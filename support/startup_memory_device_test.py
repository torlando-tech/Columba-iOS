#!/usr/bin/env python3
"""DEBUG-only physical-iPhone startup-memory smoke test runner.

Run on the Mac mini with an unlocked, connected iPhone and a DEBUG Columba
Startup Memory build installed. The runner uses the isolated test App Group and
a disposable namespace, and never seeds the live identity database, outbox, or
inbound wire directory.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from support.startup_memory_fixtures import (  # re-exported for host tests
    decode_trace_record as decode_trace_record,
    encode_trace_record as encode_trace_record,
    generate_fixtures,
    read_trace_records,
    unpack_msgpack,
)

PRODUCTION_APP_GROUP = "group.network.columba.Columba"
PRODUCTION_BUNDLE_ID = "network.columba.Columba"
TEST_APP_GROUP = "group.network.columba.Columba.startup-memory"
TEST_BUNDLE_ID = "network.columba.Columba.startup-memory"
TEST_APP_PRODUCT = "ColumbaStartupMemoryDebug.app"
TEST_EXTENSION_PRODUCT = "ColumbaStartupMemoryDebugNetworkExtension.appex"
TEST_APP_EXECUTABLE = "ColumbaStartupMemoryDebug"
TEST_EXTENSION_EXECUTABLE = "ColumbaStartupMemoryDebugNetworkExtension"


@dataclass(frozen=True)
class DeviceTarget:
    bundle_id: str
    app_group: str
    app_product: str
    extension_product: str
    app_executable: str
    extension_executable: str

    def validate_isolated(self) -> None:
        if (
            self.bundle_id == PRODUCTION_BUNDLE_ID
            or self.app_group == PRODUCTION_APP_GROUP
            or self.app_product == "ColumbaApp.app"
            or self.extension_product == "ColumbaNetworkExtension.appex"
        ):
            raise ValueError("refusing to use production app or App Group for startup-memory tests")


TEST_TARGET = DeviceTarget(
    bundle_id=TEST_BUNDLE_ID,
    app_group=TEST_APP_GROUP,
    app_product=TEST_APP_PRODUCT,
    extension_product=TEST_EXTENSION_PRODUCT,
    app_executable=TEST_APP_EXECUTABLE,
    extension_executable=TEST_EXTENSION_EXECUTABLE,
)
# Retain the original names for callers; both now refer to the isolated target.
APP_GROUP = TEST_TARGET.app_group
BUNDLE_ID = TEST_TARGET.bundle_id
PREPARE_ARGUMENT = "startup-memory-test-prepare"
RUN_ARGUMENT = "startup-memory-test-run"
CLEANUP_ARGUMENT = "startup-memory-test-cleanup"
APP_PROBE_ARGUMENT = "startup-memory-test-app-probe"
MARKER_PATH = "Library/startup-memory-test-active"
TEST_ROOT = "Library/startup-memory-test"
HEADROOM_GATE_BYTES = 8 * 1024 * 1024


def launch_command(
    device: str,
    arguments: Iterable[str] = (),
    *,
    payload_url: str | None = None,
    activate: bool = False,
    target: DeviceTarget = TEST_TARGET,
) -> list[str]:
    target.validate_isolated()
    command = ["xcrun", "devicectl", "device", "process", "launch", "--device", device]
    if not activate:
        command.append("--no-activate")
    if payload_url is None:
        # A fresh test launch must not reuse an old process with different
        # arguments. Payload launches must keep the running app to deliver
        # the stop URL, so they deliberately omit this flag.
        command.append("--terminate-existing")
    if payload_url is not None:
        command.extend(["--payload-url", payload_url])
    command.append(target.bundle_id)
    command.extend(arguments)
    return command


def parse_active_hard_mb(text: str, pid: int | None = None) -> int | None:
    for line in text.splitlines():
        if pid is not None and not re.search(
            rf"(?:\bpid\s*=\s*|\bpid\s+|\[){pid}(?!\d)", line, re.IGNORECASE
        ):
            continue
        match = re.search(r"ActiveHard\s+(\d+)\s*MB", line, re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def summarize_trace(records: list[dict[str, int]], active_hard_mb: int | None = None) -> dict[str, Any]:
    """Summarize each PID generation using self-reported footprint values."""
    generations: list[dict[str, Any]] = []
    current_pid: int | None = None
    current: list[dict[str, int]] = []

    def finish() -> None:
        nonlocal current
        if not current:
            return
        peak = max(max(record["footprint"], record["lifetime_peak"]) for record in current)
        positive_limits = [record["limit_remaining"] for record in current if record["limit_remaining"] > 0]
        if active_hard_mb is not None:
            ceiling_headroom = max(0, active_hard_mb * 1024 * 1024 - peak)
            headroom = min(positive_limits + [ceiling_headroom]) if positive_limits else ceiling_headroom
        elif positive_limits:
            headroom = min(positive_limits)
        else:
            headroom = None
        generations.append({
            "pid": current_pid,
            "samples": len(current),
            "peak_bytes": peak,
            "peak_mib": round(peak / (1024 * 1024), 3),
            "minimum_limit_remaining_bytes": min(positive_limits) if positive_limits else 0,
            "headroom_bytes": headroom,
            "clean_stop": any(record["kind"] == 3 for record in current),
            "last_kind": current[-1]["kind"],
        })
        current = []

    for record in records:
        pid = record["pid"]
        if current and pid != current_pid:
            finish()
        current_pid = pid
        current.append(record)
    finish()
    headrooms = [generation["headroom_bytes"] for generation in generations if generation["headroom_bytes"] is not None]
    return {
        "record_count": len(records),
        "generations": generations,
        "worst_headroom_bytes": min(headrooms) if headrooms else None,
        "headroom_gate_bytes": HEADROOM_GATE_BYTES,
        "headroom_gate_pass": bool(headrooms) and min(headrooms) >= HEADROOM_GATE_BYTES,
        "active_hard_bytes": active_hard_mb * 1024 * 1024 if active_hard_mb is not None else None,
    }


class DeviceCtl:
    def __init__(self, device: str, target: DeviceTarget = TEST_TARGET):
        self.device = device
        self.target = target
        self.target.validate_isolated()
        self.log_baseline: dict[str, str] = {}

    def run(self, command: list[str], *, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, errors="replace", timeout=timeout
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"command timed out: {' '.join(command)}") from error
        if check and result.returncode != 0:
            raise RuntimeError(
                f"command failed ({result.returncode}): {' '.join(command)}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result

    def devicectl(self, *arguments: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return self.run(["xcrun", "devicectl", "device", *arguments], check=check, timeout=timeout)

    def copy_from(
        self, source: str, destination: Path, *,
        domain_type: str = "appGroupDataContainer", identifier: str | None = None,
    ) -> None:
        if identifier is None:
            identifier = self.target.app_group
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.devicectl(
            "copy", "from", "--device", self.device,
            "--domain-type", domain_type, "--domain-identifier", identifier,
            "--source", source, "--destination", str(destination),
        )

    def copy_to(self, source: Path, destination: str) -> None:
        self.target.validate_isolated()
        self.devicectl(
            "copy", "to", "--device", self.device,
            "--domain-type", "appGroupDataContainer", "--domain-identifier", self.target.app_group,
            "--source", str(source), "--destination", destination,
        )

    def launch(
        self, arguments: Iterable[str] = (), *, payload_url: str | None = None, activate: bool = False
    ) -> None:
        # Logs are append-only. Snapshot them before each launch so marker
        # polling can ignore entries from earlier scenarios.
        with tempfile.TemporaryDirectory(prefix="columba-log-baseline-") as name:
            self.log_baseline = self._read_logs(Path(name))
        self.run(launch_command(
            self.device, arguments, payload_url=payload_url, activate=activate, target=self.target
        ))

    def _read_logs(self, temporary: Path) -> dict[str, str]:
        texts: dict[str, str] = {}
        sources = (
            ("appDataContainer", self.target.bundle_id, "Documents/ext-diag.log", "ext-diag.log"),
            ("appDataContainer", self.target.bundle_id, "Documents/diag.log", "diag.log"),
        )
        for domain, identifier, source, name in sources:
            destination = temporary / name
            try:
                self.copy_from(source, destination, domain_type=domain, identifier=identifier)
            except RuntimeError:
                texts[name] = ""
            else:
                texts[name] = destination.read_text(encoding="utf-8", errors="replace")
        return texts

    def processes(self) -> dict[str, int]:
        result = self.devicectl("info", "processes", "--device", self.device)
        found: dict[str, int] = {}
        app_path = f"/{self.target.app_product}/{self.target.app_executable}"
        extension_path = f"/{self.target.extension_product}/{self.target.extension_executable}"
        for line in result.stdout.splitlines():
            fields = line.split()
            if not fields or not fields[0].isdigit():
                continue
            if app_path in line:
                found["app"] = int(fields[0])
            elif extension_path in line:
                found["ne"] = int(fields[0])
        return found

    def terminate(self) -> None:
        initial = self.processes()
        for pid in set(initial.values()):
            self.devicectl(
                "process", "terminate", "--device", self.device, "--pid", str(pid), check=False
            )
        # devicectl's --terminate-existing is not reliable for every iOS
        # launch path. Wait for the observed app/NE PIDs to exit so the next
        # launch cannot reuse a process with the previous arguments.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            current = self.processes()
            if all(pid not in current.values() for pid in initial.values()):
                return
            time.sleep(0.25)
        remaining = self.processes()
        leftovers = [pid for pid in initial.values() if pid in remaining.values()]
        if leftovers:
            raise RuntimeError(f"processes did not terminate: {leftovers}")

    def terminate_cold(self) -> None:
        """Terminate until both app and NE stay absent before a cold start."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            processes = self.processes()
            for pid in set(processes.values()):
                self.devicectl(
                    "process", "terminate", "--device", self.device, "--pid", str(pid), check=False
                )
            if not processes:
                time.sleep(0.5)
                if not self.processes():
                    return
            time.sleep(0.25)
        raise RuntimeError(f"could not establish cold app/NE state: {self.processes()}")

    def wait_for_markers(
        self, markers: Iterable[str], *, timeout: int, temporary: Path
    ) -> str:
        markers = tuple(markers)
        deadline = time.monotonic() + timeout
        sources = (
            ("appDataContainer", self.target.bundle_id, "Documents/ext-diag.log", "ext-diag.log"),
            ("appDataContainer", self.target.bundle_id, "Documents/diag.log", "diag.log"),
        )
        attempt = 0
        wait_id = uuid.uuid4().hex
        while time.monotonic() < deadline:
            # A failed copy may leave a partial destination. Always advance
            # the path, including on the `continue` below, so devicectl never
            # refuses a retry because that file already exists.
            attempt += 1
            texts = []
            for domain, identifier, source, name in sources:
                # devicectl refuses to overwrite an existing destination. A
                # fresh path prevents an old log from being polled forever.
                destination = temporary / f"{wait_id}-{name}.{attempt}"
                try:
                    self.copy_from(source, destination, domain_type=domain, identifier=identifier)
                except RuntimeError:
                    continue
                text = destination.read_text(encoding="utf-8", errors="replace")
                previous = self.log_baseline.get(name, "")
                if previous and text.startswith(previous):
                    text = text[len(previous):]
                elif text == previous:
                    text = ""
                texts.append(text)
            combined = "\n".join(texts)
            if all(marker in combined for marker in markers):
                return combined
            time.sleep(2)
        raise TimeoutError(f"timed out waiting for markers: {', '.join(markers)}")

    def kernel_evidence(self, destination: Path) -> str:
        executable = shutil.which("idevicesyslog")
        if executable is None:
            text = "idevicesyslog unavailable: not found on PATH"
        else:
            try:
                result = subprocess.run(
                    [executable, "-u", self.device],
                    capture_output=True, text=True, errors="replace", timeout=15,
                )
                lines = [
                    line for line in (result.stdout + result.stderr).splitlines()
                    if "memorystatus" in line.lower() or "jetsamevent" in line.lower()
                ]
                text = "\n".join(lines)
            except subprocess.TimeoutExpired as error:
                captured = []
                for output in (error.stdout, error.stderr):
                    if isinstance(output, bytes):
                        captured.append(output.decode("utf-8", errors="replace"))
                    elif output:
                        captured.append(output)
                lines = [
                    line for line in "\n".join(captured).splitlines()
                    if "memorystatus" in line.lower() or "jetsamevent" in line.lower()
                ]
                text = "\n".join(lines) or f"idevicesyslog unavailable: {error}"
            except OSError as error:
                text = f"idevicesyslog unavailable: {error}"
        destination.write_text(text + ("\n" if text else ""), encoding="utf-8")
        return text


