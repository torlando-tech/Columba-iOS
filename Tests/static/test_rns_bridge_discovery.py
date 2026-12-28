"""Unit test for `discovery_json()` in app/rns_bridge.py (issue #193, T-B).

Runs WITHOUT a live RNS: `sys.modules['RNS']` and `sys.modules['LXMF']` are
patched with lightweight stubs BEFORE `app.rns_bridge` is imported (the module
does a top-level `import RNS` / `import LXMF`, which the stubs satisfy), then
the real `discovery_json()` from the imported module is exercised end-to-end
(JSON shape, bytes→hex coercion, enabled flag, autoconnected endpoints, and
the not-started empty shape).

Run from the worktree root:
    python3 -m unittest -v Tests.static.test_rns_bridge_discovery
    python3 Tests/static/test_rns_bridge_discovery.py
"""

import ast
import json
import sys
import types
import unittest
from pathlib import Path

# Make the worktree root importable regardless of how this file is launched
# (module runs insert CWD; running the file directly would only put
# Tests/static on sys.path).
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── Stubs, installed BEFORE `import app.rns_bridge` ─────────────────────────

def _make_autoconnected_iface(host: str, port: int):
    # Expose the two attributes the bridge reads (`target_ip` /
    # `target_port`) — mirroring the real BackboneClientInterface that
    # Discovery.autoconnect() creates from an announce's
    # `reachable_on`/`port`.
    class _Iface:
        autoconnect_hash = "fake_hash"
        target_ip = host
        target_port = port

        def __str__(self) -> str:
            return f"{host}:{port}"

    return _Iface()


def _make_plain_iface(endpoint: str):
    class _Iface:
        def __str__(self) -> str:
            return endpoint

    return _Iface()


def _install_stubs() -> tuple[types.ModuleType, types.ModuleType]:
    # Fixed discovery result from the "on-disk announce store" read path.
    # transport_id / network_id arrive as msgpack BYTES — the bridge must
    # hex-encode them.
    infos = [
        {
            "name": "Smoke Hub",
            "type": "tcp",
            "transport_id": b"\x01\x02\xab",
            "network_id": b"\xde\xad\xbe\xef",
            "status": "announced",
            "status_code": 1,
            "last_heard": 1700000000,
            "value": 1234,
            "port": 4242,
        }
    ]

    class Reticulum:
        # The `discover_interfaces` config flag (class attribute, re-read from
        # config on every Reticulum.__init__). This — NOT the autoconnect
        # count — is what discovery_json() surfaces as `enabled` (issue #193:
        # the old implementation derived `enabled` from
        # should_autoconnect_discovered_interfaces(), so sliding the
        # auto-connect limit to 0 flipped the whole feature to "Disabled").
        _Reticulum__discover_interfaces = True

        @staticmethod
        def discovered_interfaces():
            return infos

    class Transport:
        # One auto-connected endpoint ("1.2.3.4:4242") and one plain
        # interface that must be filtered out of `autoconnected`.
        interfaces = [
            _make_autoconnected_iface("1.2.3.4", 4242),
            _make_autoconnected_iface("2001:db8::1", 8080),
            _make_plain_iface("9.9.9.9:4444"),
        ]

    rns_stub = types.ModuleType("RNS")
    rns_stub.Reticulum = Reticulum
    rns_stub.Transport = Transport
    rns_stub.Identity = type("Identity", (), {})
    rns_stub.Destination = type("Destination", (), {"IN": 1, "SINGLE": 0})
    rns_stub.LOG_DEBUG = 0
    rns_stub.LOG_INFO = 1
    rns_stub.LOG_WARNING = 2
    rns_stub.LOG_ERROR = 3
    rns_stub.log = lambda *a, **kw: None  # noqa: ARG005 — silence only

    lxmf_stub = types.ModuleType("LXMF")

    return rns_stub, lxmf_stub


RNS_STUB, LXMF_STUB = _install_stubs()

# The legacy bridge imports RNS/LXMF at module import time. Patch only those
# two entries, leaving the imported bridge cached for the other test methods.
_missing = object()
_saved_rns = sys.modules.get("RNS", _missing)
_saved_lxmf = sys.modules.get("LXMF", _missing)
sys.modules["RNS"] = RNS_STUB
sys.modules["LXMF"] = LXMF_STUB
try:
    import app.rns_bridge  # noqa: E402
finally:
    if _saved_rns is _missing:
        sys.modules.pop("RNS", None)
    else:
        sys.modules["RNS"] = _saved_rns
    if _saved_lxmf is _missing:
        sys.modules.pop("LXMF", None)
    else:
        sys.modules["LXMF"] = _saved_lxmf
app.rns_bridge.RNS = RNS_STUB
app.rns_bridge.LXMF = LXMF_STUB


BRIDGE_PATH = ROOT / "app" / "rns_bridge.py"


