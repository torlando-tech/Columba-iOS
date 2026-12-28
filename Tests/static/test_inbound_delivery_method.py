import sys
import types
import unittest

from Tests.static.bridge_test_support import load_bridge


class FakeMessage:
    OPPORTUNISTIC = 0x01
    DIRECT = 0x02
    PROPAGATED = 0x03
    PAPER = 0x04

    def __init__(self, method: int):
        self.method = method
        self.fields = None
        self.source_hash = bytes.fromhex("11" * 16)
        self.hash = bytes.fromhex("22" * 32)
        self.message_id = self.hash
        self.packed = None

    def content_as_string(self) -> str:
        return "received through relay"

    def title_as_string(self) -> str:
        return ""


class InboundDeliveryMethodTests(unittest.TestCase):
    def load_callback(self, events, durable=False, durable_calls=None):
        namespace = {
            "LXMF": types.SimpleNamespace(LXMessage=FakeMessage),
            "RNS": types.SimpleNamespace(
                LOG_ERROR=1,
                LOG_DEBUG=2,
                log=lambda *_args: None,
                Transport=types.SimpleNamespace(path_table={}),
            ),
            "_put": lambda kind, **payload: events.append((kind, payload)),
            "_durable_mode": durable,
            "_block_unknown_senders": False,
        }
        if durable:
            calls = durable_calls
            namespace.update({
                "_grdb_is_known_sender": lambda data: True,
                "_write_inbound_to_grdb": lambda message: (
                    calls["persisted"].append(message) or True
                ),
                "_retry_pending_ingress": lambda: calls["retried"].append(True),
                "_is_telemetry_only_inbound": lambda message: False,
                "_publish_inbound_banner": lambda message: calls["banners"].append(message),
                "_post_darwin": lambda name: calls["pings"].append(name),
                "_DARWIN_NEW_MESSAGE": "network.columba.newMessage",
            })
        return load_bridge(namespace)["_delivery_callback"]

    def test_propagated_inbound_callback_preserves_delivery_method(self):
        events = []
        callback = self.load_callback(events)

        callback(FakeMessage(FakeMessage.PROPAGATED))

        self.assertEqual(1, len(events))
        kind, payload = events[0]
        self.assertEqual("inbound", kind)
        self.assertEqual("propagated", payload.get("method"))
        self.assertEqual("22" * 32, payload["message_hash"])

    def test_inbound_callback_maps_all_supported_delivery_methods(self):
        for value, expected in (
            (FakeMessage.OPPORTUNISTIC, "opportunistic"),
            (FakeMessage.DIRECT, "direct"),
            (FakeMessage.PROPAGATED, "propagated"),
            (FakeMessage.PAPER, "paper"),
            (0x7F, ""),
        ):
            with self.subTest(method=value):
                events = []
                callback = self.load_callback(events)
                callback(FakeMessage(value))
                self.assertEqual(expected, events[0][1].get("method"))

    def _install_umsgpack_spy(self, packed_bytes=b"\x00"):
        calls = []

        spy = types.ModuleType("RNS.vendor.umsgpack")
        spy.packb = lambda fields: calls.append(fields) or packed_bytes
        vendor = types.ModuleType("RNS.vendor")
        vendor.umsgpack = spy
        rns = types.ModuleType("RNS")
        rns.vendor = vendor
        saved = {
            name: sys.modules.get(name)
            for name in ("RNS", "RNS.vendor", "RNS.vendor.umsgpack")
        }
        sys.modules["RNS"] = rns
        sys.modules["RNS.vendor"] = vendor
        sys.modules["RNS.vendor.umsgpack"] = spy
        return calls, saved

    def _restore_modules(self, saved):
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def test_durable_callback_skips_field_packing_and_still_persists(self):
        events = []
        durable_calls = {
            "persisted": [],
            "retried": [],
            "banners": [],
            "pings": [],
        }
        callback = self.load_callback(events, durable=True, durable_calls=durable_calls)
        message = FakeMessage(FakeMessage.OPPORTUNISTIC)
        message.fields = {"telemetry": [1, 2]}
        pack_calls, saved = self._install_umsgpack_spy()
        try:
            callback(message)
        finally:
            self._restore_modules(saved)

        self.assertEqual([], pack_calls, "durable path must not pack inbound fields")
        self.assertEqual([], events, "durable path must not emit legacy inbound event")
        self.assertEqual([message], durable_calls["persisted"])
        self.assertEqual([True], durable_calls["retried"])
        self.assertEqual([message], durable_calls["banners"])
        self.assertEqual(["network.columba.newMessage"], durable_calls["pings"])

    def test_foreground_callback_packs_fields_into_fields_hex(self):
        events = []
        callback = self.load_callback(events)
        message = FakeMessage(FakeMessage.OPPORTUNISTIC)
        message.fields = {"telemetry": [1, 2]}
        packed_bytes = b"\xab\xcd\xef"
        pack_calls, saved = self._install_umsgpack_spy(packed_bytes)
        try:
            callback(message)
        finally:
            self._restore_modules(saved)

        self.assertEqual([message.fields], pack_calls)
        self.assertEqual(1, len(events))
        kind, payload = events[0]
        self.assertEqual("inbound", kind)
        self.assertEqual(packed_bytes.hex(), payload["fields_hex"])


if __name__ == "__main__":
    unittest.main()
