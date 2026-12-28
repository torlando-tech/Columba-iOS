#!/usr/bin/env python3
"""Columba-specific correctness checks with the shared lint baseline format.

The checks deliberately use small lexical scanners rather than regular
expressions over raw source. Swift comments and string literals are masked
before call/brace matching; Python checks use :mod:`ast`. The scanners are not
trying to be a Swift type checker. Rules with semantic requirements are kept
narrow:

* NE file/database rules apply to extension/host sources and to shared sources
  that are actually members of the extension target. Python NE checks are
  limited to node/inbox/wire/outbox functions in the bridge and its durable
  inbound-persistence module.
* Payload hex rules ignore hashes, identities, random IDs, and other metadata.
* Main-actor checking covers direct main-queue synchronous hops. The Xcode
  concurrency-warning gate remains responsible for compiler-detected actor
  isolation errors.
* Sensitive Swift logging is covered by the existing repo-wide
  ``test_no_message_content_in_logs`` contract, which is run by ``make lint``.
  This module adds the corresponding Python AST check.
* Duplicate persisted constants require the same normalized persisted-looking
  name and a literal value on both sides of the Python/Swift boundary. This is
  intentionally conservative; it is not a general constant-consistency pass.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent

NE_SWIFT_DIRECTORIES = (
    "Sources/ColumbaNetworkExtension",
    "Sources/RNSHost",
    "Sources/ColumbaNode",
)
NE_SHARED_DIRECTORY = "Sources/Shared"
NE_PYTHON_FILES = ("app/rns_bridge.py", "app/inbound_persistence.py", "app/ingress_retry.py")
NE_PYTHON_FUNCTION = re.compile(
    r"(?:^|_)(?:ne|inbox|wire|outbox|durable|ingress|retry|announce|drain|persist|send|receive)(?:_|$)",
    re.IGNORECASE,
)
DURABLE_PYTHON_FUNCTION = re.compile(
    r"(?:persist|write|delete|cleanup|migrate|reconcile|retry|save|commit|send)",
    re.IGNORECASE,
)
# Swift payload checks use the receiver of the conversion, not nearby JSON
# keys. Hash-like receivers and metadata properties are deliberately allowed.
SWIFT_PAYLOAD_RECEIVER = re.compile(
    r"(?:content|plaintext|messageContent|payload|rawData|frameData|attachment|"
    r"fieldsData|fields|packed|dataBuffer|data|wire|frame)$",
    re.IGNORECASE,
)
SAFE_SWIFT_RECEIVER = re.compile(
    r"(?:messageId|messageHash|sourceHash|destinationHash|destHash|identityHash|"
    r"conversationHash|sendId|signature|stamp|publicKey|privateKey|digest|raw)$",
    re.IGNORECASE,
)
PERSISTED_NAME = re.compile(
    r"(?:database|db|schema|table|grdb|outbox|inbox|wire|durable|persisted)",
    re.IGNORECASE,
)
DURABLE_SWIFT_WRITE = re.compile(
    r"\b(?:writeLocked|saveDraft|persist|commit|markSent|acknowledge)\s*(?:\(|:)|"
    r"\b(?:insert|update|delete|remove|removeItem)\s*(?:\(|:)"
)
DURABLE_SWIFT_RECEIVER = re.compile(
    r"(?:store|repo|repository|outbox|messageRepository|\bdb\b|\bconn\b|\bpool\b)",
    re.IGNORECASE,
)
NE_DIAGNOSTIC_FILES = {"ExtensionDiagLog.swift", "NEMemoryTrace.swift"}
DURABLE_FILE_WRITE_FILES = {
    "AppGroupPaths.swift", "IdentityManager.swift", "MessageStore.swift", "OutboxEntry.swift",
}
MAIN_SYNC = re.compile(
    r"\bDispatchQueue\s*\.\s*main\s*\.\s*sync\s*(?:\(|\{)|"
    r"\bdispatch_sync\s*\(\s*queue\s*:\s*\.main\b"
)
WHOLE_FILE_SWIFT = re.compile(
    r"\b(?:Data|String)\s*\(\s*contentsOf\s*:|"
    r"\breadDataToEndOfFile\s*\(|\breadToEnd\s*\("
)
LOG_LEVELS = {"log", "debug", "info", "notice", "warning", "error", "trace", "fatal", "critical", "exception"}


def _line_column(text: str, index: int) -> tuple[int, int]:
    line = text.count("\n", 0, index) + 1
    last_newline = text.rfind("\n", 0, index)
    return line, index - last_newline


def _finding(path: str, text: str, index: int, rule: str, message: str) -> dict:
    line, column = _line_column(text, index)
    return {
        "file": Path(path).as_posix(),
        "line": line,
        "column": column,
        "rule": rule,
        "message": message,
    }


def _blank(chars: list[str], start: int, end: int) -> None:
    for index in range(start, end):
        if chars[index] != "\n":
            chars[index] = " "


def _string_delimiter(text: str, index: int) -> tuple[int, bool, int, int] | None:
    """Return hashes, triple-quote flag, quote offset, and quote length."""
    cursor = index
    hashes = 0
    while cursor < len(text) and text[cursor] == "#":
        hashes += 1
        cursor += 1
    if cursor >= len(text) or text[cursor] != '"':
        return None
    triple = text.startswith('"""', cursor)
    return hashes, triple, cursor, 3 if triple else 1