class DiscoveryJsonTest(unittest.TestCase):
    def setUp(self):
        self._started = app.rns_bridge._state.get("started")
        app.rns_bridge._state["started"] = True

    def tearDown(self):
        if self._started is None:
            app.rns_bridge._state.pop("started", None)
        else:
            app.rns_bridge._state["started"] = self._started

    def test_ast_contract(self):
        """ast.parse contract: discovery_json exists and the module parses."""
        tree = ast.parse(BRIDGE_PATH.read_text(encoding="utf-8"))
        names = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
        self.assertIn("discovery_json", names)

    def test_discovery_json_shape_and_coercion(self):
        raw = app.rns_bridge.discovery_json()
        data = json.loads(raw)
        self.assertIsInstance(data, dict)
        self.assertIn("discovered", data)
        self.assertIn("enabled", data)
        self.assertIn("autoconnected", data)

        # bytes transport_id / network_id are hex-encoded for Swift.
        self.assertEqual(len(data["discovered"]), 1)
        info = data["discovered"][0]
        self.assertEqual(info["transport_id"], "0102ab")
        self.assertEqual(info["network_id"], "deadbeef")
        self.assertEqual(info["name"], "Smoke Hub")
        self.assertEqual(info["port"], 4242)

        # Autoconnect flag surfaces through the stub (True).
        self.assertIs(data["enabled"], True)

        # Only auto-connected interfaces appear, sorted. IPv4 is bare
        # host:port; IPv6 is bracketed exactly as BackboneInterface.__str__
        # renders it, so the Swift card's `reachable_on:port` comparison
        # matches a real autoconnect (issue #193 / Greptile P1 #1).
        self.assertEqual(
            data["autoconnected"],
            ["1.2.3.4:4242", "[2001:db8::1]:8080"],
        )

    def test_enabled_follows_discover_interfaces_flag_not_autoconnect_count(self):
        """Regression (issue #193): the auto-connect limit is INDEPENDENT of
        the discovery flag. `enabled` must track the `discover_interfaces`
        config flag — sliding auto-connect to 0 must NOT report the feature
        disabled. The old implementation derived `enabled` from
        should_autoconnect_discovered_interfaces() (== count > 0), so count=0
        flipped the whole feature to "Disabled". The stub exposes ONLY the
        `_Reticulum__discover_interfaces` flag (no autoconnect method at all,
        mirroring that the bridge must not depend on it), and discovery is on.
        """
        self._started = app.rns_bridge._state.get("started")
        app.rns_bridge._state["started"] = True
        try:
            import app.rns_bridge as bridge
            rns_stub = RNS_STUB

            # Discover_interfaces on, and NO autoconnect accessor at all —
            # if the bridge tried to read the autoconnect count, this would
            # raise AttributeError and `enabled` would silently fall to False
            # (the original bug).
            rns_stub.Reticulum._Reticulum__discover_interfaces = True
            for attr in (
                "should_autoconnect_discovered_interfaces",
                "max_autoconnected_interfaces",
            ):
                try:
                    delattr(rns_stub.Reticulum, attr)
                except AttributeError:
                    pass

            data = json.loads(bridge.discovery_json())
            self.assertIs(data["enabled"], True,
                          "enabled must stay True while discover_interfaces "
                          "is on, regardless of the auto-connect count")
        finally:
            # Restore the flag so other tests in the module are unaffected.
            RNS_STUB.Reticulum._Reticulum__discover_interfaces = True
            if self._started is None:
                app.rns_bridge._state.pop("started", None)
            else:
                app.rns_bridge._state["started"] = self._started

    def test_discovery_json_not_started_returns_empty_shape(self):
        app.rns_bridge._state["started"] = False
        data = json.loads(app.rns_bridge.discovery_json())
        self.assertEqual(
            data,
            {"discovered": [], "enabled": False, "autoconnected": []},
        )


class StatusAutoconnectTest(unittest.TestCase):
    """`status()` must expose `is_autoconnect` per interface (issue #193
    follow-up) so the Swift status poll can badge auto-connected discovery
    interfaces in Network Status. The marker is the `autoconnect_hash` attr
    RNS sets on auto-connected interfaces; user-configured interfaces lack it.
    """

    def setUp(self):
        self._started = app.rns_bridge._state.get("started")
        app.rns_bridge._state["started"] = True
        self._saved = RNS_STUB.Transport.interfaces

    def tearDown(self):
        RNS_STUB.Transport.interfaces = self._saved
        if self._started is None:
            app.rns_bridge._state.pop("started", None)
        else:
            app.rns_bridge._state["started"] = self._started

    @staticmethod
    def _iface(section: str, friendly: str, autoconnect: bool):
        class _Iface:
            name = section
            online = True
            rxb = 0
            txb = 0

            def __str__(self) -> str:
                return friendly

        if autoconnect:
            _Iface.autoconnect_hash = "endpoint_hash"
        return _Iface()

    def test_status_reports_is_autoconnect_per_interface(self):
        RNS_STUB.Transport.interfaces = [
            self._iface("Home", "TCPInterface[Home/10.0.4.63:4242]", autoconnect=False),
            self._iface(
                "Synth Hub",
                "BackboneInterface[Synth Hub/127.0.0.1:43221]",
                autoconnect=True,
            ),
        ]
        data = json.loads(app.rns_bridge.status_json())
        by_name = {i["section_name"]: i for i in data["interfaces"]}
        self.assertIs(by_name["Home"]["is_autoconnect"], False)
        self.assertIs(by_name["Synth Hub"]["is_autoconnect"], True)
        # The friendly name (with host:port) is what Swift parses the
        # endpoint out of.
        self.assertEqual(by_name["Home"]["name"], "TCPInterface[Home/10.0.4.63:4242]")


if __name__ == "__main__":
    unittest.main()
