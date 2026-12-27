"""Generate the committed Swift/Python v1 compatibility fixtures.

The generator deliberately uses the real import-safe bridge and the pinned
vendored MessagePack/ConfigObj implementations.  It is an explicit fixture
maintenance tool, not a runtime migration path: bump the directory/version when
the wire or persisted contract changes.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types


ROOT = Path(__file__).resolve().parents[4]
FIXTURE_VERSION = 1
FIXED_EPOCH = 1_700_000_000.0

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Tests.static.synthetic_user_state import load_bridge_namespace  # noqa: E402


def _vendored_module(relative_path: str, module_name: str):
    for wheel_dir in ("wheels-iphonesimulator", "wheels-iphoneos"):
        path = ROOT / wheel_dir / relative_path
        if path.is_file():
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise FileNotFoundError(f"missing pinned vendored module {relative_path}")


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _hex(value: bytes) -> str:
    return value.hex()


def _frame(payload: dict) -> bytes:
    body = _json_bytes(payload)
    return len(body).to_bytes(4, "big") + body


def _wire(destination: bytes, source: bytes, timestamp: float, title: bytes,
          content: bytes, fields: dict, stamp: bytes | None = None) -> bytes:
    payload = [timestamp, title, content, fields]
    if stamp is not None:
        payload.append(stamp)
    return destination + source + bytes(64) + _MP.packb(payload)


def _message(**values):
    class Message:
        def content_as_string(self):
            return self.content.decode("utf-8")

    message = Message()
    for key, value in values.items():
        setattr(message, key, value)
    return message


def _make_inbound_database(schema: str, identity: dict, inline_wire: bytes,
                           sidecar_wire: bytes, sidecar_name: str) -> bytes:
    """Persist both inbound forms through the real Python bridge writer."""
    with tempfile.TemporaryDirectory(prefix="columba-fixture-v1-") as directory:
        container = Path(directory)
        identity_dir = container / "Columba" / f"python-{identity['identityHashHex']}"
        identity_dir.mkdir(parents=True)
        database = identity_dir / "lxmf-swift.db"
        with sqlite3.connect(database) as connection:
            connection.executescript(schema)

        sidecar_dir = container / "Library" / "ne-wire"
        sidecar_dir.mkdir(parents=True)
        (sidecar_dir / sidecar_name).write_bytes(sidecar_wire)

        bridge = load_bridge_namespace()
        # The production writer reads the wall clock for receipt metadata.  A
        # fixed clock keeps the committed database reproducible.
        bridge["time"] = types.SimpleNamespace(time=lambda: FIXED_EPOCH + 100)
        bridge["_set_grdb_store"](str(database))
        inline = _message(
            hash=bytes.fromhex("55" * 32),
            source_hash=bytes.fromhex("11" * 16),
            destination_hash=bytes.fromhex("33" * 16),
            title=b"inline",
            content="hello from Python \U0001f600".encode("utf-8"),
            signature=bytes(64),
            stamp=bytes.fromhex("77" * 16),
            timestamp=FIXED_EPOCH + 0.25,
            method=3,
            rssi=-70.0,
            snr=4.5,
            q=None,
            packed=inline_wire,
            skip_conversation=False,
        )
        sidecar = _message(
            hash=bytes.fromhex("44" * 32),
            source_hash=bytes.fromhex("12" * 16),
            destination_hash=bytes.fromhex("34" * 16),
            title=b"sidecar",
            content=b"attachment marker",
            signature=bytes(64),
            stamp=None,
            timestamp=FIXED_EPOCH + 1.5,
            method=1,
            rssi=None,
            snr=None,
            q=None,
            wire_file=sidecar_name,
            packed_size=len(sidecar_wire),
            skip_conversation=False,
        )
        if not bridge["_write_inbound_to_grdb_impl"](inline):
            raise RuntimeError("real Python writer rejected inline fixture")
        if not bridge["_write_inbound_to_grdb_impl"](sidecar):
            raise RuntimeError("real Python writer rejected sidecar fixture")
        connection = bridge["_grdb_conn"]
        if connection is None:
            raise RuntimeError("real Python writer did not open fixture database")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.close()
        bridge["_grdb_conn"] = None
        bridge["_grdb_bound_path"] = None
        bridge["_grdb_path"] = None
        return database.read_bytes()


def _configuration_text() -> str:
    # Keep this as data, rather than a second Swift implementation: the hosted
    # test compares PythonConfigWriter.write output to this exact file.
    lines = [
        "[reticulum]",
        "  enable_transport = no",
        "  share_instance = no",
        "  panic_on_interface_error = no",
        "  low_memory_resource_receive = yes",
        "  discover_interfaces = yes",
        "  autoconnect_discovered_interfaces = 3",
        "",
        "[logging]",
        "  loglevel = 4",
        "",
        "[filter]",
        "  required_only = yes",
        "  allowed_types = lxmf.delivery, lxmf.propagation, nomadnetwork.node, lxst.telephony, rnstransport.discovery.interface",
        "  hop_limiter = 4",
        "",
        "[interfaces]",
        "  [[Home_Relay-abc123]]",
        "    enabled = yes",
        "    interface_enabled = yes",
        "    mode = full",
        "    type = TCPClientInterface",
        "    target_host = 192.0.2.10",
        "    target_port = 4242",
        "",
    ]
    return "\n".join(lines) + "\n"


def build() -> tuple[dict, str, str]:
    global _MP
    _MP = _vendored_module("RNS/vendor/umsgpack.py", "columba_fixture_umsgpack")

    identity_hash = hashlib.sha256(b"columba-synthetic-identity-v1").hexdigest()
    private_key = hashlib.sha256(b"columba-synthetic-private-v1").digest() * 2
    identity = {
        "identityHashHex": identity_hash,
        "privateKeyHex": _hex(private_key),
        "keychainService": "com.columba.identity",
        "keychainAccount": "reticulum-identity",
        "configDirectory": f"python-{identity_hash}",
        "databaseFile": "lxmf-swift.db",
        "ratchetFile": "ratchets",
    }

    # Insertion order is intentional and matches RNSAPI's deterministic map
    # ordering: numeric keys ascending, then string keys lexicographically.
    fields = {
        4: ["robot", bytes.fromhex("010203"), bytes.fromhex("040506")],
        5: [["doc.txt", bytes.fromhex("0001feff")]],
        6: ["png", bytes.fromhex("8950")],
        0xFD: {"count": -2, "expires": "never", "label": "wire-safe"},
    }
    fields_bytes = _MP.packb(fields)
    # The wire field extractor intentionally supports the legacy scalar subset
    # (strings, binary, arrays, and signed integers). Keep nullable/boolean
    # values in a separate field-map fixture so the wire corpus remains a real
    # production-codec round trip rather than silently dropping values.
    nullable_fields = {0xFD: {"flag": True, "optional": None}}
    nullable_fields_bytes = _MP.packb(nullable_fields)
    inline_wire = _wire(
        bytes.fromhex("33" * 16), bytes.fromhex("11" * 16),
        FIXED_EPOCH + 0.25, b"inline", "hello from Python \U0001f600".encode(),
        fields, bytes.fromhex("77" * 16),
    )
    sidecar_wire = _wire(
        bytes.fromhex("34" * 16), bytes.fromhex("12" * 16),
        FIXED_EPOCH + 1.5, b"sidecar", b"attachment marker", fields,
    )

    outbox_entry = {
        "destHashHex": "ab" * 16,
        "content": "outbox \U0001f600 \\ \"\n",
        "method": "propagated",
        "fieldsData": _b64(fields_bytes),
        "messageHashHex": "cd" * 32,
        "sendId": "send-v1-0001",
        "createdAt": FIXED_EPOCH + 0.25,
        "failureFallbackMethod": "direct",
    }
    outbox_payload = {
        "destHashHex": outbox_entry["destHashHex"],
        "method": outbox_entry["method"],
        "createdAt": outbox_entry["createdAt"],
        "sendId": outbox_entry["sendId"],
        "messageHashHex": outbox_entry["messageHashHex"],
        "failureFallbackMethod": outbox_entry["failureFallbackMethod"],
        "content": outbox_entry["content"],
        "fieldsData": outbox_entry["fieldsData"],
    }
    legacy_entry = {
        "destHashHex": "ab" * 16,
        "content": "legacy",
        "method": "direct",
        "createdAt": FIXED_EPOCH + 1,
    }

    request_with_fields = {
        "op": "lxmfSend",
        "destHashHex": outbox_entry["destHashHex"],
        "content": outbox_entry["content"],
        "method": outbox_entry["method"],
        "fieldsData": outbox_entry["fieldsData"],
        "sendId": outbox_entry["sendId"],
        "failureFallbackMethod": outbox_entry["failureFallbackMethod"],
    }
    request_without_optionals = {
        "op": "lxmfSend",
        "destHashHex": "ab" * 16,
        "content": "plain",
        "method": "opportunistic",
        "fieldsData": "",
    }
    request_null_form_fields = {
        "op": "nomadnetFetch",
        "destHashHex": "ab" * 16,
        "path": "/index",
        "timeoutSeconds": 2.5,
    }
    requests = []
    for name, payload in (
        ("lxmfSend-with-fields", request_with_fields),
        ("lxmfSend-without-optionals", request_without_optionals),
        ("nomadnetFetch-null-form-fields", request_null_form_fields),
    ):
        requests.append({
            "name": name,
            "payload": payload,
            "wireBase64": _b64(b"\xf5\x01" + _json_bytes(payload)),
        })

    inbox_events = [
        {
            "kind": "inbound", "t": FIXED_EPOCH + 2,
            "source_hash": "11" * 16, "message_hash": "55" * 32,
            "content": "hello from Python \U0001f600", "title": None,
            "fields_hex": _hex(fields_bytes), "method": "direct",
            "rssi": None, "snr": 4.5, "seq": 41,
        },
        {
            "kind": "delivery", "t": FIXED_EPOCH + 3,
            "message_hash": "55" * 32, "state": "delivered",
            "reason": None, "method": "propagated", "seq": 42,
        },
    ]
    responses = []
    for name, payload in (
        ("ok-without-payload", {"kind": "ok"}),
        ("error", {"kind": "error", "error": "synthetic failure"}),
        ("unsupported", {"kind": "unsupported"}),
        ("drain-events", {"kind": "ok", "payload": _b64(_json_bytes(inbox_events))}),
    ):
        responses.append({
            "name": name, "payload": payload,
            "wireBase64": _b64(_json_bytes(payload)),
        })
    send_outcome = {
        "kind": "queued", "detail": "cd" * 32, "idPersisted": False,
    }
    responses.append({
        "name": "ok-with-payload",
        "payload": {"kind": "ok", "payload": _b64(_json_bytes(send_outcome))},
        "wireBase64": _b64(_json_bytes({
            "kind": "ok", "payload": _b64(_json_bytes(send_outcome)),
        })),
    })

    schema = """PRAGMA foreign_keys = ON;