def mask_swift(text: str) -> str:
    """Mask Swift comments and literals while preserving code positions.

    Block comments may nest. Ordinary, multiline, and raw strings are handled;
    raw strings do not treat backslash as an escape. The resulting text is
    suitable for delimiter and call matching.
    """
    chars = list(text)
    length = len(text)
    index = 0
    block_depth = 0
    in_line_comment = False
    in_string = False
    triple = False
    raw_hashes = 0
    while index < length:
        char = text[index]
        next_char = text[index + 1] if index + 1 < length else ""
        if in_line_comment:
            if char == "\n":
                in_line_comment = False
            else:
                chars[index] = " "
            index += 1
            continue
        if block_depth:
            if char == "/" and next_char == "*":
                _blank(chars, index, index + 2)
                block_depth += 1
                index += 2
            elif char == "*" and next_char == "/":
                _blank(chars, index, index + 2)
                block_depth -= 1
                index += 2
            else:
                if char != "\n":
                    chars[index] = " "
                index += 1
            continue
        if in_string:
            delimiter = ('"""' if triple else '"') + "#" * raw_hashes
            if text.startswith(delimiter, index):
                _blank(chars, index, index + len(delimiter))
                index += len(delimiter)
                in_string = False
                triple = False
                raw_hashes = 0
                continue
            if raw_hashes == 0 and char == "\\" and index + 1 < length:
                _blank(chars, index, index + 2)
                index += 2
                continue
            if char != "\n":
                chars[index] = " "
            index += 1
            continue
        if char == "/" and next_char == "/":
            _blank(chars, index, index + 2)
            in_line_comment = True
            index += 2
            continue
        if char == "/" and next_char == "*":
            _blank(chars, index, index + 2)
            block_depth = 1
            index += 2
            continue
        delimiter_info = _string_delimiter(text, index)
        if delimiter_info is not None:
            hashes, triple, quote_offset, quote_length = delimiter_info
            raw_hashes = hashes
            _blank(chars, index, quote_offset + quote_length)
            index = quote_offset + quote_length
            in_string = True
            continue
        index += 1
    return "".join(chars)


def swift_string_literals(text: str) -> list[tuple[int, int, str]]:
    """Return ``(start, end, raw_contents)`` for Swift string literals.

    This is intentionally a lexical pass, not an evaluator. It skips comments
    and handles nested block comments, escaped quotes, and raw strings so SQL
    and literal constants cannot be invented by comment text.
    """
    result: list[tuple[int, int, str]] = []
    length = len(text)
    index = 0
    block_depth = 0
    in_line_comment = False
    while index < length:
        char = text[index]
        next_char = text[index + 1] if index + 1 < length else ""
        if in_line_comment:
            if char == "\n":
                in_line_comment = False
            index += 1
            continue
        if block_depth:
            if char == "/" and next_char == "*":
                block_depth += 1
                index += 2
            elif char == "*" and next_char == "/":
                block_depth -= 1
                index += 2
            else:
                index += 1
            continue
        if char == "/" and next_char == "/":
            in_line_comment = True
            index += 2
            continue
        if char == "/" and next_char == "*":
            block_depth = 1
            index += 2
            continue
        delimiter_info = _string_delimiter(text, index)
        if delimiter_info is None:
            index += 1
            continue
        hashes, triple, quote_offset, quote_length = delimiter_info
        start = index
        content_start = quote_offset + quote_length
        delimiter = ('"""' if triple else '"') + "#" * hashes
        index = content_start
        while index < length:
            if text.startswith(delimiter, index):
                result.append((start, index + len(delimiter), text[content_start:index]))
                index += len(delimiter)
                break
            if hashes == 0 and text[index] == "\\" and index + 1 < length:
                index += 2
            else:
                index += 1
        else:
            result.append((start, length, text[content_start:]))
    return result


