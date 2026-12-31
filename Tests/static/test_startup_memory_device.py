import base64
import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support.startup_memory_device_test import (
    DeviceCtl,
    DeviceTarget,
    PRODUCTION_APP_GROUP,
    PRODUCTION_BUNDLE_ID,
    TEST_TARGET,
    _ne_known_destination_count,
    _outbox_replay_attempted,
    _outbox_replay_id,
    _outbox_replay_outcome,
    _retained_counts,
    decode_trace_record,
    encode_trace_record,
    generate_fixtures,
    launch_command,
    parse_active_hard_mb,
    read_trace_records,
    summarize_trace,
    unpack_msgpack,
)


class StartupMemoryFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_outbox_frames_keep_large_fields_base64_encoded(self):
        fields = bytes(range(256)) * 1024
        generate_fixtures(self.root, "272", fields_size=len(fields))
        data = (self.root / "outbox").read_bytes()
        offset = 0
        records = []
        while offset < len(data):
            size = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            records.append(json.loads(data[offset:offset + size]))
            offset += size
        self.assertEqual(offset, len(data))
        self.assertEqual(len(records), 2)
        self.assertEqual(base64.b64decode(records[0]["fieldsData"]), fields)
        self.assertIsNone(records[1]["fieldsData"])
        self.assertNotEqual(records[0]["sendId"], records[1]["sendId"])
        self.assertEqual(_outbox_replay_id(self.root / "outbox"), records[1]["sendId"])

    def test_legacy_retry_record_exercises_oversized_migration(self):
        generate_fixtures(self.root, "270-retry")
        line = (self.root / "ingress-retry.jsonl").read_bytes()
        self.assertGreater(len(line), 512 * 1024)
        record = json.loads(line)
        wire = bytes.fromhex(record["packed_hex"])
        self.assertEqual(len(wire), 300 * 1024)
        decoded = unpack_msgpack(wire[96:])
        self.assertEqual(decoded[0], 1_700_000_000.0)
        self.assertGreater(len(decoded[2]), 300 * 1024 - 1024)
        self.assertEqual(len(record["message_id_hex"]), 64)

    def test_inbox_fixture_has_an_oversized_durable_row(self):
        generate_fixtures(self.root, "270-inbox")
        with sqlite3.connect(self.root / "ne-inbox.db") as conn:
            size = conn.execute("SELECT length(payload) FROM ne_inbox").fetchone()[0]
        self.assertGreater(size, 256 * 1024)

    def test_inbound_rows_have_tied_timestamps_and_decodable_field_maps(self):
        generate_fixtures(self.root, "271")
        with sqlite3.connect(self.root / "lxmf-swift.db") as conn:
            rows = conn.execute(
                "SELECT timestamp, packed_lxmf, incoming FROM messages ORDER BY message_id"
            ).fetchall()
        self.assertEqual(len(rows), 450)
        self.assertEqual(len({row[0] for row in rows}), 3)
        self.assertTrue(all(row[2] == 1 for row in rows))
        self.assertTrue(all(unpack_msgpack(row[1]) == {} for row in rows))

    def test_rns_storage_contains_retained_rows_and_nested_snapshots(self):
        generate_fixtures(self.root, "273")
        with sqlite3.connect(self.root / "storage" / "known_destinations.db") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM known_destinations").fetchone()[0], 8192)
            self.assertIn("identity_hash", {row[1] for row in conn.execute("PRAGMA table_info(known_destinations)")})
        with sqlite3.connect(self.root / "storage" / "ratchets.db") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM ratchets").fetchone()[0], 8192)
        paths = unpack_msgpack((self.root / "storage" / "destination_table").read_bytes())
        tunnels = unpack_msgpack((self.root / "storage" / "tunnels").read_bytes())
        self.assertEqual(len(paths), 8192)
        self.assertEqual(len(tunnels[0][2]), 8192)
        self.assertEqual(tunnels[1][2], [])

    def test_retained_counts_and_ne_census_are_decoded(self):
        generate_fixtures(self.root, "273")
        self.assertEqual(
            _retained_counts(self.root),
            {
                "known_destinations": 8192,
                "ratchets": 8192,
                "destination_table": 8192,
                "tunnels": [8192, 0],
                "message_rows": 0,
            },
        )
        log = self.root / "mem-diag.log"
        log.write_text(
            "[PYMEM] wall_ms=1 pid=42 category=rns_known_destinations "
            "root_bytes=10 root_len=8192 reachable_bytes=20\n",
            encoding="utf-8",
        )
        self.assertEqual(_ne_known_destination_count(log, 42), 8192)
        self.assertIsNone(_ne_known_destination_count(log, 43))
        log.write_text(
            "lxmfSend sendId=startup-memory-272-small-abc ok=false reason=requesting-path\n"
            "lxmfSend sendId=startup-memory-272-small-abc ok=true reason=queued\n",
            encoding="utf-8",
        )
        self.assertTrue(_outbox_replay_attempted(log, "startup-memory-272-small-abc"))
        self.assertFalse(_outbox_replay_attempted(log, "startup-memory-272-small-other"))
        self.assertTrue(_outbox_replay_outcome(log, "startup-memory-272-small-abc", ok=False))
        self.assertTrue(_outbox_replay_outcome(log, "startup-memory-272-small-abc", ok=True))
        self.assertFalse(_outbox_replay_outcome(log, "startup-memory-272-small-other", ok=True))

    def test_combined_fixture_contains_all_edge_cases(self):
        generate_fixtures(self.root, "all")
        for name in ("ingress-retry.jsonl", "ne-inbox.db", "lxmf-swift.db", "outbox"):
            self.assertTrue((self.root / name).exists(), name)
        self.assertTrue((self.root / "storage" / "destination_table").exists())
        retry = json.loads((self.root / "ingress-retry.jsonl").read_text(encoding="utf-8"))
        with sqlite3.connect(self.root / "lxmf-swift.db") as conn:
            seeded_ids = {row[0].hex() for row in conn.execute("SELECT message_id FROM messages")}
        self.assertNotIn(retry["message_id_hex"], seeded_ids)


