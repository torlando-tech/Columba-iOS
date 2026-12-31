#!/usr/bin/env python3
"""Focused tests for the Columba-specific correctness lint slice."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "support" / "columba_lint.py"
SPEC = importlib.util.spec_from_file_location("columba_lint", SCRIPT)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("could not load Columba lint rules")
LINT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LINT)


def rules(rows: list[dict]) -> set[str]:
    return {row["rule"] for row in rows}


class ColumbaLintTests(unittest.TestCase):
    def test_ne_whole_file_reads_are_scoped_and_diagnostics_are_excepted(self):
        source = "func postInboundBanner() { let raw = try? Data(contentsOf: url) }\n"
        rows = LINT.analyze_swift("Sources/RNSHost/NodeHostObservers.swift", source, ne=True)
        self.assertIn("ne-whole-file-read", rules(rows))
        self.assertNotIn(
            "ne-whole-file-read",
            rules(LINT.analyze_swift("Sources/ColumbaApp/Services/AppServices.swift", source)),
        )
        self.assertNotIn(
            "ne-whole-file-read",
            rules(LINT.analyze_swift("Sources/Shared/ExtensionDiagLog.swift", source, ne=True)),
        )

        python = (
            "def drain_inbox():\n"
            "    with open(path) as f:\n"
            "        return f.read()\n"
            "def diagnose_ios_ble_interface():\n"
            "    with open(path) as f:\n"
            "        return f.read()\n"
        )
        python_rows = LINT.analyze_python("app/rns_bridge.py", python, ne=True)
        self.assertEqual(
            [row["line"] for row in python_rows if row["rule"] == "ne-whole-file-read"],
            [3],
        )

    def test_ne_unbounded_database_reads_require_an_unbounded_result(self):
        python = (
            "def drain_inbox():\n"
            "    return conn.execute('SELECT seq FROM ne_inbox').fetchall()\n"
            "def bounded_inbox():\n"
            "    return conn.execute('SELECT seq FROM ne_inbox LIMIT ?', (10,)).fetchall()\n"
            "def aggregate_inbox():\n"
            "    return conn.execute('SELECT COUNT(*) FROM ne_inbox').fetchall()\n"
            "def retry():\n"
            "    return conn.execute('SELECT seq FROM ne_inbox').fetchall()\n"
            "def app_only_load():\n"
            "    return conn.execute('SELECT * FROM messages').fetchall()\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", python, ne=True)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
            [2, 8],
        )

        swift = (
            "func load(db: Database) throws {\n"
            "    let all = try Row.fetchAll(db, sql: \"SELECT * FROM messages\")\n"
            "    let one = try Row.fetchOne(db, sql: \"SELECT * FROM messages\")\n"
            "    try db.query(\"SELECT * FROM messages WHERE id = ?\", []) { _, _ in }\n"
            "}\n"
        )
        swift_rows = LINT.analyze_swift("Sources/ColumbaNode/Store/NodeStore.swift", swift, ne=True)
        self.assertEqual(
            [row["line"] for row in swift_rows if row["rule"] == "ne-unbounded-db-read"],
            [2],
        )

    def test_sql_constant_and_grouped_queries_are_not_assumed_bounded(self):
        source = (
            "def constant_inbox():\n"
            "    return conn.execute('SELECT 1').fetchall()\n"
            "def constant_rows_inbox():\n"
            "    return conn.execute('SELECT 1 FROM ne_inbox').fetchall()\n"
            "def grouped_count_inbox():\n"
            "    return conn.execute('SELECT COUNT(*) FROM ne_inbox GROUP BY kind').fetchall()\n"
            "def count_inbox():\n"
            "    return conn.execute('SELECT COUNT(*) FROM ne_inbox').fetchall()\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", source, ne=True)
        self.assertEqual(
            [4, 6],
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
        )

    def test_length_guarded_blob_read_is_not_unbounded(self):
        source = (
            "def drain_inbox():\n"
            "    with conn.blobopen('ne_inbox', 'payload', seq) as blob:\n"
            "        if len(blob) <= 128:\n"
            "            return blob.read()\n"
            "def drain_other_inbox():\n"
            "    with conn.blobopen('ne_inbox', 'payload', seq) as blob:\n"
            "        return blob.read()\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", source, ne=True)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
            [7],
        )

    def test_length_guard_checks_comparison_and_read_branch(self):
        source = (
            "def drain_inbox():\n"
            "    with conn.blobopen('ne_inbox', 'payload', seq) as blob:\n"
            "        if len(blob) > 128:\n"
            "            return blob.read()\n"
            "def drain_other_inbox():\n"
            "    with conn.blobopen('ne_inbox', 'payload', seq) as blob:\n"
            "        if len(blob) <= 128:\n"
            "            return None\n"
            "        else:\n"
            "            return blob.read()\n"
            "def drain_named_inbox():\n"
            "    with conn.blobopen('ne_inbox', 'payload', seq) as blob:\n"
            "        oversized = len(blob) > 128\n"
            "        if oversized:\n"
            "            return None\n"
            "        else:\n"
            "            return blob.read()\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", source, ne=True)
        self.assertEqual(
            [4, 10],
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
        )

    def test_sql_cursor_assignments_are_scoped_and_ordered(self):
        source = (
            "def drain_inbox():\n"
            "    cursor = conn.execute('SELECT seq FROM ne_inbox')\n"
            "    return cursor.fetchall()\n"
            "def bounded_inbox():\n"
            "    cursor = conn.execute('SELECT seq FROM ne_inbox LIMIT 1')\n"
            "    return cursor\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", source, ne=True)
        self.assertEqual(
            [3],
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
        )

        later = (
            "def later_inbox():\n"
            "    result = cursor.fetchall()\n"
            "    cursor = conn.execute('SELECT seq FROM ne_inbox')\n"
            "    return result\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", later, ne=True)
        self.assertEqual(
            [],
            [row["line"] for row in rows if row["rule"] == "ne-unbounded-db-read"],
        )

    def test_payload_hex_ignores_hashes_and_metadata(self):
        python = (
            "def f(message):\n"
            "    a = message.content.hex()\n"
            "    b = message_id.hex()\n"
            "    c = bytes(view).hex()\n"
            "    d = getattr(message, 'signature', b'').hex()\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", python)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "payload-to-hex"],
            [2, 4],
        )

        swift = (
            "func f() {\n"
            "    let a = fieldsData.map(Self.hex)\n"
            "    let b = sourceHash.map(Self.hex)\n"
            "    let c = raw.hex\n"
            "}\n"
        )
        rows = LINT.analyze_swift("Sources/Shared/OutboxEntry.swift", swift)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "payload-to-hex"],
            [2],
        )

    def test_ignored_durable_write_errors_are_not_generic_try_queries(self):
        swift = (
            "func remove(where keep: (OutboxEntry) -> Bool) {\n"
            "    try? writeLocked(survivors)\n"
            "    let data = try? Data(contentsOf: url)\n"
            "}\n"
        )
        rows = LINT.analyze_swift("Sources/Shared/OutboxQueue.swift", swift)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "ignored-durable-write-error"],
            [2],
        )
        temporary = "func f() { try? FileManager.default.removeItem(at: temporary) }\n"
        self.assertNotIn(
            "ignored-durable-write-error",
            rules(LINT.analyze_swift("Sources/RNSHost/NodeCommandDispatcher.swift", temporary)),
        )

        python = (
            "def _persist_ne_wire():\n"
            "    try:\n"
            "        write()\n"
            "    except Exception:\n"
            "        pass\n"
            "def _trailing_events_ping():\n"
            "    try:\n"
            "        sleep()\n"
            "    except Exception:\n"
            "        pass\n"
        )
        rows = LINT.analyze_python("app/rns_bridge.py", python)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "ignored-durable-write-error"],
            [4],
        )

    def test_direct_main_queue_sync_hops_are_blocking(self):
        source = (
            "DispatchQueue.main.sync { work() }\n"
            "dispatch_sync(queue: .main) { work() }\n"
            "DispatchQueue.main.async { work() }\n"
            "Task { @MainActor in work() }\n"
        )
        rows = LINT.analyze_swift("Sources/ColumbaApp/Services/AppServices.swift", source)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "main-actor-blocking"],
            [1, 2],
        )

    def test_duplicate_persisted_constants_require_cross_language_match(self):
        python = "_GRDB_LARGE_WIRE_THRESHOLD = 65536\n_ORDINARY_LIMIT = 10\n"
        swift = "final class Store { static let grdbLargeWireThreshold = 65536 }\n"
        rows = LINT.duplicate_persisted_constant_findings(
            [("app/rns_bridge.py", python)], [("Sources/Shared/Store.swift", swift)]
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rules(rows), {"duplicate-persisted-constant"})
        self.assertNotIn(
            "duplicate-persisted-constant",
            rules(LINT.duplicate_persisted_constant_findings(
                [("app/rns_bridge.py", "_ORDINARY_LIMIT = 10\n")],
                [("Sources/Shared/Store.swift", "static let ordinaryLimit = 10\n")],
            )),
        )

    def test_duplicate_persisted_constants_accept_typed_swift_declarations(self):
        python = (
            "_GRDB_LARGE_WIRE_THRESHOLD = 65536\n"
            '_OUTBOX_LABEL = "ready"\n'
            "_ORDINARY_LIMIT = 10\n"
        )
        swift = (
            "final class Store {\n"
            "    static let grdbLargeWireThreshold: Int = 65536\n"
            '    static let outboxLabel: String = "ready"\n'
            "    static let ordinaryLimit: Int = 10\n"
            "}\n"
        )
        rows = LINT.duplicate_persisted_constant_findings(
            [("app/rns_bridge.py", python)], [("Sources/Shared/Store.swift", swift)]
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(rules(rows), {"duplicate-persisted-constant"})
        self.assertEqual(
            [row["line"] for row in rows if row["file"].endswith(".swift")],
            [2, 3],
        )

    def test_xcode_membership_flags_only_missing_expected_targets(self):
        project = """// pbxproj fixture