def _matching_paren(masked: str, opening: int) -> int:
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == "(":
            depth += 1
        elif masked[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _swift_calls(masked: str, pattern: str) -> list[tuple[re.Match, int, int]]:
    calls = []
    for match in re.finditer(pattern, masked):
        opening = masked.find("(", match.start(), match.end())
        if opening < 0:
            continue
        closing = _matching_paren(masked, opening)
        if closing >= 0:
            calls.append((match, opening, closing))
    return calls


def _is_ne_python_function(name: str) -> bool:
    return bool(NE_PYTHON_FUNCTION.search(name))


def _is_durable_python_function(name: str) -> bool:
    return bool(DURABLE_PYTHON_FUNCTION.search(name))


def _sql_text(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql_text(node.left) + _sql_text(node.right)
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        )
    return ""


def _unbounded_sql(sql: str) -> bool:
    if not re.search(r"\bSELECT\b", sql, re.IGNORECASE):
        return False
    if re.search(r"\bLIMIT\b", sql, re.IGNORECASE):
        return False
    normalized = " ".join(sql.split())
    if re.search(r"\bGROUP\s+BY\b", normalized, re.IGNORECASE) or re.search(
        r"\bUNION\b", normalized, re.IGNORECASE
    ):
        return True
    # Only a bare constant or an ungrouped aggregate/existence query is
    # guaranteed to return one row. A constant with FROM can return many rows.
    if re.fullmatch(
        r"SELECT\s+1(?:\s+AS\s+[A-Za-z_]\w*)?\s*;?",
        normalized,
        re.IGNORECASE,
    ):
        return False
    if re.match(
        r"SELECT\s+COUNT\s*\([^)]*\)(?:\s+AS\s+[A-Za-z_]\w*)?\s+FROM\b",
        normalized,
        re.IGNORECASE,
    ):
        return False
    if re.match(r"SELECT\s+EXISTS\s*\(", normalized, re.IGNORECASE):
        return False
    return True


def _execute_sql(call: ast.Call) -> str:
    if not isinstance(call.func, ast.Attribute) or call.func.attr != "execute" or not call.args:
        return ""
    return _sql_text(call.args[0])


def _python_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _python_function_names(
    tree: ast.AST, parents: dict[ast.AST, ast.AST] | None = None
) -> dict[ast.AST, str]:
    if parents is None:
        parents = _python_parents(tree)
    names: dict[ast.AST, str] = {}
    for node in ast.walk(tree):
        current = node
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names[node] = current.name
                break
    return names


def _python_function_scope(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.AST | None:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
    return None


def _prior_assignment(
    assignments: list[tuple[int, int, Any]], node: ast.AST
) -> Any | None:
    """Return the latest assignment before an AST node, if one exists."""
    position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
    prior = [item for item in assignments if item[:2] < position]
    if not prior:
        return None
    return max(prior, key=lambda item: item[:2])[2]


def _normalized_name(name: str) -> str:
    return name.replace("_", "").lower()


SAFE_PYTHON_NAMES = {
    _normalized_name(name)
    for name in (
        "message_id", "message_hash", "source_hash", "destination_hash", "dest_hash",
        "identity_hash", "conversation_hash", "send_id", "signature", "stamp",
        "public_key", "private_key", "urandom", "address", "message_id_hex",
        "source_hash_hex", "destination_hash_hex", "hash", "diagnostic_label",
    )
}
PAYLOAD_PYTHON_NAMES = {
    _normalized_name(name)
    for name in (
        "content", "plaintext", "message_content", "payload", "raw_data", "frame_data",
        "attachment", "fields_data", "fields", "packed", "data_buffer", "data", "raw",
        "body", "title", "wire", "frame", "view", "content_hex", "fields_hex", "packed_hex",
        "payload_hex", "title_hex", "message",
    )
}
METADATA_PYTHON_ATTRS = {
    "count", "length", "size", "isempty", "hash", "method", "timestamp", "rssi", "snr",
    "q", "id", "diagnosticlabel",
}


def _expression_has_payload(expression: ast.AST) -> bool:
    """Follow the value expression, rather than matching nearby log text."""
    if isinstance(expression, ast.Name):
        name = _normalized_name(expression.id)
        if name in SAFE_PYTHON_NAMES:
            return False
        return name in PAYLOAD_PYTHON_NAMES or (
            name.endswith("hex") and name[:-3] in PAYLOAD_PYTHON_NAMES
        )
    if isinstance(expression, ast.Attribute):
        name = _normalized_name(expression.attr)
        if name in SAFE_PYTHON_NAMES or name in METADATA_PYTHON_ATTRS:
            return False
        if name in PAYLOAD_PYTHON_NAMES:
            return True
        return _expression_has_payload(expression.value)
    if isinstance(expression, ast.Subscript):
        key = expression.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            if _normalized_name(key.value) in SAFE_PYTHON_NAMES:
                return False
        return _expression_has_payload(expression.value)
    if isinstance(expression, ast.Call):
        if isinstance(expression.func, ast.Name) and expression.func.id == "len":
            return False
        is_getattr = (
            isinstance(expression.func, ast.Name) and expression.func.id == "getattr"
        ) or (
            isinstance(expression.func, ast.Attribute) and expression.func.attr == "getattr"
        )
        if is_getattr:
            if len(expression.args) >= 2 and isinstance(expression.args[1], ast.Constant):
                key = expression.args[1].value
                if isinstance(key, str):
                    name = _normalized_name(key)
                    if name in SAFE_PYTHON_NAMES:
                        return False
                    if name in PAYLOAD_PYTHON_NAMES:
                        return True
        values = [expression.func, *expression.args, *(item.value for item in expression.keywords)]
        return any(_expression_has_payload(value) for value in values if isinstance(value, ast.AST))
    if isinstance(expression, ast.JoinedStr):
        return any(
            _expression_has_payload(value.value)
            for value in expression.values if isinstance(value, ast.FormattedValue)
        )
    return any(
        _expression_has_payload(child)
        for child in ast.iter_child_nodes(expression)
    )


def _is_metadata_expression(expression: ast.AST) -> bool:
    text = ast.unparse(expression).replace(" ", "")
    if re.search(r"\.(?:count|length|size|isEmpty)(?:\(\))?$", text):
        return True
    return bool(re.fullmatch(r"len\(.+\)", text))


def _python_log_sensitive(call: ast.Call) -> bool:
    values = list(call.args) + [keyword.value for keyword in call.keywords]
    for value in values:
        if isinstance(value, ast.JoinedStr):
            expressions = [
                item.value for item in value.values if isinstance(item, ast.FormattedValue)
            ]
        else:
            expressions = [value]
        for expression in expressions:
            if not _is_metadata_expression(expression) and _expression_has_payload(expression):
                return True
    return False


def analyze_python(path: str, text: str, *, ne: bool = False) -> list[dict]:
    """Analyze one Python source file, returning baseline-shaped findings."""
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        # Ruff owns syntax errors; do not duplicate or hide them here.
        return []
    findings: list[dict] = []
    parents = _python_parents(tree)
    function_names = _python_function_names(tree, parents)
    execute_variables: dict[
        tuple[int, str], list[tuple[int, int, str]]
    ] = {}
    size_checks: dict[
        tuple[int, str], list[tuple[int, int, ast.Compare]]
    ] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if isinstance(value, ast.Call):
                sql = _execute_sql(value)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if sql and isinstance(target, ast.Name):
                        scope_key = id(_python_function_scope(node, parents))
                        execute_variables.setdefault(
                            (scope_key, target.id), []
                        ).append((node.lineno, node.col_offset, sql))
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Compare):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(
                isinstance(comparison, ast.Call)
                and isinstance(comparison.func, ast.Name)
                and comparison.func.id == "len"
                and len(comparison.args) == 1
                for comparison in [node.value.left, *node.value.comparators]
            ):
                scope_key = id(_python_function_scope(node, parents))
                for target in targets:
                    if isinstance(target, ast.Name):
                        size_checks.setdefault(
                            (scope_key, target.id), []
                        ).append((node.lineno, node.col_offset, node.value))

    for node in ast.walk(tree):
        function_name = function_names.get(node, "")
        is_ne_function = ne and _is_ne_python_function(function_name)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            if _python_log_sensitive(node):
                findings.append(_finding(path, text, _offset_for_node(text, node), "sensitive-logging", "log call includes message/attachment content"))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attribute = node.func.attr
            receiver = ast.unparse(node.func.value)
            if attribute == "hex" and _expression_has_payload(node.func.value):
                findings.append(_finding(path, text, _offset_for_node(text, node), "payload-to-hex", "payload is converted to hex; keep payload bytes out of logs and NE staging copies"))
            if attribute in LOG_LEVELS and _python_log_sensitive(node):
                findings.append(_finding(path, text, _offset_for_node(text, node), "sensitive-logging", "log call includes message/attachment content"))
            if is_ne_function and attribute == "fetchall":
                sql = ""
                if isinstance(node.func.value, ast.Call):
                    sql = _execute_sql(node.func.value)
                elif isinstance(node.func.value, ast.Name):
                    scope_key = id(_python_function_scope(node, parents))
                    assignments = execute_variables.get(
                        (scope_key, node.func.value.id), []
                    )
                    sql = _prior_assignment(assignments, node) or ""
                if _unbounded_sql(sql):
                    findings.append(_finding(path, text, _offset_for_node(text, node), "ne-unbounded-db-read", "NE database read has no LIMIT or bounded aggregate"))
            if is_ne_function and attribute in {"read", "read_bytes", "read_text"}:
                if attribute != "read" or not node.args:
                    if re.search(r"(?:blob|src|cursor)", receiver, re.IGNORECASE):
                        if not _read_has_bound(node, receiver, parents, size_checks):
                            findings.append(_finding(path, text, _offset_for_node(text, node), "ne-unbounded-db-read", "NE SQLite blob read has no byte bound"))
                    elif attribute in {"read_bytes", "read_text"} or re.search(r"(?:\bf|file|handle|open\()", receiver):
                        findings.append(_finding(path, text, _offset_for_node(text, node), "ne-whole-file-read", "NE hot path reads a whole file; use bounded/chunked I/O"))
        if isinstance(node, ast.ExceptHandler) and any(isinstance(item, ast.Pass) for item in node.body):
            # Only durable functions are in scope; ping/transport cleanup
            # exception suppression is not silently reclassified as a write.
            if _is_durable_python_function(function_name):
                findings.append(_finding(path, text, _offset_for_node(text, node), "ignored-durable-write-error", "durable-write exception is silently ignored"))
    return _deduplicate(findings)


def _offset_for_node(text: str, node: ast.AST) -> int:
    # AST nodes provide line/column, but findings are more useful at the start
    # of the complete call. Convert the node location back to an offset.
    line = getattr(node, "lineno", 1)
    column = getattr(node, "col_offset", 0)
    lines = text.splitlines(keepends=True)
    return sum(len(item) for item in lines[: line - 1]) + column


def _length_guard(
    expression: ast.AST,
    receiver: str,
    parents: dict[ast.AST, ast.AST],
    size_checks: dict[tuple[int, str], list[tuple[int, int, ast.Compare]]],
) -> tuple[bool, bool] | None:
    """Return whether true/false branches guarantee a length upper bound."""
    if isinstance(expression, ast.UnaryOp) and isinstance(expression.op, ast.Not):
        guard = _length_guard(expression.operand, receiver, parents, size_checks)
        return (guard[1], guard[0]) if guard is not None else None
    if isinstance(expression, ast.Name):
        scope_key = id(_python_function_scope(expression, parents))
        assignments = size_checks.get((scope_key, expression.id), [])
        comparison = _prior_assignment(assignments, expression)
        if comparison is None:
            return None
        return _length_guard(comparison, receiver, parents, size_checks)
    if not isinstance(expression, ast.Compare) or len(expression.ops) != 1:
        return None
    left = expression.left
    if not (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Name)
        and left.func.id == "len"
        and len(left.args) == 1
        and ast.unparse(left.args[0]) == receiver
    ):
        return None
    if isinstance(expression.ops[0], (ast.Lt, ast.LtE, ast.Eq)):
        return (True, False)
    if isinstance(expression.ops[0], (ast.Gt, ast.GtE, ast.NotEq)):
        return (False, True)
    return None