def _stage_directory(ctl: DeviceCtl, local: Path, remote: str) -> None:
    """Stage only the disposable token directory, then verify every file."""
    # Never use --remove-existing-content here: devicectl applies it to the
    # whole transfer domain, not just the destination token directory. The
    # token is unique per run, so staging into it needs no domain-wide wipe.
    ctl.copy_to(local, remote)
    verify = local.parent / "verify-stage-directory"
    ctl.copy_from(remote, verify)
    for source in local.rglob("*"):
        if source.is_file():
            relative = source.relative_to(local)
            if not (verify / relative).is_file():
                raise RuntimeError(f"staged fixture missing after copy: {relative}")


def _read_trace(path: Path) -> list[dict[str, int]]:
    data = path.read_bytes()
    capacity = struct.unpack_from("<I", data, 8)[0] if len(data) >= 12 else 8192
    return read_trace_records(path, capacity=capacity)


def _app_memory_summary(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"samples": 0}
    samples = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            samples.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not samples:
        return {"samples": 0}
    limits = [int(sample["limit_remaining"]) for sample in samples if int(sample.get("limit_remaining", 0)) > 0]
    return {
        "samples": len(samples),
        "peak_bytes": max(max(int(sample.get("footprint", 0)), int(sample.get("lifetime_peak", 0))) for sample in samples),
        "minimum_limit_remaining_bytes": min(limits) if limits else 0,
        "last": samples[-1],
    }