CREATE TABLE conversations (
    destination_hash BLOB PRIMARY KEY NOT NULL,
    display_name TEXT,
    last_message_timestamp DOUBLE,
    last_message_preview TEXT,
    unread_count INTEGER DEFAULT 0,
    is_unread INTEGER DEFAULT 0,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    is_favorite INTEGER DEFAULT 0,
    icon_name TEXT,
    icon_fg_color TEXT,
    icon_bg_color TEXT,
    is_pinned INTEGER DEFAULT 0
);
CREATE TABLE messages (
    message_id BLOB PRIMARY KEY NOT NULL,
    conversation_hash BLOB NOT NULL REFERENCES conversations(destination_hash) ON DELETE CASCADE,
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
    delivery_attempts INTEGER DEFAULT 0,
    progress DOUBLE DEFAULT 0.0,
    incoming INTEGER NOT NULL,
    rssi DOUBLE,
    snr DOUBLE,
    q DOUBLE,
    ratchet_id BLOB,
    packed_lxmf BLOB NOT NULL,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    receiving_interface TEXT,
    reply_to_id TEXT,
    reactions_json TEXT,
    sent_interface TEXT
);
CREATE INDEX idx_messages_conversation_timestamp ON messages(conversation_hash, timestamp);
CREATE INDEX idx_messages_state ON messages(state);
CREATE INDEX idx_messages_timestamp ON messages(timestamp);
CREATE INDEX idx_conversations_last_timestamp ON conversations(last_message_timestamp);
CREATE INDEX idx_messages_reply_to ON messages(reply_to_id);
PRAGMA user_version = 7;
"""
    config = _configuration_text()
    sidecar_name = "44" * 32 + ".lxmf"
    database = _make_inbound_database(
        schema, identity, inline_wire, sidecar_wire, sidecar_name,
    )

    manifest = {
        "formatVersion": FIXTURE_VERSION,
        "proxy": {"requests": requests, "responses": responses},
        "messagePack": {
            "fieldsHex": _hex(fields_bytes),
            "nullableFieldsHex": _hex(nullable_fields_bytes),
            "inlineWireHex": _hex(inline_wire),
            "sidecarWireHex": _hex(sidecar_wire),
            "expectedFields": {
                "4": ["robot", "010203", "040506"],
                "5": [["doc.txt", "0001feff"]],
                "6": ["png", "8950"],
                "253": {"count": -2, "expires": "never", "label": "wire-safe"},
            },
            "expectedNullableFields": {
                "253": {"flag": True, "optional": None},
            },
        },
        "outbox": {
            "frameBase64": _b64(_frame(outbox_payload)),
            "entry": outbox_entry,
            "legacyFrameBase64": _b64(_frame(legacy_entry)),
            "legacyEntry": legacy_entry,
        },
        "inbox": {"events": inbox_events},
        "inbound": {
            "databaseBase64": _b64(database),
            "inlineMessageIdHex": "55" * 32,
            "sidecarMessageIdHex": "44" * 32,
            "inlineWireHex": _hex(inline_wire),
            "sidecarWireHex": _hex(sidecar_wire),
        },
        "sidecar": {
            "messageIdHex": "44" * 32,
            "fileName": sidecar_name,
            "markerHex": _hex(b"NE-WIRE-V1:" + sidecar_name.encode()),
            "wireHex": _hex(sidecar_wire),
        },
        "vocabulary": {
            "states": [
                {"name": "generating", "raw": 0, "semantic": "draft"},
                {"name": "outbound", "raw": 1, "semantic": "outbound"},
                {"name": "sending", "raw": 2, "semantic": "sending"},
                {"name": "sent", "raw": 4, "semantic": "sent"},
                {"name": "delivered", "raw": 8, "semantic": "delivered"},
                {"name": "rejected", "raw": 253, "semantic": "failed"},
                {"name": "cancelled", "raw": 254, "semantic": "failed"},
                {"name": "failed", "raw": 255, "semantic": "failed"},
            ],
            "methods": [
                {"name": "opportunistic", "raw": 1, "wire": "opportunistic"},
                {"name": "direct", "raw": 2, "wire": "direct"},
                {"name": "propagated", "raw": 3, "wire": "propagated"},
                {"name": "paper", "raw": 5, "wire": "paper"},
                {"name": "unknown", "raw": 0, "wire": ""},
            ],
        },
        "identity": identity,
        "schema": {
            "file": "schema.sql",
            "version": 7,
            "messagesColumns": [
                "message_id", "conversation_hash", "destination_hash", "source_hash",
                "signature", "timestamp", "title", "content", "fields", "stamp",
                "state", "method", "delivery_attempts", "progress", "incoming",
                "rssi", "snr", "q", "ratchet_id", "packed_lxmf", "created_at",
                "updated_at", "receiving_interface", "reply_to_id", "reactions_json",
                "sent_interface",
            ],
            "conversationsColumns": [
                "destination_hash", "display_name", "last_message_timestamp",
                "last_message_preview", "unread_count", "is_unread", "created_at",
                "updated_at", "is_favorite", "icon_name", "icon_fg_color",
                "icon_bg_color", "is_pinned",
            ],
            "indexes": [
                "idx_messages_conversation_timestamp", "idx_messages_state",
                "idx_messages_timestamp", "idx_conversations_last_timestamp",
                "idx_messages_reply_to",
            ],
        },
        "configuration": {
            "file": "config.txt",
            "interface": {
                "id": "abc123", "name": "Home Relay", "targetHost": "192.0.2.10",
                "targetPort": 4242,
            },
            "options": {
                "enableTransport": False, "discoverInterfaces": True,
                "autoconnectDiscoveredCount": 3, "announceFilterEnabled": True,
                "announceAllowNodes": True, "announceAllowCalls": True,
                "announceMaxHops": 4, "lowMemoryResourceReceive": True,
            },
        },
    }
    return manifest, schema, config


def main() -> None:
    output = Path(__file__).resolve().parent
    manifest, schema, config = build()
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (output / "schema.sql").write_text(schema, encoding="utf-8")
    (output / "config.txt").write_text(config, encoding="utf-8")


if __name__ == "__main__":
    main()
