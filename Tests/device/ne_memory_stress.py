#!/usr/bin/env python3
"""Run a real peer-driven Network Extension memory stress check on a device.

This is intentionally a manual macOS/devicectl entry point, not a host test and
not a simulator substitute.  ``--traffic-command`` must drive the selected real
workload through a peer or the app's existing test traffic path.  The script
pulls the NE's own NEMemoryTrace ring and numeric diagnostic fields, then checks
physical footprint against the ceiling reported by task_vm_info.  It never
claims a 50 MB pass when that measurement is unavailable.

Example (the command is an external real-traffic driver)::

    make test-memory-device DEVICE_UDID=<udid> \
      DEVICE_TRAFFIC_COMMAND='python3 /path/to/peer_driver.py --attachment-mb 32'

The driver receives COLUMBA_STRESS_WORKLOAD, COLUMBA_STRESS_SIZE, and
COLUMBA_STRESS_COMPLETION_MARKER.  After real traffic completes it must write
{"complete":true,"workload":...,"size":...} to that marker; a no-op command is
therefore unverified.  The device must be unlocked, background hosting must be
selected, and the app must be built with the DEBUG NEMemoryTrace sampler.  No
device result is produced by this script on Linux.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


MB = 1024 * 1024
MAGIC = 0x544D4243
HEADER_SIZE = 64
V2_RECORD_SIZE = 72
POST_TRAFFIC_SAMPLE_GRACE_SECONDS = 6.0


class DeviceError(RuntimeError):
    pass


def _run(command: list[str], *, timeout: int = 30,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=True, env=env,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DeviceError(f"command failed: {command[0]} {command[1] if len(command) > 1 else ''}") from error


def _copy_from_device(device: str, group: str, source: str, destination: Path) -> None:
    _run([
        "xcrun", "devicectl", "device", "copy", "from", "--device", device,
        "--domain-type", "appGroupDataContainer", "--domain-identifier", group,
        "--source", source, "--destination", str(destination),
    ], timeout=60)


def _fnv_high32(data: bytes) -> int:
    value = 0xCBF29CE484222325
    for byte in data:
        value ^= byte
        value = (value * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return (value >> 32) & 0xFFFFFFFF


def _uint(data: bytes, offset: int, width: int) -> int:
    return int.from_bytes(data[offset:offset + width], "little")


def _record(data: bytes, record_size: int) -> dict[str, int] | None:
    if len(data) != record_size or record_size < V2_RECORD_SIZE:
        return None
    if _uint(data, 68, 4) != _fnv_high32(data[:68]):
        return None
    kind = _uint(data, 0, 1)
    if kind not in (1, 2, 3, 4):
        return None
    return {
        "kind": kind,
        "wall_ms": int.from_bytes(data[8:16], "little", signed=True),
        "uptime_ms": int.from_bytes(data[16:24], "little", signed=True),
        "footprint": _uint(data, 24, 8),
        "window_max": _uint(data, 32, 8),
        "lifetime_peak": _uint(data, 40, 8),
        "limit_remaining": _uint(data, 48, 8),
        "pid": _uint(data, 64, 4),
    }


def decode_ring(data: bytes) -> dict[str, Any]:
    """Decode the current v2 ring without trusting torn live/ring slots."""
    if len(data) < HEADER_SIZE + V2_RECORD_SIZE:
        raise DeviceError("memory ring is too short")
    if _uint(data, 0, 4) != MAGIC or _uint(data, 4, 2) != 2:
        raise DeviceError("unsupported or invalid memory ring header")
    record_size = _uint(data, 6, 2)
    capacity = _uint(data, 8, 4)
    boot_count = _uint(data, 20, 4)
    if record_size != V2_RECORD_SIZE or capacity == 0:
        raise DeviceError("unsupported memory ring layout")
    records = []
    live = _record(data[HEADER_SIZE:HEADER_SIZE + record_size], record_size)
    if live is not None:
        records.append(live)
    ring_start = HEADER_SIZE + record_size
    available = max(0, (len(data) - ring_start) // record_size)
    for slot in range(min(capacity, available)):
        start = ring_start + slot * record_size
        record = _record(data[start:start + record_size], record_size)
        if record is not None:
            records.append(record)
    if not records:
        raise DeviceError("memory ring contains no checksum-valid records")

    # Uptime is monotonic across process restarts; wall time is only a display
    # and host-clock freshness value.  In particular, do not let a stale record
    # with a skewed future wall timestamp select a different generation.
    newest = max(records, key=lambda item: (item["uptime_ms"], item["wall_ms"]))
    latest_boot = max(
        (item for item in records
         if item["kind"] == 2 and item["pid"] == newest["pid"]),
        key=lambda item: (item["uptime_ms"], item["wall_ms"]),
        default=None,
    )
    if latest_boot is None:
        generation = [item for item in records if item["pid"] == newest["pid"]]
    else:
        boot_order = (latest_boot["uptime_ms"], latest_boot["wall_ms"])
        generation = [
            item for item in records
            if item["pid"] == newest["pid"]
            and (item["uptime_ms"], item["wall_ms"]) >= boot_order
        ]
    samples = [item for item in generation if item["kind"] in (1, 4)]
    if not samples:
        raise DeviceError("newest NE generation has no footprint samples")
    latest = max(samples, key=lambda item: (item["uptime_ms"], item["wall_ms"]))
    peak = max(max(item["lifetime_peak"], item["footprint"]) for item in samples)
    remaining = latest["limit_remaining"]
    ceiling = latest["footprint"] + remaining if remaining else None
    latest_order = (latest["uptime_ms"], latest["wall_ms"])
    clean_stop = any(
        item["kind"] == 3
        and (item["uptime_ms"], item["wall_ms"]) >= latest_order
        for item in generation
    )
    return {
        "pid": newest["pid"],
        "boot_count": boot_count,
        "sample_count": len(samples),
        "latest_footprint": latest["footprint"],
        "latest_wall_ms": latest["wall_ms"],
        "latest_uptime_ms": latest["uptime_ms"],
        "boot_wall_ms": latest_boot["wall_ms"] if latest_boot is not None else None,
        "boot_uptime_ms": latest_boot["uptime_ms"] if latest_boot is not None else None,
        "peak_footprint": peak,
        "limit_remaining": remaining,
        "reported_ceiling": ceiling,
        "clean_stop": clean_stop,
    }


def validate_stress_ring(
    baseline: dict[str, Any],
    ring: dict[str, Any],
    *,
    traffic_started_ms: int,
    traffic_finished_ms: int,
    final_captured_ms: int,
) -> None:
    """Reject stale, restarted, or non-advancing NE samples before a pass."""
    if baseline["pid"] != ring["pid"]:
        raise DeviceError("NE generation changed during traffic")
    if baseline["boot_count"] != ring["boot_count"]:
        raise DeviceError("NE restarted during traffic")
    baseline_boot = (baseline["boot_uptime_ms"], baseline["boot_wall_ms"])
    final_boot = (ring["boot_uptime_ms"], ring["boot_wall_ms"])
    if (baseline_boot[0] is not None and final_boot[0] is not None
            and baseline_boot != final_boot):
        raise DeviceError("NE generation changed during traffic")

    # Both timestamps are intentionally strict.  A tolerance would let a sample
    # collected before the driver finished satisfy the post-completion check.
    if baseline["latest_wall_ms"] >= traffic_started_ms:
        raise DeviceError("baseline NE sample is not pre-traffic")
    if baseline["latest_uptime_ms"] or ring["latest_uptime_ms"]:
        advancing = ring["latest_uptime_ms"] > baseline["latest_uptime_ms"]
    else:
        # Synthetic/older rings may not carry a usable uptime value.
        advancing = ring["latest_wall_ms"] > baseline["latest_wall_ms"]
    if not advancing or ring["latest_wall_ms"] <= baseline["latest_wall_ms"]:
        raise DeviceError("NE ring did not advance during traffic")
    if ring["latest_wall_ms"] <= traffic_finished_ms:
        raise DeviceError("NE ring lacks a post-completion footprint sample")
    if ring["latest_wall_ms"] > final_captured_ms:
        raise DeviceError("NE sample timestamp is beyond the final device read")


def validate_ring_sequence(
    baseline: dict[str, Any], at_finish: dict[str, Any], final: dict[str, Any],
) -> None:
    """Require one unchanged NE generation and a sample after traffic completion.

    ``at_finish`` is copied only after the driver's completion marker. A final
    sample newer than both snapshots therefore proves sampling continued after
    completion without comparing host and device clocks.
    """
    for ring in (at_finish, final):
        if ring["pid"] != baseline["pid"]:
            raise DeviceError("NE generation changed during traffic")
        if ring["boot_count"] != baseline["boot_count"]:
            raise DeviceError("NE restarted during traffic")
    previous_sample = max(baseline["latest_wall_ms"], at_finish["latest_wall_ms"])
    if final["sample_count"] < 1 or final["latest_wall_ms"] <= previous_sample:
        raise DeviceError("NE ring lacks a footprint sample written after traffic completion")


def _last_numbers(lines: list[str], marker: str, fields: tuple[str, ...]) -> dict[str, int | float]:
    result: dict[str, int | float] = {}
    pattern = re.compile(r"(?:^|\s)(" + "|".join(fields) + r")=([0-9]+(?:\.[0-9]+)?)")
    for line in lines:
        if marker not in line:
            continue
        for match in pattern.finditer(line):
            value = float(match.group(2)) if "." in match.group(2) else int(match.group(2))
            result[match.group(1)] = value
    return result


def parse_numeric_diagnostics(text: str) -> dict[str, Any]:
    """Extract numbers only; never copy diagnostic payloads or paths."""
    lines = text.splitlines()
    python = _last_numbers(lines, "[PYMEM]", (
        "allocated_blocks", "arena_bytes", "allocated_block_bytes",
        "available_block_bytes", "unused_pool_bytes", "graph_elapsed_ms",
    ))
    native = _last_numbers(lines, "[MEM-NATIVE]", (
        "size_in_use", "size_allocated", "blocks_in_use", "phys_footprint",
        "resident_bytes", "virtual_bytes", "compressed_bytes",
    ))
    process: dict[str, int | float] = {}
    for line in lines:
        if "[STEP]" not in line:
            continue
        match = re.search(r"(?:^|\s)rss=([0-9]+(?:\.[0-9]+)?)MB", line)
        if match:
            # _step_line formats decimal MB; keep that unit explicit.
            process["peak_rss_decimal_mb"] = float(match.group(1))
    return {
        "python": python or {"status": "unavailable"},
        "native": native or {"status": "unavailable"},
        "process": process or {"status": "unavailable"},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True, help="physical device UDID")
    parser.add_argument("--bundle-id", default="network.columba.Columba")
    parser.add_argument("--app-group", default="group.network.columba.Columba")
    parser.add_argument("--traffic-command", required=True,
                        help="real peer/app traffic driver, parsed without a shell")
    parser.add_argument("--workload", required=True, help="workload name reported by the driver")
    parser.add_argument("--size", required=True, type=int, help="workload count or byte size")
    parser.add_argument("--timeout", type=int, default=120,
                        help="bounded traffic-driver timeout in seconds")
    parser.add_argument("--launch-delay", type=float, default=5.0)
    parser.add_argument("--settle-seconds", type=float, default=5.0)
    parser.add_argument("--expected-ceiling-mb", type=int, default=50)
    parser.add_argument("--headroom-mb", type=int, default=8)
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print(json.dumps({"status": "unverified", "reason": "requires macOS and devicectl"}))
        return 2
    if (args.timeout <= 0 or args.launch_delay < 0 or args.settle_seconds < 0
            or args.size <= 0 or args.expected_ceiling_mb <= 0 or args.headroom_mb < 0
            or not args.workload):
        parser.error("invalid timeout, delay, workload, size, ceiling, or headroom")
    command = shlex.split(args.traffic_command)
    if not command:
        parser.error("--traffic-command must not be empty")

    try:
        with tempfile.TemporaryDirectory(prefix="columba-ne-memory-") as directory:
            marker = Path(directory) / "traffic-complete.json"
            environment = os.environ.copy()
            environment.update({
                "COLUMBA_STRESS_WORKLOAD": args.workload,
                "COLUMBA_STRESS_SIZE": str(args.size),
                "COLUMBA_STRESS_COMPLETION_MARKER": str(marker),
            })
            _run([
                "xcrun", "devicectl", "device", "process", "launch", "--device", args.device,
                "--terminate-existing", args.bundle_id,
            ], timeout=60)
            if args.launch_delay:
                time.sleep(args.launch_delay)
            baseline_path = Path(directory) / "ne-memory-before.bin"
            at_finish_path = Path(directory) / "ne-memory-at-finish.bin"
            # Capture the existing generation before traffic. An already-running
            # tunnel is valid; a PID or header boot-count change during the run is not.
            _copy_from_device(args.device, args.app_group, "Library/ne-memory.bin", baseline_path)
            baseline = decode_ring(baseline_path.read_bytes())
            traffic_started_ms = int(time.time() * 1000)
            _run(command, timeout=args.timeout, env=environment)
            try:
                completion = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise DeviceError(
                    "traffic driver did not write a valid completion marker; no stress pass claimed"
                ) from error
            if (not isinstance(completion, dict)
                    or completion.get("complete") is not True
                    or completion.get("workload") != args.workload
                    or completion.get("size") != args.size):
                raise DeviceError("traffic completion marker does not match the requested workload")
            traffic_finished_ms = int(time.time() * 1000)
            # This snapshot is taken after the completion marker. Requiring a
            # later sample than both snapshots proves post-completion sampling
            # without relying on host/device clock alignment. One live sample is
            # sufficient; the boot marker is not counted as a footprint sample.
            _copy_from_device(args.device, args.app_group, "Library/ne-memory.bin", at_finish_path)
            at_finish = decode_ring(at_finish_path.read_bytes())
            if args.settle_seconds:
                time.sleep(args.settle_seconds)
            previous_sample = max(baseline["latest_wall_ms"], at_finish["latest_wall_ms"])
            deadline = time.monotonic() + POST_TRAFFIC_SAMPLE_GRACE_SECONDS
            poll_attempt = 0
            while True:
                ring_path = Path(directory) / f"ne-memory-poll-{poll_attempt}.bin"
                poll_attempt += 1
                _copy_from_device(args.device, args.app_group, "Library/ne-memory.bin", ring_path)
                ring = decode_ring(ring_path.read_bytes())
                if ring["latest_wall_ms"] > previous_sample:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(1.0, remaining))
            validate_ring_sequence(baseline, at_finish, ring)
            log_path = Path(directory) / "ext-diag.log"
            final_captured_ms = int(time.time() * 1000)
            validate_stress_ring(
                baseline,
                ring,
                traffic_started_ms=traffic_started_ms,
                traffic_finished_ms=traffic_finished_ms,
                final_captured_ms=final_captured_ms,
            )
            try:
                _copy_from_device(args.device, args.app_group, "Library/ext-diag.log", log_path)
                diagnostics = parse_numeric_diagnostics(
                    log_path.read_text(encoding="utf-8", errors="replace")
                )
            except DeviceError:
                diagnostics = {
                    "python": {"status": "unavailable"},
                    "native": {"status": "unavailable"},
                    "process": {"status": "unavailable"},
                }
    except DeviceError as error:
        print(json.dumps({"status": "unverified", "reason": str(error)}))
        return 2

    expected_ceiling = args.expected_ceiling_mb * MB
    headroom = args.headroom_mb * MB
    reported_ceiling = ring["reported_ceiling"]
    # A missing task_vm_info remaining-budget value is not permission to use a
    # hardcoded 50 MB as though it had been measured on this device.
    verified = reported_ceiling is not None and reported_ceiling <= expected_ceiling
    within_budget = verified and ring["peak_footprint"] + headroom <= reported_ceiling
    report = {
        "status": "pass" if within_budget else ("fail" if verified else "unverified"),
        "verified": within_budget,
        "traffic": {"workload": args.workload, "size": args.size, "completion_verified": True},
        "physical_footprint": {
            "peak_bytes": ring["peak_footprint"],
            "latest_bytes": ring["latest_footprint"],
            "limit_remaining_bytes": ring["limit_remaining"],
            "reported_ceiling_bytes": reported_ceiling,
            "expected_ceiling_bytes": expected_ceiling,
            "required_headroom_bytes": headroom,
            "ceiling_source": "task_vm_info" if reported_ceiling is not None else "unavailable",
        },
        "generation": {
            "pid": ring["pid"], "sample_count": ring["sample_count"],
            "clean_stop": ring["clean_stop"],
        },
        **diagnostics,
    }
    if not verified:
        report["reason"] = "device did not report a usable task_vm_info ceiling; no 50 MB pass claimed"
    elif not within_budget:
        report["reason"] = "physical footprint plus required headroom exceeded the reported ceiling"
    print(json.dumps(report, sort_keys=True))
    return 0 if within_budget else (1 if verified else 2)


if __name__ == "__main__":
    raise SystemExit(main())