def _retained_counts(store: Path) -> dict[str, Any]:
    counts: dict[str, Any] = {}
    for filename, table, key in (
        ("storage/known_destinations.db", "known_destinations", "known_destinations"),
        ("storage/ratchets.db", "ratchets", "ratchets"),
    ):
        path = store / filename
        if path.exists():
            with sqlite3.connect(path) as conn:
                counts[key] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    paths = store / "storage" / "destination_table"
    if paths.exists():
        counts["destination_table"] = len(unpack_msgpack(paths.read_bytes()))
    tunnels = store / "storage" / "tunnels"
    if tunnels.exists():
        counts["tunnels"] = [len(entry[2]) for entry in unpack_msgpack(tunnels.read_bytes())]
    inbox = store / "ne-inbox.db"
    if inbox.exists():
        with sqlite3.connect(inbox) as conn:
            for table, key in (
                ("ne_inbox", "inbox_rows"),
                ("ne_inbox_quarantine", "inbox_quarantine"),
                ("ne_inbox_quarantine_chunks", "inbox_quarantine_chunks"),
            ):
                try:
                    counts[key] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                except sqlite3.OperationalError:
                    counts[key] = 0
    messages = store / "lxmf-swift.db"
    if messages.exists():
        with sqlite3.connect(messages) as conn:
            try:
                counts["message_rows"] = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            except sqlite3.OperationalError:
                counts["message_rows"] = 0
    outbox = store / "outbox"
    if outbox.exists():
        data = outbox.read_bytes()
        offset = 0
        frames = 0
        while offset + 4 <= len(data):
            size = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            if offset + size > len(data):
                break
            frames += 1
            offset += size
        counts["outbox_frames"] = frames
        counts["outbox_bytes"] = len(data)
    if (store / "inbound-replay-checkpoint.json").exists():
        counts["inbound_replay_checkpoint"] = True
    legacy_retry = store / "ingress-retry.jsonl"
    if legacy_retry.exists():
        counts["legacy_retry_bytes"] = legacy_retry.stat().st_size
    sidecars = sorted((store / "ne-wire").glob("*.lxmf"))
    if sidecars:
        counts["retry_sidecars"] = len(sidecars)
        counts["retry_sidecar_bytes"] = [path.stat().st_size for path in sidecars]
    return counts


