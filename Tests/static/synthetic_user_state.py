"""Deterministic, isolated user-state fixtures for bridge regression tests.

The builders use only synthetic bytes and temporary directories.  They deliberately
use the same SQLite schema and durable ingress-retry representation as the bridge;
tests can therefore exercise the real persistence functions without an identity or
an external peer.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import mmap
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import types
from typing import Iterator


ROOT = Path(__file__).resolve().parents[2]
BRIDGE_PATH = ROOT / "app" / "rns_bridge.py"
FIXED_EPOCH = 1_700_000_000.0

# Keep this list in one place: the existing persistence tests and the fixture
# library both drive these real bridge functions through an isolated AST namespace.
INGRESS_RETRY_FUNCTIONS = [
    "_write_inbound_to_grdb",
    "_write_inbound_to_grdb_impl",
    "_open_grdb",
    "_set_grdb_store",
    "_is_telemetry_only_inbound",
    "_ingress_retry_path",
    "_packed_blob_view",
    "_close_packed_blob_view",
    "_ingress_retry_sidecar_dir",
    "_GRDB_LARGE_WIRE_THRESHOLD",
    "_GRDB_LARGE_WIRE_CHUNK",
    "_NE_WIRE_MARKER_PREFIX",
    "_NE_WIRE_DIRECTORY_NAME",
    "_ne_wire_directory",
    "_ne_wire_filename",
    "_ne_wire_path",
    "_ne_wire_marker",
    "_write_view_to_file",
    "_persist_ne_wire",
    "_ingress_retry_sidecar_path",
    "_delete_ingress_retry_sidecar",
    "_wire_file_is_referenced",
    "_delete_retained_wire",
    "_is_ne_wire_filename",
    "_ne_wire_filename_from_marker",
    "_identity_store_dirs_for_ne_wire",
    "_collect_sibling_wire_references",
    "_committed_wire_references",
    "_cleanup_ingress_retry_store",
    "_reconcile_ingress_cleanup_record",
    "_ingress_retry_fields",
    "_store_ingress_retry_artifact",
    "_reconstruct_ingress_message",
    "_retry_pending_ingress",
    "_ingress_retry_loop",
    "_has_pending_ingress",
    "_INGRESS_RETRY_PACKED_HEX_LIMIT",
    "_retry_lines",
    "_retry_line",
    "_RETRY_LINE_LIMIT",
    "_migrate_legacy_wires",
    "_extract_legacy_wire",
]

INBOX_FUNCTIONS = [
    "_set_inbox_path",
    "_open_inbox",
    "_publish_durable",
    "_put",
]


def extract_bridge(names: list[str] | tuple[str, ...]) -> list[ast.AST]:
    """Extract function/constant definitions without importing iOS-only bridge code."""
    tree = ast.parse(BRIDGE_PATH.read_text(encoding="utf-8"))
    wanted = set(names)
    if "_cleanup_ingress_retry_store" in wanted:
        wanted.update({
            "_retry_lines", "_retry_line", "_RETRY_LINE_LIMIT",
            "_migrate_legacy_wires", "_extract_legacy_wire",
        })
    return [
        node for node in tree.body
        if (
            isinstance(node, ast.FunctionDef) and node.name in wanted
        ) or (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id in wanted for target in node.targets)
        ) or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name) and node.target.id in wanted
        )
    ]


def make_grdb_store(path: str | Path, *, legacy: bool = False) -> Path:
    """Create the real bridge-facing GRDB schema in an isolated database.

    ``legacy=True`` represents the pre-``sent_interface`` schema used by the
    existing persistence tests and by the partial-migration fixture.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sent_interface = "" if legacy else ", sent_interface BLOB"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            " message_id BLOB PRIMARY KEY, conversation_hash BLOB, destination_hash BLOB,"
            " source_hash BLOB, signature BLOB, timestamp REAL, title BLOB, content BLOB,"
            " fields BLOB, stamp BLOB, state INTEGER, method INTEGER, delivery_attempts INTEGER,"
            " progress REAL, incoming INTEGER, rssi REAL, snr REAL, q REAL, ratchet_id BLOB,"
            " packed_lxmf BLOB, receiving_interface TEXT, reply_to_id BLOB,"
            " reactions_json TEXT, created_at REAL, updated_at REAL" + sent_interface + ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversations ("
            " destination_hash BLOB, display_name TEXT, last_message_timestamp REAL,"
            " last_message_preview TEXT, unread_count INTEGER, is_unread INTEGER,"
            " is_favorite INTEGER, icon_name TEXT, icon_fg_color TEXT, icon_bg_color TEXT,"
            " created_at REAL, updated_at REAL, is_pinned INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
    return path


def make_inbox_store(path: str | Path) -> Path:
    """Create the durable NE inbox table used by the bridge."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ne_inbox ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,"
            " payload TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        conn.commit()
    return path


def digest(identity: str, kind: str, index: int) -> bytes:
    """Return stable synthetic hashes; no UUID, random, or wall-clock input."""
    return hashlib.sha256(f"{identity}:{kind}:{index}".encode("utf-8")).digest()


def patterned_bytes(size: int, seed: int) -> bytes:
    """Generate a repeatable binary payload without randomness."""
    block = bytes((seed + index) % 256 for index in range(256))
    return (block * ((size + len(block) - 1) // len(block)))[:size]


def write_patterned_file(path: Path, size: int, seed: int) -> Path:
    """Write a large deterministic file in bounded chunks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    block = bytes((seed + index) % 256 for index in range(256))
    with path.open("wb") as handle:
        remaining = size
        while remaining:
            count = min(remaining, len(block))
            handle.write(block[:count])
            remaining -= count
    return path


@dataclass
class IdentityFixture:
    identity_hash: str
    directory: Path
    database: Path
    inbox_database: Path
    retry_queue: Path
    wire_directory: Path
    destination_hashes: tuple[bytes, ...] = ()
    ratchet_ids: tuple[bytes, ...] = ()
    message_ids: tuple[bytes, ...] = ()
    attachment_paths: tuple[Path, ...] = ()
    schema_version: int = 2
    partial_migration: bool = False

    @property
    def identity_bytes(self) -> bytes:
        return bytes.fromhex(self.identity_hash)

    def manifest(self) -> dict:
        return {
            "identity_hash": self.identity_hash,
            "destinations": len(self.destination_hashes),
            "ratchets": len(self.ratchet_ids),
            "messages": len(self.message_ids),
            "attachments": len(self.attachment_paths),
            "schema_version": self.schema_version,
            "partial_migration": self.partial_migration,
        }


@dataclass
class UserStateFixture:
    scenario: str
    root: Path
    identities: dict[str, IdentityFixture] = field(default_factory=dict)
    outbox_path: Path | None = None
    failure: str | None = None

    @property
    def identity(self) -> IdentityFixture:
        return next(iter(self.identities.values()))

    def identity_named(self, name: str) -> IdentityFixture:
        return self.identities[name]

    def manifest(self) -> dict:
        return {
            "scenario": self.scenario,
            "failure": self.failure,
            "identities": {name: item.manifest() for name, item in self.identities.items()},
        }


def _new_identity(root: Path, name: str, identity_byte: int) -> IdentityFixture:
    identity_hash = f"{identity_byte:02x}" * 32
    directory = root / f"identity-{identity_hash[:8]}"
    directory.mkdir(parents=True, exist_ok=True)
    return IdentityFixture(
        identity_hash=identity_hash,
        directory=directory,
        database=directory / "lxmf-swift.db",
        inbox_database=directory / "ne-inbox.db",
        retry_queue=directory / "ingress-retry.jsonl",
        wire_directory=directory / "ne-wire",
    )


def _insert_message(
    conn: sqlite3.Connection,
    identity: IdentityFixture,
    index: int,
    *,
    destination: bytes | None = None,
    ratchet: bytes | None = None,
    packed: bytes | None = None,
) -> bytes:
    message_id = digest(identity.identity_hash, "message", index)
    destination = destination or digest(identity.identity_hash, "destination", index % 8)
    ratchet = ratchet or digest(identity.identity_hash, "ratchet", index % 8)
    packed = packed if packed is not None else patterned_bytes(96 + index % 31, index + 3)
    timestamp = FIXED_EPOCH + index
    conn.execute(
        "INSERT OR REPLACE INTO messages "
        "(message_id, conversation_hash, destination_hash, source_hash, signature, timestamp, "
        " title, content, fields, stamp, state, method, delivery_attempts, progress, incoming, "
        " rssi, snr, q, ratchet_id, packed_lxmf, receiving_interface, reply_to_id, "
        " reactions_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            message_id, destination, destination, digest(identity.identity_hash, "source", index),
            b"synthetic-signature", timestamp, b"synthetic-title",
            f"synthetic message {index}".encode(), None, None, 8, 4, 0, 0.0, 1,
            None, None, None, ratchet, packed, None, None, None, timestamp, timestamp,
        ),
    )
    return message_id