A /* App */ = {
  isa = PBXNativeTarget;
  buildPhases = (P /* Sources */,);
  name = ColumbaApp;
};
P /* Sources */ = {
  isa = PBXSourcesBuildPhase;
  files = (B /* A.swift in Sources */,);
};
N /* Python.xcframework in Embed Frameworks */ = {isa = PBXBuildFile; fileRef = F; settings = {ATTRIBUTES = (CodeSignOnCopy, ); }; };
B /* A.swift in Sources */ = {isa = PBXBuildFile; fileRef = R /* A.swift */; };
R /* A.swift */ = {isa = PBXFileReference; path = Sources/ColumbaApp/A.swift; };
}
"""
        files = ["Sources/ColumbaApp/A.swift", "Sources/ColumbaApp/B.swift"]
        rows = LINT.membership_findings(project, files)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file"], "Sources/ColumbaApp/B.swift")
        self.assertIn("ColumbaApp", rows[0]["message"])

    def test_python_sensitive_logging_allows_metadata_and_hash_fields(self):
        source = (
            "def f(message, fields):\n"
            "    RNS.log(f\"content={message.content}\")\n"
            "    RNS.log(f\"length={len(message.content)}\")\n"
            "    RNS.log(f\"hash={fields['message_id_hex'][:8]}\")\n"
            "    print(message.body)\n"
        )
        rows = LINT.analyze_python("app/rnode/IOSRNodeInterface.py", source)
        self.assertEqual(
            [row["line"] for row in rows if row["rule"] == "sensitive-logging"],
            [2, 5],
        )

    def test_raw_swift_strings_cannot_fake_calls(self):
        source = 'let hint = #"Data(contentsOf: url) DispatchQueue.main.sync {}"#\n'
        self.assertEqual(LINT.analyze_swift("Sources/RNSHost/X.swift", source, ne=True), [])


if __name__ == "__main__":
    unittest.main()