def _outbox_replay_id(path: Path) -> str | None:
    if not path.exists():
        return None
    data = path.read_bytes()
    offset = 0
    while offset + 4 <= len(data):
        size = struct.unpack_from(">I", data, offset)[0]
        offset += 4
        if offset + size > len(data):
            return None
        record = json.loads(data[offset:offset + size])
        send_id = record.get("sendId", "")
        if isinstance(send_id, str) and send_id.startswith("startup-memory-272-small-"):
            return send_id
        offset += size
    return None


def _outbox_replay_attempted(path: Path, send_id: str | None = None) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    marker = f"sendId={send_id}" if send_id else "startup-memory-272-small-"
    return "lxmfSend" in text and marker in text


def _outbox_replay_outcome(path: Path, send_id: str, ok: bool) -> bool:
    if not send_id or not path.exists():
        return False
    marker = f"sendId={send_id}"
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "lxmfSend" not in line or marker not in line:
            continue
        if ok and "ok=true" in line and "reason=queued" in line:
            return True
        if not ok and "ok=false" in line:
            return True
    return False


def _ne_known_destination_count(path: Path, pid: int) -> int | None:
    if not path.exists():
        return None
    pattern = re.compile(rf"pid={pid} .*category=rns_known_destinations .*root_len=(\d+)")
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = pattern.search(line)
        if match:
            return int(match.group(1))
    return None