def _read_has_bound(
    node: ast.Call,
    receiver: str,
    parents: dict[ast.AST, ast.AST],
    size_checks: dict[tuple[int, str], list[tuple[int, int, ast.Compare]]],
) -> bool:
    """Recognize only guards that bound the branch containing the read."""
    current = node
    while current in parents:
        parent = parents[current]
        if isinstance(parent, (ast.If, ast.IfExp)) and parent.test is not current:
            if isinstance(parent, ast.If):
                if current in parent.body:
                    branch = True
                elif current in parent.orelse:
                    branch = False
                else:
                    current = parent
                    continue
            elif current is parent.body:
                branch = True
            elif current is parent.orelse:
                branch = False
            else:
                current = parent
                continue
            guard = _length_guard(parent.test, receiver, parents, size_checks)
            if guard is not None and (guard[0] if branch else guard[1]):
                return True
        current = parent
    return False


def _deduplicate(findings: Iterable[dict]) -> list[dict]:
    result = []
    seen = set()
    for finding in findings:
        key = (finding["file"], finding["line"], finding["column"], finding["rule"], finding["message"])
        if key not in seen:
            seen.add(key)
            result.append(finding)
    return result


def analyze_swift(path: str, text: str, *, ne: bool = False) -> list[dict]:
    """Analyze one Swift source file using comment/string-aware scanning."""
    masked = mask_swift(text)
    strings = swift_string_literals(text)
    findings: list[dict] = []
    if ne and Path(path).name not in NE_DIAGNOSTIC_FILES:
        for match, _opening, _closing in _swift_calls(masked, WHOLE_FILE_SWIFT):
            findings.append(_finding(path, text, match.start(), "ne-whole-file-read", "NE hot path reads an entire file; use bounded/chunked I/O"))
        # A query callback can iterate an unbounded result. A WHERE clause is
        # not proof of cardinality, so only flag queries without one; fetchAll
        # is flagged even with a predicate because it materializes every row.
        for match, opening, closing in _swift_calls(masked, r"\b(?:fetchAll|fetch|query|fetchOne|scalar)\s*\("):
            method = re.search(r"[A-Za-z_]\w*", match.group(0)).group(0)
            if method in {"fetchOne", "scalar"}:
                continue
            for start, _end, raw in strings:
                if not opening < start < closing or not _unbounded_sql(raw):
                    continue
                if method == "query" and re.search(r"\bWHERE\b", raw, re.IGNORECASE):
                    continue
                findings.append(_finding(path, text, start, "ne-unbounded-db-read", "NE SQL read has no LIMIT or bounded aggregate"))
    conversion = re.compile(
        r"(?P<receiver>[A-Za-z_][A-Za-z0-9_.]*)\s*\.\s*"
        r"(?:map\s*\(\s*(?:[A-Za-z_]\w*\s*\.\s*)?hex\s*\)|(?P<property>hex|toHex)\b)"
    )
    for match in conversion.finditer(masked):
        receiver = match.group("receiver").split(".")[-1]
        if SWIFT_PAYLOAD_RECEIVER.search(receiver) and not SAFE_SWIFT_RECEIVER.search(receiver):
            findings.append(_finding(path, text, match.start(), "payload-to-hex", "payload is converted to hex; avoid payload-sized NE staging/log copies"))
    durable_path = (
        path.startswith(("Sources/Shared/", "Sources/RNSHost/", "Sources/ColumbaApp/Services/MessageStore/"))
        or Path(path).name in {"MessageRepository.swift", "CallHistoryRepository.swift", "InterfaceRepository.swift", "IdentityManager.swift"}
    ) and Path(path).name not in NE_DIAGNOSTIC_FILES
    for match in re.finditer(r"\btry\?", masked):
        if not durable_path:
            continue
        end = masked.find("\n", match.end())
        if end < 0:
            end = len(masked)
        statement = masked[match.start():end]
        explicit = re.search(r"\b(?:writeLocked|saveDraft|persist|commit|markSent|acknowledge)\s*(?:\(|:)", statement)
        general = DURABLE_SWIFT_WRITE.search(statement) and DURABLE_SWIFT_RECEIVER.search(statement)
        durable_file_remove = (
            Path(path).name in DURABLE_FILE_WRITE_FILES
            and re.search(r"\bremoveItem\s*\(", statement) is not None
        )
        if explicit or general or durable_file_remove:
            findings.append(_finding(path, text, match.start(), "ignored-durable-write-error", "durable write uses try? and silently discards its error"))
    for match in MAIN_SYNC.finditer(masked):
        findings.append(_finding(path, text, match.start(), "main-actor-blocking", "synchronous main-queue hop blocks the main actor"))
    return _deduplicate(findings)


