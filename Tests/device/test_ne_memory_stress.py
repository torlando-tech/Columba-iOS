from __future__ import annotations

import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from Tests.device import ne_memory_stress as stress


BASE_MS = 1_700_000_000_000
MB = stress.MB


class SimulatedDevice:
    """Drive the harness without a Mac, device, or real traffic."""

    def __init__(
        self,
        baseline: bytes,
        final: bytes,
        *,
        finish_ms: int,
        final_capture_ms: int,
        poll_rings: list[bytes] | None = None,
    ) -> None:
        self.baseline = baseline
        self.final = final
        self.finish_ms = finish_ms
        self.final_capture_ms = final_capture_ms
        self.poll_rings = poll_rings
        self.poll_count = 0
        self.now_ms = BASE_MS

    def time(self) -> float:
        return self.now_ms / 1000

    def run(
        self,
        command: list[str],
        *,
        timeout: int = 30,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if command[:5] == ["xcrun", "devicectl", "device", "process", "launch"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command == ["driver"]:
            assert env is not None
            Path(env["COLUMBA_STRESS_COMPLETION_MARKER"]).write_text(
                json.dumps({"complete": True, "workload": "simulated", "size": 1}),
                encoding="utf-8",
            )
            self.now_ms = self.finish_ms
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    def copy(
        self,
        device: str,
        group: str,
        source: str,
        destination: Path,
    ) -> None:
        if source == "Library/ext-diag.log":
            raise stress.DeviceError("simulated log unavailable")
        if source != "Library/ne-memory.bin":
            raise AssertionError(f"unexpected copy source: {source}")
        if destination.exists():
            raise stress.DeviceError("simulated device copy destination already exists")
        if destination.name in {
            "baseline-ne-memory.bin", "ne-memory-before.bin", "ne-memory-at-finish.bin",
        }:
            destination.write_bytes(self.baseline)
            # The baseline copy is the traffic-start boundary in the simulation.
            if destination.name != "ne-memory-at-finish.bin":
                self.now_ms = BASE_MS + 2_000
        else:
            if self.poll_rings is None:
                contents = self.final
            else:
                index = min(self.poll_count, len(self.poll_rings) - 1)
                contents = self.poll_rings[index]
            self.poll_count += 1
            destination.write_bytes(contents)
            self.now_ms = self.final_capture_ms


class DeviceStressFreshnessTests(unittest.TestCase):
    @staticmethod
    def record(
        kind: int,
        wall_ms: int,
        *,
        pid: int = 100,
        footprint: int = 10 * MB,
        lifetime: int | None = None,
        remaining: int = 40 * MB,
    ) -> bytes:
        record = bytearray(stress.V2_RECORD_SIZE)
        record[0] = kind
        record[8:16] = wall_ms.to_bytes(8, "little", signed=True)
        record[16:24] = (wall_ms - BASE_MS).to_bytes(8, "little", signed=True)
        record[24:32] = footprint.to_bytes(8, "little")
        record[32:40] = footprint.to_bytes(8, "little")
        record[40:48] = (footprint if lifetime is None else lifetime).to_bytes(8, "little")
        record[48:56] = remaining.to_bytes(8, "little")
        record[64:68] = pid.to_bytes(4, "little")
        record[68:72] = stress._fnv_high32(bytes(record[:68])).to_bytes(4, "little")
        return bytes(record)

    @classmethod
    def ring(
        cls,
        records: list[bytes],
        *,
        live: bytes | None = None,
        boot_count: int | None = None,
    ) -> bytes:
        capacity = max(1, len(records))
        header = bytearray(stress.HEADER_SIZE)
        header[0:4] = stress.MAGIC.to_bytes(4, "little")
        header[4:6] = (2).to_bytes(2, "little")
        header[6:8] = stress.V2_RECORD_SIZE.to_bytes(2, "little")
        header[8:12] = capacity.to_bytes(4, "little")
        header[12:16] = (len(records) % capacity).to_bytes(4, "little")
        header[16:20] = len(records).to_bytes(4, "little")
        if boot_count is None:
            boot_count = sum(record[0] == 2 for record in records)
        header[20:24] = boot_count.to_bytes(4, "little")
        live_slot = live if live is not None else bytes(stress.V2_RECORD_SIZE)
        ring = b"".join(records)
        ring += bytes(capacity * stress.V2_RECORD_SIZE - len(ring))
        return bytes(header) + live_slot + ring

    @classmethod
    def baseline_ring(cls, *, pid: int = 100) -> bytes:
        boot = cls.record(2, BASE_MS + 500, pid=pid)
        sample = cls.record(1, BASE_MS + 1_000, pid=pid)
        return cls.ring([boot, sample], live=sample)

    def run_harness(
        self, baseline: bytes, final: bytes, *, poll_rings: list[bytes] | None = None,
    ) -> tuple[int, dict]:
        finish_ms = BASE_MS + 10_000
        final_capture_ms = finish_ms + 500
        device = SimulatedDevice(
            baseline,
            final,
            finish_ms=finish_ms,
            final_capture_ms=final_capture_ms,
            poll_rings=poll_rings,
        )
        output = io.StringIO()
        with (
            patch.object(stress.sys, "platform", "darwin"),
            patch.object(stress, "_run", side_effect=device.run),
            patch.object(stress, "_copy_from_device", side_effect=device.copy),
            patch.object(stress.time, "time", side_effect=device.time),
            patch.object(stress.time, "sleep", return_value=None),
            redirect_stdout(output),
        ):
            result = stress.main([
                "--device", "simulated",
                "--traffic-command", "driver",
                "--workload", "simulated",
                "--size", "1",
                "--launch-delay", "0",
                "--settle-seconds", "0",
                "--expected-ceiling-mb", "50",
                "--headroom-mb", "0",
            ])
        return result, json.loads(output.getvalue())

    def test_valid_baseline_and_post_completion_sample_pass(self) -> None:
        baseline = self.baseline_ring()
        post = self.record(1, BASE_MS + 10_100)
        final = self.ring(
            [
                self.record(2, BASE_MS + 500),
                self.record(1, BASE_MS + 1_000),
                post,
            ],
            live=post,
        )
        result, report = self.run_harness(baseline, final)
        self.assertEqual(result, 0, report)
        self.assertEqual(report["status"], "pass")

    def test_delayed_sample_retries_with_fresh_copy_destination(self) -> None:
        baseline = self.baseline_ring()
        post = self.record(1, BASE_MS + 10_100)
        final = self.ring(
            [
                self.record(2, BASE_MS + 500),
                self.record(1, BASE_MS + 1_000),
                post,
            ],
            live=post,
        )
        result, report = self.run_harness(
            baseline, final, poll_rings=[baseline, final],
        )
        self.assertEqual(result, 0, report)
        self.assertEqual(report["status"], "pass")

    def test_stale_pre_traffic_ring_is_rejected(self) -> None:
        baseline = self.baseline_ring()
        result, report = self.run_harness(baseline, baseline)
        self.assertEqual(result, 2, report)
        self.assertEqual(report["status"], "unverified")

    def test_advancing_sample_without_post_completion_sample_is_rejected(self) -> None:
        baseline = self.baseline_ring()
        during = self.record(1, BASE_MS + 9_000)
        final = self.ring(
            [
                self.record(2, BASE_MS + 500),
                self.record(1, BASE_MS + 1_000),
                during,
            ],
            live=during,
        )
        result, report = self.run_harness(baseline, final)
        self.assertEqual(result, 2, report)
        self.assertEqual(report["status"], "unverified")

    def test_generation_change_is_rejected(self) -> None:
        baseline = self.baseline_ring(pid=100)
        new_boot = self.record(2, BASE_MS + 10_050, pid=200)
        new_sample = self.record(1, BASE_MS + 10_100, pid=200)
        final = self.ring(
            [
                self.record(2, BASE_MS + 500, pid=100),
                self.record(1, BASE_MS + 1_000, pid=100),
                new_boot,
                new_sample,
            ],
            live=new_sample,
            boot_count=2,
        )
        result, report = self.run_harness(baseline, final)
        self.assertEqual(result, 2, report)
        self.assertIn("generation", report["reason"])

    def test_same_pid_restart_is_rejected(self) -> None:
        baseline = self.baseline_ring(pid=100)
        new_boot = self.record(2, BASE_MS + 10_050, pid=100)
        new_sample = self.record(1, BASE_MS + 10_100, pid=100)
        final = self.ring(
            [
                self.record(2, BASE_MS + 500, pid=100),
                self.record(1, BASE_MS + 1_000, pid=100),
                new_boot,
                new_sample,
            ],
            live=new_sample,
            boot_count=2,
        )
        result, report = self.run_harness(baseline, final)
        self.assertEqual(result, 2, report)
        self.assertIn("restart", report["reason"])


if __name__ == "__main__":
    unittest.main()
