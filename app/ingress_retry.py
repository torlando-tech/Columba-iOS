"""Durable ingress-retry queue for inbound GRDB persistence.

The bridge supplies the GRDB projection and wire-sidecar callbacks.  This module
owns the NE-owned JSONL artifact file, bounded record reads, append-on-failure,
and the merge-aware replay that preserves deliveries appended during a retry.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
import threading
from typing import Any, Callable


# Above the normal 128 KiB inline hex maximum, with room for metadata.
# A failed conversion must never fall back to an unbounded read on retry.
RETRY_LINE_LIMIT = 512 * 1024


class RetryOwnershipChanged(Exception):
    """The retry pass no longer owns the captured identity/database.

    Raised only for a live ownership transition (the store path or
    generation changed while the pass was running).  The whole pass must
    abort so no record is projected into a store the pass no longer owns.
    """


class RetryRecordStale(Exception):
    """One retained record's durable ownership no longer matches.

    Unlike :class:`RetryOwnershipChanged`, this is per-record: the record
    is quarantined (retained in the queue) and the pass continues with
    the remaining records.
    """


def retry_line(src):
    line = src.readline(RETRY_LINE_LIMIT + 1)
    if len(line) > RETRY_LINE_LIMIT:
        raise ValueError("oversized ingress retry record needs migration")
    return line


def retry_lines(src):
    while line := retry_line(src):
        yield line


def _ignore(fields: dict) -> None:
    pass


def _ignore_log(text: str, level: str) -> None:
    pass


class IngressRetryStore:
    """Own durable ingress artifacts and replay them idempotently.

    ``project`` receives one decoded artifact and returns whether its GRDB
    projection committed.  ``on_projected`` receives only small sidecar
    descriptors after the queue rewrite commits.  ``on_append_error`` receives
    the original fields when retention cannot be completed.  These callbacks
    keep GRDB and wire ownership in the bridge without making the queue depend
    on RNS or iOS.

    The queue lock is exposed for the bridge's startup wire-GC reconciliation;
    callers must not hold it while calling :meth:`append` or :meth:`retry`.
    """

    def __init__(
        self,
        *,
        path: str | None = None,
        project: Callable[[dict], bool],
        on_projected: Callable[[dict], None] | None = None,
        on_append_error: Callable[[dict], None] | None = None,
        log: Callable[[str, str], None] | None = None,
    ) -> None:
        self._store_path = path
        self._project = project
        self._on_projected = on_projected or _ignore
        self._on_append_error = on_append_error or _ignore
        self._log = log or _ignore_log
        self._lock = threading.Lock()
        self._retrying = False
        self._generation = 0

    @staticmethod
    def _queue_path(store_path: str | None) -> str | None:
        if store_path is None:
            return None
        try:
            directory = os.path.dirname(store_path)
            if not directory:
                return None
            return os.path.join(directory, "ingress-retry.jsonl")
        except Exception:  # noqa: BLE001
            return None

    @property
    def path(self) -> str | None:
        """The durable JSONL queue next to the configured GRDB store."""
        return self._queue_path(self._store_path)

    @property
    def lock(self) -> threading.Lock:
        """The queue lock shared with bridge-side sidecar reconciliation."""
        return self._lock

    @property
    def retrying(self) -> bool:
        """Whether this store is currently projecting a retry snapshot."""
        return self._retrying

    def set_path(self, path: str | None) -> None:
        """Select the per-identity GRDB store; ``None`` disables retention."""
        if path != self._store_path:
            self._store_path = path
            self._generation += 1

    def has_pending(self) -> bool:
        """Return whether the configured artifact file exists and is non-empty."""
        path = self.path
        if path is None:
            return False
        try:
            with self._lock:
                return os.path.isfile(path) and os.path.getsize(path) > 0
        except Exception:  # noqa: BLE001
            return False

    def append(self, fields: dict, *, database_path: str | None = None) -> None:
        """Best-effort append one artifact, never raising into delivery.

        ``database_path`` pins the append to the captured originating store
        even if the current store has since switched identities.
        """
        path = self._queue_path(database_path) if database_path is not None else self.path
        if path is None:
            self._on_append_error(fields)
            return
        try:
            with self._lock:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(fields) + "\n")
            self._log(
                f"rns_bridge: inbound retained for ingress retry id={fields['message_id_hex'][:8]}",
                "LOG_ERROR",
            )
        except Exception as e:  # noqa: BLE001
            self._on_append_error(fields)
            self._log(f"rns_bridge: ingress-retry store failed: {e}", "LOG_ERROR")

    def retry(
        self,
        *,
        database_path: str | None = None,
        generation: int | None = None,
        identity_hash: str | None = None,
        project_at: Callable[[dict, str, int, str | None], bool] | None = None,
        rewrite_guard: Callable[[str, int], Any] | None = None,
    ) -> int:
        """Project retained artifacts and return the committed count.

        The rewrite is merge-aware: records appended while projection runs are
        retained unless they are duplicates of an already-accounted snapshot
        line.  Invalid lines are dropped only when a rewrite is needed.  A
        failed rewrite leaves the original queue and its sidecars intact.
        ``database_path`` and ``generation`` capture the bridge identity for
        the whole pass; ``project_at`` and ``rewrite_guard`` enforce that
        ownership while using the bridge's database lock.
        """
        if self._retrying:
            return 0
        try:
            with self._lock:
                if database_path is None:
                    database_path = self._store_path
                if generation is None:
                    generation = self._generation
                path = self._queue_path(database_path)
                if path is None or not os.path.isfile(path):
                    return 0
                snapshot_end = os.path.getsize(path)
        except Exception as e:  # noqa: BLE001
            self._log(f"rns_bridge: ingress-retry read failed: {e}", "LOG_ERROR")
            return 0
        if snapshot_end <= 0:
            return 0

        def key(line: str) -> bytes:
            try:
                canonical = json.dumps(
                    json.loads(line), sort_keys=True, separators=(",", ":")
                )
            except Exception:  # noqa: BLE001
                canonical = line
            return hashlib.sha256(canonical.encode("utf-8")).digest()

        self._retrying = True
        try:
            projected = 0
            snapshot_keys: set[bytes] = set()
            drop_keys: set[bytes] = set()
            dropped_invalid = False
            completed: list[dict] = []
            try:
                with open(path, "rb") as src:
                    while src.tell() < snapshot_end:
                        raw = retry_line(src)
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            dropped_invalid = True
                            continue
                        line_key = key(line)
                        snapshot_keys.add(line_key)
                        try:
                            fields = json.loads(line)
                        except Exception:  # noqa: BLE001
                            dropped_invalid = True
                            drop_keys.add(line_key)
                            continue
                        try:
                            if project_at is None:
                                projected_ok = self._project(fields)
                            else:
                                projected_ok = project_at(
                                    fields, database_path, generation, identity_hash
                                )
                        except RetryRecordStale:
                            # Quarantine this record only: it stays in the
                            # queue (not in drop_keys) and the pass continues.
                            self._log(
                                f"rns_bridge: ingress-retry record quarantined "
                                f"id={fields.get('message_id_hex', '')[:8]}",
                                "LOG_ERROR",
                            )
                            continue
                        except RetryOwnershipChanged:
                            return projected
                        except Exception:  # noqa: BLE001
                            projected_ok = False
                        if projected_ok:
                            projected += 1
                            drop_keys.add(line_key)
                            # Keep only the sidecar descriptor; a full fields
                            # dict can carry a payload-sized packed_hex string.
                            if fields.get("packed_file"):
                                completed.append({"packed_file": fields.get("packed_file")})
            except Exception as e:  # noqa: BLE001
                self._log(f"rns_bridge: ingress-retry read failed: {e}", "LOG_ERROR")
                return 0
            if projected == 0 and not dropped_invalid:
                # Leave a queue whose records all remain pending untouched,
                # including any lines appended during this pass.
                return 0
            failure_path = path + ".tmp-" + os.urandom(8).hex()
            rewrite_ok = False
            try:
                guard = (
                    rewrite_guard(database_path, generation)
                    if rewrite_guard is not None
                    else nullcontext()
                )
                with self._lock, guard:
                    with open(path, "rb") as src, open(failure_path, "w", encoding="utf-8") as out_fh:
                        # Stream the snapshot again and copy only retained failures.
                        while src.tell() < snapshot_end:
                            raw = retry_line(src)
                            if not raw:
                                break
                            line = raw.decode("utf-8", errors="replace").strip()
                            if not line:
                                continue
                            if key(line) in drop_keys:
                                continue
                            out_fh.write(line + "\n")
                        # Append new lines since the snapshot, deduplicating
                        # against lines already accounted for above.
                        try:
                            with open(path, "rb") as disk_fh:
                                disk_fh.seek(snapshot_end)
                                while True:
                                    raw = retry_line(disk_fh)
                                    if not raw:
                                        break
                                    line = raw.decode("utf-8", errors="replace").strip()
                                    if not line:
                                        continue
                                    if key(line) in snapshot_keys:
                                        continue
                                    out_fh.write(line + "\n")
                        except Exception as e:  # noqa: BLE001
                            raise RuntimeError("ingress retry tail unreadable") from e
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                    # Publish the queue before deleting obsolete sidecars.  A
                    # crash mid-rewrite must not orphan a retained record.
                    os.replace(failure_path, path)
                rewrite_ok = True
            except RetryOwnershipChanged:
                return projected
            except Exception as e:  # noqa: BLE001
                self._log(f"rns_bridge: ingress-retry rewrite failed: {e}", "LOG_ERROR")
                try:
                    os.unlink(failure_path)
                except Exception:  # noqa: BLE001
                    pass
            if not rewrite_ok:
                return projected
            for fields in completed:
                self._on_projected(fields)
            return projected
        finally:
            self._retrying = False