class StartupMemoryDeviceCommandTests(unittest.TestCase):
    def test_marker_poll_retries_with_fresh_path_after_partial_copy(self):
        ctl = DeviceCtl("test-device")
        attempts = 0

        def copy_from(source, destination, **kwargs):
            nonlocal attempts
            if destination.exists():
                raise RuntimeError("destination already exists")
            if source.endswith("ext-diag.log") and attempts == 0:
                attempts += 1
                destination.write_text("partial", encoding="utf-8")
                raise RuntimeError("temporary copy failure")
            destination.write_text(
                "stage=ready\n[RNS] started identity\n[NE-PY-RNS] start OK\n",
                encoding="utf-8",
            )

        ctl.copy_from = copy_from
        with tempfile.TemporaryDirectory() as name:
            with patch("support.startup_memory_device_test.time.sleep", return_value=None), patch(
                "support.startup_memory_device_test.time.monotonic", side_effect=[0, 0, 0, 2]
            ):
                result = ctl.wait_for_markers(
                    ["stage=ready", "[RNS] started identity", "[NE-PY-RNS] start OK"],
                    timeout=1,
                    temporary=Path(name),
                )
        self.assertIn("stage=ready", result)
        self.assertGreaterEqual(attempts, 1)

    def test_launch_command_supports_background_and_payload_url(self):
        command = launch_command(
            "device-id", ["startup-memory-test-run"],
            payload_url="lxma://test-stop-tunnel", activate=False,
        )
        self.assertIn("--no-activate", command)
        self.assertIn("--payload-url", command)
        self.assertEqual(
            command[command.index("--payload-url") + 1], "lxma://test-stop-tunnel"
        )
        self.assertEqual(command[-2:], [TEST_TARGET.bundle_id, "startup-memory-test-run"])
        self.assertNotIn("--terminate-existing", command)
        fresh = launch_command("device-id", ["startup-memory-test-prepare"])
        self.assertIn("--terminate-existing", fresh)

    def test_default_target_is_isolated_and_process_matching_uses_test_products(self):
        self.assertEqual(TEST_TARGET.app_group, "group.network.columba.Columba.startup-memory")
        self.assertNotEqual(TEST_TARGET.bundle_id, PRODUCTION_BUNDLE_ID)
        ctl = DeviceCtl("test-device")
        ctl.devicectl = lambda *args, **kwargs: SimpleNamespace(stdout=(
            "123 test /ColumbaStartupMemoryDebug.app/ColumbaStartupMemoryDebug\n"
            "456 test /ColumbaStartupMemoryDebugNetworkExtension.appex/ColumbaStartupMemoryDebugNetworkExtension\n"
            "789 test /ColumbaApp.app/ColumbaApp\n"
        ))
        self.assertEqual(ctl.processes(), {"app": 123, "ne": 456})

    def test_copy_domains_default_to_isolated_group(self):
        ctl = DeviceCtl("test-device")
        with tempfile.TemporaryDirectory() as name, patch.object(ctl, "devicectl") as devicectl:
            source = Path(name) / "source"
            ctl.copy_from("Library/value", Path(name) / "copied")
            self.assertIn(TEST_TARGET.app_group, devicectl.call_args.args)
            ctl.copy_to(source, "Library/value")
            self.assertIn(TEST_TARGET.app_group, devicectl.call_args.args)

    def test_production_target_is_rejected(self):
        with self.assertRaises(ValueError):
            DeviceCtl("test-device", target=DeviceTarget(
                bundle_id=PRODUCTION_BUNDLE_ID,
                app_group=PRODUCTION_APP_GROUP,
                app_product="ColumbaApp.app",
                extension_product="ColumbaNetworkExtension.appex",
                app_executable="ColumbaApp",
                extension_executable="ColumbaNetworkExtension",
            ))

    def test_kernel_ceiling_and_generation_summary(self):
        self.assertEqual(parse_active_hard_mb("memorystatus: exceeded mem limit: ActiveHard 50 MB"), 50)
        self.assertEqual(
            parse_active_hard_mb("memorystatus: pid=42 exceeded mem limit: ActiveHard 50 MB", pid=42),
            50,
        )
        self.assertIsNone(
            parse_active_hard_mb("memorystatus: pid=43 exceeded mem limit: ActiveHard 10 MB", pid=42)
        )
        records = [
            {"kind": 2, "pid": 10, "footprint": 10, "lifetime_peak": 20, "limit_remaining": 30},
            {"kind": 1, "pid": 10, "footprint": 25, "lifetime_peak": 35, "limit_remaining": 15},
            {"kind": 3, "pid": 10, "footprint": 25, "lifetime_peak": 35, "limit_remaining": 15},
            {"kind": 2, "pid": 11, "footprint": 10, "lifetime_peak": 12, "limit_remaining": 38},
        ]
        summary = summarize_trace(records, active_hard_mb=50)
        self.assertEqual(summary["generations"][0]["pid"], 10)
        self.assertEqual(summary["generations"][0]["peak_bytes"], 35)
        self.assertEqual(summary["generations"][0]["clean_stop"], True)
        self.assertEqual(summary["generations"][1]["clean_stop"], False)
        self.assertEqual(summary["worst_headroom_bytes"], 15)


