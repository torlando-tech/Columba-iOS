"""P1 #2 (ne-python-architecture-review): an identity switch must rebind the
durable inbox + GRDB store connections.

Bug: `_set_inbox_path` / `_set_grdb_store` set the new per-identity path and then
call `InboxStore.set_path()` / `_open_grdb()`. But both openers early-return when a
connection already exists, so after an in-NE identity switch (A -> B, same process)
the module keeps holding identity A's SQLite connection and writes identity B's
durable events into A's database. This is a silent cross-identity data leak.

These tests load fresh copies of the import-safe `app/rns_bridge.py` module with
test-only runtime doubles. They assert against rows in REAL temp files opened by
an independent connection, not against the internals.
"""

import json
import mmap
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import types
import unittest
from unittest import mock
from pathlib import Path

try:
    from Tests.static.bridge_test_support import load_bridge
    from Tests.static.synthetic_user_state import make_grdb_store
    from app.inbound_persistence import InboxStore
except ModuleNotFoundError:  # Direct script invocation puts Tests/static on sys.path.
    from bridge_test_support import load_bridge
    from synthetic_user_state import make_grdb_store
    from app.inbound_persistence import InboxStore

ROOT = Path(__file__).resolve().parents[2]

_INBOX_TABLE = """CREATE TABLE IF NOT EXISTS ne_inbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
)"""


class RnsBridgePersistenceTest(unittest.TestCase):
    """Identity switch must rebind the durable inbox/GRDB connections."""

    def setUp(self):
        self._fresh()

    def _fresh(self):
        """Build a clean namespace for the persistence functions."""
        ns = {
            "Any": object,
            "os": __import__("os"),
            "sqlite3": sqlite3,
            "json": json,
            "time": time,
            "threading": threading,
            "RNS": types.SimpleNamespace(
                log=lambda *a, **k: None,
                LOG_ERROR=0,
                LOG_WARNING=0,
            ),
            "_inbox_store": InboxStore(post=lambda name: None, log=lambda message, level: None),
            "_post_darwin": lambda *args: None,
            "_durable_mode": False,
            "_grdb_path": None,
            "_grdb_conn": None,
            "_grdb_bound_path": None,
            "_grdb_lock": threading.Lock(),
        }
        self.ns = load_bridge(ns)

    # -- real-file helper ------------------------------------------------

    def _create_store(self, path):
        """Create the ne_inbox table in a real file (independent connection)."""
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(_INBOX_TABLE)
            conn.commit()
        finally:
            conn.close()

    def _inbox_count(self, path):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(_INBOX_TABLE)
            cur = conn.execute("SELECT COUNT(*) FROM ne_inbox")
            return cur.fetchone()[0]
        finally:
            conn.close()

    # -- inbox: write lands in the file the path currently points at -----

    def test_inbox_write_lands_in_current_path(self):
        a = self._test_dir() / "a.db"
        b = self._test_dir() / "b.db"
        self._create_store(a)
        self._create_store(b)

        self.ns["_set_inbox_path"](str(a))
        self.ns["_put"]("state", note="at-a")

        self.assertEqual(1, self._inbox_count(a), "write should land in A while pointed at A")
        self.assertEqual(0, self._inbox_count(b), "B should be empty while pointed at A")

    def test_inbox_path_switch_rebinds_to_new_file(self):
        """Switching the path to B must move subsequent writes to B, not A."""
        a = self._test_dir() / "a.db"
        b = self._test_dir() / "b.db"
        self._create_store(a)
        self._create_store(b)

        self.ns["_set_inbox_path"](str(a))
        self.ns["_put"]("state", note="at-a")
        self.assertEqual(1, self._inbox_count(a))

        # In-NE identity switch: point the same running module at B.
        self.ns["_set_inbox_path"](str(b))
        self.ns["_put"]("state", note="at-b")

        self.assertEqual(
            1, self._inbox_count(b),
            "after switching to B, the write must land in B's store",
        )
        self.assertEqual(
            1, self._inbox_count(a),
            "A must NOT receive B's write (would be a cross-identity leak)",
        )

    def test_store_rebinds_when_path_changes(self):
        """The extracted store must reopen when the identity path changes."""
        a = self._test_dir() / "a.db"
        b = self._test_dir() / "b.db"
        self._create_store(a)
        self._create_store(b)

        store = self.ns["_inbox_store"]
        store.set_path(str(a))
        self.assertIsNotNone(store.connection, "should open a conn at A")
        store.set_path(str(b))

        # The live connection must now target B: writing through it lands in B.
        with store._lock:
            store.connection.execute(
                "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?, ?, ?)",
                ("state", json.dumps({"t": time.time()}), time.time()),
            )
            store.connection.commit()

        self.assertEqual(
            1, self._inbox_count(b),
            "the re-opened connection must write to B, not the stale A",
        )
        self.assertEqual(0, self._inbox_count(a))

    def test_buffered_announces_stay_with_their_originating_identity(self):
        """A queued announce must not be flushed into the next identity's DB."""
        a = self._test_dir() / "announce-a.db"
        b = self._test_dir() / "announce-b.db"
        self._create_store(a)
        self._create_store(b)

        store = self.ns["_inbox_store"]
        store._announce_flush_interval = 600.0
        store._announce_flush_max = 10_000
        store._announce_last_flush = float("inf")
        store.set_path(str(a))
        store.queue_announce({"dest_hash": "a" * 32, "app_data": "from-a", "t": 1.0})
        store.set_path(str(b))
        store.flush()

        self.assertEqual(0, self._inbox_count(b), "B must not receive A's buffered announce")
        self.assertEqual(0, self._inbox_count(a), "A's announce remains buffered while A is inactive")

        store.set_path(str(a))
        store.flush()
        conn = sqlite3.connect(str(a))
        try:
            rows = conn.execute("SELECT kind, payload FROM ne_inbox").fetchall()
        finally:
            conn.close()
        self.assertEqual(1, len(rows))
        self.assertEqual("announce", rows[0][0])
        self.assertEqual("from-a", json.loads(rows[0][1])["app_data"])
        self.assertEqual(0, self._inbox_count(b))

    def test_in_flight_announce_is_retained_after_identity_switch(self):
        """A batch already removed from the buffer must still honor ownership."""
        a = self._test_dir() / "in-flight-a.db"
        b = self._test_dir() / "in-flight-b.db"
        self._create_store(a)
        self._create_store(b)

        store = self.ns["_inbox_store"]
        store._announce_flush_interval = 600.0
        store._announce_flush_max = 10_000
        store._announce_last_flush = float("inf")
        store.set_path(str(a))
        store.queue_announce({"dest_hash": "a" * 32, "app_data": "from-a", "t": 1.0})

        original_append = store._append_announces
        entered = threading.Event()
        resume = threading.Event()
        self.addCleanup(resume.set)

        def delayed_append(batch, path, generation):
            entered.set()
            if not resume.wait(5.0):
                raise TimeoutError("timed out waiting to resume announce append")
            original_append(batch, path, generation)

        store._append_announces = delayed_append
        flushed = threading.Thread(target=store.flush)
        flushed.start()
        self.assertTrue(entered.wait(5.0), "flush did not reach the append seam")
        store.set_path(str(b))
        resume.set()
        flushed.join(5.0)
        store._append_announces = original_append
        self.assertFalse(flushed.is_alive(), "flush did not finish")

        self.assertEqual(0, self._inbox_count(b))
        self.assertEqual(0, self._inbox_count(a))
        store.set_path(str(a))
        store.flush()
        conn = sqlite3.connect(str(a))
        try:
            rows = conn.execute("SELECT kind, payload FROM ne_inbox").fetchall()
        finally:
            conn.close()
        self.assertEqual(1, len(rows))
        self.assertEqual("from-a", json.loads(rows[0][1])["app_data"])
        self.assertEqual(0, self._inbox_count(b))

    # -- grdb: same rebind discipline ------------------------------------

    def test_grdb_path_switch_rebinds_to_new_file(self):
        """The GRDB store must rebind on a path switch, mirroring the inbox fix."""
        a = self._test_dir() / "grdb_a.db"
        b = self._test_dir() / "grdb_b.db"
        self._create_grdb_store(a)
        self._create_grdb_store(b)

        self.ns["_set_grdb_store"](str(a))
        self.assertIsNotNone(self.ns["_grdb_conn"], "should open a GRDB conn at A")

        self.ns["_set_grdb_store"](str(b))

        # The live GRDB connection must now target B.
        with self.ns["_grdb_lock"]:
            self.ns["_grdb_conn"].execute(
                "INSERT INTO messages (message_id, packed) VALUES (?, ?)",
                (b"mid-b", b"packed-b"),
            )
            self.ns["_grdb_conn"].commit()

        self.assertEqual(
            1, self._grdb_count(b),
            "after switching the GRDB store to B, writes must land in B",
        )
        self.assertEqual(
            0, self._grdb_count(a),
            "A must NOT receive B's write (cross-identity GRDB leak)",
        )

    # -- grdb real-file helpers -----------------------------------------

    def _create_grdb_store(self, path):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS messages (message_id BLOB, packed BLOB)")
            conn.execute("CREATE TABLE IF NOT EXISTS conversations (is_pinned INTEGER NOT NULL DEFAULT 0)")
            conn.commit()
        finally:
            conn.close()

    def _grdb_count(self, path):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS messages (message_id BLOB, packed BLOB)")
            cur = conn.execute("SELECT COUNT(*) FROM messages")
            return cur.fetchone()[0]
        finally:
            conn.close()

    # -- temp dir helper --------------------------------------------------

    def _test_dir(self):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="rns_persist_"))
        self.addCleanup(self._rmtree, d)
        return d

    @staticmethod
    def _rmtree(d):
        import shutil
        shutil.rmtree(d, ignore_errors=True)


