"""Exercise the actual staged RNS package in the pinned-dependency CI lane."""
import io
from pathlib import Path
import tempfile
import tracemalloc
import unittest

from Tests.static.memory_scaling import run_isolated


class StartupStorageTests(unittest.TestCase):
    def test_known_destination_loader_preserves_every_peer_without_batch_copy(self):
        from RNS.Storage import KnownDestinationsStore
        with tempfile.TemporaryDirectory() as tmp:
            store = KnownDestinationsStore(str(Path(tmp) / "peers.db"))
            try:
                store._conn.executemany(
                    "INSERT INTO known_destinations "
                    "(destination_hash,last_heard,public_key,app_data,identity_hash) "
                    "VALUES (?,1,zeroblob(64),zeroblob(256),zeroblob(16))",
                    ((i.to_bytes(16, 'big'),) for i in range(8192)),
                )
                tracemalloc.start()
                try:
                    # Separate the working set of the reader from the retained
                    # Identity dictionary. A fetchmany(4096) copy blows this cap.
                    count = sum(1 for _ in store.load_all())
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertEqual(count, 8192)
                self.assertLess(peak, 512 * 1024)
                peers = dict(store.load_all())
                self.assertEqual(len(peers), 8192)
                self.assertEqual(peers[bytes(16)], [1, None, bytes(64), bytes(256), 0, None, None, None])
            finally:
                store.close()

    def test_ratchets_stream_all_fields_without_batch_copy(self):
        from RNS.Storage import KnownDestinationsStore

        def row(i):
            return (i.to_bytes(16, "big"), (i + 1).to_bytes(32, "little"), i + 0.125)

        with tempfile.TemporaryDirectory() as tmp:
            store = KnownDestinationsStore(str(Path(tmp) / "ratchets.db"))
            try:
                count = 8192
                store._conn.executemany(
                    "INSERT INTO ratchets(destination_hash, ratchet, received) VALUES (?, ?, ?)",
                    (row(i) for i in range(count)),
                )
                # SQLite does not guarantee order. Record coverage in one byte
                # per ID without keeping any returned rows alive.
                seen = bytearray(count)
                tracemalloc.start()
                try:
                    for destination, ratchet, received in store.load_ratchets():
                        i = int.from_bytes(destination, "big")
                        self.assertLess(i, count)
                        self.assertFalse(seen[i])
                        self.assertEqual((destination, ratchet, received), row(i))
                        seen[i] = 1
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertEqual(sum(seen), count)
                self.assertLess(peak, 512 * 1024)
            finally:
                store.close()

    def test_streams_path_and_nested_tunnel_snapshots(self):
        from RNS.Transport import _saved_paths, _saved_tunnels, _table_entries
        from RNS.vendor import umsgpack
        with tempfile.TemporaryDirectory() as tmp:
            paths = Path(tmp) / "destination_table"
            tunnels = Path(tmp) / "tunnels"
            row = [bytes(16), 0.5, bytes(16), 2, 1.0, [bytes(10)] * 16, bytes(32), bytes(32), 0]
            paths.write_bytes(umsgpack.packb([row] * 8192))
            tunnels.write_bytes(umsgpack.packb([[b"a", None, [row] * 8192, 123], [b"b", None, [], 124]]))
            tracemalloc.start()
            try:
                self.assertEqual(sum(entry == row for entry in _saved_paths(paths)), 8192)
                restored = []
                for key, interface, stream in _saved_tunnels(tunnels):
                    count = sum(entry == row for entry in _table_entries(stream))
                    restored.append((key, interface, count, umsgpack.unpack(stream)))
                self.assertEqual(restored, [(b"a", None, 8192, 123), (b"b", None, 0, 124)])
                self.assertLess(tracemalloc.get_traced_memory()[1], 512 * 1024)
            finally:
                tracemalloc.stop()

    def test_snapshot_headers(self):
        from RNS.Transport import _table_count
        from RNS.vendor import umsgpack
        for count in [0, 15, 16, 65535, 65536]:
            self.assertEqual(_table_count(io.BytesIO(umsgpack.packb([0] * count))), count)
        with self.assertRaises(EOFError):
            _table_count(io.BytesIO())
        with self.assertRaises(ValueError):
            _table_count(io.BytesIO(umsgpack.packb({})))


class MemoryScalingProductionPathTests(unittest.TestCase):
    def test_known_destinations_workload_uses_pinned_reader(self):
        report = run_isolated("known_destinations", 100, require_rns=True)
        details = report["details"]
        self.assertEqual(details["fixture_mode"], "production")
        self.assertFalse(details["calibration_only"])
        self.assertEqual(details["persisted"], 100)
        self.assertEqual(details["reader_calls"], 1)
        self.assertEqual(details["known"], 100)

    def test_pending_messages_workload_uses_pinned_router(self):
        report = run_isolated("pending_messages", 10, require_rns=True)
        details = report["details"]
        self.assertEqual(details["fixture_mode"], "production")
        self.assertFalse(details["calibration_only"])
        self.assertEqual(details["router_calls"], 10)
        self.assertEqual(details["real_messages"], 10)
        self.assertEqual(details["inbound"], 5)
        self.assertEqual(details["outbound_deferred"], 5)
        self.assertEqual(details["pending_router"], 10)