def run_scenario(
    device: str,
    scenario: str,
    output: Path,
    *,
    settle_seconds: int = 15,
    prepare_timeout: int = 90,
    run_timeout: int = 120,
    target: DeviceTarget = TEST_TARGET,
) -> dict[str, Any]:
    ctl = DeviceCtl(device, target=target)
    output.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    prepare_token = uuid.uuid4().hex
    remote_prepare = f"{TEST_ROOT}/{prepare_token}"
    remote_test = f"{TEST_ROOT}/{token}"
    marker_written = False
    with tempfile.TemporaryDirectory(prefix="columba-startup-memory-") as temporary_name:
        temporary = Path(temporary_name)
        try:
            ctl.terminate()
            marker = temporary / "startup-memory-test-active"
            marker.write_text(prepare_token, encoding="utf-8")
            ctl.copy_to(marker, MARKER_PATH)
            marker_written = True

            # A foreground prepare launch creates a real migrated schema and
            # disables on-demand tunnel startup. No scenario fixture is present yet.
            ctl.launch([PREPARE_ARGUMENT], activate=True)
            ctl.wait_for_markers(
                ["[INIT2] Initialization complete"], timeout=prepare_timeout, temporary=temporary
            )
            ctl.terminate_cold()

            prepared = temporary / "prepared"
            ctl.copy_from(remote_prepare, prepared)
            fixtures = temporary / "fixtures"
            manifest = generate_fixtures(fixtures, scenario, template_dir=prepared)
            outbox_replay_id = (
                _outbox_replay_id(fixtures / "outbox") if scenario in ("272", "all") else None
            )
            (output / "fixture-manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            # Prepare and run use different directories. The newline changes
            # the marker size so devicectl cannot skip the token update as an
            # unmodified same-size file. No directory-wide clearing is used.
            marker.write_text(token + "\n", encoding="utf-8")
            ctl.copy_to(marker, MARKER_PATH)
            verify_marker = temporary / "verify-marker"
            ctl.copy_from(MARKER_PATH, verify_marker)
            if verify_marker.read_text(encoding="utf-8").strip() != token:
                raise RuntimeError("run marker did not update before launch")
            _stage_directory(ctl, fixtures, remote_test)
            ctl.terminate_cold()

            arguments = [RUN_ARGUMENT]
            if scenario in ("271", "all"):
                arguments.append(APP_PROBE_ARGUMENT)
            ctl.launch(arguments, activate=True)
            # The app log is reliable while devicectl holds the NE mirror open.
            # These markers prove the test tunnel connected and the backend
            # started; the settle period below collects the NE samples.
            ctl.wait_for_markers(
                [
                    "[TEST-STARTUP-MEMORY] test tunnel connected",
                    "[RNS] started identity",
                    "[INIT2] Initialization complete",
                ],
                timeout=run_timeout, temporary=temporary,
            )
            time.sleep(settle_seconds)
            scenario_ne_pid = ctl.processes().get("ne")
            if scenario_ne_pid is None:
                raise RuntimeError("scenario NE process was not running before stop")

            # A clean stop writes the final lifetime peak and makes kill
            # attribution unambiguous. The payload is delivered to the running app.
            ctl.launch([], payload_url="lxma://test-stop-tunnel", activate=True)
            time.sleep(4)

            ctl.copy_from("Library/ne-memory.bin", output / "ne-memory.bin")
            try:
                ctl.copy_from("Library/ext-diag.log", output / "ext-diag.log")
            except RuntimeError:
                ctl.copy_from("Documents/ext-diag.log", output / "ext-diag.log",
                    domain_type="appDataContainer", identifier=ctl.target.bundle_id,
                )
            try:
                ctl.copy_from(
                    "Documents/diag.log", output / "diag.log",
                    domain_type="appDataContainer", identifier=ctl.target.bundle_id,
                )
            except RuntimeError:
                pass
            try:
                ctl.copy_from(remote_test, output / "test-store")
            except RuntimeError:
                pass
            retained_counts = _retained_counts(output / "test-store")
            ne_known_destinations = _ne_known_destination_count(
                output / "test-store" / "mem-diag.log", scenario_ne_pid
            )
            if scenario in ("270", "270-retry", "all"):
                expected_messages = 451 if scenario == "all" else 1
                if retained_counts.get("message_rows") != expected_messages:
                    raise RuntimeError(f"retry projection row count was {retained_counts.get('message_rows')!r}, expected {expected_messages}")
                if not retained_counts.get("inbound_replay_checkpoint"):
                    raise RuntimeError("migrated retry row did not reach the app replay checkpoint")
                expected = {"legacy_retry_bytes": 0, "retry_sidecars": 1, "retry_sidecar_bytes": [307200]}
                for key, value in expected.items():
                    if retained_counts.get(key) != value:
                        raise RuntimeError(f"retry {key} was {retained_counts.get(key)!r}, expected {value!r}")
            if scenario in ("270", "270-inbox", "all"):
                expected = {"inbox_rows": 0, "inbox_quarantine": 1, "inbox_quarantine_chunks": 5}
                for key, value in expected.items():
                    if retained_counts.get(key) != value:
                        raise RuntimeError(f"inbox {key} count was {retained_counts.get(key)!r}, expected {value!r}")
            if scenario in ("271", "all"):
                expected_messages = 451 if scenario == "all" else 450
                if retained_counts.get("message_rows") != expected_messages:
                    raise RuntimeError(f"replay message count was {retained_counts.get('message_rows')!r}, expected {expected_messages}")
                if not retained_counts.get("inbound_replay_checkpoint"):
                    raise RuntimeError("app replay did not write a fresh checkpoint")
            outbox_replay_attempted = None
            outbox_replay_status = None
            if scenario in ("272", "all"):
                outbox_replay_attempted = _outbox_replay_attempted(
                    output / "ext-diag.log", outbox_replay_id
                )
                if not outbox_replay_attempted:
                    raise RuntimeError("no small-frame outbox replay attempt was logged for this run")
                frames = retained_counts.get("outbox_frames")
                if scenario == "272":
                    if frames != 2 or not retained_counts.get("outbox_bytes") or not _outbox_replay_outcome(
                        output / "ext-diag.log", outbox_replay_id, ok=False
                    ):
                        raise RuntimeError(f"outbox frames were not retained after failed replay: {retained_counts}")
                    outbox_replay_status = "retained"
                elif frames == 0 and _outbox_replay_outcome(
                    output / "ext-diag.log", outbox_replay_id, ok=True
                ):
                    outbox_replay_status = "pruned"
                elif frames == 2 and _outbox_replay_outcome(
                    output / "ext-diag.log", outbox_replay_id, ok=False
                ):
                    outbox_replay_status = "retained"
                else:
                    raise RuntimeError(f"outbox replay outcome does not match queue state: {retained_counts}")
            if scenario in ("273", "all"):
                expected = {
                    "known_destinations": 8192,
                    "ratchets": 8192,
                    "destination_table": 8192,
                    "tunnels": [8192, 0],
                }
                for key, value in expected.items():
                    if retained_counts.get(key) != value:
                        raise RuntimeError(f"retained {key} count was {retained_counts.get(key)!r}, expected {value!r}")
                if ne_known_destinations != 8192:
                    raise RuntimeError(f"NE known-destination census was {ne_known_destinations!r}, expected 8192")
            kernel = ctl.kernel_evidence(output / "kernel.log")
            ring_records = _read_trace(output / "ne-memory.bin")
            records = [record for record in ring_records if record["pid"] == scenario_ne_pid]
            if not records:
                raise RuntimeError(f"no trace records for scenario NE PID {scenario_ne_pid}")
            active_hard = parse_active_hard_mb(kernel, pid=scenario_ne_pid)
            summary = summarize_trace(records, active_hard_mb=active_hard)
            summary["ring_record_count"] = len(ring_records)
            summary["scenario_ne_pid"] = scenario_ne_pid
            summary.update({
                "scenario": scenario,
                "bundle_id": ctl.target.bundle_id,
                "app_group": ctl.target.app_group,
                "token": token,
                "fixture_manifest": manifest,
                "app_memory": _app_memory_summary(output / "test-store" / "app-memory.jsonl"),
                "retained_counts": retained_counts,
                "ne_known_destinations_root_len": ne_known_destinations,
                "outbox_replay_attempted": outbox_replay_attempted,
                "outbox_replay_status": outbox_replay_status,
                "kernel_active_hard_mb": active_hard,
                "clean_stop": bool(summary["generations"]) and summary["generations"][0]["clean_stop"],
            })
            (output / "result.json").write_text(
                json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            failures = []
            if not summary["headroom_gate_pass"]:
                failures.append("memory headroom gate failed or has no measurements")
            if not summary["clean_stop"]:
                failures.append("scenario NE did not stop cleanly")
            if scenario in ("271", "all") and summary["app_memory"].get("samples", 0) == 0:
                failures.append("app memory probe produced no samples")
            if failures:
                raise RuntimeError("; ".join(failures))
            return summary
        finally:
            if marker_written:
                # Stop first, then let the DEBUG cleanup launch remove the
                # marker and the dedicated prepare/run token root. A normal
                # launch restores the saved hosting selection.
                try:
                    ctl.terminate()
                    ctl.launch([CLEANUP_ARGUMENT], activate=True)
                    ctl.wait_for_markers(
                        ["[INIT2] Initialization complete"], timeout=30, temporary=temporary
                    )
                    ctl.launch([], activate=True)
                    ctl.wait_for_markers(
                        ["[INIT2] Initialization complete"], timeout=30, temporary=temporary
                    )
                except (RuntimeError, TimeoutError) as error:
                    print(f"cleanup warning: {error}", file=sys.stderr)


def main() -> None:
    scenarios = {"270", "270-retry", "270-inbox", "271", "272", "273", "all"}
    if len(sys.argv) > 1 and sys.argv[1] in scenarios:
        from support.startup_memory_fixtures import main as fixture_main
        fixture_main()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    fixture_parser = subparsers.add_parser("fixtures")
    fixture_parser.add_argument("scenario", choices=sorted(scenarios))
    fixture_parser.add_argument("output", type=Path)
    fixture_parser.add_argument("--template", type=Path)
    fixture_parser.add_argument("--fields-size", type=int, default=2 * 1024 * 1024)
    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--device", required=True)
    run_parser.add_argument("--scenario", required=True, choices=sorted(scenarios))
    run_parser.add_argument("--output", required=True, type=Path)
    run_parser.add_argument("--settle-seconds", type=int, default=15)
    run_parser.add_argument("--prepare-timeout", type=int, default=90)
    run_parser.add_argument("--run-timeout", type=int, default=120)
    args = parser.parse_args()
    if args.command == "fixtures":
        manifest = generate_fixtures(
            args.output, args.scenario, template_dir=args.template, fields_size=args.fields_size
        )
        print(json.dumps(manifest, sort_keys=True))
    else:
        summary = run_scenario(
            args.device, args.scenario, args.output,
            settle_seconds=args.settle_seconds,
            prepare_timeout=args.prepare_timeout,
            run_timeout=args.run_timeout,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        if not summary.get("headroom_gate_pass"):
            raise SystemExit("memory headroom gate failed or could not be checked")
        if not summary.get("clean_stop"):
            raise SystemExit("memory run did not observe a clean stop")


if __name__ == "__main__":
    main()