def _normalized_constant_name(name: str) -> str:
    name = name.strip("_")
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return name.lower().replace("-", "_")


def _python_constants(text: str) -> list[tuple[str, str, object, int]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    constants = []
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Constant) or not isinstance(value.value, (str, int)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name) and PERSISTED_NAME.search(target.id):
                constants.append((_normalized_constant_name(target.id), target.id, value.value, node.lineno))
    return constants


def _swift_constants(text: str) -> list[tuple[str, str, object, int]]:
    masked = mask_swift(text)
    strings = {start: raw for start, _end, raw in swift_string_literals(text)}
    constants = []
    pattern = re.compile(
        r"\b(?:static\s+)?let\s+([A-Za-z_]\w*)\s*"
        r"(?::\s*[^=;\n]+?)?\s*="
    )
    for match in pattern.finditer(masked):
        name = match.group(1)
        if not PERSISTED_NAME.search(name):
            continue
        start = match.end()
        while start < len(text) and text[start].isspace():
            start += 1
        value: object | None = None
        if start in strings:
            value = strings[start]
        else:
            number = re.match(r"-?\d+", text[start:])
            if number:
                value = int(number.group(0))
        if value is not None:
            constants.append((_normalized_constant_name(name), name, value, text.count("\n", 0, match.start()) + 1))
    return constants


