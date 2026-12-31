"""Run the real inbox path with a native SQLite limit in an isolated process."""
import subprocess
import sys
import unittest
from pathlib import Path


class SQLiteBudgetTests(unittest.TestCase):
    def test_oversized_inbox_under_native_heap_limit(self):
        # hard_heap_limit is process-wide and cannot be raised again.
        subprocess.run([sys.executable, "-m", "Tests.static.test_sqlite_memory_budget"],
                       cwd=Path(__file__).resolve().parents[2], check=True, timeout=30)


if __name__ == "__main__":
    import sqlite3
    from Tests.static.test_rns_bridge_inbox import InboxReplayTests
    from app.inbound_persistence import InboxStore

    fixture = InboxReplayTests()
    fixture.setUp()
    db = sqlite3.connect("", cached_statements=0)
    db.execute("PRAGMA cache_size=-256")
    db.execute("CREATE TABLE ne_inbox(seq INTEGER PRIMARY KEY, kind TEXT, payload TEXT)")
    wire = "abcdef01" * 1048576
    db.execute("INSERT INTO ne_inbox VALUES (1, 'state', ?)", (wire,))
    db.execute("""INSERT INTO ne_inbox VALUES (2, 'state', '{"kind":"state"}')""")
    db.commit()
    fixture.ns["_inbox_store"] = InboxStore(
        post=lambda name: None,
        log=lambda message, level: None,
        connection=db,
    )
    fixture.assertEqual(db.execute("PRAGMA hard_heap_limit=4194304").fetchone(), (4194304,))
    batch = fixture.drain()
    fixture.assertEqual([row["kind"] for row in batch], ["inbox_error", "state"])
    fixture.assertEqual(fixture.drain(), batch)
    fixture.assertTrue(fixture.ns["ack_inbox"](2))
    chunks = db.execute("SELECT bytes FROM ne_inbox_quarantine_chunks WHERE seq=1 ORDER BY offset")
    fixture.assertEqual(b"".join(row[0] for row in chunks), wire.encode())
    db.close()
    fixture.doCleanups()
