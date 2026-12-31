"""Shared v1 fixtures and real cross-language production-path checks."""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest

from Tests.static import swift_python_compat as compat
from Tests.static.bridge_test_support import load_bridge


ROOT = compat.ROOT
FIXTURES = compat.FIXTURE_DIR


def _load_generator():
    path = FIXTURES / "generate.py"
    spec = importlib.util.spec_from_file_location("columba_fixture_generator", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _logical_sqlite_value(value):
    if value is None:
        return ("null", "")
    if isinstance(value, bytes):
        return ("blob", value.hex())
    if isinstance(value, str):
        return ("text", value)
    if isinstance(value, int):
        return ("integer", value)
    if isinstance(value, float):
        return ("real", value.hex())
    raise TypeError(f"unsupported SQLite value: {type(value)!r}")


def _database_snapshot(encoded: str):
    """Return logical schema and rows, excluding SQLite's file-header metadata."""
    with tempfile.TemporaryDirectory(prefix="columba-fixture-db-") as directory:
        database = Path(directory) / "fixture.db"
        database.write_bytes(base64.b64decode(encoded))
        with closing(sqlite3.connect(database)) as connection:
            schema = connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "ORDER BY type, name"
            ).fetchall()
            tables = {}
            for object_type, name, _table_name, _sql in schema:
                if object_type != "table":
                    continue
                quoted_name = '"' + name.replace('"', '""') + '"'
                rows = connection.execute(f"SELECT * FROM {quoted_name}").fetchall()
                tables[name] = sorted(
                    tuple(_logical_sqlite_value(value) for value in row)
                    for row in rows
                )
            return {
                "schema": schema,
                "tables": tables,
                "user_version": connection.execute("PRAGMA user_version").fetchone()[0],
            }


class SwiftPythonCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = compat.load_manifest()

    def test_versioned_corpus_is_reproducible(self):
        generator = _load_generator()
        generated, schema, config = generator.build()
        self.assertEqual(1, self.manifest["formatVersion"])
        fixture_manifest = dict(self.manifest)
        generated_manifest = dict(generated)
        fixture_manifest["inbound"] = dict(fixture_manifest["inbound"])
        generated_manifest["inbound"] = dict(generated_manifest["inbound"])
        fixture_database = fixture_manifest["inbound"].pop("databaseBase64")
        generated_database = generated_manifest["inbound"].pop("databaseBase64")
        self.assertEqual(fixture_manifest, generated_manifest)
        self.assertEqual(
            _database_snapshot(fixture_database),
            _database_snapshot(generated_database),
        )
        self.assertEqual(schema, (FIXTURES / "schema.sql").read_text(encoding="utf-8"))
        self.assertEqual(config, (FIXTURES / "config.txt").read_text(encoding="utf-8"))

    def test_proxy_request_and_response_fixture_envelopes(self):
        for fixture in self.manifest["proxy"]["requests"]:
            with self.subTest(fixture=fixture["name"]):
                wire = base64.b64decode(fixture["wireBase64"])
                self.assertEqual(fixture["payload"], compat.decode_proxy_envelope(wire, request=True))
        for fixture in self.manifest["proxy"]["responses"]:
            with self.subTest(fixture=fixture["name"]):
                wire = base64.b64decode(fixture["wireBase64"])
                self.assertEqual(fixture["payload"], compat.decode_proxy_envelope(wire, request=False))
        drain = next(
            item for item in self.manifest["proxy"]["responses"]
            if item["name"] == "drain-events"
        )
        events = json.loads(base64.b64decode(drain["payload"]["payload"]))
        self.assertEqual(self.manifest["inbox"]["events"], events)

    def test_messagepack_fields_and_wire_use_pinned_codec(self):
        mp = compat.load_umsgpack()
        fields_bytes = bytes.fromhex(self.manifest["messagePack"]["fieldsHex"])
        fields = mp.unpackb(fields_bytes)
        self.assertEqual(
            self.manifest["messagePack"]["expectedFields"],
            compat.normalized_messagepack(fields),
        )
        self.assertEqual(fields_bytes, mp.packb(fields))
        nullable_bytes = bytes.fromhex(self.manifest["messagePack"]["nullableFieldsHex"])
        nullable = mp.unpackb(nullable_bytes)
        self.assertEqual(
            self.manifest["messagePack"]["expectedNullableFields"],
            compat.normalized_messagepack(nullable),
        )
        self.assertEqual(nullable_bytes, mp.packb(nullable))
        for key in ("inlineWireHex", "sidecarWireHex"):
            with self.subTest(wire=key):
                wire = bytes.fromhex(self.manifest["messagePack"][key])
                payload = mp.unpackb(wire[96:])
                self.assertEqual(5 if key == "inlineWireHex" else 4, len(payload))
                self.assertEqual(
                    self.manifest["messagePack"]["expectedFields"],
                    compat.normalized_messagepack(payload[3]),
                )

    def test_outbox_fixture_uses_real_streaming_parser_and_bridge(self):
        frames = compat.read_outbox_frames(self._write_fixture("outbox", self.manifest["outbox"]["frameBase64"]))
        self.assertEqual(1, len(frames))
        frame = frames[0]
        expected_header = dict(self.manifest["outbox"]["entry"])
        expected_header.update(content="", fieldsData="")
        self.assertEqual(expected_header, frame["header"])
        self.assertEqual(self.manifest["outbox"]["entry"]["content"], frame["content"])
        self.assertEqual(
            self.manifest["outbox"]["entry"]["fieldsData"], frame["fieldsData"]
        )
        captured = compat.process_outbox_frame(
            self._write_fixture("outbox-process", self.manifest["outbox"]["frameBase64"])
        )
        self.assertEqual(self.manifest["outbox"]["entry"]["content"], captured["args"][1])
        self.assertEqual("ab" * 16, captured["args"][0])
        self.assertEqual("propagated", captured["kwargs"]["method"])
        self.assertEqual("direct", captured["kwargs"]["failure_fallback_method"])
        self.assertTrue(captured["kwargs"]["replay"])
        self.assertEqual(
            base64.b64decode(self.manifest["outbox"]["entry"]["fieldsData"]),
            captured["kwargs"]["fields_data"],
        )
        self.assertNotIn("frame", captured["kwargs"])
        self.assertNotIn("body", captured["kwargs"])

        legacy_path = self._write_fixture(
            "outbox-legacy", self.manifest["outbox"]["legacyFrameBase64"]
        )
        legacy = compat.read_outbox_frames(legacy_path)[0]
        expected_legacy = dict(self.manifest["outbox"]["legacyEntry"])
        expected_legacy["content"] = ""
        self.assertEqual(expected_legacy, legacy["header"])
        self.assertEqual(self.manifest["outbox"]["legacyEntry"]["content"], legacy["content"])
        self.assertNotIn("sendId", legacy["header"])
        self.assertNotIn("fieldsData", legacy["header"])

    def test_python_persisted_database_matches_shared_schema_and_markers(self):
        with tempfile.TemporaryDirectory(prefix="columba-swift-python-db-") as directory:
            database, sidecar = compat.materialize_inbound(self.manifest, Path(directory))
            with sqlite3.connect(database) as connection:
                messages = [
                    row[1] for row in connection.execute("PRAGMA table_info(messages)")
                ]
                conversations = [
                    row[1] for row in connection.execute("PRAGMA table_info(conversations)")
                ]
                indexes = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    )
                }
                self.assertEqual(self.manifest["schema"]["messagesColumns"], messages)
                self.assertEqual(
                    self.manifest["schema"]["conversationsColumns"], conversations
                )
                self.assertTrue(set(self.manifest["schema"]["indexes"]).issubset(indexes))
                self.assertEqual(7, connection.execute("PRAGMA user_version").fetchone()[0])
                inline = connection.execute(
                    "SELECT packed_lxmf, state, method, incoming, rssi, snr, q, stamp, "
                    "receiving_interface, sent_interface FROM messages WHERE message_id = ?",
                    (bytes.fromhex(self.manifest["inbound"]["inlineMessageIdHex"]),),
                ).fetchone()
                sidecar_row = connection.execute(
                    "SELECT packed_lxmf, state, method, incoming, rssi, snr, q, stamp, "
                    "receiving_interface, sent_interface FROM messages WHERE message_id = ?",
                    (bytes.fromhex(self.manifest["inbound"]["sidecarMessageIdHex"]),),
                ).fetchone()
            self.assertEqual(bytes.fromhex(self.manifest["inbound"]["inlineWireHex"]), inline[0])
            self.assertEqual(bytes.fromhex(self.manifest["sidecar"]["markerHex"]), sidecar_row[0])
            self.assertEqual((8, 3, 1, -70.0, 4.5, None), inline[1:7])
            self.assertEqual(bytes.fromhex("77" * 16), inline[7])
            self.assertEqual((None, None), inline[8:10])
            self.assertEqual((8, 1, 1, None, None, None), sidecar_row[1:7])
            self.assertEqual((None, None, None), sidecar_row[7:10])
            self.assertEqual(
                bytes.fromhex(self.manifest["sidecar"]["wireHex"]), sidecar.read_bytes()
            )

    def test_durable_inbox_events_use_real_drain_and_ack(self):
        with tempfile.TemporaryDirectory(prefix="columba-swift-python-inbox-") as directory:
            path = Path(directory) / "ne-inbox.db"
            bridge = load_bridge({
                "RNS": types.SimpleNamespace(
                    log=lambda *_args, **_kwargs: None,
                    LOG_DEBUG=1,
                    LOG_ERROR=2,
                )
            })
            bridge["_set_inbox_path"](str(path))
            connection = bridge["_inbox_store"].connection
            for event in self.manifest["inbox"]["events"]:
                connection.execute(
                    "INSERT INTO ne_inbox(seq, kind, payload, created_at) VALUES(?,?,?,?)",
                    (event["seq"], event["kind"], json.dumps(event), event["t"]),
                )
            connection.commit()
            self.assertEqual(self.manifest["inbox"]["events"], bridge["drain_inbox"]())
            self.assertTrue(bridge["ack_inbox"](42))
            self.assertEqual([], bridge["drain_inbox"]())
            connection.close()

    def test_identity_and_configuration_storage_fixture(self):
        identity = self.manifest["identity"]
        self.assertEqual(32, len(bytes.fromhex(identity["identityHashHex"])))
        self.assertEqual(64, len(bytes.fromhex(identity["privateKeyHex"])))
        self.assertEqual(
            hashlib.sha256(b"columba-synthetic-identity-v1").hexdigest(),
            identity["identityHashHex"],
        )
        self.assertEqual("com.columba.identity", identity["keychainService"])
        self.assertEqual("reticulum-identity", identity["keychainAccount"])
        config = compat.load_configobj()(
            str(FIXTURES / "config.txt"), list_values=True, encoding="utf-8"
        )
        self.assertEqual("yes", config["reticulum"]["low_memory_resource_receive"])
        self.assertEqual("3", config["reticulum"]["autoconnect_discovered_interfaces"])
        self.assertEqual("4", config["filter"]["hop_limiter"])
        interface = config["interfaces"]["Home_Relay-abc123"]
        self.assertEqual("yes", interface["enabled"])
        self.assertEqual("192.0.2.10", interface["target_host"])
        self.assertEqual("4242", interface["target_port"])

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS Swift compiler")
    def test_swift_writer_feeds_python_outbox_and_proxy_codecs(self):
        compiler = shutil.which("swiftc")
        self.assertIsNotNone(compiler, "macOS static lane requires swiftc")
        with tempfile.TemporaryDirectory(prefix="columba-swift-python-swift-") as directory:
            root = Path(directory)
            executable = root / "roundtrip"
            sources = [
                ROOT / "Sources" / "Shared" / "OutboxEntry.swift",
                ROOT / "Sources" / "Shared" / "OutboxQueue.swift",
                ROOT / "Sources" / "Shared" / "AppGroupPaths.swift",
                ROOT / "Sources" / "Shared" / "ProxyIPC.swift",
                ROOT / "Sources" / "Shared" / "AppGroupConstants.swift",
                ROOT / "Tests" / "host-contracts" / "swift-python" / "main.swift",
            ]
            subprocess.run(
                [compiler, "-swift-version", "5", *map(str, sources), "-o", str(executable)],
                cwd=ROOT, check=True, capture_output=True, text=True,
            )
            output = root / "output"
            output.mkdir()
            subprocess.run(
                [str(executable), str(FIXTURES / "manifest.json"), str(output)],
                cwd=ROOT, check=True, capture_output=True, text=True,
            )
            frames = compat.read_outbox_frames(output / "outbox.bin")
            expected_header = dict(self.manifest["outbox"]["entry"])
            expected_header.update(content="", fieldsData="")
            self.assertEqual(expected_header, frames[0]["header"])
            self.assertEqual(
                self.manifest["outbox"]["entry"]["fieldsData"], frames[0]["fieldsData"]
            )
            processed = compat.process_outbox_frame(output / "outbox.bin")
            self.assertEqual(self.manifest["outbox"]["entry"]["content"], processed["args"][1])
            self.assertEqual("ab" * 16, processed["args"][0])
            self.assertEqual("propagated", processed["kwargs"]["method"])
            self.assertEqual("direct", processed["kwargs"]["failure_fallback_method"])
            self.assertTrue(processed["kwargs"]["replay"])
            self.assertEqual(
                base64.b64decode(self.manifest["outbox"]["entry"]["fieldsData"]),
                processed["kwargs"]["fields_data"],
            )
            self.assertNotIn("frame", processed["kwargs"])
            self.assertNotIn("body", processed["kwargs"])
            request = self.manifest["proxy"]["requests"][0]
            self.assertEqual(
                request["payload"],
                compat.decode_proxy_envelope((output / "request.bin").read_bytes(), request=True),
            )
            for name, filename in (
                ("ok-with-payload", "response.bin"),
                ("ok-without-payload", "empty-response.bin"),
            ):
                fixture = next(
                    item for item in self.manifest["proxy"]["responses"]
                    if item["name"] == name
                )
                self.assertEqual(
                    fixture["payload"],
                    compat.decode_proxy_envelope(
                        (output / filename).read_bytes(), request=False
                    ),
                )

    def _write_fixture(self, name: str, encoded: str) -> Path:
        directory = tempfile.TemporaryDirectory(prefix=f"columba-{name}-")
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.write_bytes(base64.b64decode(encoded))
        return path


if __name__ == "__main__":
    unittest.main()