def duplicate_persisted_constant_findings(
    python_sources: Iterable[tuple[str, str]], swift_sources: Iterable[tuple[str, str]]
) -> list[dict]:
    """Find same-named literal persisted constants across the language boundary."""
    python = []
    swift = []
    for path, text in python_sources:
        python.extend((path, text, *item) for item in _python_constants(text))
    for path, text in swift_sources:
        swift.extend((path, text, *item) for item in _swift_constants(text))
    findings = []
    for python_path, _python_text, python_key, python_name, python_value, python_line in python:
        for swift_path, _swift_text, swift_key, swift_name, swift_value, swift_line in swift:
            if python_key != swift_key:
                continue
            message = (
                f"persisted constant {python_name}/{swift_name} is defined in both Python and Swift "
                f"({python_value!r} at {python_path}:{python_line}; {swift_value!r} at {swift_path}:{swift_line})"
            )
            findings.append({
                "file": python_path, "line": python_line, "column": 1,
                "rule": "duplicate-persisted-constant", "message": message,
            })
            findings.append({
                "file": swift_path, "line": swift_line, "column": 1,
                "rule": "duplicate-persisted-constant", "message": message,
            })
    return _deduplicate(findings)


def _pbx_entries(text: str) -> Iterable[tuple[str, str]]:
    # PBX entries used here have no nested dictionaries. Restricting the block
    # body to non-braces avoids accidentally consuming the next project entry.
    # Comments are single-line; crossing newlines can skip a nested settings
    # dictionary and associate the next entry with this identifier.
    pattern = re.compile(
        r"(?m)^[ \t]*([A-Za-z0-9_]+)(?:[ \t]+/\*[^\n]*?\*/)?[ \t]*=[ \t]*\{([^{}]*)\};"
    )
    for match in pattern.finditer(text):
        yield match.group(1), match.group(2)


