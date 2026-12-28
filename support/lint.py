#!/usr/bin/env python3
"""Run targeted Python, shell, workflow, and Columba lint checks with baselines.

Baseline entries match the file, rule, normalized offending expression, and
occurrence. Locations and messages are diagnostic only. A finding is not
suppressed merely because another finding has the same rule in the same file.
Use --write-baseline only when intentionally reviewing and recording new
findings; normal lint runs fail for new findings and stale baseline entries.
"""

import argparse
import io
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

try:
    from .columba_lint import columba_findings
except ImportError:  # Direct execution: python3 support/lint.py
    from columba_lint import columba_findings

ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = ROOT / "support" / "lint-baselines"
PYTHON_PATHS = ("app", "engine", "Tests", "support")
SHELL_DIRECTORIES = ("support", "ci_scripts")
BASELINE_KEYS = ("file", "rule", "expression", "occurrence")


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


def python_logical_expression(source, line, column):
    """Return the complete logical Python statement containing a finding."""
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        logical_lines = []
        start = None
        end = None
        for token in tokens:
            if token.type == tokenize.COMMENT:
                if start is not None:
                    end = token.end
                continue
            if token.type in {
                tokenize.ENCODING,
                tokenize.ENDMARKER,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.NL,
            }:
                continue
            if token.type == tokenize.NEWLINE:
                if start is not None:
                    logical_lines.append((start, end))
                    start = end = None
                continue
            if start is None:
                start = token.start
            end = token.end
        if start is not None:
            logical_lines.append((start, end))
    except (SyntaxError, tokenize.TokenError):
        return None

    candidates = [
        (start, end)
        for start, end in logical_lines
        if start[0] <= line <= end[0]
    ]
    if not candidates:
        return None
    start, end = min(
        candidates,
        key=lambda item: (
            item[1][0] - item[0][0],
            abs(item[0][1] - (column - 1)),
        ),
    )
    lines = source.splitlines()
    if start[0] == end[0]:
        return lines[start[0] - 1][start[1]:end[1]]
    parts = [lines[start[0] - 1][start[1]:]]
    parts.extend(lines[start[0]:end[0] - 1])
    parts.append(lines[end[0] - 1][:end[1]])
    return "\n".join(parts)


def finding_expression(finding, root, logical_python=False):
    if finding.get("expression"):
        return normalized_expression(finding["expression"])
    path = Path(finding["file"])
    if not path.is_absolute():
        path = root / path
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    line = int(finding["line"])
    if not 1 <= line <= len(lines):
        raise ValueError(f"{finding['file']}:{line}: finding location is outside the file")
    if logical_python and path.suffix == ".py":
        expression = python_logical_expression(
            source, line, int(finding.get("column", 1))
        )
        if expression:
            return normalized_expression(expression)
    expression = normalized_expression(lines[line - 1])
    return expression or normalized_expression(finding["message"])


def actionlint_expression(item, root):
    """Identify the command and ShellCheck code behind an Actionlint finding."""
    message = normalized_expression(item["message"])
    match = re.search(r"\bSC(?P<code>\d+):\w+:(?P<line>\d+):\d+:", message)
    if not match:
        return message

    path = Path(item.get("filepath") or item.get("file") or "")
    if not path.is_absolute():
        path = root / path
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return message

    run_line = int(item["line"])
    if not 1 <= run_line <= len(lines):
        return message
    if not re.search(r"\brun:\s*\|[+-]?\s*(?:#.*)?$", lines[run_line - 1]):
        return message

    # Actionlint reports the run: position and a line within the script. For
    # literal blocks, the first script line immediately follows the header.
    source_line = run_line + int(match.group("line"))
    if source_line > len(lines):
        return message
    expression = normalized_expression(lines[source_line - 1])
    if not expression:
        return message
    return f"{expression} [SC{match.group('code')}]"


def fingerprint_findings(findings, root=ROOT, logical_python=False):
    ordered = sorted(
        findings,
        key=lambda item: (
            item["file"], item["line"], item["column"], item["rule"], item["message"]
        ),
    )
    occurrences = {}
    result = []
    for finding in ordered:
        expression = finding_expression(finding, root, logical_python=logical_python)
        base = (finding["file"], finding["rule"], expression)
        occurrence = occurrences.get(base, 0) + 1
        occurrences[base] = occurrence
        row = dict(finding)
        row.update(expression=expression, occurrence=occurrence)
        result.append(row)
    return result


def finding_key(finding):
    return tuple(finding[key] for key in BASELINE_KEYS)


def load_baseline(tool):
    path = BASELINE_DIR / f"{tool}.json"
    if not path.exists():
        return []
    findings = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(findings, list):
        raise ValueError(f"{path} must contain a JSON list")
    for finding in findings:
        if not isinstance(finding, dict) or any(key not in finding for key in BASELINE_KEYS):
            raise ValueError(f"{path} contains an invalid baseline entry")
    return findings


def write_baseline(tool, findings):
    rows = [{key: finding[key] for key in BASELINE_KEYS} for finding in findings]
    rows.sort(key=finding_key)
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
    findings = []
    for item in raw:
        finding = make_finding(
            item.get("filepath") or item.get("file"),
            item["line"],
            item["column"],
            item.get("kind") or "unknown",
            item["message"],
        )
        finding["expression"] = actionlint_expression(item, ROOT)
        findings.append(finding)
    return findings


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
            current = {"columba": columba_findings()}
        else:
            current = {
                "ruff": ruff_findings(args.ruff),
                "shellcheck": shellcheck_findings(args.shellcheck),
                "actionlint": actionlint_findings(args.actionlint, args.shellcheck),
            }
        # Ruff points at the start of multiline expressions. Other tools keep
        # physical-line identities, including Columba's inline noqa comments.
        current = {
            tool: fingerprint_findings(
                findings, logical_python=(tool == "ruff")
            )
            for tool, findings in current.items()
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
        baseline_keys = {finding_key(finding) for finding in baseline}
        current_keys = {finding_key(finding) for finding in findings}
        new_findings = [finding for finding in findings if finding_key(finding) not in baseline_keys]
        stale_entries = [finding for finding in baseline if finding_key(finding) not in current_keys]
        for finding in new_findings:
            print(
                f"{finding['file']}:{finding['line']}:{finding['column']}: "
                f"{finding['rule']}: {finding['message']}",
                file=sys.stderr,
            )
        for finding in stale_entries:
            print(
                f"stale {tool} baseline: {finding['file']}: {finding['rule']}: "
                f"{finding['expression']} (occurrence {finding['occurrence']})",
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
