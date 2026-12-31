"""Behavioral tests for the reusable synthetic user-state fixtures."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Tests.static.synthetic_user_state import (  # noqa: E402
    artifact_record,
    build_user_state,
    load_bridge_namespace,
    make_grdb_store,
    patterned_bytes,
    retry_records,
    synthetic_message,
)


class SyntheticUserStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="columba-synthetic-test-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def build(self, scenario: str, name: str | None = None, **kwargs):
        return build_user_state(scenario, self.root / (name or scenario), **kwargs)

    @staticmethod
    def rows(path: Path, table: str) -> list[tuple]:
        with sqlite3.connect(str(path)) as conn:
            return conn.execute(f"SELECT * FROM {table}").fetchall()

    def test_fresh_installation_has_no_user_database(self) -> None:
        state = self.build("fresh_installation")
        identity = state.identity
        self.assertFalse(identity.database.exists())
        self.assertFalse(identity.inbox_database.exists())
        self.assertFalse(identity.retry_queue.exists())
        self.assertEqual(0, len(identity.message_ids))
        self.assertEqual("fresh_installation", state.manifest()["scenario"])

    def test_established_history_is_deterministic_and_uses_real_sqlite(self) -> None:
        first = self.build("established_identity", "one", destinations=3, messages_per_destination=2)
        second = self.build("established_identity", "two", destinations=3, messages_per_destination=2)
        self.assertEqual(first.manifest(), second.manifest())
        self.assertEqual(first.identity.destination_hashes, second.identity.destination_hashes)
        self.assertEqual(first.identity.ratchet_ids, second.identity.ratchet_ids)
        self.assertEqual(6, len(self.rows(first.identity.database, "messages")))
        self.assertEqual(3, len(self.rows(first.identity.database, "fixture_destinations")))
        self.assertEqual(3, len(self.rows(first.identity.inbox_database, "ne_inbox")))

    def test_attachment_heavy_state_keeps_inline_and_file_backed_payloads(self) -> None:
        state = self.build(
            "attachment_heavy",
            inline_attachments=2,
            inline_wire_size=70_000,
            file_attachments=2,
            file_wire_size=131_072,
        )
        identity = state.identity
        records = retry_records(identity)
        self.assertEqual(4, len(records))
        inline = [record for record in records if "packed_hex" in record]
        file_backed = [record for record in records if "wire_file" in record]
        self.assertEqual(2, len(inline))
        self.assertEqual(2, len(file_backed))
        self.assertTrue(all(len(record["packed_hex"]) == 140_000 for record in inline))
        self.assertEqual(2, len(identity.attachment_paths))
        for index, path in enumerate(identity.attachment_paths):
            self.assertEqual(patterned_bytes(131_072, 80 + index), path.read_bytes())
        self.assertEqual(2, len(self.rows(identity.database, "fixture_attachments")))

    def test_large_inline_legacy_wire_recovers_through_real_retry(self) -> None:
        state = self.build(
            "attachment_heavy",
            destinations=1,
            messages_per_destination=1,
            inline_attachments=1,
            inline_wire_size=70_000,
            file_attachments=0,
        )
        identity = state.identity
        record = retry_records(identity)[0]
        namespace = load_bridge_namespace()
        namespace["_set_grdb_store"](str(identity.database))
        self.assertEqual(1, namespace["_retry_pending_ingress"]())
        self.assertEqual([], retry_records(identity))
        with sqlite3.connect(str(identity.database)) as conn:
            packed = conn.execute(
                "SELECT packed_lxmf FROM messages WHERE message_id = ?",
                (bytes.fromhex(record["message_id_hex"]),),
            ).fetchone()[0]
        self.assertTrue(packed.startswith(b"NE-WIRE-V1:"))
        name = packed.split(b":", 1)[1].decode("ascii")
        self.assertEqual(patterned_bytes(70_000, 40), (identity.wire_directory / name).read_bytes())

    def test_file_backed_attachment_recovers_through_real_retry(self) -> None:
        state = self.build(
            "attachment_heavy",
            destinations=1,
            messages_per_destination=1,
            inline_attachments=0,
            file_attachments=1,
            file_wire_size=70_000,
        )
        identity = state.identity
        record = retry_records(identity)[0]
        namespace = load_bridge_namespace()
        namespace["_set_grdb_store"](str(identity.database))
        self.assertEqual(1, namespace["_retry_pending_ingress"]())
        self.assertEqual([], retry_records(identity))
        with sqlite3.connect(str(identity.database)) as conn:
            packed = conn.execute(
                "SELECT packed_lxmf FROM messages WHERE message_id = ?",
                (bytes.fromhex(record["message_id_hex"]),),
            ).fetchone()[0]
        self.assertEqual(
            record["wire_file"], namespace["_ne_wire_filename_from_marker"](packed)
        )
        self.assertEqual(
            patterned_bytes(70_000, 80),
            (identity.wire_directory / record["wire_file"]).read_bytes(),
        )

    def test_interrupted_upgrade_preserves_original_when_migration_cannot_replace(self) -> None:
        state = self.build("interrupted_upgrade")
        identity = state.identity
        self.assertTrue(identity.partial_migration)
        self.assertEqual(1, identity.schema_version)
        with sqlite3.connect(str(identity.database)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        self.assertNotIn("sent_interface", columns)
        self.assertEqual(len(identity.message_ids), len(self.rows(identity.database, "messages")))
        original = identity.retry_queue.read_bytes()
        namespace = load_bridge_namespace()
        namespace["_grdb_path"] = str(identity.database)
        with mock.patch.object(
            os, "replace", side_effect=OSError(errno.ENOSPC, "synthetic disk full")
        ) as replace:
            namespace["_cleanup_ingress_retry_store"]()
        replace.assert_called_once()
        self.assertEqual(original, identity.retry_queue.read_bytes())
        self.assertTrue((identity.directory / "migration.json").exists())

    def test_unavailable_database_recovers_durable_artifacts_without_duplicates(self) -> None:
        state = self.build("unavailable_database")
        identity = state.identity
        namespace = load_bridge_namespace()
        namespace["_grdb_path"] = str(identity.database)
        message = synthetic_message(identity)
        self.assertFalse(namespace["_write_inbound_to_grdb"](message))
        self.assertEqual(2, len(retry_records(identity)))

        make_grdb_store(identity.database)
        namespace["_open_grdb"]()
        self.assertGreaterEqual(namespace["_retry_pending_ingress"](), 1)
        self.assertEqual([], retry_records(identity))
        message_ids = {row[0] for row in self.rows(identity.database, "messages")}
        self.assertIn(message.hash, message_ids)
        count = len(message_ids)
        self.assertEqual(0, namespace["_retry_pending_ingress"]())
        self.assertEqual(count, len(self.rows(identity.database, "messages")))

    def test_disk_full_write_is_reported_and_retained_until_recovery(self) -> None:
        state = self.build("low_disk_space")
        identity = state.identity
        namespace = load_bridge_namespace()
        namespace["_set_grdb_store"](str(identity.database))
        message = synthetic_message(identity)
        self.assertFalse(namespace["_write_inbound_to_grdb"](message))
        self.assertEqual(2, len(retry_records(identity)))
        with sqlite3.connect(str(identity.database)) as conn:
            conn.execute("DROP TRIGGER synthetic_disk_full")
            conn.commit()
        self.assertGreaterEqual(namespace["_retry_pending_ingress"](), 1)
        self.assertEqual([], retry_records(identity))
        message_ids = {row[0] for row in self.rows(identity.database, "messages")}
        self.assertIn(message.hash, message_ids)

    def test_identity_switch_rebinds_inbox_and_message_ownership(self) -> None:
        state = self.build("identity_switch", destinations=2, messages_per_destination=2)
        namespace = load_bridge_namespace(inbox=True)
        namespace["_durable_mode"] = True
        a = state.identity_named("a")
        b = state.identity_named("b")
        message_a = synthetic_message(a, 901)
        message_b = synthetic_message(b, 902)

        namespace["_set_inbox_path"](str(a.inbox_database))
        namespace["_set_grdb_store"](str(a.database))
        namespace["_put"]("state", note="only-a")
        self.assertTrue(namespace["_write_inbound_to_grdb"](message_a))
        namespace["_set_inbox_path"](str(b.inbox_database))
        namespace["_set_grdb_store"](str(b.database))
        namespace["_put"]("state", note="only-b")
        self.assertTrue(namespace["_write_inbound_to_grdb"](message_b))

        a_messages = {row[0] for row in self.rows(a.database, "messages")}
        b_messages = {row[0] for row in self.rows(b.database, "messages")}
        self.assertIn(message_a.hash, a_messages)
        self.assertNotIn(message_b.hash, a_messages)
        self.assertIn(message_b.hash, b_messages)
        self.assertNotIn(message_a.hash, b_messages)
        a_inbox = self.rows(a.inbox_database, "ne_inbox")
        b_inbox = self.rows(b.inbox_database, "ne_inbox")
        self.assertTrue(any(json.loads(row[2]).get("note") == "only-a" for row in a_inbox))
        self.assertFalse(any(json.loads(row[2]).get("note") == "only-b" for row in a_inbox))
        self.assertTrue(any(json.loads(row[2]).get("note") == "only-b" for row in b_inbox))

    def test_concurrent_app_and_ne_writes_are_locked_and_deduplicated(self) -> None:
        state = self.build("concurrent_activity", destinations=1, messages_per_destination=1)
        identity = state.identity
        retained = synthetic_message(identity, 910)
        append_record = artifact_record(identity, 0, retained.packed)
        append_record.update({
            "message_id_hex": retained.hash.hex(),
            "source_hash_hex": retained.source_hash.hex(),
            "destination_hash_hex": retained.destination_hash.hex(),
        })
        identity.retry_queue.write_text(
            json.dumps(append_record, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        app = load_bridge_namespace()
        ne = load_bridge_namespace()
        app["_set_grdb_store"](str(identity.database))
        ne["_set_grdb_store"](str(identity.database))
        live = synthetic_message(identity, 911)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def app_write() -> None:
            try:
                barrier.wait()
                app["_write_inbound_to_grdb"](live)
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)

        def ne_retry() -> None:
            try:
                barrier.wait()
                ne["_retry_pending_ingress"]()
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)

        threads = [threading.Thread(target=app_write), threading.Thread(target=ne_retry)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual([], errors)
        message_ids = {row[0] for row in self.rows(identity.database, "messages")}
        self.assertIn(live.hash, message_ids)
        self.assertIn(retained.hash, message_ids)
        self.assertEqual([], retry_records(identity))
        # Replaying the same retained record must not increment unread again.
        identity.retry_queue.write_text(
            json.dumps(append_record, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(1, ne["_retry_pending_ingress"]())
        with sqlite3.connect(str(identity.database)) as conn:
            unread = conn.execute(
                "SELECT unread_count FROM conversations WHERE destination_hash = ?",
                (retained.source_hash,),
            ).fetchone()[0]
        self.assertEqual(1, unread)

    def test_repeated_restart_closes_connections_and_stops_retry_loop(self) -> None:
        state = self.build("restart", destinations=1, messages_per_destination=1)
        identity = state.identity
        other = make_grdb_store(identity.directory / "other.db")
        namespace = load_bridge_namespace()
        connections = []
        for index in range(12):
            path = identity.database if index % 2 == 0 else other
            namespace["_set_grdb_store"](str(path))
            connection = namespace["_grdb_conn"]
            self.assertIsNotNone(connection)
            connections.append(connection)
            if len(connections) > 1:
                with self.assertRaises(sqlite3.ProgrammingError):
                    connections[-2].execute("SELECT 1")
            generation = namespace["_ingress_retry_generation"] + 1
            namespace["_ingress_retry_generation"] = generation

            def stop_loop(_seconds: float) -> None:
                namespace["_ingress_retry_generation"] += 1

            with mock.patch.object(namespace["time"], "sleep", side_effect=stop_loop):
                namespace["_ingress_retry_loop"](generation)
            self.assertEqual(generation + 1, namespace["_ingress_retry_generation"])
        namespace["_set_grdb_store"](str(identity.directory / "missing.db"))
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[-1].execute("SELECT 1")


if __name__ == "__main__":
    unittest.main()
