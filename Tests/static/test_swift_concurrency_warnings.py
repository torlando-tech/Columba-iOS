#!/usr/bin/env python3
"""Focused tests for the Xcode Swift concurrency warning baseline."""

from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "support" / "swift_concurrency_warnings.py"
SPEC = importlib.util.spec_from_file_location("swift_concurrency_warnings", SCRIPT)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("could not load Swift concurrency warning comparator")
WARNINGS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WARNINGS)


SENDABLE = (
    "reference to captured var 'self' in concurrently-executing code; "
    "this is an error in the Swift 6 language mode [#SendableClosureCaptures]"
)
LOCK = (
    "instance method 'lock' is unavailable from asynchronous contexts; "
    "Use async-safe scoped locking instead; this is an error in the Swift 6 language mode"
)


def diagnostic(path: str, line: int, message: str, column: int = 4) -> str:
    return f"{path}:{line}:{column}: warning: {message}"


class SwiftConcurrencyWarningTests(unittest.TestCase):
    def test_parser_normalizes_deduplicates_and_filters_unrelated_warnings(self):
        log = "\n".join(
            [
                "2026-12-26T20:48:10.8376320Z "
                + diagnostic("/Users/test/worktree/Sources/Example.swift", 10, SENDABLE),
                "     |                        `- warning: " + SENDABLE,
                diagnostic("/Users/test/worktree/Sources/Example.swift", 10, SENDABLE),
                diagnostic("Sources/Example.swift", 11, LOCK, column=8),
                diagnostic(
                    "Sources/Example.swift",
                    12,
                    "switch covers known cases, but 'State' may have additional unknown values; "
                    "this is an error in the Swift 6 language mode",
                ),
                diagnostic(
                    "/Users/test/worktree/SourcePackages/Dependency/Sources/Ignored.swift",
                    1,
                    "capture of 'value' with non-Sendable type 'Value' in a '@Sendable' closure "
                    "[#SendableClosureCaptures]",
                ),
            ]
        )

        findings = WARNINGS.parse_warnings(log)

        self.assertEqual(2, len(findings))
        self.assertEqual("Sources/Example.swift", findings[0]["file"])
        self.assertEqual("SendableClosureCaptures", findings[0]["kind"])
        self.assertNotIn("[#", findings[0]["message"])
        self.assertEqual("AsyncLock", findings[1]["kind"])

    def test_comparison_detects_new_locations_kinds_and_stale_entries(self):
        baseline = WARNINGS.parse_warnings(
            diagnostic("Sources/Example.swift", 10, SENDABLE)
        )
        new_location = WARNINGS.parse_warnings(
            diagnostic("Sources/Example.swift", 11, SENDABLE)
        )
        new_kind = WARNINGS.parse_warnings(
            diagnostic(
                "Sources/Example.swift",
                10,
                "call to main actor-isolated instance method 'update' in a synchronous "
                "nonisolated context [#ActorIsolatedCall]",
            )
        )

        new, stale = WARNINGS.compare(new_location + baseline, baseline)
        self.assertEqual(1, len(new))
        self.assertEqual(11, new[0]["line"])
        self.assertEqual([], stale)

        new, stale = WARNINGS.compare(new_kind, baseline)
        self.assertEqual(1, len(new))
        self.assertEqual("ActorIsolatedCall", new[0]["kind"])
        self.assertEqual(1, len(stale))

        new_id = WARNINGS.parse_warnings(
            diagnostic(
                "Sources/Example.swift",
                10,
                SENDABLE.replace("SendableClosureCaptures", "FutureConcurrencyDiagnostic"),
            )
        )
        new, stale = WARNINGS.compare(new_id, baseline)
        self.assertEqual("FutureConcurrencyDiagnostic", new[0]["kind"])
        self.assertEqual(1, len(stale))

        new, stale = WARNINGS.compare([], baseline)
        self.assertEqual([], new)
        self.assertEqual(1, len(stale))

    def test_capture_then_check_and_deliberate_rebaseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "build.log"
            baseline = root / "baseline.json"
            log.write_text(diagnostic("Sources/Example.swift", 10, SENDABLE) + "\n")

            self.assertEqual(
                0,
                WARNINGS.main(
                    ["capture", "--log", str(log), "--output", str(baseline)]
                ),
            )
            self.assertEqual(
                0,
                WARNINGS.main(
                    ["check", "--log", str(log), "--baseline", str(baseline)]
                ),
            )

            log.write_text(
                log.read_text()
                + diagnostic("Sources/Example.swift", 11, LOCK)
                + "\n"
            )
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    1,
                    WARNINGS.main(
                        ["check", "--log", str(log), "--baseline", str(baseline)]
                    ),
                )

            self.assertEqual(
                0,
                WARNINGS.main(
                    ["capture", "--log", str(log), "--output", str(baseline)]
                ),
            )
            log.write_text(diagnostic("Sources/Example.swift", 10, SENDABLE) + "\n")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    0,
                    WARNINGS.main(
                        ["check", "--log", str(log), "--baseline", str(baseline)]
                    ),
                )
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    1,
                    WARNINGS.main(
                        [
                            "check",
                            "--log",
                            str(log),
                            "--baseline",
                            str(baseline),
                            "--fail-stale",
                        ]
                    ),
                )


if __name__ == "__main__":
    unittest.main()
