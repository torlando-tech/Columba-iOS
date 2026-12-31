"""Behavioral coverage for the durable ingress retry queue."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.ingress_retry import IngressRetryStore, RetryRecordStale


class IngressRetryStoreTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="ingress-retry-test-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.database = self.root / "lxmf-swift.db"
        self.queue = self.root / "ingress-retry.jsonl"

    def _create_database(self):
        with sqlite3.connect(self.database) as conn:
            conn.execute(
                "CREATE TABLE messages ("
                "message_id BLOB PRIMARY KEY, packed_lxmf BLOB)"
            )

    def _project(self, fields):
        """Project through a real SQLite file, failing while it is absent."""
        if not self.database.exists():
            return False
        message_id = bytes.fromhex(fields["message_id_hex"])
        packed = bytes.fromhex(fields.get("packed_hex") or "")
        with sqlite3.connect(self.database) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO messages(message_id, packed_lxmf) VALUES (?, ?)",
                (message_id, packed),
            )
        return True

    def _store(self, **kwargs):
        return IngressRetryStore(
            path=str(self.database), project=self._project, **kwargs
        )

    @staticmethod
    def _record(message_id: bytes, packed: bytes = b"wire"):
        return {
            "message_id_hex": message_id.hex(),
            "packed_hex": packed.hex(),
        }

    def _records(self):
        if not self.queue.exists():
            return []
        return [
            json.loads(line)
            for line in self.queue.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def test_failed_projection_is_retained_then_replayed_once(self):
        store = self._store()
        record = self._record(b"\x01" * 32, b"retained-wire")
        store.append(record)

        self.assertEqual(0, store.retry())
        self.assertEqual([record], self._records())

        self._create_database()
        self.assertEqual(1, store.retry())
        self.assertEqual([], self._records())
        with sqlite3.connect(self.database) as conn:
            self.assertEqual(
                (b"retained-wire",),
                conn.execute(
                    "SELECT packed_lxmf FROM messages WHERE message_id = ?",
                    (b"\x01" * 32,),
                ).fetchone(),
            )
        self.assertEqual(0, store.retry())

    def test_stale_record_is_quarantined_without_aborting_valid_retries(self):
        self._create_database()
        stale = self._record(b"\x03" * 32, b"stale-wire")
        valid = self._record(b"\x04" * 32, b"valid-wire")
        self.queue.write_text(
            json.dumps(stale) + "\n" + json.dumps(valid) + "\n", encoding="utf-8"
        )

        def project_at(fields, database_path, generation, identity_hash):
            if fields["message_id_hex"] == stale["message_id_hex"]:
                raise RetryRecordStale
            return self._project(fields)

        store = IngressRetryStore(path=str(self.database), project=self._project)
        # IngressRetryStore.retry() takes project_at per call.
        self.assertEqual(1, store.retry(project_at=project_at))
        self.assertEqual([stale], self._records())
        with sqlite3.connect(self.database) as conn:
            self.assertEqual(
                [(b"valid-wire",)],
                conn.execute(
                    "SELECT packed_lxmf FROM messages WHERE message_id = ?",
                    (b"\x04" * 32,),
                ).fetchall(),
            )
            self.assertEqual(
                0,
                conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE message_id = ?",
                    (b"\x03" * 32,),
                ).fetchone()[0],
            )

    def test_retry_merges_appends_and_deduplicates_snapshot_lines(self):
        self._create_database()
        good = self._record(b"\x02" * 32, b"good-wire")
        bad = {"message_id_hex": "not-hex", "packed_hex": "01"}
        new_bad = {"message_id_hex": "also-not-hex", "packed_hex": "02"}
        self.queue.write_text(
            json.dumps(bad) + "\n" + json.dumps(good) + "\n", encoding="utf-8"
        )
        appended = False

        def project(fields):
            nonlocal appended
            if fields.get("message_id_hex") != good["message_id_hex"]:
                return False
            if not appended:
                appended = True
                with self.queue.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(bad) + "\n")
                    handle.write(json.dumps(good) + "\n")
                    handle.write(json.dumps(new_bad) + "\n")
            return self._project(fields)

        store = IngressRetryStore(path=str(self.database), project=project)
        self.assertEqual(1, store.retry())
        self.assertTrue(appended)
        self.assertEqual([bad, new_bad], self._records())
        with sqlite3.connect(self.database) as conn:
            self.assertEqual(
                1,
                conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            )


if __name__ == "__main__":
    unittest.main()