def seed_history(
    identity: IdentityFixture,
    *,
    destinations: int = 48,
    messages_per_destination: int = 12,
) -> IdentityFixture:
    """Populate deterministic destination, ratchet, message, and inbox history."""
    if destinations < 0 or messages_per_destination < 0:
        raise ValueError("history counts must be non-negative")
    make_grdb_store(identity.database)
    make_inbox_store(identity.inbox_database)
    destination_hashes = tuple(
        digest(identity.identity_hash, "destination", index) for index in range(destinations)
    )
    ratchet_ids = tuple(
        digest(identity.identity_hash, "ratchet", index) for index in range(destinations)
    )
    message_ids: list[bytes] = []
    with sqlite3.connect(str(identity.database)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fixture_destinations ("
            " destination_hash BLOB PRIMARY KEY, ratchet_id BLOB NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fixture_attachments ("
            " message_id BLOB PRIMARY KEY, file_name TEXT NOT NULL, size INTEGER NOT NULL)"
        )
        for destination_index, (destination, ratchet) in enumerate(zip(destination_hashes, ratchet_ids)):
            timestamp = FIXED_EPOCH + destination_index
            conn.execute(
                "INSERT OR REPLACE INTO conversations "
                "(destination_hash, display_name, last_message_timestamp, last_message_preview, "
                " unread_count, is_unread, is_favorite, icon_name, icon_fg_color, icon_bg_color, "
                " created_at, updated_at, is_pinned) VALUES (?,?,?,?,?,?,0,NULL,NULL,NULL,?,?,0)",
                (destination, f"Synthetic peer {destination_index}", timestamp,
                 f"message {messages_per_destination - 1}", messages_per_destination,
                 1 if messages_per_destination else 0, timestamp, timestamp),
            )
            conn.execute(
                "INSERT OR REPLACE INTO fixture_destinations (destination_hash, ratchet_id) VALUES (?,?)",
                (destination, ratchet),
            )
            for message_index in range(messages_per_destination):
                index = destination_index * messages_per_destination + message_index
                message_ids.append(_insert_message(
                    conn, identity, index, destination=destination, ratchet=ratchet,
                ))
        conn.commit()
    with sqlite3.connect(str(identity.inbox_database)) as conn:
        for index in range(min(3, destinations)):
            conn.execute(
                "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?,?,?)",
                ("state", json.dumps({"synthetic": index}, sort_keys=True), FIXED_EPOCH + index),
            )
        conn.commit()
    identity.destination_hashes = destination_hashes
    identity.ratchet_ids = ratchet_ids
    identity.message_ids = tuple(message_ids)
    identity.schema_version = 2
    return identity


def artifact_record(identity: IdentityFixture, index: int, packed: bytes) -> dict:
    """Build a durable ingress-retry record in the bridge's JSONL vocabulary."""
    message_id = digest(identity.identity_hash, "retry-message", index)
    destination = digest(identity.identity_hash, "retry-destination", index)
    return {
        "message_id_hex": message_id.hex(),
        "source_hash_hex": digest(identity.identity_hash, "retry-source", index).hex(),
        "destination_hash_hex": destination.hex(),
        "title_hex": b"synthetic attachment".hex(),
        "content_hex": b"synthetic attachment body".hex(),
        "signature_hex": b"synthetic-signature".hex(),
        "stamp_hex": None,
        "timestamp": FIXED_EPOCH + index,
        "method": 4,
        "rssi": None,
        "snr": None,
        "q": None,
        "skip_conversation": False,
        "packed_hex": packed.hex(),
    }


def append_retry_records(identity: IdentityFixture, records: list[dict]) -> None:
    identity.retry_queue.parent.mkdir(parents=True, exist_ok=True)
    with identity.retry_queue.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


def retry_records(identity: IdentityFixture) -> list[dict]:
    if not identity.retry_queue.exists():
        return []
    return [json.loads(line) for line in identity.retry_queue.read_text(encoding="utf-8").splitlines() if line]


def synthetic_message(identity: IdentityFixture, index: int = 900, *, packed: bytes | None = None):
    """Create the message-shaped object consumed by the real bridge writer."""
    return types.SimpleNamespace(
        hash=digest(identity.identity_hash, "live-message", index),
        source_hash=digest(identity.identity_hash, "live-source", index),
        destination_hash=digest(identity.identity_hash, "live-destination", index),
        title=b"synthetic live title",
        content=b"synthetic live body",
        signature=b"synthetic-signature",
        stamp=None,
        timestamp=FIXED_EPOCH + index,
        method=4,
        rssi=None,
        snr=None,
        q=None,
        packed=packed if packed is not None else b"synthetic-live-packed-wire",
    )


def load_bridge_namespace(*, inbox: bool = False) -> dict:
    """Load real persistence functions with explicit, test-only dependencies."""
    names = list(INGRESS_RETRY_FUNCTIONS) + (INBOX_FUNCTIONS if inbox else [])
    namespace = {
        "Any": object,
        "os": os,
        "sqlite3": sqlite3,
        "json": json,
        "hashlib": hashlib,
        "time": time,
        "threading": threading,
        "types": types,
        "mmap": mmap,
        "RNS": types.SimpleNamespace(log=lambda *args, **kwargs: None, LOG_ERROR=0, LOG_DEBUG=1),
        "_grdb_path": None,
        "_grdb_conn": None,
        "_grdb_bound_path": None,
        "_grdb_lock": threading.Lock(),
        "_block_unknown_senders": False,
        "_GRDB_STATE_DELIVERED": 0x08,
        "_ingress_retry_lock": threading.Lock(),
        "_retrying_ingress": False,
        "_ingress_retry_generation": 0,
        "_inbox_path": None,
        "_inbox_conn": None,
        "_inbox_bound_path": None,
        "_inbox_lock": threading.Lock(),
        "_durable_mode": False,
        "_coalesced_events_ping": lambda: None,
        "_post_link_events_ping": lambda: None,
        "_post_darwin": lambda *args: None,
        "_DARWIN_NEW_MESSAGE": "synthetic.newMessage",
        "_DARWIN_INBOUND_BANNER": "synthetic.inboundBanner",
    }
    module = ast.Module(body=extract_bridge(names), type_ignores=[])
    exec(compile(module, str(BRIDGE_PATH), "exec"), namespace)
    return namespace


def _add_inline_attachments(identity: IdentityFixture, count: int, size: int) -> None:
    records = []
    for index in range(count):
        wire = patterned_bytes(size, 40 + index)
        records.append(artifact_record(identity, index, wire))
    append_retry_records(identity, records)


def _add_file_attachments(identity: IdentityFixture, count: int, size: int) -> None:
    identity.wire_directory.mkdir(parents=True, exist_ok=True)
    paths = []
    records = []
    with sqlite3.connect(str(identity.database)) as conn:
        for index in range(count):
            wire_message_id = digest(identity.identity_hash, "message", 1000 + index)
            path = write_patterned_file(
                identity.wire_directory / f"{wire_message_id.hex()}.lxmf", size, 80 + index,
            )
            paths.append(path)
            message_id = _insert_message(
                conn, identity, 1000 + index,
                packed=b"NE-WIRE-V1:" + path.name.encode(),
            )
            conn.execute(
                "INSERT OR REPLACE INTO fixture_attachments (message_id, file_name, size) VALUES (?,?,?)",
                (message_id, path.name, size),
            )
            record = artifact_record(identity, 100 + index, b"")
            record.update({
                "message_id_hex": message_id.hex(),
                "source_hash_hex": digest(identity.identity_hash, "source", 1000 + index).hex(),
                "destination_hash_hex": digest(
                    identity.identity_hash, "destination", (1000 + index) % 8
                ).hex(),
                "wire_file": path.name,
                "packed_size": size,
            })
            record.pop("packed_hex")
            records.append(record)
        conn.commit()
    append_retry_records(identity, records)
    identity.attachment_paths = tuple(paths)
    identity.message_ids += tuple(
        digest(identity.identity_hash, "message", 1000 + index) for index in range(count)
    )


def build_user_state(
    scenario: str,
    root: str | Path,
    *,
    destinations: int = 48,
    messages_per_destination: int = 12,
    inline_attachments: int = 3,
    inline_wire_size: int = 256 * 1024,
    file_attachments: int = 2,
    file_wire_size: int = 1024 * 1024,
) -> UserStateFixture:
    """Materialize one named synthetic user state below ``root``.

    The scenario names are intentionally stable so tests and other agents can
    share them: fresh_installation, established_identity, attachment_heavy,
    interrupted_upgrade, unavailable_database, low_disk_space, identity_switch,
    concurrent_activity, and restart.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    aliases = {
        "fresh": "fresh_installation",
        "established": "established_identity",
        "attachments": "attachment_heavy",
        "disk_full": "low_disk_space",
        "concurrent": "concurrent_activity",
    }
    scenario = aliases.get(scenario, scenario)
    known = {
        "fresh_installation", "established_identity", "attachment_heavy",
        "interrupted_upgrade", "unavailable_database", "low_disk_space",
        "identity_switch", "concurrent_activity", "restart",
    }
    if scenario not in known:
        raise ValueError(f"unknown synthetic user-state scenario: {scenario}")
    state = UserStateFixture(
        scenario=scenario,
        root=root,
        outbox_path=root / "outbox",
        failure={
            "interrupted_upgrade": "partial_migration",
            "unavailable_database": "database_unavailable",
            "low_disk_space": "disk_full",
        }.get(scenario),
    )
    if scenario == "identity_switch":
        for name, byte in (("a", 0xA1), ("b", 0xB2)):
            identity = _new_identity(root, name, byte)
            seed_history(identity, destinations=destinations, messages_per_destination=messages_per_destination)
            state.identities[name] = identity
        return state

    identity = _new_identity(root, "primary", 0x41)
    state.identities["primary"] = identity
    if scenario == "fresh_installation":
        return state

    if scenario == "unavailable_database":
        append_retry_records(identity, [artifact_record(identity, 0, b"retained-while-store-is-down")])
        return state

    if scenario == "interrupted_upgrade":
        # Start with the legacy schema; seed_history must not migrate it behind
        # the fixture's back.
        make_grdb_store(identity.database, legacy=True)
    seed_history(
        identity,
        destinations=destinations if scenario in {"established_identity", "identity_switch"} else min(destinations, 4),
        messages_per_destination=messages_per_destination if scenario in {"established_identity", "identity_switch"} else min(messages_per_destination, 2),
    )
    if scenario == "attachment_heavy":
        _add_inline_attachments(identity, inline_attachments, inline_wire_size)
        _add_file_attachments(identity, file_attachments, file_wire_size)
    elif scenario == "interrupted_upgrade":
        # Leave both the original queue and an interrupted staging file.  The
        # real cleanup can then be failure-injected.
        identity.schema_version = 1
        identity.partial_migration = True
        append_retry_records(identity, [artifact_record(identity, 0, patterned_bytes(300 * 1024, 12))])
        staging = Path(str(identity.retry_queue) + ".tmp-interrupted")
        staging.write_bytes(b"partial-migration")
        (identity.directory / "migration.json").write_text(
            json.dumps({"from": 1, "to": 2, "status": "interrupted"}, sort_keys=True),
            encoding="utf-8",
        )
    elif scenario == "low_disk_space":
        # A deterministic SQLite failure seam: writes report failure and the
        # bridge must retain the ingress artifact until the trigger is removed.
        with sqlite3.connect(str(identity.database)) as conn:
            conn.execute(
                "CREATE TRIGGER synthetic_disk_full BEFORE INSERT ON messages "
                "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
            )
            conn.commit()
        append_retry_records(identity, [artifact_record(identity, 0, b"disk-full-retained-wire")])
    return state


@contextmanager
def fixture_workspace(prefix: str = "columba-synthetic-") -> Iterator[Path]:
    """Yield an isolated temporary root and remove it after the test."""
    with tempfile.TemporaryDirectory(prefix=prefix) as directory:
        yield Path(directory)
