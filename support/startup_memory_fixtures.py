#!/usr/bin/env python3
"""Durable fixtures and NE memory-ring decoding for the DEBUG device smoke test.

This module intentionally uses only the Python standard library.  The fixtures
mirror the on-disk formats consumed by the app and the pinned RNS/LXMF code;
they are not a substitute for the device measurement.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import struct
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

RETRY_LINE_LIMIT = 512 * 1024
INBOX_BATCH_BYTES = 256 * 1024
REPLAY_ROW_COUNT = 450
RNS_ROW_COUNT = 8192
TRACE_HEADER_SIZE = 64
TRACE_RECORD_SIZE = 72
TRACE_MAGIC = 0x544D4243
TRACE_VERSION = 2


def _pack_int(value: int) -> bytes:
    if 0 <= value <= 0x7F:
        return bytes([value])
    if -32 <= value < 0:
        return bytes([value & 0xFF])
    if 0 <= value <= 0xFF:
        return b"\xcc" + struct.pack(">B", value)
    if 0 <= value <= 0xFFFF:
        return b"\xcd" + struct.pack(">H", value)
    if 0 <= value <= 0xFFFFFFFF:
        return b"\xce" + struct.pack(">I", value)
    if 0 <= value <= 0xFFFFFFFFFFFFFFFF:
        return b"\xcf" + struct.pack(">Q", value)
    if -0x80 <= value < 0:
        return b"\xd0" + struct.pack(">b", value)
    if -0x8000 <= value < 0:
        return b"\xd1" + struct.pack(">h", value)
    if -0x80000000 <= value < 0:
        return b"\xd2" + struct.pack(">i", value)
    if -0x8000000000000000 <= value < 0:
        return b"\xd3" + struct.pack(">q", value)
    raise ValueError("integer outside MessagePack range")


def _pack_bytes(value: bytes) -> bytes:
    size = len(value)
    if size <= 0xFF:
        return b"\xc4" + struct.pack(">B", size) + value
    if size <= 0xFFFF:
        return b"\xc5" + struct.pack(">H", size) + value
    if size <= 0xFFFFFFFF:
        return b"\xc6" + struct.pack(">I", size) + value
    raise ValueError("binary value too large")


def _pack_str(value: str) -> bytes:
    encoded = value.encode("utf-8")
    size = len(encoded)
    if size <= 31:
        return bytes([0xA0 | size]) + encoded
    if size <= 0xFF:
        return b"\xd9" + struct.pack(">B", size) + encoded
    if size <= 0xFFFF:
        return b"\xda" + struct.pack(">H", size) + encoded
    return b"\xdb" + struct.pack(">I", size) + encoded


def _pack_array(value: Iterable[Any]) -> bytes:
    values = list(value)
    size = len(values)
    if size <= 15:
        header = bytes([0x90 | size])
    elif size <= 0xFFFF:
        header = b"\xdc" + struct.pack(">H", size)
    else:
        header = b"\xdd" + struct.pack(">I", size)
    return header + b"".join(pack_msgpack(item) for item in values)


def _pack_map(value: dict[Any, Any]) -> bytes:
    size = len(value)
    if size <= 15:
        header = bytes([0x80 | size])
    elif size <= 0xFFFF:
        header = b"\xde" + struct.pack(">H", size)
    else:
        header = b"\xdf" + struct.pack(">I", size)
    return header + b"".join(
        pack_msgpack(key) + pack_msgpack(item) for key, item in value.items()
    )


def pack_msgpack(value: Any) -> bytes:
    """Encode the small MessagePack subset used by RNS durable snapshots."""
    if value is None:
        return b"\xc0"
    if value is False:
        return b"\xc2"
    if value is True:
        return b"\xc3"
    if isinstance(value, int):
        return _pack_int(value)
    if isinstance(value, float):
        return b"\xcb" + struct.pack(">d", value)
    if isinstance(value, bytes):
        return _pack_bytes(value)
    if isinstance(value, str):
        return _pack_str(value)
    if isinstance(value, (list, tuple)):
        return _pack_array(value)
    if isinstance(value, dict):
        return _pack_map(value)
    raise TypeError(f"unsupported MessagePack value: {type(value).__name__}")


def unpack_msgpack(data: bytes) -> Any:
    """Decode one complete MessagePack value, rejecting trailing bytes."""
    value, offset = _unpack_at(data, 0)
    if offset != len(data):
        raise ValueError("trailing bytes after MessagePack value")
    return value


def _take(data: bytes, offset: int, size: int) -> tuple[bytes, int]:
    end = offset + size
    if end > len(data):
        raise EOFError("truncated MessagePack value")
    return data[offset:end], end


def _unpack_at(data: bytes, offset: int) -> tuple[Any, int]:
    marker_data, offset = _take(data, offset, 1)
    marker = marker_data[0]
    if marker <= 0x7F:
        return marker, offset
    if marker >= 0xE0:
        return marker - 256, offset
    if 0x80 <= marker <= 0x8F:
        return _unpack_map(data, offset, marker & 0x0F)
    if 0x90 <= marker <= 0x9F:
        return _unpack_array(data, offset, marker & 0x0F)
    if 0xA0 <= marker <= 0xBF:
        raw, offset = _take(data, offset, marker & 0x1F)
        return raw.decode("utf-8"), offset
    if marker == 0xC0:
        return None, offset
    if marker == 0xC2:
        return False, offset
    if marker == 0xC3:
        return True, offset
    if marker in (0xC4, 0xC5, 0xC6):
        width = {0xC4: 1, 0xC5: 2, 0xC6: 4}[marker]
        size_raw, offset = _take(data, offset, width)
        size = int.from_bytes(size_raw, "big")
        return _take(data, offset, size)
    if marker in (0xCC, 0xCD, 0xCE, 0xCF):
        width = {0xCC: 1, 0xCD: 2, 0xCE: 4, 0xCF: 8}[marker]
        raw, offset = _take(data, offset, width)
        return int.from_bytes(raw, "big"), offset
    if marker in (0xD0, 0xD1, 0xD2, 0xD3):
        width = {0xD0: 1, 0xD1: 2, 0xD2: 4, 0xD3: 8}[marker]
        raw, offset = _take(data, offset, width)
        return int.from_bytes(raw, "big", signed=True), offset
    if marker in (0xD9, 0xDA, 0xDB):
        width = {0xD9: 1, 0xDA: 2, 0xDB: 4}[marker]
        size_raw, offset = _take(data, offset, width)
        size = int.from_bytes(size_raw, "big")
        raw, offset = _take(data, offset, size)
        return raw.decode("utf-8"), offset
    if marker in (0xDC, 0xDD):
        width = 2 if marker == 0xDC else 4
        size_raw, offset = _take(data, offset, width)
        return _unpack_array(data, offset, int.from_bytes(size_raw, "big"))
    if marker in (0xDE, 0xDF):
        width = 2 if marker == 0xDE else 4
        size_raw, offset = _take(data, offset, width)
        return _unpack_map(data, offset, int.from_bytes(size_raw, "big"))
    if marker == 0xCB:
        raw, offset = _take(data, offset, 8)
        return struct.unpack(">d", raw)[0], offset
    if marker == 0xCA:
        raw, offset = _take(data, offset, 4)
        return struct.unpack(">f", raw)[0], offset
    raise ValueError(f"unsupported MessagePack marker 0x{marker:02x}")


def _unpack_array(data: bytes, offset: int, count: int) -> tuple[list[Any], int]:
    values = []
    for _ in range(count):
        value, offset = _unpack_at(data, offset)
        values.append(value)
    return values, offset


def _unpack_map(data: bytes, offset: int, count: int) -> tuple[dict[Any, Any], int]:
    values = {}
    for _ in range(count):
        key, offset = _unpack_at(data, offset)
        value, offset = _unpack_at(data, offset)
        values[key] = value
    return values, offset


def create_message_store(path: Path) -> None:
    """Create a schema-compatible store for host-side fixture tests.

    Device runs use a store prepared by the app itself; this fallback keeps the
    generator independently testable without reproducing GRDB migrations.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE conversations (
                destination_hash BLOB PRIMARY KEY NOT NULL,
                display_name TEXT,
                last_message_timestamp DOUBLE,
                last_message_preview TEXT,
                unread_count INTEGER NOT NULL DEFAULT 0,
                is_unread INTEGER NOT NULL DEFAULT 0,
                created_at DOUBLE NOT NULL,
                updated_at DOUBLE NOT NULL,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                icon_name TEXT,
                icon_fg_color TEXT,
                icon_bg_color TEXT,
                is_pinned INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE messages (
                message_id BLOB PRIMARY KEY NOT NULL,
                conversation_hash BLOB NOT NULL,
                destination_hash BLOB NOT NULL,
                source_hash BLOB NOT NULL,
                signature BLOB NOT NULL,
                timestamp DOUBLE NOT NULL,
                title BLOB,
                content BLOB NOT NULL,
                fields BLOB,
                stamp BLOB,
                state INTEGER NOT NULL,
                method INTEGER NOT NULL,
                delivery_attempts INTEGER NOT NULL DEFAULT 0,
                progress DOUBLE NOT NULL DEFAULT 0,
                incoming INTEGER NOT NULL,
                rssi DOUBLE,
                snr DOUBLE,
                q DOUBLE,
                ratchet_id BLOB,
                packed_lxmf BLOB NOT NULL,
                receiving_interface TEXT,
                reply_to_id TEXT,
                reactions_json TEXT,
                created_at DOUBLE NOT NULL,
                updated_at DOUBLE NOT NULL,
                sent_interface TEXT
            );
            """
        )


def _insert_message(conn: sqlite3.Connection, index: int, timestamp: float, packed: bytes) -> None:
    message_id = index.to_bytes(32, "big")
    peer = (0x11).to_bytes(16, "big")
    conn.execute(
        """
        INSERT OR REPLACE INTO messages (
            message_id, conversation_hash, destination_hash, source_hash, signature,
            timestamp, title, content, state, method, incoming, packed_lxmf,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 8, 1, 1, ?, ?, ?)
        """,
        (
            message_id, peer, peer, peer, bytes(64), timestamp, b"",
            b"startup-memory replay", packed, timestamp, timestamp,
        ),
    )


def seed_message_store(path: Path, count: int = REPLAY_ROW_COUNT) -> None:
    if not path.exists():
        create_message_store(path)
    with sqlite3.connect(path) as conn:
        peer = (0x11).to_bytes(16, "big")
        conn.execute(
            """
            INSERT OR REPLACE INTO conversations (
                destination_hash, created_at, updated_at, unread_count, is_unread,
                is_favorite, is_pinned
            ) VALUES (?, 0, 0, 0, 0, 0, 0)
            """,
            (peer,),
        )
        packed = pack_msgpack({})
        # Three timestamp groups deliberately exercise tied-watermark replay.
        for index in range(count):
            _insert_message(conn, index + 1, 1_700_000_000.0 + (index % 3), packed)
        conn.commit()


def _wire_bytes(size: int) -> bytes:
    prefix = bytes(16) + bytes([1]) * 16 + bytes([2]) * 64
    body = pack_msgpack([1_700_000_000.0, b"", b"startup-memory retry", {}])
    if size <= len(prefix) + len(body):
        raise ValueError("wire size is too small")
    # Keep a valid LXMF-shaped prefix and make the payload large enough to
    # exercise the legacy packed_hex migration without allocating a second copy.
    content_size = size - len(prefix) - len(body)
    for _ in range(8):
        wire = prefix + pack_msgpack([1_700_000_000.0, b"", b"r" * content_size, {}])
        difference = size - len(wire)
        if difference == 0:
            return wire
        # MessagePack length headers can change the size by a few bytes.
        content_size += difference
    raise ValueError("could not construct exact-size valid LXMF wire")


def write_legacy_retry(root: Path, wire_size: int = 300 * 1024) -> None:
    wire = _wire_bytes(wire_size)
    record = {
        "packed_hex": wire.hex(),
        # Must not collide with the 450 seeded replay rows in the combined
        # scenario; migrations use INSERT OR REPLACE by message ID.
        "message_id_hex": (0x1000).to_bytes(32, "big").hex(),
        "source_hash_hex": (0x22).to_bytes(16, "big").hex(),
        "destination_hash_hex": (0x33).to_bytes(16, "big").hex(),
        "title_hex": "",
        "content_hex": b"startup-memory retry".hex(),
        "signature_hex": (bytes([2]) * 64).hex(),
        "stamp_hex": None,
        "timestamp": 1_700_000_000.0,
        "method": 1,
        "rssi": None,
        "snr": None,
        "q": None,
        "skip_conversation": False,
    }
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    if len(line) <= RETRY_LINE_LIMIT:
        raise ValueError("retry fixture did not exceed the legacy line limit")
    (root / "ingress-retry.jsonl").write_bytes(line)


def write_inbox(root: Path) -> None:
    path = root / "ne-inbox.db"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE ne_inbox (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        payload = json.dumps({"kind": "message", "content": "x" * (300 * 1024)})
        conn.execute(
            "INSERT INTO ne_inbox(kind, payload, created_at) VALUES (?, ?, ?)",
            ("message", payload, 1_700_000_000.0),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def write_outbox(root: Path, fields_size: int = 2 * 1024 * 1024) -> None:
    fields = bytes(range(256)) * (fields_size // 256)
    if len(fields) < fields_size:
        fields += bytes(fields_size - len(fields))
    entry = {
        "destHashHex": (0x44).to_bytes(16, "big").hex(),
        "content": "startup-memory outbox replay",
        "method": "opportunistic",
        "failureFallbackMethod": None,
        "fieldsData": base64.b64encode(fields).decode("ascii"),
        "messageHashHex": None,
        "sendId": f"startup-memory-272-{uuid.uuid4().hex}",
        "createdAt": 1_700_000_000.0,
    }
    small_entry = {
        **entry,
        "content": "small replay probe",
        "fieldsData": None,
        "sendId": f"startup-memory-272-small-{uuid.uuid4().hex}",
    }
    frames = []
    for record in (entry, small_entry):
        payload = json.dumps(record, separators=(",", ":")).encode("utf-8")
        frames.append(struct.pack(">I", len(payload)) + payload)
    (root / "outbox").write_bytes(b"".join(frames))


def write_rns_storage(root: Path, count: int = RNS_ROW_COUNT) -> None:
    storage = root / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    now = time.time()
    with sqlite3.connect(storage / "known_destinations.db") as conn:
        conn.execute(
            """
            CREATE TABLE known_destinations (
                destination_hash BLOB PRIMARY KEY,
                last_heard REAL,
                packet_hash BLOB,
                public_key BLOB,
                app_data BLOB,
                used INTEGER,
                stamp BLOB,
                stamp_value REAL,
                lr_cost REAL,
                identity_hash BLOB NOT NULL
             )
            """
        )
        conn.executemany(
            """
            INSERT INTO known_destinations
                (destination_hash, last_heard, packet_hash, public_key, app_data,
                 used, stamp, stamp_value, lr_cost, identity_hash)
            VALUES (?, ?, NULL, ?, ?, 0, NULL, NULL, NULL, ?)
            """,
            (
                (index.to_bytes(16, "big"), now, bytes(64), bytes(256), bytes(16))
                for index in range(count)
            ),
        )
    with sqlite3.connect(storage / "ratchets.db") as conn:
        conn.execute(
            """
            CREATE TABLE ratchets (
                destination_hash BLOB PRIMARY KEY,
                ratchet BLOB NOT NULL,
                received REAL NOT NULL
            )
            """
        )
        conn.executemany(
            "INSERT INTO ratchets VALUES (?, ?, ?)",
            (
                (index.to_bytes(16, "big"), (index + 1).to_bytes(32, "little"), now - index * 0.001)
                for index in range(count)
            ),
        )
    row = [bytes(16), now, bytes(16), 2, now + 3600, [bytes(10)] * 16, bytes(32), bytes(32), 1]
    (storage / "destination_table").write_bytes(pack_msgpack([row] * count))
    (storage / "tunnels").write_bytes(
        pack_msgpack([[b"a", None, [row] * count, now + 3600], [b"b", None, [], now + 3600]])
    )


def generate_fixtures(
    root: Path,
    scenario: str,
    *,
    template_dir: Path | None = None,
    fields_size: int = 2 * 1024 * 1024,
) -> dict[str, int]:
    """Create one scenario's durable files and return a small manifest."""
    root.mkdir(parents=True, exist_ok=True)
    if template_dir is not None:
        for suffix in ("", "-wal", "-shm"):
            source = template_dir / ("lxmf-swift.db" + suffix)
            if source.exists():
                (root / source.name).write_bytes(source.read_bytes())
    elif not (root / "lxmf-swift.db").exists():
        create_message_store(root / "lxmf-swift.db")

    if scenario in ("270", "270-retry", "all"):
        write_legacy_retry(root)
    if scenario in ("270", "270-inbox", "all"):
        write_inbox(root)
    if scenario in ("271", "all"):
        seed_message_store(root / "lxmf-swift.db")
    if scenario in ("272", "all"):
        write_outbox(root, fields_size=fields_size)
    if scenario in ("273", "all"):
        write_rns_storage(root)
    if scenario not in ("270", "270-retry", "270-inbox", "271", "272", "273", "all"):
        raise ValueError(f"unknown scenario: {scenario}")
    return {
        "scenario": scenario,
        "bytes": sum(path.stat().st_size for path in root.rglob("*") if path.is_file()),
        "files": sum(1 for path in root.rglob("*") if path.is_file()),
    }


def _fnv1a(data: bytes) -> int:
    value = 0xCBF29CE484222325
    for byte in data:
        value ^= byte
        value = (value * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value >> 32


def encode_trace_record(record: dict[str, int]) -> bytes:
    """Encode the v2 72-byte NE memory-ring record."""
    body = struct.pack(
        "<B3xIqqQQQQQI",
        record["kind"], record["reason"], record["wall_ms"], record["uptime_ms"],
        record["footprint"], record["window_max"], record["lifetime_peak"],
        record["limit_remaining"], record["disk_written"], record["pid"],
    )
    if len(body) != 68:
        raise AssertionError("unexpected trace record body size")
    return body + struct.pack("<I", _fnv1a(body))


def decode_trace_record(data: bytes) -> dict[str, int] | None:
    if len(data) != TRACE_RECORD_SIZE:
        return None
    if struct.unpack_from("<I", data, 68)[0] != _fnv1a(data[:68]):
        return None
    kind = data[0]
    if kind not in (1, 2, 3, 4):
        return None
    (
        _kind, reason, wall_ms, uptime_ms, footprint, window_max, lifetime_peak,
        limit_remaining, disk_written, pid,
    ) = struct.unpack_from("<B3xIqqQQQQQI", data, 0)
    return {
        "kind": kind, "reason": reason, "wall_ms": wall_ms, "uptime_ms": uptime_ms,
        "footprint": footprint, "window_max": window_max, "lifetime_peak": lifetime_peak,
        "limit_remaining": limit_remaining, "disk_written": disk_written, "pid": pid,
    }


def read_trace_records(path: Path, capacity: int = 8192) -> list[dict[str, int]]:
    """Read valid ring and live records from a v2 trace file."""
    data = path.read_bytes()
    if len(data) < TRACE_HEADER_SIZE + TRACE_RECORD_SIZE:
        return []
    magic, version, record_size, ring_capacity = struct.unpack_from("<IHHI", data, 0)
    if (magic, version, record_size, ring_capacity) != (
        TRACE_MAGIC, TRACE_VERSION, TRACE_RECORD_SIZE, capacity
    ):
        return []
    records = []
    live_end = TRACE_HEADER_SIZE + TRACE_RECORD_SIZE
    ring_end = min(len(data), TRACE_HEADER_SIZE + TRACE_RECORD_SIZE * (capacity + 1))
    for start, end in ((TRACE_HEADER_SIZE, live_end), (live_end, ring_end)):
        for slot in range(start, end, TRACE_RECORD_SIZE):
            record = decode_trace_record(data[slot:slot + TRACE_RECORD_SIZE])
            if record is not None:
                records.append(record)
    return sorted(records, key=lambda record: (record["uptime_ms"], record["wall_ms"]))


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("270", "270-retry", "270-inbox", "271", "272", "273", "all"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--template", type=Path)
    parser.add_argument("--fields-size", type=int, default=2 * 1024 * 1024)
    args = parser.parse_args()
    manifest = generate_fixtures(
        args.output, args.scenario, template_dir=args.template, fields_size=args.fields_size
    )
    print(json.dumps(manifest, sort_keys=True))


if __name__ == "__main__":
    main()
