#!/usr/bin/env python3
"""Convert an xcodebuild log into SwiftLint compilation-database entries.

Xcode 26 can put source lists in @response files, and a scheme build can compile
the same file into more than one module. SwiftLint's log parser handles neither
situation reliably: it can skip files or choose the extension's compiler
arguments for an app file. This converter expands response files and emits one
entry per source file, preferring the app target for shared app/extension files.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path


COMPILE_MARKER = "builtin-Swift-Compilation --"
SWIFTC_MARKER = "swiftc "
MODULE_RE = re.compile(r"(?:^|\s)-module-name\s+(\S+)")
SOURCE_ROOTS = ("Sources", "Tests")
MODULE_PRIORITY = {
    "ColumbaApp": 0,
    "ColumbaAppTests": 1,
    "ColumbaNetworkExtension": 2,
}


def expand_response_files(arguments: list[str], root: Path, stack: tuple[Path, ...] = ()) -> list[str]:
    expanded: list[str] = []
    for argument in arguments:
        if not argument.startswith("@"):
            expanded.append(argument)
            continue
        response = Path(argument[1:])
        if not response.is_absolute():
            response = root / response
        response = response.resolve()
        if response in stack:
            raise ValueError(f"recursive compiler response file: {response}")
        try:
            contents = response.read_text(encoding="utf-8")
        except OSError as error:
            raise ValueError(f"cannot read compiler response file {response}: {error}") from error
        nested = shlex.split(contents, comments=False, posix=True)
        expanded.extend(expand_response_files(nested, response.parent, stack + (response,)))
    return expanded


def repo_source_path(value: str, root: Path) -> str | None:
    if not value.endswith(".swift"):
        return None
    path = Path(value)
    candidates = [path if path.is_absolute() else root / path]
    # A saved log may come from another checkout. Remap its repository source
    # paths when the corresponding file exists in this checkout.
    for marker in ("/Sources/", "/Tests/"):
        if marker in value:
            candidates.append(root / marker.strip("/") / value.split(marker, 1)[1])
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            relative = resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if relative.parts and relative.parts[0] in SOURCE_ROOTS and resolved.exists():
            return str(resolved)
    return None


def parse_invocation(line: str, root: Path) -> tuple[str, list[str]] | None:
    if COMPILE_MARKER not in line or SWIFTC_MARKER not in line:
        return None
    start = line.index(SWIFTC_MARKER) + len(SWIFTC_MARKER)
    try:
        arguments = shlex.split(line[start:], comments=False, posix=True)
    except ValueError as error:
        raise ValueError(f"cannot parse compiler invocation: {error}") from error
    match = MODULE_RE.search(line[start:])
    if not match:
        return None
    arguments = expand_response_files(arguments, root)
    return match.group(1), arguments


def convert(log_path: Path, root: Path) -> tuple[list[dict[str, object]], int]:
    lines = log_path.read_text(encoding="utf-8").splitlines()
    candidates = [line for line in lines if COMPILE_MARKER in line and SWIFTC_MARKER in line]
    if not candidates:
        raise ValueError(f"no Swift compilation invocations found in {log_path}")

    # Keep the actual compilation invocation for each module. Driver and
    # requirements lines describe the same module and would only add duplicate
    # SourceKit contexts.
    invocations: dict[str, list[str]] = {}
    for line in candidates:
        parsed = parse_invocation(line, root)
        if parsed is not None:
            module, arguments = parsed
            invocations.setdefault(module, arguments)
    if not invocations:
        raise ValueError(f"no usable Swift module invocations found in {log_path}")

    ordered_modules = sorted(
        invocations,
        key=lambda module: (MODULE_PRIORITY.get(module, 3), module),
    )
    entries: list[dict[str, object]] = []
    claimed: set[str] = set()
    for module in ordered_modules:
        normalized_arguments: list[str] = []
        module_files: list[str] = []
        for argument in invocations[module]:
            source = repo_source_path(argument, root)
            if source is None:
                normalized_arguments.append(argument)
            else:
                normalized_arguments.append(source)
                module_files.append(source)
        for source in dict.fromkeys(module_files):
            if source in claimed:
                continue
            claimed.add(source)
            entries.append({"file": source, "arguments": normalized_arguments})

    if not entries:
        raise ValueError(f"no repository Swift sources found in {log_path}")
    if not any(
        Path(entry["file"]).is_relative_to(root / "Tests" / "ColumbaAppTests")
        for entry in entries
    ):
        raise ValueError("missing hosted test sources, capture a clean xcodebuild build-for-testing log")
    return entries, len(ordered_modules)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        entries, module_count = convert(args.log, root)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(entries), encoding="utf-8")
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"wrote {len(entries)} SwiftLint compilation entries from {module_count} modules", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
