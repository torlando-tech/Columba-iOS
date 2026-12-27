"""Helpers shared by the Python and macOS Swift/Python compatibility tests."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types

from Tests.static.bridge_test_support import load_bridge


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "Tests" / "fixtures" / "swift-python" / "v1"


def load_manifest() -> dict:
    return json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))


def load_vendored_module(relative_path: str, module_name: str):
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


def load_umsgpack():
    return load_vendored_module("RNS/vendor/umsgpack.py", "columba_test_umsgpack")


def load_configobj():
    module = load_vendored_module("RNS/vendor/configobj.py", "columba_test_configobj")
    return module.ConfigObj


def materialize_inbound(manifest: dict, container: Path) -> tuple[Path, Path]:
    """Materialize the Python-produced database and its shared sidecar."""
    inbound = manifest["inbound"]
    identity = manifest["identity"]
    database = (
        container / "Columba" / identity["configDirectory"] / identity["databaseFile"]
    )
    database.parent.mkdir(parents=True, exist_ok=True)
    database.write_bytes(base64.b64decode(inbound["databaseBase64"]))
    sidecar = manifest["sidecar"]
    sidecar_path = container / "Library" / "ne-wire" / sidecar["fileName"]
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.write_bytes(bytes.fromhex(sidecar["wireHex"]))
    return database, sidecar_path


@contextmanager
def outbox_wire_module():
    """Load the real outbox parser with only its unused LXMF/RNS imports doubled."""
    mp = load_umsgpack()
    lxmf = types.ModuleType("LXMF")
    lxmf.LXMessage = type("LXMessage", (), {})
    rns = types.ModuleType("RNS")
    rns.Resource = type("Resource", (), {"MAX_EFFICIENT_SIZE": 1024 * 1024})
    rns.Destination = types.SimpleNamespace(LINK=1)
    rns.Link = types.SimpleNamespace(ACTIVE=1)
    vendor = types.ModuleType("RNS.vendor")
    vendor.umsgpack = mp
    rns.vendor = vendor
    replacements = {
        "LXMF": lxmf,
        "RNS": rns,
        "RNS.vendor": vendor,
    }
    missing = object()
    previous = {name: sys.modules.get(name, missing) for name in replacements}
    sys.modules.update(replacements)
    try:
        path = ROOT / "app" / "outbox_wire.py"
        spec = importlib.util.spec_from_file_location("outbox_wire", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["outbox_wire"] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop("outbox_wire", None)
        for name, old in previous.items():
            if old is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def read_outbox_frames(path: Path) -> list[dict]:
    """Read framed records with the production streaming parser and Body."""
    with outbox_wire_module() as wire:
        fd = os.open(path, os.O_RDONLY)
        try:
            size = os.fstat(fd).st_size
            offset = 0
            result = []
            while offset + 4 <= size:
                length = int.from_bytes(os.pread(fd, 4, offset), "big")
                body = wire.Body()
                try:
                    header = wire.read_frame(fd, offset + 4, length, body)
                    body.content.seek(0)
                    body.fields.seek(0)
                    content = body.content.read().decode("utf-8")
                    fields = body.fields.read()
                    result.append({
                        "header": header,
                        "content": content,
                        "fieldsData": base64.b64encode(fields).decode("ascii"),
                        "offset": offset + 4,
                        "length": length,
                    })
                finally:
                    body.content.close()
                    body.fields.close()
                offset += 4 + length
            return result
        finally:
            os.close(fd)


def process_outbox_frame(path: Path) -> dict:
    """Run the real bridge outbox processing entry point with a transport double."""
    with outbox_wire_module():
        bridge = load_bridge({
            "RNS": types.SimpleNamespace(
                log=lambda *_args, **_kwargs: None,
                LOG_DEBUG=1,
                LOG_ERROR=2,
            )
        })
        captured = {}

        def send_opportunistic(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return {"ok": True}

        bridge["send_opportunistic"] = send_opportunistic
        fd = os.open(path, os.O_RDONLY)
        try:
            length = int.from_bytes(os.pread(fd, 4, 0), "big")
            result = bridge["send_outbox_frame"](fd, 4, length)
        finally:
            os.close(fd)
    if result.get("unreadable"):
        raise AssertionError(f"production outbox processing failed: {result}")
    return captured


def decode_proxy_envelope(data: bytes, *, request: bool) -> dict:
    if request:
        if data[:2] != b"\xf5\x01":
            raise AssertionError("proxy request magic/version changed")
        data = data[2:]
    return json.loads(data.decode("utf-8"))


def normalized_messagepack(value):
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {
            str(key) if isinstance(key, int) else key: normalized_messagepack(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [normalized_messagepack(item) for item in value]
    return value
