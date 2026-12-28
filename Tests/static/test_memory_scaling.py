"""Small/medium/large peak and scaling checks for the NE memory harness."""
from __future__ import annotations

import unittest

from Tests.device.ne_memory_stress import DeviceError, decode_ring, validate_ring_sequence
from Tests.static.memory_scaling import (
    ABSOLUTE_PEAK_BUDGETS,
    MB,
    GROWTH_BUDGETS,
    GROWTH_NOISE_BYTES,
    WORKLOAD_SIZES,
    run_isolated,
)


class MemoryScalingTests(unittest.TestCase):
    def check_workload(self, workload: str, *, expect_retained_growth: bool = False) -> None:
        reports = [run_isolated(workload, size) for size in WORKLOAD_SIZES[workload]]
        for report in reports:
            with self.subTest(workload=workload, size=report["size"], phase="absolute"):
                self.assertEqual(report["workload"], workload)
                self.assertEqual(report["details"]["workload_size"], report["size"])
                self.assertIn(
                    report["details"]["fixture_mode"], ("production", "calibration-only"),
                )
                self.assertEqual(
                    report["details"]["calibration_only"],
                    report["details"]["fixture_mode"] == "calibration-only",
                )
                result_field = {
                    "pending_messages": "pending_router",
                    "attachments": "attachment_size",
                    "known_destinations": "known",
                    "pending_retries": "projected",
                }[workload]
                self.assertEqual(report["details"][result_field], report["size"])
                for metric in ("python", "sqlite", "process"):
                    measurement = report[metric]
                    self.assertIn(measurement["status"], ("reported", "unavailable"))
                    if measurement["status"] == "reported":
                        self.assertIsNotNone(measurement["peak"])
                        self.assertLessEqual(
                            measurement["peak"], ABSOLUTE_PEAK_BUDGETS[metric],
                            f"{workload}/{report['size']} {metric} absolute peak is too high",
                        )
                        self.assertLessEqual(
                            measurement["peak_growth"], GROWTH_BUDGETS[workload][metric],
                            f"{workload}/{report['size']} {metric} peak growth is too high",
                        )
                        if measurement["current_growth"] is not None:
                            self.assertLessEqual(
                                measurement["current_growth"], GROWTH_BUDGETS[workload][metric],
                                f"{workload}/{report['size']} {metric} current growth is too high",
                            )
                    else:
                        # Unavailable is explicit, never a fake zero measurement.
                        self.assertIsNone(measurement["peak"])
                        self.assertTrue(measurement["reason"])
                self.assertEqual(report["python"]["status"], "reported")
                self.assertEqual(report["process"]["status"], "reported")
                self.assertIn("physical_footprint", report)
                if report["physical_footprint"]["status"] == "unavailable":
                    self.assertIsNone(report["physical_footprint"]["peak"])
        # Some Python builds statically link SQLite and cannot expose its C
        # allocator counters.  That is reported as unavailable above; when the
        # counters are available, require real allocation activity as well.
        if all(report["sqlite"]["status"] == "reported" for report in reports):
            self.assertTrue(
                any((report["sqlite"]["current_growth"] or 0) > 0 for report in reports),
                f"{workload} did not produce observable native SQLite allocation growth",
            )

        # Compare independent processes, not cumulative high-water marks in one
        # interpreter.  A large case may be flat (streaming/file-backed paths),
        # but its additional peak growth must remain bounded and must not hide
        # a large regression behind allocator noise.
        for metric in ("python", "sqlite", "process"):
            measurements = [report[metric] for report in reports]
            if any(item["status"] != "reported" for item in measurements):
                continue
            growth = [item["peak_growth"] for item in measurements]
            current_growth = [item["current_growth"] for item in measurements]
            with self.subTest(workload=workload, metric=metric, phase="growth"):
                self.assertGreaterEqual(
                    growth[-1] - growth[0], -GROWTH_NOISE_BYTES,
                    f"large {metric} peak fell unexpectedly across workload sizes",
                )
                self.assertLessEqual(
                    growth[-1] - growth[0], GROWTH_BUDGETS[workload][metric],
                    f"large {metric} peak grew too much across workload sizes",
                )
                if all(value is not None for value in current_growth):
                    self.assertGreaterEqual(
                        current_growth[-1] - current_growth[0], -GROWTH_NOISE_BYTES,
                        f"large {metric} current usage fell unexpectedly across workload sizes",
                    )
                    self.assertLessEqual(
                        current_growth[-1] - current_growth[0], GROWTH_BUDGETS[workload][metric],
                        f"large {metric} current usage grew too much across workload sizes",
                    )
        if expect_retained_growth:
            self.assertGreater(
                reports[-1]["python"]["current_growth"],
                reports[0]["python"]["current_growth"] + 1024 * 1024,
                "the known-destination working set must grow with the workload",
            )

    def test_pending_messages_scaling(self) -> None:
        self.check_workload("pending_messages")

    def test_attachment_size_scaling(self) -> None:
        self.check_workload("attachments")

    def test_known_destinations_scaling(self) -> None:
        self.check_workload("known_destinations", expect_retained_growth=True)

    def test_pending_retries_scaling(self) -> None:
        self.check_workload("pending_retries")