def _array_ids(block: str, key: str) -> list[str]:
    match = re.search(r"\b" + re.escape(key) + r"\s*=\s*\((.*?)\);", block, re.DOTALL)
    if not match:
        return []
    return re.findall(r"([A-Za-z0-9_]+)(?:\s*/\*.*?\*/)?\s*,", match.group(1), re.DOTALL)


def _pbx_path(block: str) -> str | None:
    match = re.search(r"\bpath\s*=\s*(?:\"([^\"]+)\"|([^;]+));", block)
    if match:
        return (match.group(1) or match.group(2)).strip()
    match = re.search(r"\bname\s*=\s*(?:\"([^\"]+)\"|([^;]+));", block)
    return (match.group(1) or match.group(2)).strip() if match else None


def xcode_membership(project_text: str, swift_files: Iterable[str]) -> dict[str, set[str]]:
    """Map repo-relative Swift paths to native targets using pbxproj entries."""
    files = list(swift_files)
    by_name: dict[str, list[str]] = {}
    for path in files:
        by_name.setdefault(Path(path).name, []).append(path)
    file_refs: dict[str, str] = {}
    build_refs: dict[str, str] = {}
    targets: dict[str, list[str]] = {}
    phases: dict[str, str] = {}
    for identifier, block in _pbx_entries(project_text):
        if re.search(r"\bisa\s*=\s*PBXFileReference\b", block):
            path = _pbx_path(block)
            if path:
                if not path.startswith(("Sources/", "Tests/")):
                    candidates = by_name.get(Path(path).name, [])
                    if len(candidates) == 1:
                        path = candidates[0]
                file_refs[identifier] = Path(path).as_posix()
        elif re.search(r"\bisa\s*=\s*PBXBuildFile\b", block):
            match = re.search(r"\bfileRef\s*=\s*([A-Za-z0-9_]+)", block)
            if match:
                build_refs[identifier] = match.group(1)
        elif re.search(r"\bisa\s*=\s*PBXNativeTarget\b", block):
            name = re.search(r"\bname\s*=\s*(?:\"([^\"]+)\"|([^;]+));", block)
            if name:
                targets[identifier] = [(name.group(1) or name.group(2)).strip()]
        elif re.search(r"\bisa\s*=\s*PBXSourcesBuildPhase\b", block):
            phases[identifier] = block
    membership: dict[str, set[str]] = {}
    for target_id, names in targets.items():
        target_block = next((block for identifier, block in _pbx_entries(project_text) if identifier == target_id), "")
        for phase_id in _array_ids(target_block, "buildPhases"):
            phase = phases.get(phase_id, "")
            for build_id in _array_ids(phase, "files"):
                path = file_refs.get(build_refs.get(build_id, ""), "")
                if path:
                    membership.setdefault(path, set()).update(names)
    return membership