class StartupMemoryTraceTests(unittest.TestCase):
    def test_trace_record_round_trip_and_torn_slot_rejection(self):
        record = {
            "kind": 2,
            "reason": 0,
            "wall_ms": 1_700_000_000_000,
            "uptime_ms": 1234,
            "footprint": 40 * 1024 * 1024,
            "window_max": 41 * 1024 * 1024,
            "lifetime_peak": 42 * 1024 * 1024,
            "limit_remaining": 8 * 1024 * 1024,
            "disk_written": 1234,
            "pid": 4242,
        }
        encoded = encode_trace_record(record)
        self.assertEqual(decode_trace_record(encoded), record)
        torn = bytearray(encoded)
        torn[-1] ^= 0xFF
        self.assertIsNone(decode_trace_record(bytes(torn)))

    def test_trace_reader_returns_only_valid_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ne-memory.bin"
            good = encode_trace_record({
                "kind": 1, "reason": 0, "wall_ms": 1, "uptime_ms": 2,
                "footprint": 3, "window_max": 4, "lifetime_peak": 5,
                "limit_remaining": 6, "disk_written": 7, "pid": 8,
            })
            header = struct.pack("<IHHI", 0x544D4243, 2, 72, 1) + b"\0" * 52
            path.write_bytes(header + b"\0" * 72 + good + b"\0" * 72)
            records = read_trace_records(path, capacity=1)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["pid"], 8)


if __name__ == "__main__":
    unittest.main()
