#!/usr/bin/env python3
"""Focused tests for stable lint baseline fingerprints."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from support import lint


class LintBaselineTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "sample.py"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def fingerprint(self, line, column=1, logical_python=False):
        finding = {
            "file": "sample.py",
            "line": line,
            "column": column,
            "rule": "F401",
            "message": "imported but unused",
        }
        return lint.fingerprint_findings(
            [finding], root=self.root, logical_python=logical_python
        )[0]

    def test_line_shifts_and_whitespace_do_not_change_identity(self):
        self.source.write_text("# first\n# second\nimport   unused\n", encoding="utf-8")
        before = self.fingerprint(line=3)

        self.source.write_text(
            "# first\n# second\n# third\n# fourth\nimport unused\n",
            encoding="utf-8",
        )
        after = self.fingerprint(line=5, column=3)

        self.assertEqual(lint.finding_key(before), lint.finding_key(after))
        self.assertEqual(after["expression"], "import unused")

    def test_changed_expression_changes_identity(self):
        self.source.write_text("import unused\n", encoding="utf-8")
        before = self.fingerprint(line=1)

        self.source.write_text("import used\n", encoding="utf-8")
        after = self.fingerprint(line=1)

        self.assertNotEqual(lint.finding_key(before), lint.finding_key(after))

    def test_occurrence_distinguishes_identical_expressions(self):
        self.source.write_text("import unused\nimport unused\n", encoding="utf-8")
        findings = [
            {
                "file": "sample.py",
                "line": line,
                "column": 1,
                "rule": "F401",
                "message": "imported but unused",
            }
            for line in (1, 2)
        ]

        rows = lint.fingerprint_findings(findings, root=self.root)

        self.assertEqual([row["occurrence"] for row in rows], [1, 2])
        self.assertEqual(len({lint.finding_key(row) for row in rows}), 2)

    def test_actionlint_expression_uses_command_and_shellcheck_code(self):
        workflow = self.root / ".github/workflows/tests.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(
            "jobs:\n  test:\n    steps:\n      - run: |\n"
            "          set -e\n          echo old\n",
            encoding="utf-8",
        )
        finding = {
            "filepath": ".github/workflows/tests.yml",
            "line": 4,
            "column": 9,
            "kind": "shellcheck",
            "message": "shellcheck reported issue in this script: SC2012:info:2:9: Use find instead of ls",
        }

        before = lint.actionlint_expression(finding, self.root)
        self.assertIn("echo old [SC2012]", before)

        finding["message"] = finding["message"].replace("SC2012", "SC2086")
        self.assertNotEqual(before, lint.actionlint_expression(finding, self.root))

        finding["message"] = finding["message"].replace("SC2086", "SC2012")
        workflow.write_text(
            "jobs:\n  test:\n    steps:\n      - run: |\n"
            "          set -e\n          echo new\n",
            encoding="utf-8",
        )
        self.assertNotEqual(before, lint.actionlint_expression(finding, self.root))

    def test_multiline_expression_changes_identity(self):
        self.source.write_text(
            "setattr(\n    object,\n    \"old\",\n    value,\n)\n",
            encoding="utf-8",
        )
        before = self.fingerprint(line=1, logical_python=True)

        self.source.write_text(
            "setattr(\n    object,\n    \"new\",\n    value,\n)\n",
            encoding="utf-8",
        )
        after = self.fingerprint(line=1, logical_python=True)

        self.assertNotEqual(lint.finding_key(before), lint.finding_key(after))
        self.assertIn('\"new\"', after["expression"])

    def test_columba_inline_comments_remain_part_of_identity(self):
        self.source.write_text("except Exception: # noqa: BLE001\n", encoding="utf-8")
        finding = {
            "file": "sample.py",
            "line": 1,
            "column": 1,
            "rule": "ignored-durable-write-error",
            "message": "durable-write exception is silently ignored",
        }
        row = lint.fingerprint_findings([finding], root=self.root)[0]
        self.assertEqual(row["expression"], "except Exception: # noqa: BLE001")


if __name__ == "__main__":
    unittest.main()