def expected_xcode_targets(path: str) -> set[str]:
    if path.startswith("Sources/ColumbaApp/"):
        return {"ColumbaApp"}
    if path.startswith("Sources/ColumbaNetworkExtension/"):
        return {"ColumbaNetworkExtension"}
    if path.startswith(("Sources/RNSHost/", "Sources/Shared/")):
        return {"ColumbaApp", "ColumbaNetworkExtension"}
    if path.startswith("Tests/ColumbaAppTests/"):
        return {"ColumbaAppTests"}
    return set()


def membership_findings(project_text: str, swift_files: Iterable[str]) -> list[dict]:
    files = list(swift_files)
    membership = xcode_membership(project_text, files)
    findings = []
    for path in files:
        expected = expected_xcode_targets(path)
        missing = expected - membership.get(path, set())
        if missing:
            message = "missing Xcode target membership: " + ", ".join(sorted(missing))
            findings.append({
                "file": path, "line": 1, "column": 1,
                "rule": "xcode-target-membership",
                "message": message,
                "expression": message,
            })
    return findings


def _is_ne_swift(path: str, membership: dict[str, set[str]]) -> bool:
    if path.startswith(NE_SWIFT_DIRECTORIES):
        return True
    if path.startswith(NE_SHARED_DIRECTORY):
        return "ColumbaNetworkExtension" in membership.get(path, set())
    return False


def columba_findings(root: Path = ROOT) -> list[dict]:
    """Run all custom checks for a checkout and return baseline-shaped rows."""
    root = Path(root)
    swift_files = sorted(
        path.relative_to(root).as_posix()
        for base in ("Sources", "Tests/ColumbaAppTests")
        for path in (root / base).rglob("*.swift")
    ) if (root / "Sources").exists() else []
    project_path = root / "Columba.xcodeproj/project.pbxproj"
    project_text = project_path.read_text(encoding="utf-8") if project_path.exists() else ""
    membership = xcode_membership(project_text, swift_files)
    findings = membership_findings(project_text, swift_files)
    swift_sources = []
    python_sources = []
    for path in swift_files:
        text = (root / path).read_text(encoding="utf-8")
        swift_sources.append((path, text))
        if not path.startswith("Tests/"):
            findings.extend(analyze_swift(path, text, ne=_is_ne_swift(path, membership)))
    for path in sorted((root / "app").rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        python_sources.append((relative, text))
        findings.extend(analyze_python(relative, text, ne=relative in NE_PYTHON_FILES))
    findings.extend(duplicate_persisted_constant_findings(python_sources, swift_sources))
    return _deduplicate(findings)


if __name__ == "__main__":
    import json
    import sys

    try:
        from .lint import fingerprint_findings, write_baseline
    except ImportError:  # Direct execution: python3 support/columba_lint.py
        from lint import fingerprint_findings, write_baseline

    rows = fingerprint_findings(columba_findings())
    if "--write-baseline" in sys.argv:
        write_baseline("columba", rows)
        print(f"columba: wrote {len(rows)} baseline entries")
    else:
        print(json.dumps(rows, indent=2))