class RnsBridgeStartPersistenceModeTest(unittest.TestCase):
    """P1 #1 (ne-python-architecture-review): the Python API default start()
    must not enter durable mode.

    `start()` takes an explicit `host_persistence` opt-in and defaults to
    "in_process", so callers that do not opt in must leave `_durable_mode` off.
    This is the Python API default for standalone in-process callers, not the
    iOS app's foreground hosting path: app foreground and background commands
    both dispatch through the shared `PythonNodeEngine`, use the shared
    App-Group config directory and pass `host_persistence: "ne"`; the app also
    starts `NodeInboundReplay` without checking the hosting mode. Persistence
    must remain explicit: the NE and shared app engine pass it, while the
    Python API default leaves it off.

    These tests drive the real `start()` through its persistence-wiring section:
    the stubbed `RNS.Reticulum` raises a sentinel, which `start`'s `finally`
    restores `signal.signal` on, and which stops the run before any identity or
    router work. We then assert on `_durable_mode` + the inbox path globals.
    """

    class _StopAfterPersistence(Exception):
        """Sentinel raised by the stubbed RNS.Reticulum to stop start() right
        after the persistence globals are wired."""

    def _build(self):
        ns = {
            "Any": object,
            "os": __import__("os"),
            "sqlite3": sqlite3,
            "json": json,
            "time": time,
            "threading": threading,
            "RNS": types.SimpleNamespace(
                log=lambda *a, **k: None,
                LOG_ERROR=0,
                LOG_WARNING=0,
                Reticulum=lambda *a, **k: (_ for _ in ()).throw(
                    self._StopAfterPersistence()
                ),
            ),
            "LXMF": types.SimpleNamespace(),
            "_lock": threading.Lock(),
            "_state": {
                "started": False,
                "reticulum": None,
                "router": None,
                "identity": None,
                "destination": None,
                "handler": None,
                "config_dir": None,
            },
            "_inbox_store": InboxStore(post=lambda name: None, log=lambda message, level: None),
            "_post_darwin": lambda *args: None,
            "_durable_mode": False,
            "_grdb_path": None,
            "_grdb_conn": None,
            "_grdb_bound_path": None,
            "_grdb_lock": threading.Lock(),
            "_NE_WIRE_MARKER_PREFIX": b"NE-WIRE-V1:",
            "_NE_WIRE_DIRECTORY_NAME": "ne-wire",
            "_local_info": lambda: {},
            "_uninstall_native_stamp_search": lambda: None,
        }
        return load_bridge(ns)

    def test_start_default_keeps_inprocess_mode(self):
        ns = self._build()
        cfg = self._temp_config_dir()
        with self.assertRaises(self._StopAfterPersistence):
            ns["start"](
                config_dir=str(cfg),
                identity_path=str(cfg / "identity"),
                display_name="host",
            )
        self.assertFalse(
            ns["_durable_mode"],
            "default Python API start must NOT enter durable mode",
        )
        self.assertIsNone(
            ns["_inbox_store"].path,
            "default start must not point the durable inbox at a store",
        )
        self.assertIsNone(
            ns["_grdb_path"],
            "default start must not point the GRDB store at a file",
        )

    def test_start_ne_mode_reconciles_ingress_retry_queue(self):
        ns = self._build()
        cfg = self._temp_config_dir()
        db = cfg / "lxmf-swift.db"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TABLE messages (message_id BLOB PRIMARY KEY, packed_lxmf BLOB)"
            )
            conn.execute(
                "CREATE TABLE conversations (is_pinned INTEGER NOT NULL DEFAULT 0)"
            )
            mid = b"\xaa" * 32
            conn.execute(
                "INSERT OR REPLACE INTO messages (message_id, packed_lxmf) VALUES (?, ?)",
                (mid, b"inline-wire"),
            )
            conn.commit()
        finally:
            conn.close()
        queue = cfg / "ingress-retry.jsonl"
        queue.write_text(
            json.dumps({"message_id_hex": mid.hex(), "packed_hex": "01"}) + "\n",
            encoding="utf-8",
        )
        legacy_dir = cfg / "ingress-retry-packed"
        legacy_dir.mkdir()
        orphan = legacy_dir / "orphan.bin"
        orphan.write_bytes(b"leftover")

        checkpoints = []
        ns["_diag_append"] = checkpoints.append
        ns["_committed_wire_references"] = mock.Mock()
        ns["_collect_sibling_wire_references"] = mock.Mock()
        with self.assertRaises(self._StopAfterPersistence):
            ns["start"](
                config_dir=str(cfg),
                identity_path=str(cfg / "identity"),
                display_name="host",
                host_persistence="ne",
            )
        ns["_committed_wire_references"].assert_not_called()
        ns["_collect_sibling_wire_references"].assert_not_called()
        self.assertEqual(
            [line.split("stage=")[-1] for line in checkpoints],
            ["storage", "ingress", "reticulum"],
        )
        self.assertEqual(
            "", queue.read_text(encoding="utf-8"),
            "startup must clear an already-committed ingress-retry record",
        )
        self.assertFalse(
            orphan.exists(),
            "startup must remove unreferenced legacy ingress sidecars",
        )

    def test_start_ne_mode_enables_durable(self):
        ns = self._build()
        cfg = self._temp_config_dir()
        with self.assertRaises(self._StopAfterPersistence):
            ns["start"](
                config_dir=str(cfg),
                identity_path=str(cfg / "identity"),
                display_name="host",
                host_persistence="ne",
            )
        self.assertTrue(
            ns["_durable_mode"],
            "NE host_persistence must enable durable mode",
        )
        self.assertEqual(
            str(cfg / "ne-inbox.db"),
            ns["_inbox_store"].path,
            "NE mode must point the inbox at <config_dir>/ne-inbox.db",
        )
        self.assertEqual(
            str(cfg / "lxmf-swift.db"),
            ns["_grdb_path"],
            "NE mode must point the GRDB store at <config_dir>/lxmf-swift.db",
        )

    def _temp_config_dir(self):
        import tempfile

        d = Path(tempfile.mkdtemp(prefix="rns_start_cfg_"))
        self.addCleanup(self._rmtree, d)
        return d

    @staticmethod
    def _rmtree(d):
        import shutil

        shutil.rmtree(d, ignore_errors=True)