class DeviceRingDecodingTests(unittest.TestCase):
    @staticmethod
    def record(kind: int, wall: int, footprint: int, lifetime: int, remaining: int) -> bytes:
        record = bytearray(72)
        record[0] = kind
        record[8:16] = wall.to_bytes(8, "little", signed=True)
        record[24:32] = footprint.to_bytes(8, "little")
        record[40:48] = lifetime.to_bytes(8, "little")
        record[48:56] = remaining.to_bytes(8, "little")
        record[64:68] = (7).to_bytes(4, "little")
        checksum = 0xCBF29CE484222325
        for byte in record[:68]:
            checksum ^= byte
            checksum = (checksum * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        record[68:72] = ((checksum >> 32) & 0xFFFFFFFF).to_bytes(4, "little")
        return bytes(record)

    def test_v2_ring_uses_samples_not_marker_peaks(self) -> None:
        header = bytearray(64)
        header[0:4] = (0x544D4243).to_bytes(4, "little")
        header[4:6] = (2).to_bytes(2, "little")
        header[6:8] = (72).to_bytes(2, "little")
        header[8:12] = (2).to_bytes(4, "little")
        header[20:24] = (3).to_bytes(4, "little")
        live = self.record(4, 300, 40 * MB, 45 * MB, 5 * MB)
        bucket = self.record(1, 200, 30 * MB, 35 * MB, 10 * MB)
        # A stop marker may carry a lifetime field, but it is not a sample and
        # its large value must not become the stress peak.
        stop = self.record(3, 400, 45 * MB, 999 * MB, 0)
        ring = bytes(header) + live + bucket + stop
        decoded = decode_ring(ring)
        self.assertEqual(decoded["pid"], 7)
        self.assertEqual(decoded["boot_count"], 3)
        self.assertEqual(decoded["sample_count"], 2)
        self.assertEqual(decoded["peak_footprint"], 45 * MB)
        self.assertEqual(decoded["reported_ceiling"], 45 * MB)
        self.assertTrue(decoded["clean_stop"])

    def test_torn_live_slot_is_skipped(self) -> None:
        header = bytearray(64)
        header[0:4] = (0x544D4243).to_bytes(4, "little")
        header[4:6] = (2).to_bytes(2, "little")
        header[6:8] = (72).to_bytes(2, "little")
        header[8:12] = (1).to_bytes(4, "little")
        live = bytearray(self.record(4, 300, 40 * MB, 45 * MB, 5 * MB))
        live[24] ^= 1
        bucket = self.record(1, 200, 30 * MB, 35 * MB, 10 * MB)
        decoded = decode_ring(bytes(header) + bytes(live) + bucket)
        self.assertEqual(decoded["sample_count"], 1)
        self.assertEqual(decoded["peak_footprint"], 35 * MB)
        self.assertEqual(decoded["reported_ceiling"], 40 * MB)


class DeviceRingSequenceTests(unittest.TestCase):
    @staticmethod
    def ring(
        pid: int = 7, boot_count: int = 1, boot_wall: int | None = 100,
        latest: int = 100, count: int = 1,
    ) -> dict:
        return {
            "pid": pid,
            "boot_count": boot_count,
            "boot_wall_ms": boot_wall,
            "latest_wall_ms": latest,
            "sample_count": count,
        }

    def test_one_post_completion_sample_in_existing_generation_is_valid(self) -> None:
        validate_ring_sequence(
            self.ring(latest=100),
            self.ring(boot_wall=None, latest=150),
            self.ring(boot_wall=None, latest=200, count=1),
        )

    def test_replacement_generation_cannot_hide_a_restart(self) -> None:
        with self.assertRaises(DeviceError):
            validate_ring_sequence(
                self.ring(),
                self.ring(pid=8, boot_count=2, latest=150),
                self.ring(pid=8, boot_count=2, latest=200),
            )

    def test_same_pid_tunnel_restart_is_rejected(self) -> None:
        with self.assertRaises(DeviceError):
            validate_ring_sequence(
                self.ring(),
                self.ring(),
                self.ring(boot_count=2, latest=200),
            )

    def test_sample_from_before_completion_is_not_enough(self) -> None:
        with self.assertRaises(DeviceError):
            validate_ring_sequence(
                self.ring(latest=100),
                self.ring(latest=150),
                self.ring(latest=150),
            )


if __name__ == "__main__":
    unittest.main()
