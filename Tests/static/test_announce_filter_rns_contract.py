"""Contract: the `[filter]` block `PythonConfigWriter` emits must drive the
PINNED RNS build's real `[filter]` parsing (`Reticulum.__apply_config`) to
the Transport state the Settings UI promises — i.e. which announces pass the
`required_only` gate and what hop ceiling applies.

Two-sided lock (same reference-vector pattern as the canonical-encoding
contracts):
- `PythonConfigWriterTests` (Swift) pins the exact emitted text per toggle
  combination.
- This test feeds the same text through the pinned RNS's own vendored
  configobj and the AST-extracted `if "filter" in self.config:` block from
  the pinned `Reticulum.py`, asserting the resulting `Transport` state.

The block is AST-extracted and exec'd against stubs instead of importing RNS
whole because the iOS wheels' C extensions are not importable on the host.
This is an architectural exception: it executes the pinned RNS parsing block
rather than a host simulation. If the RNS pin changes the `[filter]` parsing,
the extraction fails loudly here.
"""

import ast
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

WRITER_SOURCE = "Sources/ColumbaApp/Services/PythonConfigWriter.swift"


class _TransportStub:
    """Mirrors the Transport class attributes the [filter] block writes."""

    PATHFINDER_M = 128          # Transport.py: max-hops ceiling
    HOP_LIMITER = PATHFINDER_M  # Transport.py: default = unlimited
    required_destinations_only = False

    def __init__(self):
        self.allowed = []
        self.blocked = []

    def allow_destination_type(self, name):
        self.allowed.append(name)

    def block_destination_type(self, name):
        self.blocked.append(name)


class _RNSStub:
    def __init__(self):
        self.Transport = _TransportStub()


class _SelfStub:
    def __init__(self, config):
        self.config = config


def _find_wheels_dir():
    for name in ("wheels-iphonesimulator", "wheels-iphoneos"):
        candidate = ROOT / name
        if (candidate / "RNS" / "Reticulum.py").is_file():
            return candidate
    return None


def _load_vendored_configobj(wheels):
    path = wheels / "RNS" / "vendor" / "configobj.py"
    spec = importlib.util.spec_from_file_location("rns_vendored_configobj", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ConfigObj


def _extract_filter_block(source):
    """Return the source of the `if "filter" in self.config:` statement from
    the pinned Reticulum.py, or None when the pin no longer parses it this
    way (fail loudly — the contract moved)."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Constant)
            and test.left.value == "filter"
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.In)
            and isinstance(test.comparators[0], ast.Attribute)
            and test.comparators[0].attr == "config"
        ):
            segment = ast.get_source_segment(source, node)
            if segment is not None:
                return segment
    return None


def _apply_filter(configobj_cls, config_text):
    """Run the pinned RNS [filter] parsing over `config_text` and return the
    resulting Transport stub state."""
    wheels = _find_wheels_dir()
    if wheels is None:
        raise AssertionError(
            "pinned RNS wheels not found (run support/fetch-wheels.sh) — "
            "the filter contract cannot be verified against the pin"
        )
    block = _extract_filter_block((wheels / "RNS" / "Reticulum.py").read_text())
    if block is None:
        raise AssertionError(
            "pinned Reticulum.py no longer contains the "
            '`if "filter" in self.config:` block — update this contract'
        )
    config = configobj_cls(config_text.splitlines())
    rns = _RNSStub()
    namespace = {"self": _SelfStub(config), "RNS": rns}
    exec(block, namespace)
    return rns.Transport


def _filter_config(allowed_types, hops=None):
    """The exact [filter] text PythonConfigWriter emits for the given
    allow-list and hop setting (pinned by PythonConfigWriterTests)."""
    lines = [
        "[reticulum]",
        "  enable_transport = no",
        "",
        "[logging]",
        "  loglevel = 4",
        "",
        "[filter]",
        "  required_only = yes",
        "  allowed_types = " + ", ".join(allowed_types),
    ]
    if hops is not None:
        lines.append("  hop_limiter = {}".format(hops))
    return "\n".join(lines) + "\n"


ALL_TYPES = [
    "lxmf.delivery",
    "lxmf.propagation",
    "nomadnetwork.node",
    "lxst.telephony",
    "rnstransport.discovery.interface",
]


class AnnounceFilterRNSContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.configobj = _load_vendored_configobj(_find_wheels_dir())

    def test_swift_writer_emits_the_pinned_contract(self):
        """Drift guard: the fixture below must stay byte-identical to what
        PythonConfigWriter actually appends (its Swift tests pin behavior;
        this pins that this file describes the same writer)."""
        writer = (ROOT / WRITER_SOURCE).read_text()
        for fragment in (
            'lines.append("[filter]")',
            'lines.append("  required_only = yes")',
            'var allowedTypes = ["lxmf.delivery", "lxmf.propagation"]',
            'if announceAllowNodes { allowedTypes.append("nomadnetwork.node") }',
            'if announceAllowCalls { allowedTypes.append("lxst.telephony") }',
            'if discoverInterfaces { allowedTypes.append("rnstransport.discovery.interface") }',
            'lines.append("  allowed_types = \\(allowedTypes.joined(separator: ", "))")',
            'lines.append("  hop_limiter = \\(announceMaxHops)")',
        ):
            self.assertIn(fragment, writer)

    def test_full_filter_opens_gate_for_exactly_the_allowed_types(self):
        transport = _apply_filter(self.configobj, _filter_config(ALL_TYPES, hops=24))
        self.assertTrue(transport.required_destinations_only)
        self.assertEqual(transport.allowed, ALL_TYPES)
        self.assertEqual(transport.HOP_LIMITER, 24)

    def test_optional_types_off_do_not_pass_the_gate(self):
        """Nodes + calls toggles off (discovery on): the pinned RNS must
        never register those aspects as allowed, so with required_only an
        announce for them is dropped before verification/dispatch."""
        allowed = ["lxmf.delivery", "lxmf.propagation", "rnstransport.discovery.interface"]
        transport = _apply_filter(self.configobj, _filter_config(allowed))
        self.assertTrue(transport.required_destinations_only)
        self.assertEqual(transport.allowed, allowed)
        self.assertNotIn("nomadnetwork.node", transport.allowed)
        self.assertNotIn("lxst.telephony", transport.allowed)

    def test_hop_limiter_omitted_keeps_rns_default_ceiling(self):
        """0 = unlimited: the writer omits the line, so the pinned RNS keeps
        its default HOP_LIMITER (PATHFINDER_M)."""
        transport = _apply_filter(self.configobj, _filter_config(ALL_TYPES))
        self.assertEqual(transport.HOP_LIMITER, transport.PATHFINDER_M)

    def test_hop_limiter_clamped_to_pathfinder_m(self):
        """Out-of-range values are clamped by RNS itself; the Swift setter
        clamps identically, so both sides agree at the ceiling."""
        transport = _apply_filter(self.configobj, _filter_config(ALL_TYPES, hops=200))
        self.assertEqual(transport.HOP_LIMITER, transport.PATHFINDER_M)


if __name__ == "__main__":
    unittest.main()
