#!/usr/bin/env python3
"""Capture and enforce the Swift concurrency warning baseline.

Xcode emits the same diagnostic both on its source line and on a caret line.
Only the source-line diagnostic is parsed. Paths are made repository-relative
so a log from a differently named checkout still compares correctly. Dependency
and build-directory Swift files are ignored; this gate is for the app's own
Sources and Tests trees.

Usage:
  python3 support/swift_concurrency_warnings.py check --log build.log
  python3 support/swift_concurrency_warnings.py capture --log build.log

``capture`` is the deliberate rebaseline operation. It accepts repeated
``--log`` options to combine inventories from different Xcode versions.
New warnings fail a normal ``check``. Stale entries are reported but allowed
by default because compiler releases emit different subsets and fixes can be
reduced progressively; pass ``--fail-stale`` for a strict exact inventory.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE = ROOT / "support" / "lint-baselines" / "swift-concurrency.json"
BASELINE_KEYS = ("file", "line", "column", "kind", "message")
WARNING_RE = re.compile(
    r"^(?P<file>.+?\.swift):(?P<line>\d+):(?P<column>\d+): warning: (?P<message>.*)$"
)
DIAGNOSTIC_RE = re.compile(r"\[#(?P<kind>[A-Za-z0-9_]+)\]")
DIAGNOSTIC_SUFFIX_RE = re.compile(
    r"\s*\[#[A-Za-z0-9_]+\](?:\s+\(in target .*\))?\s*$"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
GITHUB_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+"
)
SOURCE_MARKER_RE = re.compile(r"/(Sources|Tests)/")

# Diagnostic IDs are stable compiler vocabulary. The message fallbacks cover
# Swift 6 diagnostics which do not carry an ID (notably NSLock lock/unlock and
# main-actor isolation errors). Do not broaden this to every Swift 6 warning:
# switch coverage, unnecessary try/await, and deprecation warnings are unrelated.
CONCURRENCY_KINDS = {
    "ActorIsolation",
    "ActorIsolatedCall",
    "ActorIsolatedMethod",
    "ActorIsolatedProperty",
    "AsyncLock",
    "AsyncLocking",
    "AsyncUnlock",
    "ConformanceIsolation",
    "DataRace",
    "ExplicitSelfCapture",
    "GlobalActorIsolation",
    "MainActorIsolation",
    "NonisolatedUnsafe",
    "Sendable",
    "SendableClosureCaptures",
    "SendableConformance",
    "SendableConversion",
    "StrictConcurrency",
    "TaskIsolation",
}
CONCURRENCY_MESSAGE_MARKERS = (
    "actor-isolated",
    "asynchronous contexts",
    "async-safe",
    "capture semantics",
    "concurrent",
    "concurrency",
    "data race",
    "explicit use of 'self'",
    "main actor",
    "non-sendable",
    "nonisolated",
    "sendable",
)


def diagnostic_kind(message: str) -> str:
    """Return a semantic kind shared by Xcode releases with/without IDs."""
    match = DIAGNOSTIC_RE.search(message)
    if match:
        # Preserve a present ID so a genuinely new diagnostic kind still fails.
        # Xcode 26 omits IDs; the message fallback below supplies the same
        # semantic kind for those diagnostics.
        return match.group("kind")
    lowered = message.lower()
    if "instance method 'lock'" in lowered:
        return "AsyncLock"
    if "instance method 'unlock'" in lowered:
        return "AsyncUnlock"
    if "conformance" in lowered and (
        "actor-isolated" in lowered or "data race" in lowered
    ):
        return "ConformanceIsolation"
    if "call to" in lowered and "actor-isolated" in lowered:
        return "ActorIsolatedCall"
    if "main actor" in lowered:
        return "MainActorIsolation"
    if "nonisolated(unsafe)" in lowered:
        return "NonisolatedUnsafe"
    if "capture semantics" in lowered or "explicit use of 'self'" in lowered:
        return "ExplicitSelfCapture"
    if "converting non-sendable" in lowered or "sendable function value" in lowered:
        return "SendableConversion"
    if "concurrently-executing" in lowered or (
        "capture" in lowered and "sendable" in lowered
    ):
        return "SendableClosureCaptures"
    return "SwiftConcurrency"


def is_concurrency_warning(message: str, kind: str) -> bool:
    if kind in CONCURRENCY_KINDS:
        return True
    lowered = message.lower()
    return any(marker in lowered for marker in CONCURRENCY_MESSAGE_MARKERS)


def normalize_source_path(value: str) -> str | None:
    """Return a project-relative path, or None for dependencies/other files."""
    value = value.replace("\\", "/")
    if not value.startswith("/"):
        relative = value[2:] if value.startswith("./") else value
        if relative.startswith(("Sources/", "Tests/")):
            return relative
        return None

    # A log can come from a worktree whose absolute path is not this checkout.
    # Recognize the project source roots after that checkout prefix, while
    # excluding Swift package and derived-data copies.
    for marker in reversed(list(SOURCE_MARKER_RE.finditer(value))):
        prefix = value[: marker.start()].lower()
        if not any(
            excluded in prefix
            for excluded in ("/sourcepackages/", "/.build/", "/deriveddata")
        ):
            return value[marker.start() + 1 :]

    try:
        relative = Path(value).resolve().relative_to(ROOT)
    except (OSError, ValueError):
        return None
    if relative.parts and relative.parts[0] in {"Sources", "Tests"}:
        return relative.as_posix()
    return None


def normalize_log_line(raw_line: str) -> str:
    """Remove GitHub Actions timestamps/ANSI styling from downloaded logs."""
    return GITHUB_TIMESTAMP_RE.sub("", ANSI_RE.sub("", raw_line))


def parse_warnings(text: str) -> list[dict[str, Any]]:
    """Extract unique, repository-owned concurrency warnings from build output."""
    findings: dict[tuple[Any, ...], dict[str, Any]] = {}
    for raw_line in text.splitlines():
        # Xcode's secondary caret diagnostic starts with whitespace and '|',
        # so it cannot match this anchored source-line expression.
        match = WARNING_RE.match(normalize_log_line(raw_line))
        if not match:
            continue
        file = normalize_source_path(match.group("file"))
        if file is None:
            continue
        raw_message = match.group("message")
        kind = diagnostic_kind(raw_message)
        if not is_concurrency_warning(raw_message, kind):
            continue
        # Xcode 27 includes diagnostic IDs that Xcode 26 omits. Compare the
        # semantic diagnostic rather than making CI depend on that formatting.
        message = DIAGNOSTIC_SUFFIX_RE.sub("", raw_message).rstrip()
        finding = {
            "file": file,
            "line": int(match.group("line")),
            "column": int(match.group("column")),
            "kind": kind,
            "message": message,
        }
        findings[finding_key(finding)] = finding
    return sorted(
        findings.values(),
        key=lambda finding: (
            finding["file"],
            finding["line"],
            finding["column"],
            finding["kind"],
            finding["message"],
        ),
    )


def finding_key(finding: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(finding[key] for key in BASELINE_KEYS)


def load_baseline(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise ValueError(f"baseline does not exist: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, list):
        raise ValueError(f"{path} must contain a JSON list")
    seen: set[tuple[Any, ...]] = set()
    for finding in value:
        if not isinstance(finding, dict) or any(key not in finding for key in BASELINE_KEYS):
            raise ValueError(f"{path} contains an invalid baseline entry")
        if not isinstance(finding["file"], str) or not finding["file"]:
            raise ValueError(f"{path} contains an invalid source path")
        if not isinstance(finding["line"], int) or finding["line"] < 1:
            raise ValueError(f"{path} contains an invalid line number")
        if not isinstance(finding["column"], int) or finding["column"] < 1:
            raise ValueError(f"{path} contains an invalid column number")
        if not isinstance(finding["kind"], str) or not finding["kind"]:
            raise ValueError(f"{path} contains an invalid diagnostic kind")
        if not isinstance(finding["message"], str):
            raise ValueError(f"{path} contains an invalid diagnostic message")
        key = finding_key(finding)
        if key in seen:
            raise ValueError(f"{path} contains a duplicate baseline entry")
        seen.add(key)
    return value


def write_baseline(path: Path, findings: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")


def format_finding(finding: dict[str, Any]) -> str:
    return (
        f"{finding['file']}:{finding['line']}:{finding['column']}: "
        f"[{finding['kind']}] {finding['message']}"
    )


def compare(
    current: list[dict[str, Any]], baseline: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    baseline_keys = {finding_key(finding) for finding in baseline}
    current_keys = {finding_key(finding) for finding in current}
    new = [finding for finding in current if finding_key(finding) not in baseline_keys]
    stale = [finding for finding in baseline if finding_key(finding) not in current_keys]
    return new, stale


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "capture"):
        subparser = commands.add_parser(command)
        subparser.add_argument(
            "--log",
            required=True,
            action="append",
            help="xcodebuild text log; repeat to combine Xcode inventories",
        )
        if command == "check":
            subparser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
            subparser.add_argument(
                "--fail-stale",
                action="store_true",
                help="fail when baseline entries are absent from the current log",
            )
        else:
            subparser.add_argument("--output", type=Path, default=DEFAULT_BASELINE)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        current_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
        for log in args.log:
            for finding in parse_warnings(Path(log).read_text(encoding="utf-8")):
                current_by_key[finding_key(finding)] = finding
        current = [current_by_key[key] for key in sorted(current_by_key)]
        if args.command == "capture":
            write_baseline(args.output, current)
            print(f"swift-concurrency: wrote {len(current)} baseline entries to {args.output}")
            return 0
        baseline = load_baseline(args.baseline)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    new, stale = compare(current, baseline)
    for finding in new:
        print(f"new Swift concurrency warning: {format_finding(finding)}", file=sys.stderr)
    for finding in stale:
        print(f"stale Swift concurrency baseline entry: {format_finding(finding)}", file=sys.stderr)
    print(
        f"swift-concurrency: {len(current)} current, {len(current) - len(new)} baselined, "
        f"{len(new)} new, {len(stale)} stale"
    )
    if new or (args.fail_stale and stale):
        print(
            "review and deliberately update the baseline with 'capture' after fixing warnings",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
