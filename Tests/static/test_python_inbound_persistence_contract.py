import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from Tests.static.bridge_test_support import load_bridge, make_grdb_store


ROOT = Path(__file__).resolve().parents[2]


class PythonInboundPersistenceContractTests(unittest.TestCase):
    def test_import_does_not_initialize_ios_runtime(self):
        script = """
import platform
import sys
stdout = sys.stdout
system = platform.system
import app.rns_bridge
assert sys.stdout is stdout
assert platform.system is system
assert 'RNS' not in sys.modules
assert 'LXMF' not in sys.modules
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_importable_business_logic_is_executable(self):
        bridge = load_bridge({})
        bounded = bridge["_bounded_incoming_message_size_limit_kb"]
        self.assertEqual(1024, bounded(None))
        self.assertEqual(512, bounded(1))
        self.assertEqual(131072, bounded(999999))

        class Message:
            OPPORTUNISTIC = 1
            DIRECT = 2
            PROPAGATED = 3
            PAPER = 4

            def __init__(self, method):
                self.method = method

        bridge["LXMF"] = types.SimpleNamespace(LXMessage=Message)
        delivery_method = bridge["_inbound_delivery_method_name"]
        self.assertEqual("opportunistic", delivery_method(Message(1)))
        self.assertEqual("direct", delivery_method(Message(2)))
        self.assertEqual("propagated", delivery_method(Message(3)))
        self.assertEqual("paper", delivery_method(Message(4)))
        self.assertEqual("", delivery_method(Message(99)))

    def test_real_grdb_persistence_for_unknown_peer(self):
        bridge = load_bridge({
            "RNS": types.SimpleNamespace(
                log=lambda *_args, **_kwargs: None,
                LOG_DEBUG=1,
                LOG_ERROR=2,
            ),
            "_block_unknown_senders": False,
        })
        with tempfile.TemporaryDirectory(prefix="columba-python-inbound-") as directory:
            path = Path(directory) / "lxmf-swift.db"
            make_grdb_store(path)
            bridge["_set_grdb_store"](str(path))

            class Message:
                hash = bytes.fromhex("22" * 32)
                source_hash = bytes.fromhex("11" * 32)
                destination_hash = bytes.fromhex("33" * 16)
                packed = b"synthetic-lxmf-wire"
                title = b""
                content = b"unknown peer message"
                signature = bytes(64)
                stamp = None
                timestamp = 1_700_000_000.0
                method = 1
                rssi = -70
                snr = 4.5
                q = None
                skip_conversation = False

                def content_as_string(self):
                    return self.content.decode()

            self.assertTrue(bridge["_write_inbound_to_grdb_impl"](Message()))
            with sqlite3.connect(path) as connection:
                row = connection.execute(
                    "SELECT last_message_preview, last_message_timestamp, "
                    "unread_count, display_name FROM conversations "
                    "WHERE destination_hash = ?",
                    (Message.source_hash,),
                ).fetchone()
            self.assertEqual("unknown peer message", row[0])
            self.assertEqual(Message.timestamp, row[1])
            self.assertEqual(1, row[2])
            # The Swift inbound path supplies the user-facing fallback name.
            self.assertIsNone(row[3])

        if bridge["_grdb_conn"] is not None:
            bridge["_grdb_conn"].close()
        bridge["_grdb_conn"] = None
        bridge["_grdb_bound_path"] = None
        bridge["_grdb_path"] = None


if __name__ == "__main__":
    unittest.main()
