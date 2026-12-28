#!/usr/bin/env python3
"""Run targeted Python, shell, workflow, and Columba lint checks with baselines.

Columba baseline entries use the existing file, rule, normalized offending
expression, and occurrence schema. Other tools retain location-based identities.
A finding is not suppressed merely because another finding has the same rule in
the same file.
Use --write-baseline only when intentionally reviewing and recording new
findings; normal lint runs fail for new findings and stale baseline entries.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

try:
    from .columba_lint import columba_findings
except ImportError:  # Direct execution: python3 support/lint.py
    from columba_lint import columba_findings

ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = ROOT / "support" / "lint-baselines"
PYTHON_PATHS = ("app", "engine", "tests", "Tests/static", "support")
SHELL_DIRECTORIES = ("support", "ci_scripts")
BASELINE_KEYS = ("file", "rule", "expression", "occurrence")
LOCATION_BASELINE_KEYS = ("file", "line", "column", "rule", "message")


def relative_path(value):
    path = Path(value)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(ROOT)
        except ValueError:
            pass
    return path.as_posix()


def make_finding(file, line, column, rule, message):
    return {
        "file": relative_path(file),
        "line": int(line),
        "column": int(column),
        "rule": str(rule),
        "message": str(message),
    }


def normalized_expression(value):
    return " ".join(str(value).split())


def finding_expression(finding, root):
    if finding.get("expression"):
        return normalized_expression(finding["expression"])
    path = Path(finding["file"])
    if not path.is_absolute():
        path = root / path
    lines = path.read_text(encoding="utf-8").splitlines()
    line = int(finding["line"])
    if not 1 <= line <= len(lines):
        raise ValueError(f"{finding['file']}:{line}: finding location is outside the file")
    expression = normalized_expression(lines[line - 1])
    return expression or normalized_expression(finding["message"])


def fingerprint_findings(findings, root=ROOT):
    """Give Columba findings stable identities despite location drift."""
    ordered = sorted(
        findings,
        key=lambda item: (
            item["file"], item["line"], item["column"], item["rule"], item["message"]
        ),
    )
    occurrences = {}
    result = []
    for finding in ordered:
        expression = finding_expression(finding, root)
        base = (finding["file"], finding["rule"], expression)
        occurrence = occurrences.get(base, 0) + 1
        occurrences[base] = occurrence
        row = dict(finding)
        row.update(expression=expression, occurrence=occurrence)
        result.append(row)
    return result


def baseline_keys_for_tool(tool):
    return BASELINE_KEYS if tool == "columba" else LOCATION_BASELINE_KEYS


def finding_key(finding, keys=BASELINE_KEYS):
    return tuple(finding[key] for key in keys)


def load_baseline(tool):
    path = BASELINE_DIR / f"{tool}.json"
    if not path.exists():
        return []
    findings = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(findings, list):
        raise ValueError(f"{path} must contain a JSON list")
    keys = baseline_keys_for_tool(tool)
    for finding in findings:
        if not isinstance(finding, dict) or any(key not in finding for key in keys):
            raise ValueError(f"{path} contains an invalid baseline entry")
    return findings


def write_baseline(tool, findings):
    rows = findings
    if tool == "columba":
        keys = baseline_keys_for_tool(tool)
        rows = [{key: finding[key] for key in keys} for finding in findings]
        rows.sort(key=lambda finding: finding_key(finding, keys))
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    path = BASELINE_DIR / f"{tool}.json"
    path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


def run_json(command):
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run {command[0]}: {exc}") from exc
    if result.returncode not in (0, 1):
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise RuntimeError(f"{command[0]} exited with status {result.returncode}")
    if result.stderr:
        sys.stderr.write(result.stderr)
    try:
        findings = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        sys.stderr.write(result.stdout)
        raise RuntimeError(f"{command[0]} did not produce JSON: {exc}") from exc
    if not isinstance(findings, list):
        raise RuntimeError(f"{command[0]} produced an unexpected JSON value")
    return findings


def python_files():
    """Select Python files without case-aliased directory traversal."""
    # On a case-insensitive filesystem, the `tests` directory argument can
    # resolve to `Tests` and recursively lint interop tests. Git's pathspecs
    # preserve the intended tracked paths instead of following that alias.
    try:
        result = subprocess.run(
            [
                "git", "ls-files", "-z", "--cached", "--others",
                "--exclude-standard", "--", *PYTHON_PATHS,
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run git ls-files: {exc}") from exc
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise RuntimeError("git ls-files failed while selecting Python files")
    return [path for path in result.stdout.split("\0") if path.endswith(".py")]


def ruff_findings(ruff):
    files = python_files()
    if not files:
        raise RuntimeError("no Python files selected for Ruff")
    raw = run_json([ruff, "check", *files, "--output-format=json"])
    return [
        make_finding(
            item["filename"],
            item["location"]["row"],
            item["location"]["column"],
            item.get("code") or "E999",
            item["message"],
        )
        for item in raw
    ]


def shell_scripts():
    return [
        path.relative_to(ROOT).as_posix()
        for directory in SHELL_DIRECTORIES
        for path in sorted((ROOT / directory).glob("*.sh"))
    ]


def shellcheck_findings(shellcheck):
    raw = run_json([shellcheck, "--format=json", *shell_scripts()])
    return [
        make_finding(
            item["file"],
            item["line"],
            item["column"],
            f"SC{item['code']}",
            item["message"],
        )
        for item in raw
    ]


def actionlint_findings(actionlint, shellcheck):
    workflows = [
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    ]
    raw = run_json(
        [
            actionlint,
            "-shellcheck",
            shellcheck,
            "-format",
            "{{json .}}",
            *workflows,
        ]
    )
    return [
        make_finding(
            item.get("filepath") or item.get("file"),
            item["line"],
            item["column"],
            item.get("kind") or "unknown",
            item["message"],
        )
        for item in raw
    ]


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ruff", default="ruff")
    parser.add_argument("--shellcheck", default="shellcheck")
    parser.add_argument("--actionlint", default="actionlint")
    parser.add_argument(
        "--columba-only",
        action="store_true",
        help="run only the Columba-specific correctness checks",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="review and replace the selected JSON baselines with current findings",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    try:
        if args.columba_only:
            current = {"columba": fingerprint_findings(columba_findings())}
        else:
            current = {
                "ruff": ruff_findings(args.ruff),
                "shellcheck": shellcheck_findings(args.shellcheck),
                "actionlint": actionlint_findings(args.actionlint, args.shellcheck),
            }
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.write_baseline:
        for tool, findings in current.items():
            write_baseline(tool, findings)
            print(f"{tool}: wrote {len(findings)} baseline entries")
        return 0

    failed = False
    for tool, findings in current.items():
        try:
            baseline = load_baseline(tool)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"error: could not read {tool} baseline: {exc}", file=sys.stderr)
            failed = True
            continue
        keys = baseline_keys_for_tool(tool)
        baseline_key_values = {finding_key(finding, keys) for finding in baseline}
        current_key_values = {finding_key(finding, keys) for finding in findings}
        new_findings = [finding for finding in findings if finding_key(finding, keys) not in baseline_key_values]
        stale_entries = [finding for finding in baseline if finding_key(finding, keys) not in current_key_values]
        for finding in new_findings:
            print(
                f"{finding['file']}:{finding['line']}:{finding['column']}: "
                f"{finding['rule']}: {finding['message']}",
                file=sys.stderr,
            )
        for finding in stale_entries:
            if tool == "columba":
                print(
                    f"stale {tool} baseline: {finding['file']}: {finding['rule']}: "
                    f"{finding['expression']} (occurrence {finding['occurrence']})",
                    file=sys.stderr,
                )
            else:
                print(
                    f"stale {tool} baseline: {finding['file']}:{finding['line']}:"
                    f"{finding['column']}: {finding['rule']}",
                    file=sys.stderr,
                )
        print(
            f"{tool}: {len(findings)} finding(s), "
            f"{len(findings) - len(new_findings)} baselined, {len(new_findings)} new"
        )
        if new_findings or stale_entries:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
