"""Summarize advisory SwiftLint analyzer findings without masking tool failures."""

from collections import Counter
import json
from pathlib import Path
import sys


def summarize(report: Path) -> str:
    findings = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(findings, list) or not findings:
        raise ValueError("SwiftLint failed without reporting analyzer findings")
    counts = Counter()
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("rule_id") not in (
            "unused_import", "unused_declaration"
        ):
            raise ValueError("Unexpected SwiftLint error outside the advisory rules")
        counts[finding["rule_id"]] += 1
    return "### Advisory SwiftLint findings\n\n" + "\n".join(
        f"- {count} `{rule}`" for rule, count in sorted(counts.items())
    )


if __name__ == "__main__":
    print(summarize(Path(sys.argv[1])))