class RnsBridgeIngressRetryTest(unittest.TestCase):
    """P1 #4 (ne-python-architecture-review): a failed inbound GRDB write must
    not permanently drop the accepted message.

    The legacy `_delivery_callback` failure branch logged "message lost until the
    peer re-sends" and returned, dropping the content. The real failure mode: the
    NE sets `_grdb_path` to the shared dir, but the app hasn't launched / migrated
    the store file yet, so `_open_grdb`'s isfile guard leaves the connection None
    and the write fails. The fix retains the raw artifact durably in a NE-owned
    JSONL file (`ingress-retry.jsonl`, next to the store) and re-projects it into
    the store as soon as the store file is reachable again. The file is NE-owned
    (the app's `drain_inbox` never touches it) and the projection is idempotent
    (INSERT OR REPLACE by message_id), so a retried message is not double-inserted.
    """

    _PACKED_SIZE = 10 * 1024 * 1024
    _PATTERN = bytes(((i % 251) + 1) for i in range(64 * 1024))
    _PATTERN_REPEATS = _PACKED_SIZE // len(_PATTERN)

    def _build(self):
        ns = {
            "Any": object,
            "os": __import__("os"),
            "sqlite3": sqlite3,
            "json": json,
            "hashlib": __import__("hashlib"),
            "time": time,
            "threading": threading,
            "types": types,
            "mmap": __import__("mmap"),
            "RNS": types.SimpleNamespace(log=lambda *a, **k: None, LOG_ERROR=0, LOG_DEBUG=1),
            "_grdb_path": None,
            "_grdb_conn": None,
            "_grdb_bound_path": None,
            "_grdb_lock": threading.Lock(),
            "_GRDB_STATE_DELIVERED": 0x08,
        }
        return load_bridge(ns)

    def _msg(self, *, src: bytes = b"aa" * 32, dst: bytes = b"bb" * 32, content: bytes = b"hello"):
        return types.SimpleNamespace(
            hash=b"cc" * 32,
            source_hash=src,
            destination_hash=dst,
            title=b"t",
            content=content,
            signature=b"sig",
            stamp=None,
            timestamp=1234.0,
            method=4,
            rssi=None,
            snr=None,
            q=None,
            packed=b"\x01\x02\x03packed-lxmf-wire",
        )

    def _artifact_lines(self, ns):
        path = ns["_ingress_retry_path"]()
        if path is None or not os.path.isfile(path):
            return []
        with open(path, "r", encoding="utf-8") as fh:
            return [line for line in fh.read().splitlines() if line.strip()]

    def test_failed_grdb_write_retains_artifact_durable(self):
        ns = self._build()
        store_dir = self._dir()
        store = store_dir / "lxmf-swift.db"
        # NE points at the shared dir, but the app has not created the store yet.
        ns["_grdb_path"] = str(store)

        self.assertFalse(
            ns["_write_inbound_to_grdb"](self._msg()),
            "the GRDB write must fail while the store file is absent",
        )
        lines = self._artifact_lines(ns)
        self.assertEqual(1, len(lines),
                         "a failed GRDB write must retain a durable artifact (not drop the message)")
        payload = json.loads(lines[0])
        self.assertEqual(b"\x01\x02\x03packed-lxmf-wire", bytes.fromhex(payload["packed_hex"]),
                         "the retained artifact must carry the raw packed wire for re-projection")

    def test_retry_projects_into_store_and_clears_artifact(self):
        ns = self._build()
        store_dir = self._dir()
        store = store_dir / "lxmf-swift.db"
        self._make_grdb(store)  # app has now launched + created the store
        ns["_grdb_path"] = str(store)

        # 1) First write before the store existed would have failed; here we
        #    pre-seed the artifact to simulate that earlier failed delivery.
        self._store_artifact_directly(ns, self._msg())
        self.assertEqual(1, len(self._artifact_lines(ns)))

        # 2) Store is now reachable -> retry projects the artifact into it.
        projected = ns["_retry_pending_ingress"]()
        self.assertGreaterEqual(projected, 1, "retry must project the retained artifact into the store")
        self.assertEqual(0, len(self._artifact_lines(ns)),
                         "a successfully projected artifact must be cleared from the file")
        self.assertEqual(1, self._grdb_message_count(store),
                         "the message must land in the GRDB store, not be lost")

    def test_retry_is_idempotent(self):
        """Re-running the retry must not double-insert an already-projected row."""
        ns = self._build()
        store_dir = self._dir()
        store = store_dir / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)
        self._store_artifact_directly(ns, self._msg())

        ns["_retry_pending_ingress"]()
        first = self._grdb_message_count(store)
        self.assertEqual(1, first)
        # No artifacts remain, so a second retry is a no-op.
        ns["_retry_pending_ingress"]()
        self.assertEqual(1, self._grdb_message_count(store),
                         "a retried message must be projected exactly once (idempotent)")

    def test_retry_identity_switch_aborts_without_cross_identity_write(self):
        ns = self._build()
        root = self._dir()
        a_dir = root / "a"
        b_dir = root / "b"
        a = a_dir / "lxmf-swift.db"
        b = b_dir / "lxmf-swift.db"
        self._make_grdb(a)
        self._make_grdb(b)
        ns["_set_grdb_store"](str(a))

        first = self._msg(content=b"first")
        first.hash = b"\x11" * 32
        second = self._msg(content=b"second")
        second.hash = b"\x22" * 32
        self._store_artifact_directly(ns, first)
        self._store_artifact_directly(ns, second)

        original_write = ns["_write_inbound_to_grdb_impl"]
        writes = 0

        def switch_after_first(message, **kwargs):
            nonlocal writes
            result = original_write(message, **kwargs)
            writes += 1
            if writes == 1:
                ns["_set_grdb_store"](str(b))
            return result

        ns["_write_inbound_to_grdb_impl"] = switch_after_first
        ns["_retry_pending_ingress"]()

        with sqlite3.connect(str(a)) as conn:
            a_ids = {row[0] for row in conn.execute("SELECT message_id FROM messages")}
        with sqlite3.connect(str(b)) as conn:
            b_ids = {row[0] for row in conn.execute("SELECT message_id FROM messages")}
        self.assertEqual({first.hash}, a_ids)
        self.assertEqual(set(), b_ids, "identity B must not receive A's retry pass")

        queue = a_dir / "ingress-retry.jsonl"
        retained = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            {first.hash.hex(), second.hash.hex()},
            {record["message_id_hex"] for record in retained},
            "an aborted pass must retain every retry record",
        )

    def test_initial_write_identity_switch_retains_in_originating_identity(self):
        ns = self._build()
        root = self._dir()
        a_dir = root / "a"
        b_dir = root / "b"
        a = a_dir / "lxmf-swift.db"
        b = b_dir / "lxmf-swift.db"
        self._make_grdb(a)
        self._make_grdb(b)
        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))

        msg = self._msg(content=b"origin-a")
        msg.hash = b"\x33" * 32
        msg.destination_hash = b"\xaa" * 32

        def fail_and_switch(message, **kwargs):
            ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xbb" * 32)}
            ns["_grdb_path"] = str(b)
            ns["_ingress_retry_generation"] = 2
            ns["_ingress_retry_store"].set_path(str(b))
            return False

        real_impl = ns["_write_inbound_to_grdb_impl"]
        ns["_write_inbound_to_grdb_impl"] = fail_and_switch
        self.assertFalse(ns["_write_inbound_to_grdb"](msg))
        ns["_write_inbound_to_grdb_impl"] = real_impl

        a_queue = a_dir / "ingress-retry.jsonl"
        self.assertTrue(a_queue.is_file(), "artifact must land in A's queue")
        record = json.loads(a_queue.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual("aa" * 32, record["identity_hash"])
        self.assertEqual(str(a), record["database_path"])
        self.assertEqual(1, record["generation"])
        self.assertFalse((b_dir / "ingress-retry.jsonl").exists(),
                         "artifact must not land in B's queue")
        self.assertEqual(0, self._grdb_message_count(a))
        self.assertEqual(0, self._grdb_message_count(b))

        self.assertEqual(0, ns["_retry_pending_ingress"](),
                         "retry under B must not project A's artifact")
        self.assertEqual(0, self._grdb_message_count(b))
        self.assertEqual(1, len(a_queue.read_text(encoding="utf-8").splitlines()))

        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))
        self.assertEqual(1, ns["_retry_pending_ingress"]())
        self.assertEqual(1, self._grdb_message_count(a))
        self.assertEqual(0, self._grdb_message_count(b))

    def test_durable_record_retries_after_same_identity_restart(self):
        # Same-process stop/start bumps _ingress_retry_generation while the
        # identity and database stay the same. Durable records must still
        # project; generation is a session counter, not durable provenance.
        ns = self._build()
        root = self._dir()
        a_dir = root / "a"
        a = a_dir / "lxmf-swift.db"
        self._make_grdb(a)
        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))

        msg = self._msg(content=b"restart-a")
        msg.hash = b"\x55" * 32
        msg.destination_hash = b"\xaa" * 32

        def fail(message, **kwargs):
            return False

        real_impl = ns["_write_inbound_to_grdb_impl"]
        ns["_write_inbound_to_grdb_impl"] = fail
        self.assertFalse(ns["_write_inbound_to_grdb"](msg))
        ns["_write_inbound_to_grdb_impl"] = real_impl

        a_queue = a_dir / "ingress-retry.jsonl"
        self.assertTrue(a_queue.is_file(), "artifact must be retained")
        record = json.loads(a_queue.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(1, record["generation"])

        # Restart: same identity and database, generation counter moved on.
        ns["_ingress_retry_generation"] = 2
        self.assertEqual(1, ns["_retry_pending_ingress"]())
        self.assertEqual(1, self._grdb_message_count(a))
        self.assertEqual([], a_queue.read_text(encoding="utf-8").splitlines())

    def test_relocated_store_projects_record_with_stale_database_path(self):
        # Same identity, store moved to a new absolute path: the durable
        # ownership is the identity hash, so a record stamped with the old
        # path must still project into the relocated store.
        ns = self._build()
        root = self._dir()
        old_dir = root / "old"
        new_dir = root / "new"
        old = old_dir / "lxmf-swift.db"
        new = new_dir / "lxmf-swift.db"
        self._make_grdb(old)
        self._make_grdb(new)
        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(old)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(old))

        stale_msg = self._msg(content=b"relocated-stale")
        stale_msg.hash = b"\x66" * 32
        stale_msg.destination_hash = b"\xaa" * 32
        self._store_artifact_directly(ns, stale_msg)
        stale_line = (old_dir / "ingress-retry.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()[0]
        self.assertEqual(str(old), json.loads(stale_line)["database_path"])

        # Relocate the store; a fresh record is retained under the new path.
        ns["_grdb_path"] = str(new)
        ns["_ingress_retry_generation"] = 2
        ns["_ingress_retry_store"].set_path(str(new))
        valid_msg = self._msg(content=b"relocated-valid")
        valid_msg.hash = b"\x77" * 32
        valid_msg.destination_hash = b"\xaa" * 32
        self._store_artifact_directly(ns, valid_msg)
        new_queue = new_dir / "ingress-retry.jsonl"
        new_queue.write_text(
            stale_line + "\n" + new_queue.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        self.assertEqual(2, ns["_retry_pending_ingress"]())
        self.assertEqual(2, self._grdb_message_count(new))
        self.assertEqual(0, self._grdb_message_count(old))
        self.assertEqual([], new_queue.read_text(encoding="utf-8").splitlines())

    def test_stale_identity_record_quarantined_while_valid_record_projects(self):
        # A record owned by identity A sitting ahead of a valid B record must
        # not abort the pass: B projects, A's record is preserved, and
        # restoring A projects it exactly once.
        ns = self._build()
        root = self._dir()
        a_dir = root / "a"
        b_dir = root / "b"
        a = a_dir / "lxmf-swift.db"
        b = b_dir / "lxmf-swift.db"
        self._make_grdb(a)
        self._make_grdb(b)

        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))
        a_msg = self._msg(content=b"owned-by-a")
        a_msg.hash = b"\x88" * 32
        a_msg.destination_hash = b"\xaa" * 32
        self._store_artifact_directly(ns, a_msg)
        a_line = (a_dir / "ingress-retry.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()[0]

        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xbb" * 32)}
        ns["_grdb_path"] = str(b)
        ns["_ingress_retry_generation"] = 2
        ns["_ingress_retry_store"].set_path(str(b))
        b_msg = self._msg(content=b"owned-by-b")
        b_msg.hash = b"\x99" * 32
        b_msg.destination_hash = b"\xbb" * 32
        self._store_artifact_directly(ns, b_msg)
        b_queue = b_dir / "ingress-retry.jsonl"
        b_queue.write_text(
            a_line + "\n" + b_queue.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        self.assertEqual(1, ns["_retry_pending_ingress"]())
        self.assertEqual(1, self._grdb_message_count(b))
        self.assertEqual(0, self._grdb_message_count(a))
        retained = [json.loads(line) for line in b_queue.read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([a_msg.hash.hex()],
                         [record["message_id_hex"] for record in retained])

        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))
        # A's queue still holds its original line; the quarantined copy in
        # B's queue is not re-projected under A (different queue file).
        self.assertEqual(1, ns["_retry_pending_ingress"]())
        self.assertEqual(1, self._grdb_message_count(a))
        self.assertEqual(1, self._grdb_message_count(b))

    def test_initial_write_large_wire_sidecar_uses_originating_identity(self):
        ns = self._build()
        root = self._dir()
        a_dir = root / "a"
        b_dir = root / "b"
        a = a_dir / "lxmf-swift.db"
        b = b_dir / "lxmf-swift.db"
        self._make_grdb(a)
        self._make_grdb(b)
        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))

        msg = self._msg(content=b"large-a")
        msg.hash = b"\x44" * 32
        msg.destination_hash = b"\xaa" * 32
        msg.packed = b"\x07" * 70_000

        def fail_and_switch(message, **kwargs):
            ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xbb" * 32)}
            ns["_grdb_path"] = str(b)
            ns["_ingress_retry_generation"] = 2
            ns["_ingress_retry_store"].set_path(str(b))
            return False

        real_impl = ns["_write_inbound_to_grdb_impl"]
        ns["_write_inbound_to_grdb_impl"] = fail_and_switch
        self.assertFalse(ns["_write_inbound_to_grdb"](msg))
        ns["_write_inbound_to_grdb_impl"] = real_impl

        sidecar = a_dir / "ne-wire" / (msg.hash.hex() + ".lxmf")
        self.assertTrue(sidecar.is_file(), "large wire sidecar must use A's captured path")
        self.assertFalse((b_dir / "ne-wire" / (msg.hash.hex() + ".lxmf")).exists())
        self.assertEqual(0, ns["_retry_pending_ingress"]())
        self.assertEqual(0, self._grdb_message_count(b))

        ns["_state"] = {"identity": types.SimpleNamespace(hash=b"\xaa" * 32)}
        ns["_grdb_path"] = str(a)
        ns["_ingress_retry_generation"] = 1
        ns["_ingress_retry_store"].set_path(str(a))
        self.assertEqual(1, ns["_retry_pending_ingress"]())
        self.assertEqual(1, self._grdb_message_count(a))
        self.assertEqual(0, self._grdb_message_count(b))

    def test_single_legacy_wire_stays_bounded_through_retry(self):
        ns = self._build()
        store = self._dir() / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)
        wire = bytes(range(256)) * 32768
        mid = b"a" * 32
        self._write_queue_records(ns, [{
            "packed_hex": wire.hex(), "message_id_hex": mid.hex(),
            "source_hash_hex": "11" * 16, "destination_hash_hex": "22" * 16,
        }])
        tracemalloc.start()
        try:
            ns["_cleanup_ingress_retry_store"]()
            self.assertEqual(ns["_retry_pending_ingress"](), 1)
            self.assertLess(tracemalloc.get_traced_memory()[1], 4 * 1024 * 1024)
        finally:
            tracemalloc.stop()
        ns["_grdb_conn"].close()
        self.assertEqual(self._artifact_lines(ns), [])
        self.assertEqual(Path(ns["_ne_wire_path"](mid.hex() + ".lxmf")).read_bytes(), wire)

    def test_migrated_wire_retries_after_insert_failure_without_restart(self):
        ns = self._build()
        store = self._dir() / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)
        mid = b"r" * 32
        wire = bytes(range(256)) * 2048
        self._write_queue_records(ns, [{
            "packed_hex": wire.hex(), "message_id_hex": mid.hex(),
            "source_hash_hex": "11" * 16, "destination_hash_hex": "22" * 16,
        }])
        ns["_cleanup_ingress_retry_store"]()
        record = json.loads(self._artifact_lines(ns)[0])
        source = Path(ns["_ingress_retry_sidecar_path"](record))
        self.assertTrue(source.exists())
        with sqlite3.connect(store) as db:
            db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON messages
                          BEGIN SELECT RAISE(ABORT, 'transient failure'); END""")
        self.assertEqual(ns["_retry_pending_ingress"](), 0)
        self.assertFalse(source.exists())
        name = ns["_ne_wire_filename"](mid)
        self.assertEqual(Path(ns["_ne_wire_path"](name)).read_bytes(), wire)
        self.assertEqual(json.loads(self._artifact_lines(ns)[0]), record)
        with sqlite3.connect(store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM conversations").fetchone(), (0,))
            db.execute("DROP TRIGGER fail_insert")
        self.assertEqual(ns["_retry_pending_ingress"](), 1)
        self.assertEqual(self._artifact_lines(ns), [])
        with sqlite3.connect(store) as db:
            self.assertEqual(db.execute("SELECT packed_lxmf FROM messages WHERE message_id = ?",
                                        (mid,)).fetchone(), (ns["_ne_wire_marker"](name),))
            self.assertEqual(db.execute("SELECT unread_count FROM conversations").fetchall(), [(1,)])
        self.assertEqual(Path(ns["_ne_wire_path"](name)).read_bytes(), wire)
        ns["_grdb_conn"].close()

    def test_failed_migration_preserves_original_and_removes_staging(self):
        ns = self._build()
        ns["_grdb_path"] = str(self._dir() / "lxmf-swift.db")
        self._write_queue_records(ns, [{"packed_hex": "01" * 600000, "message_id_hex": "ab" * 32}])
        queue = Path(ns["_ingress_retry_path"]())
        original = queue.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("no space")):
            ns["_cleanup_ingress_retry_store"]()
        self.assertEqual(queue.read_bytes(), original)
        self.assertFalse(list(Path(ns["_ingress_retry_sidecar_dir"]()).iterdir()))
        self.assertEqual(ns["_retry_pending_ingress"](), 0)
        self.assertEqual(queue.read_bytes(), original)

    def test_startup_cleanup_streams_large_pending_queue(self):
        """A large ingress-retry queue must not be buffered whole into the NE
        process at startup; the NE has a ~50 MB jetsam limit while the foreground
        app has none, which made a large queue crash the NE in a relaunch loop."""
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        committed = b"\xaa" * 32
        self._insert_message_row(store, committed, b"committed-wire")
        payload_hex = self._PATTERN[:32 * 1024].hex()  # 64 KiB hex wire per row
        queue = Path(ns["_ingress_retry_path"]())
        queue.parent.mkdir(parents=True, exist_ok=True)
        with open(queue, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "message_id_hex": committed.hex(),
                "packed_hex": "01",
            }) + "\n")
            for i in range(256):
                fh.write(json.dumps({
                    "message_id_hex": f"{i + 1:064x}",
                    "packed_hex": payload_hex,
                }) + "\n")

        tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        try:
            ns["_cleanup_ingress_retry_store"]()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(
            peak - baseline,
            4 * 1024 * 1024,
            "startup cleanup must stream the queue one record at a time",
        )
        lines = self._artifact_lines(ns)
        self.assertEqual(256, len(lines),
                         "cleanup must drop only the committed record")
        self.assertNotIn(
            committed.hex(),
            [json.loads(line).get("message_id_hex") for line in lines],
            "committed record must not survive cleanup",
        )

    def test_startup_cleanup_skips_copy_for_unchanged_queue(self):
        """An unchanged queue must not be copied and fsynced on every startup,
        and stale temp files must be removed before any rewrite could need space."""
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        queue = Path(ns["_ingress_retry_path"]())
        queue.parent.mkdir(parents=True, exist_ok=True)
        record = json.dumps({
            "message_id_hex": (b"\xbb" * 32).hex(),
            "packed_hex": "01",
        })
        queue.write_text(record + "\n", encoding="utf-8")
        stale_tmp = queue.with_name(queue.name + ".tmp-stale")
        stale_tmp.write_text("stale", encoding="utf-8")

        with mock.patch.object(os, "fsync") as fsync:
            ns["_cleanup_ingress_retry_store"]()
        self.assertFalse(fsync.called,
                         "unchanged queue cleanup must not fsync a temp copy")
        self.assertEqual(record + "\n", queue.read_text(encoding="utf-8"))
        self.assertFalse(stale_tmp.exists(),
                         "stale queue temp files must be cleaned before a rewrite")

    def test_retry_streams_large_pending_queue(self):
        """The periodic retry pass must also stream the queue; buffering every
        record made the NE jetsam after startup cleanup survived."""
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        payload_hex = self._PATTERN[:32 * 1024].hex()
        queue = Path(ns["_ingress_retry_path"]())
        queue.parent.mkdir(parents=True, exist_ok=True)
        with open(queue, "w", encoding="utf-8") as fh:
            for i in range(256):
                mid = (i + 1).to_bytes(32, "big")
                fh.write(json.dumps({
                    "message_id_hex": mid.hex(),
                    "source_hash_hex": (b"\x11" * 32).hex(),
                    "destination_hash_hex": (b"\x22" * 32).hex(),
                    "title_hex": "",
                    "content_hex": b"hello".hex(),
                    "signature_hex": (b"\x33" * 64).hex(),
                    "stamp_hex": None,
                    "timestamp": 1_700_000_000.0,
                    "method": 4,
                    "skip_conversation": False,
                    "packed_hex": payload_hex,
                }) + "\n")

        tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        try:
            projected = ns["_retry_pending_ingress"]()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(256, projected)
        self.assertLess(
            peak - baseline,
            4 * 1024 * 1024,
            "ingress retry must not retain payload-sized records across the queue",
        )
        self.assertEqual(0, len(self._artifact_lines(ns)))
        self.assertEqual(256, self._grdb_message_count(store))

    def test_retry_merges_lines_appended_during_projection_and_dedupes(self):
        """A delivery that fails and appends while retry projects must survive,
        while duplicates of snapshot/failed lines must not be doubled."""
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        good_fields = ns["_ingress_retry_fields"](self._msg())
        self.assertIsNotNone(good_fields)
        good_line = json.dumps(good_fields)
        bad_line = json.dumps({"message_id_hex": "not-hex", "packed_hex": "01"})
        new_bad_line = json.dumps({"message_id_hex": "also-not-hex", "packed_hex": "02"})
        queue_path = ns["_ingress_retry_path"]()
        self.assertIsNotNone(queue_path)
        os.makedirs(os.path.dirname(queue_path), exist_ok=True)
        with open(queue_path, "w", encoding="utf-8") as fh:
            fh.write(bad_line + "\n")
            fh.write(good_line + "\n")

        real_impl = ns["_write_inbound_to_grdb_impl"]
        appended = False

        def wrapper(message, **kwargs):
            nonlocal appended
            ok = real_impl(message, **kwargs)
            if not appended:
                appended = True
                with open(queue_path, "a", encoding="utf-8") as fh:
                    fh.write(bad_line + "\n")     # duplicate failed snapshot line
                    fh.write(good_line + "\n")    # duplicate successful snapshot line
                    fh.write(new_bad_line + "\n") # new failed append during the pass
            return ok

        ns["_write_inbound_to_grdb_impl"] = wrapper
        self.assertEqual(1, ns["_retry_pending_ingress"]())
        records = [json.loads(line) for line in self._artifact_lines(ns)]
        self.assertEqual(
            ["not-hex", "also-not-hex"],
            [record["message_id_hex"] for record in records],
            "new appends must merge, while duplicates of snapshot failures/successes must dedupe",
        )
        self.assertEqual(1, self._grdb_message_count(store))

    def test_duplicate_write_preserves_original_created_at(self):
        """Issue #204: a re-delivered message keeps its first receipt time.

        `created_at` is the local receipt time the app shows as "Received" on
        the message-details screen. The `INSERT OR REPLACE` refresh on a
        duplicate delivery must advance only `updated_at`; resetting
        `created_at` would silently move the displayed receipt time.
        """
        ns = self._build()
        store = self._dir() / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        # Deterministic clock: the exec'd functions resolve `time` from the
        # namespace at call time, so swap the module for a stub.
        current = [1_700_000_000.0]
        ns["time"] = types.SimpleNamespace(time=lambda: current[0])

        msg = self._msg()
        self.assertTrue(ns["_write_inbound_to_grdb_impl"](msg))
        row = self._grdb_row(store)
        self.assertEqual(1_700_000_000.0, row["created_at"])
        self.assertEqual(1_700_000_000.0, row["updated_at"])

        # Duplicate delivery an hour later (same message_id).
        current[0] = 1_700_003_600.0
        self.assertTrue(ns["_write_inbound_to_grdb_impl"](msg))
        row = self._grdb_row(store)
        self.assertEqual(
            1_700_000_000.0, row["created_at"],
            "a duplicate write must preserve the original receipt time",
        )
        self.assertEqual(
            1_700_003_600.0, row["updated_at"],
            "updated_at must still advance on a refresh",
        )

    def test_large_mmap_write_is_zero_copy(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        packed_path = self._patterned_packed_file(directory)
        with open(packed_path, "rb") as fh:
            mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                message = self._msg()
                message.packed = mapping
                message.packed_file_path = str(packed_path)
                expected_marker = (
                    ns["_NE_WIRE_MARKER_PREFIX"]
                    + (message.hash.hex() + ".lxmf").encode()
                )

                tracemalloc.start()
                baseline = tracemalloc.get_traced_memory()[0]
                try:
                    ok = ns["_write_inbound_to_grdb_impl"](message)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertTrue(ok)
                self.assertLess(
                    peak - baseline,
                    2 * 1024 * 1024,
                    "persisting a 10 MB mmap-backed wire must not copy it through Python bytes",
                )
                wire_name = message.hash.hex() + ".lxmf"
                wire_path = ns["_ne_wire_path"](wire_name)
                assert wire_path is not None
                self._assert_wire_pattern(wire_path)
                self.assertFalse(os.path.exists(packed_path),
                                 "the concluded resource file must be moved, not copied")
                self.assertEqual(
                    expected_marker,
                    self._grdb_packed_bytes(store),
                    "the row must store the sidecar marker, not the payload blob",
                )
            finally:
                mapping.close()

    def test_large_mmap_write_never_binds_blob_or_uses_blobopen(self):
        """A large packed wire must never be bound to SQLite or blob-written.

        SQLite blob bind copies into its C heap; incremental blob writes keep
        payload-sized dirty pages in memory and write the payload multiple times.
        The wire is moved to the durable file sidecar and the row stores a marker.
        """
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        real_connect = sqlite3.connect
        large_binds = []
        blob_opens = []

        class RecordingConnection:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, params=()):
                for value in params:
                    if isinstance(value, (bytes, bytearray, memoryview)) and len(value) > ns["_GRDB_LARGE_WIRE_THRESHOLD"]:
                        large_binds.append(len(value))
                return self._real.execute(sql, params)

            def blobopen(self, *args, **kwargs):
                blob_opens.append(args)
                return self._real.blobopen(*args, **kwargs)

            def commit(self):
                return self._real.commit()

        def connect(path, **kwargs):
            return RecordingConnection(real_connect(path, **kwargs))

        ns["sqlite3"] = types.SimpleNamespace(connect=connect)

        packed_path = self._patterned_packed_file(directory)
        with open(packed_path, "rb") as fh:
            mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                message = self._msg()
                message.packed = mapping
                message.packed_file_path = str(packed_path)
                self.assertTrue(ns["_write_inbound_to_grdb_impl"](message))
            finally:
                mapping.close()

        self.assertEqual([], large_binds, "SQLite must not bind a payload-sized blob")
        self.assertEqual([], blob_opens, "large write must not use incremental blob I/O")
        wire_name = message.hash.hex() + ".lxmf"
        wire_path = ns["_ne_wire_path"](wire_name)
        assert wire_path is not None
        self._assert_wire_pattern(wire_path)
        self.assertEqual(
            ns["_NE_WIRE_MARKER_PREFIX"] + wire_name.encode(),
            self._grdb_packed_bytes(store),
            "SQLite must store the sidecar marker, not the 10 MB payload",
        )

    def test_large_retry_artifact_reuses_durable_wire(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        # Store file absent -> the GRDB write fails and the artifact is retained.
        ns["_grdb_path"] = str(store)

        packed_path = self._patterned_packed_file(directory)
        with open(packed_path, "rb") as fh:
            mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                message = self._msg()
                message.packed = mapping
                message.packed_file_path = str(packed_path)

                tracemalloc.start()
                baseline = tracemalloc.get_traced_memory()[0]
                try:
                    ok = ns["_write_inbound_to_grdb"](message)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertFalse(ok)
                self.assertLess(
                    peak - baseline,
                    2 * 1024 * 1024,
                    "retaining a 10 MB mmap-backed wire must not copy it through bytes/hex",
                )
                lines = self._artifact_lines(ns)
                self.assertEqual(1, len(lines))
                payload = json.loads(lines[0])
                self.assertIn("wire_file", payload)
                self.assertNotIn("packed_file", payload)
                self.assertNotIn("packed_hex", payload)
                wire_path = ns["_ne_wire_path"](payload["wire_file"])
                assert wire_path is not None
                self._assert_wire_pattern(wire_path)
                self.assertFalse(os.path.exists(packed_path))

                self._make_grdb(store)
                self.assertEqual(1, ns["_retry_pending_ingress"]())
                self.assertEqual(0, len(self._artifact_lines(ns)))
                self.assertTrue(os.path.exists(wire_path),
                                "the durable wire must survive for the app to read")
                self._assert_wire_pattern(wire_path)
                self.assertEqual(1, self._grdb_message_count(store))
                self.assertEqual(
                    ns["_NE_WIRE_MARKER_PREFIX"] + payload["wire_file"].encode(),
                    self._grdb_packed_bytes(store),
                    "retried row must store the marker, not the payload",
                )
            finally:
                mapping.close()

    def test_large_in_memory_wire_is_streamed_to_sidecar(self):
        # A non-mapped large wire takes the chunked-copy fallback; verify the
        # copied sidecar matches nonzero source data across all chunks.
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        packed = self._PATTERN * self._PATTERN_REPEATS
        message = self._msg()
        message.packed = packed
        message.packed_file_path = None

        tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        try:
            ok = ns["_write_inbound_to_grdb_impl"](message)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertTrue(ok)
        self.assertLess(
            peak - baseline,
            2 * 1024 * 1024,
            "chunked sidecar copy must not duplicate the 10 MB wire in Python memory",
        )
        wire_name = message.hash.hex() + ".lxmf"
        wire_path = ns["_ne_wire_path"](wire_name)
        assert wire_path is not None
        self._assert_wire_pattern(wire_path)
        self.assertEqual(
            ns["_NE_WIRE_MARKER_PREFIX"] + wire_name.encode(),
            self._grdb_packed_bytes(store),
        )

    def test_write_view_to_file_handles_short_writes(self):
        ns = self._build()
        directory = self._dir()
        ns["_grdb_path"] = str(directory / "lxmf-swift.db")
        destination = directory / "wire-short.lxmf"
        payload = self._PATTERN * 4  # 256 KiB spans multiple write chunks
        view = memoryview(payload)
        real_open = open

        class ShortFile:
            def __init__(self, fh):
                self._fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._fh.close()

            def write(self, data):
                n = min(len(data), 4096)
                wrote = self._fh.write(data[:n])
                return wrote if wrote is not None else 0

            def flush(self):
                self._fh.flush()

            def fileno(self):
                return self._fh.fileno()

        def short_open(path, mode="r", buffering=-1, *args, **kwargs):
            return ShortFile(real_open(path, mode, buffering=buffering))

        ns["open"] = short_open
        try:
            ns["_write_view_to_file"](view, str(destination))
        finally:
            view.release()
        self.assertEqual(payload, destination.read_bytes(),
                         "short writes must be retried until every chunk byte is stored")

    def test_delete_retained_wire_preserves_referenced_shared_sidecar(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        ns["_grdb_path"] = str(store)  # store absent -> retain artifact

        packed_path = self._patterned_packed_file(directory)
        with open(packed_path, "rb") as fh:
            mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                message = self._msg()
                message.packed = mapping
                message.packed_file_path = str(packed_path)
                fields = ns["_ingress_retry_fields"](message)
                self.assertIsNotNone(fields)
                wire_file = fields["wire_file"]
                wire_path = ns["_ne_wire_path"](wire_file)
                assert wire_path is not None
                ns["_store_ingress_retry_artifact"](fields)
                self.assertEqual(1, len(self._artifact_lines(ns)))

                # A duplicate retry shares `<message_id>.lxmf`; cleanup after an
                # append failure must not delete a sidecar an earlier record needs.
                ns["_delete_retained_wire"](dict(fields))
                self.assertTrue(os.path.exists(wire_path))
                self.assertEqual(1, len(self._artifact_lines(ns)))

                # Unreferenced orphan wire files are still removable.
                orphan_name = "deadbeef" * 8 + ".lxmf"
                orphan_path = ns["_ne_wire_path"](orphan_name)
                assert orphan_path is not None
                with open(orphan_path, "wb") as orphan_fh:
                    orphan_fh.write(b"orphan")
                ns["_delete_retained_wire"]({"wire_file": orphan_name})
                self.assertFalse(os.path.exists(orphan_path))

                # The retained record still projects once the store is reachable.
                self._make_grdb(store)
                self.assertEqual(1, ns["_retry_pending_ingress"]())
                self._assert_wire_pattern(wire_path)
                self.assertEqual(
                    ns["_NE_WIRE_MARKER_PREFIX"] + wire_file.encode(),
                    self._grdb_packed_bytes(store),
                )
            finally:
                mapping.close()

    def test_retry_rejects_truncated_sidecar(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        ns["_grdb_path"] = str(store)

        packed_path = self._patterned_packed_file(directory)
        with open(packed_path, "rb") as fh:
            mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                message = self._msg()
                message.packed = mapping
                message.packed_file_path = str(packed_path)
                fields = ns["_ingress_retry_fields"](message)
                self.assertIsNotNone(fields)
                ns["_store_ingress_retry_artifact"](fields)
                wire_path = ns["_ne_wire_path"](fields["wire_file"])
                assert wire_path is not None

                self._make_grdb(store)
                with open(wire_path, "wb") as truncated:
                    truncated.write(b"x" * (128 * 1024))
                self.assertEqual(0, ns["_retry_pending_ingress"]())
                self.assertEqual(1, len(self._artifact_lines(ns)),
                                 "a wrong-size wire must not drop the retained record")
                self.assertEqual(0, self._grdb_message_count(store))
            finally:
                mapping.close()

    def _write_queue_records(self, ns, records):
        path = ns["_ingress_retry_path"]()
        assert path is not None
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record) + "\n")

    def _insert_message_row(self, store, mid, packed):
        conn = sqlite3.connect(str(store))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO messages (message_id, packed_lxmf) VALUES (?, ?)",
                (mid, packed),
            )
            conn.commit()
        finally:
            conn.close()

    def _write_wire(self, ns, mid, payload=b"wire-data"):
        name = ns["_ne_wire_filename"](mid)
        path = ns["_ne_wire_path"](name)
        assert path is not None
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(payload)
        return name, Path(path)

    def test_startup_cleanup_reconciles_queue_and_sidecars(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        committed_id = b"\x11" * 32
        pending_id = b"\x22" * 32
        legacy_pending_id = b"\x33" * 32
        db_only_id = b"\x44" * 32
        orphan_id = b"\x55" * 32

        committed_name, committed_path = self._write_wire(ns, committed_id)
        self._insert_message_row(store, committed_id, ns["_ne_wire_marker"](committed_name))
        db_only_name, db_only_path = self._write_wire(ns, db_only_id)
        self._insert_message_row(store, db_only_id, ns["_ne_wire_marker"](db_only_name))
        pending_name, pending_path = self._write_wire(ns, pending_id)
        orphan_name, orphan_path = self._write_wire(ns, orphan_id, b"orphan")
        temp_path = str(pending_path) + ".tmp-deadbeef"
        Path(temp_path).write_bytes(b"partial")
        queue_temp = Path(ns["_ingress_retry_path"]() + ".tmp-deadbeef")
        queue_temp.write_bytes(b"partial-queue")

        legacy_dir = Path(ns["_ingress_retry_sidecar_dir"]())
        legacy_dir.mkdir(parents=True, exist_ok=True)
        committed_legacy = legacy_dir / "committed-legacy.bin"
        pending_legacy = legacy_dir / "pending-legacy.bin"
        orphan_legacy = legacy_dir / "orphan-legacy.bin"
        committed_legacy.write_bytes(b"old-committed")
        pending_legacy.write_bytes(b"old-pending")
        orphan_legacy.write_bytes(b"old-orphan")

        self._write_queue_records(ns, [
            {
                "message_id_hex": committed_id.hex(),
                "packed_file": committed_legacy.name,
                "packed_size": len(b"old-committed"),
            },
            {
                "message_id_hex": pending_id.hex(),
                "wire_file": pending_name,
                "packed_size": len(b"wire-data"),
            },
            {
                "message_id_hex": legacy_pending_id.hex(),
                "packed_file": pending_legacy.name,
                "packed_size": len(b"old-pending"),
            },
        ])

        ns["_cleanup_ingress_retry_store"]()
        records = [json.loads(line) for line in self._artifact_lines(ns)]
        self.assertEqual(
            [pending_id.hex(), legacy_pending_id.hex()],
            [record["message_id_hex"] for record in records],
            "only pending records must remain in the queue",
        )
        self.assertTrue(committed_path.exists(), "DB marker wire must be preserved")
        self.assertTrue(db_only_path.exists(), "DB marker-only wire must be preserved")
        self.assertTrue(pending_path.exists(), "pending wire must be preserved")
        self.assertEqual(pending_name, records[0]["wire_file"])
        self.assertTrue(pending_legacy.exists(), "pending legacy sidecar must remain")
        self.assertFalse(committed_legacy.exists(), "cleared committed record legacy sidecar must go")
        self.assertFalse(orphan_legacy.exists(), "unreferenced legacy sidecar must go")
        self.assertFalse(orphan_path.exists(), "unreferenced durable wire orphan must go")
        self.assertFalse(Path(temp_path).exists(), "stale wire temp file must go")
        self.assertFalse(queue_temp.exists(), "stale queue temp file must go")
        self.assertFalse(
            os.path.exists(str(Path(ns["_ne_wire_path"](orphan_name)))),
            "orphan helper path should be gone",
        )

    def test_startup_cleanup_recovers_moved_legacy_wire_record(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        self._make_grdb(store)
        ns["_grdb_path"] = str(store)

        legacy_id = b"\x66" * 32
        payload = b"moved-wire"
        candidate, candidate_path = self._write_wire(ns, legacy_id, payload)
        legacy_dir = Path(ns["_ingress_retry_sidecar_dir"]())
        legacy_dir.mkdir(parents=True, exist_ok=True)
        self._write_queue_records(ns, [{
            "message_id_hex": legacy_id.hex(),
            "source_hash_hex": (b"\x01" * 16).hex(),
            "destination_hash_hex": (b"\x02" * 16).hex(),
            "title_hex": "",
            "content_hex": b"hello".hex(),
            "signature_hex": (b"\x03" * 64).hex(),
            "packed_file": "already-moved.bin",
            "packed_size": len(payload),
        }])

        ns["_cleanup_ingress_retry_store"]()
        records = [json.loads(line) for line in self._artifact_lines(ns)]
        self.assertEqual(1, len(records))
        self.assertEqual(candidate, records[0]["wire_file"])
        self.assertNotIn("packed_file", records[0], "moved legacy record must be rewritten")
        self.assertTrue(candidate_path.exists())

        self.assertEqual(1, ns["_retry_pending_ingress"]())
        conn = sqlite3.connect(str(store))
        try:
            row = conn.execute(
                "SELECT packed_lxmf FROM messages WHERE message_id = ?",
                (legacy_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(ns["_ne_wire_marker"](candidate), row[0])
        self.assertTrue(candidate_path.exists(), "durable wire survives projection")

    def test_startup_cleanup_defers_wire_gc_without_committed_store(self):
        ns = self._build()
        directory = self._dir()
        store = directory / "lxmf-swift.db"
        ns["_grdb_path"] = str(store)  # app has not created the store yet
        pending_id = b"\x77" * 32
        pending_name, pending_path = self._write_wire(ns, pending_id)
        orphan_id = b"\x88" * 32
        orphan_name, orphan_path = self._write_wire(ns, orphan_id, b"orphan")
        temp_path = str(pending_path) + ".tmp-deadbeef"
        Path(temp_path).write_bytes(b"partial")
        self._write_queue_records(ns, [{
            "message_id_hex": pending_id.hex(),
            "wire_file": pending_name,
            "packed_size": len(b"wire-data"),
        }])

        ns["_cleanup_ingress_retry_store"]()
        self.assertTrue(pending_path.exists())
        self.assertTrue(orphan_path.exists(),
                        "without committed markers, durable wire GC must be conservative")
        self.assertFalse(Path(temp_path).exists(), "temp leftovers are always safe to remove")
        records = [json.loads(line) for line in self._artifact_lines(ns)]
        self.assertEqual([pending_id.hex()], [record["message_id_hex"] for record in records])

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setlimit"), "requires SQLite connection limits")
    def test_startup_gc_does_not_materialize_inline_attachments(self):
        ns = self._build()
        root = self._dir() / "Columba"
        stores = [root / identity / "lxmf-swift.db" for identity in ("python-a", "python-b")]
        ns["_grdb_path"] = str(stores[0])
        retained = []
        for index, store in enumerate(stores):
            store.parent.mkdir(parents=True)
            self._make_grdb(store)
            self._insert_message_row(store, b"x" * 32, bytes(2 * 1024 * 1024))
            mid = bytes([index]) * 32
            name, path = self._write_wire(ns, mid)
            self._insert_message_row(store, mid, ns["_ne_wire_marker"](name))
            retained.append(path)
        _, orphan = self._write_wire(ns, b"z" * 32)

        # tracemalloc misses SQLite's native allocations. Force reads of whole
        # legacy blobs (even through substr) to fail on both connections.
        connect = sqlite3.connect

        def limited_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64 * 1024)
            return conn

        with mock.patch.object(sqlite3, "connect", limited_connect):
            ns["_cleanup_ingress_retry_store"]()
        ns["_grdb_conn"].close()
        self.assertTrue(all(path.exists() for path in retained))
        self.assertFalse(orphan.exists(), "an oversized read would abort the sweep")

    def test_startup_cleanup_preserves_other_identity_wire_files(self):
        ns = self._build()
        app_group = self._dir()
        identity_a = app_group / "Columba" / "python-a"
        identity_b = app_group / "Columba" / "python-b"
        identity_a.mkdir(parents=True)
        identity_b.mkdir(parents=True)
        a_store = identity_a / "lxmf-swift.db"
        b_store = identity_b / "lxmf-swift.db"
        self._make_grdb(a_store)
        self._make_grdb(b_store)
        ns["_grdb_path"] = str(b_store)

        a_mid = b"\x91" * 32
        a_queue_mid = b"\x92" * 32
        b_orphan_mid = b"\x93" * 32
        a_name, a_path = self._write_wire(ns, a_mid, b"identity-a-wire")
        self._insert_message_row(a_store, a_mid, ns["_ne_wire_marker"](a_name))
        a_queue_name, a_queue_path = self._write_wire(ns, a_queue_mid, b"identity-a-queue")
        (identity_a / "ingress-retry.jsonl").write_text(
            json.dumps({
                "message_id_hex": a_queue_mid.hex(),
                "wire_file": a_queue_name,
                "packed_size": len(b"identity-a-queue"),
            }) + "\n",
            encoding="utf-8",
        )
        orphan_name, orphan_path = self._write_wire(ns, b_orphan_mid, b"orphan")

        ns["_cleanup_ingress_retry_store"]()
        self.assertTrue(a_path.exists(), "identity A's committed attachment must survive B startup")
        self.assertTrue(a_queue_path.exists(), "identity A's pending retry wire must survive B startup")
        self.assertFalse(orphan_path.exists(), "unreferenced shared wire orphan must go")

    def test_startup_cleanup_skips_wire_gc_when_other_identity_store_unreadable(self):
        ns = self._build()
        app_group = self._dir()
        identity_a = app_group / "Columba" / "python-a"
        identity_b = app_group / "Columba" / "python-b"
        identity_a.mkdir(parents=True)
        identity_b.mkdir(parents=True)
        (identity_a / "lxmf-swift.db").write_bytes(b"not-a-sqlite-database")
        b_store = identity_b / "lxmf-swift.db"
        self._make_grdb(b_store)
        ns["_grdb_path"] = str(b_store)
        orphan_name, orphan_path = self._write_wire(ns, b"\x94" * 32, b"orphan")

        ns["_cleanup_ingress_retry_store"]()
        self.assertTrue(
            orphan_path.exists(),
            "unreadable sibling identity must force conservative shared wire GC",
        )

    def _store_artifact_directly(self, ns, message):
        fields = ns["_ingress_retry_fields"](message)
        self.assertIsNotNone(fields)
        ns["_store_ingress_retry_artifact"](fields)

    def _make_grdb(self, path):
        make_grdb_store(path, legacy=True)

    def _grdb_message_count(self, path):
        conn = sqlite3.connect(str(path))
        try:
            return conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            conn.close()

    def _grdb_row(self, path):
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT created_at, updated_at FROM messages"
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _patterned_packed_file(self, directory):
        path = directory / "packed.bin"
        with open(path, "wb") as fh:
            for _ in range(self._PATTERN_REPEATS):
                fh.write(self._PATTERN)
        return path

    def _assert_wire_pattern(self, wire_path):
        self.assertEqual(self._PACKED_SIZE, os.path.getsize(wire_path))
        with open(wire_path, "rb") as fh:
            for _ in range(self._PATTERN_REPEATS):
                self.assertEqual(self._PATTERN, fh.read(len(self._PATTERN)))
            self.assertEqual(b"", fh.read(1))

    def _grdb_packed_length(self, path):
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute("SELECT length(packed_lxmf) FROM messages").fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def _grdb_packed_bytes(self, path):
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute("SELECT packed_lxmf FROM messages").fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def _dir(self):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="rns_ingress_"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return d


class RnsBridgeIncomingSizeLimitTest(unittest.TestCase):
    """Incoming size-limit normalization for router construction and live updates."""

    def _build(self):
        return load_bridge({"Any": object})["_bounded_incoming_message_size_limit_kb"]

    def test_none_and_invalid_inputs_return_default(self):
        bounded = self._build()
        for value in (None, "", "  ", "not-a-number", object()):
            with self.subTest(value=value):
                self.assertEqual(1024, bounded(value))

    def test_valid_inputs_clamp_to_bounds(self):
        bounded = self._build()
        for value, expected in ((1, 512), (25600, 25600), (500000, 131072)):
            with self.subTest(value=value):
                self.assertEqual(expected, bounded(value))


class RnsBridgeInboxDrainTest(unittest.TestCase):
    """Spec #5: durable events must not be deleted on read.

    Bug: `drain_inbox` read + `DELETE FROM ne_inbox` the whole table, so a lost
    IPC reply (or app termination before the drain reply is processed) loses
    delivery-state updates and announces permanently. The review (Contract §5)
    requires bounded reads + an explicit ack/cursor advance AFTER the consumer
    processes the rows.

    These tests assert against REAL temp files via an independent connection:
    - `drain_inbox` reads but does NOT delete (the rows survive the read).
    - `drain_inbox` returns each row's `seq` so the consumer can ack precisely.
    - `ack_inbox(max_seq)` deletes only rows at or below the ack'd cursor,
      leaving newer (not-yet-acked) rows intact.
    """

    def setUp(self):
        self._fresh()

    def _fresh(self):
        ns = {
            "Any": object,
            "os": __import__("os"),
            "sqlite3": sqlite3,
            "json": json,
            "time": time,
            "threading": threading,
            "RNS": types.SimpleNamespace(
                log=lambda *a, **k: None,
                LOG_ERROR=0,
                LOG_WARNING=0,
            ),
            "_inbox_store": InboxStore(post=lambda name: None, log=lambda message, level: None),
            "_post_darwin": lambda *args: None,
            "_durable_mode": False,
        }
        self.ns = load_bridge(ns)

    def _create_store(self, path):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(_INBOX_TABLE)
            conn.commit()
        finally:
            conn.close()

    def _inbox_count(self, path):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(_INBOX_TABLE)
            return conn.execute("SELECT COUNT(*) FROM ne_inbox").fetchone()[0]
        finally:
            conn.close()

    def _dir(self):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="rns_inbox_drain_"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return d

    def _point_at(self, path):
        self._create_store(path)
        self.ns["_set_inbox_path"](str(path))

    def test_drain_inbox_does_not_delete(self):
        """Reading the inbox must NOT delete rows (bounded read)."""
        p = self._dir() / "inbox.db"
        self._point_at(p)
        self.ns["_put"]("state", note="e1")
        self.ns["_put"]("delivery", note="e2")
        self.assertEqual(2, self._inbox_count(p))

        events = self.ns["drain_inbox"]()
        self.assertEqual(2, len(events), "drain must return both events")

        # The read must NOT have cleared the table: a lost reply / app death
        # before the consumer acks must not lose the events.
        self.assertEqual(
            2, self._inbox_count(p),
            "drain_inbox must be a bounded read; rows survive until ack_inbox",
        )

    def test_drain_inbox_carries_seq(self):
        """Each drained event carries its `seq` so the consumer can ack it."""
        p = self._dir() / "inbox.db"
        self._point_at(p)
        self.ns["_put"]("state", note="first")
        self.ns["_put"]("state", note="second")

        events = self.ns["drain_inbox"]()
        self.assertEqual(2, len(events))
        self.assertIn("seq", events[0], "drained event must carry its seq")
        self.assertIn("seq", events[1], "drained event must carry its seq")
        self.assertLess(events[0]["seq"], events[1]["seq"], "oldest-first seq order")

    def test_ack_inbox_deletes_only_below_cursor(self):
        """ack_inbox(max_seq) deletes rows at/below the cursor, keeps newer."""
        p = self._dir() / "inbox.db"
        self._point_at(p)
        self.ns["_put"]("state", note="a")
        self.ns["_put"]("state", note="b")
        self.ns["_put"]("state", note="c")

        events = self.ns["drain_inbox"]()
        self.assertEqual(3, len(events))
        seq_b = events[1]["seq"]  # ack through the middle row

        self.ns["ack_inbox"](seq_b)
        self.assertEqual(
            1, self._inbox_count(p),
            "only rows at/below the ack'd cursor are deleted; the newest survives",
        )

    def test_ack_inbox_is_idempotent_and_safe_below_floor(self):
        """A second ack at the same / a lower cursor deletes nothing new."""
        p = self._dir() / "inbox.db"
        self._point_at(p)
        self.ns["_put"]("state", note="a")
        self.ns["_put"]("state", note="b")

        events = self.ns["drain_inbox"]()
        seq_a = events[0]["seq"]
        self.ns["ack_inbox"](seq_a)
        self.assertEqual(1, self._inbox_count(p))

        # Re-ack at the same cursor: no-op (row already gone), count unchanged.
        self.ns["ack_inbox"](seq_a)
        self.assertEqual(1, self._inbox_count(p))

    def test_drain_after_ack_returns_only_unacked(self):
        """After an ack, a re-drain returns only the still-unacked rows."""
        p = self._dir() / "inbox.db"
        self._point_at(p)
        self.ns["_put"]("state", note="a")
        self.ns["_put"]("state", note="b")

        first = self.ns["drain_inbox"]()
        self.assertEqual(2, len(first))
        self.ns["ack_inbox"](first[0]["seq"])

        second = self.ns["drain_inbox"]()
        self.assertEqual(1, len(second), "only the unacked row is re-returned")
        self.assertEqual("b", second[0].get("note"))


class RnsBridgeNEImportHazardTest(unittest.TestCase):
    """The NE Python process has no UIKit: importing `uuid` at bridge import
    time calls `platform.system()` -> `_ios_support.get_platform_ios()`, where
    `UIDevice` is nil and `.decode()` raises AttributeError, failing every node
    start. Sidecar names therefore use `os.urandom`; keep `uuid` out of the bridge."""

    def test_bridge_does_not_import_uuid(self):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; import app.rns_bridge; assert 'uuid' not in sys.modules",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)


class ResourceStagingCleanupTests(unittest.TestCase):
    """A killed NE leaves partial incoming resource files under
    `storage/resources` (including legacy `.ct`/`.meta` companions). Startup
    must remove every file there before RNS starts new transfers, without
    touching sibling storage directories."""

    def _load_cleanup(self):
        ns = {
            "os": os,
            "RNS": types.SimpleNamespace(
                log=lambda *args, **kwargs: None,
                LOG_DEBUG=0,
                LOG_WARNING=0,
            ),
        }
        return load_bridge(ns)["_cleanup_resource_staging"]

    def test_startup_cleanup_removes_orphaned_resource_files_only(self):
        cleanup = self._load_cleanup()
        with tempfile.TemporaryDirectory() as root:
            resources = Path(root) / "storage" / "resources"
            identities = Path(root) / "storage" / "identities"
            resources.mkdir(parents=True)
            identities.mkdir(parents=True)
            for name in (
                "a" * 64,
                ("b" * 64) + ".ct",
                ("c" * 64) + ".meta",
                "partial.tmp",
            ):
                (resources / name).write_bytes(b"partial transfer")
            kept = identities / "identity.bin"
            kept.write_bytes(b"identity")
            cleanup(root)
            self.assertEqual(list(resources.iterdir()), [])
            self.assertEqual(kept.read_bytes(), b"identity")
            cleanup(os.path.join(root, "missing"))


if __name__ == "__main__":
    unittest.main()