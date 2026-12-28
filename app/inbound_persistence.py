"""Durable cross-process inbox persistence for the Python node bridge.

The Network Extension appends events to a shared SQLite store while the app is
suspended.  This module owns that store, its bounded replay/acknowledgement
protocol, announce coalescing, and the corresponding drain notifications.  The
bridge supplies logging and Darwin notification callbacks so this module remains
importable by host-side tests without initializing iOS or RNS.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Callable


EVENTS_NOTIFICATION = "network.columba.events"


class InboxStore:
    """Own the durable NE-to-app event log.

    ``set_path`` selects the per-identity database and rebinds on identity
    switches. ``publish``/``queue_announce`` append events, ``drain`` returns a
    bounded non-destructive page, and ``ack`` advances the consumer cursor only
    after a successful commit.  The callbacks are the only bridge dependencies;
    all persistence behavior lives here.
    """

    def __init__(
        self,
        *,
        post: Callable[[str], None],
        log: Callable[[str, str], None],
        clock: Callable[[], float] = time.time,
        connection: sqlite3.Connection | None = None,
        path: str | None = None,
    ) -> None:
        self._post = post
        self._log = log
        self._now = clock
        self._path = path
        self._conn = connection
        self._bound_path = path if connection is not None else None
        self._lock = threading.Lock()
        self._generation = 0

        self._announce_flush_interval = 10.0
        self._announce_flush_max = 512
        self._announce_rows_max = 1024
        self._inbox_rows_max = 8192
        # Each identity has its own destination coalescing partition. Values
        # carry the generation in which the announce was buffered.
        self._announce_buf: dict[str, dict[str, tuple[int, dict]]] = {}
        self._announce_buf_lock = threading.Lock()
        self._announce_last_flush = 0.0
        self._announce_flusher_started = False

        self._ping_coalesce_s = 1.2
        self._ping_lock = threading.Lock()
        self._last_ping_ts = 0.0
        self._ping_trailing_scheduled = False

        self._batch_rows = 128
        self._batch_bytes = 256 * 1024

    @property
    def path(self) -> str | None:
        return self._path

    @property
    def connection(self) -> sqlite3.Connection | None:
        """The current connection, for host lifecycle inspection and tests."""
        return self._conn

    def set_path(self, path: str) -> None:
        """Select the shared per-identity store and switch to durable mode."""
        with self._lock:
            if self._path != path or self._bound_path != path:
                self._generation += 1
            self._path = path
            self._open()
            with self._announce_buf_lock:
                # Retained announces become eligible again when their identity
                # is active. They remain partitioned by their original path.
                buffered = self._announce_buf.get(path)
                if buffered:
                    for dest, (_, payload) in buffered.items():
                        buffered[dest] = (self._generation, payload)

    def _open(self) -> None:
        """Open/migrate the store, rebinding when the identity path changes."""
        if self._conn is not None:
            if self._path is None or self._bound_path == self._path:
                return
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
            self._bound_path = None
        if self._path is None:
            return
        try:
            conn = sqlite3.connect(self._path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS ne_inbox (
                       seq INTEGER PRIMARY KEY AUTOINCREMENT,
                       kind TEXT NOT NULL,
                       payload TEXT NOT NULL,
                       created_at REAL NOT NULL
                   )"""
            )
            conn.commit()
            self._conn = conn
            self._bound_path = self._path
        except Exception as e:  # noqa: BLE001
            self._log(f"rns_bridge: inbox open failed: {e}", "LOG_ERROR")

    def _coalesced_events_ping(self) -> None:
        """Post at most one events ping per coalescing window, with a tail post."""
        try:
            now = self._now()
            with self._ping_lock:
                elapsed = now - self._last_ping_ts
                if elapsed >= self._ping_coalesce_s:
                    self._last_ping_ts = now
                    self._ping_trailing_scheduled = False
                    self._post(EVENTS_NOTIFICATION)
                    return
                if not self._ping_trailing_scheduled:
                    self._ping_trailing_scheduled = True
                    delay = self._ping_coalesce_s - elapsed
                    threading.Thread(
                        target=self._trailing_events_ping, args=(delay,), daemon=True
                    ).start()
        except Exception as e:  # noqa: BLE001
            self._log(f"rns_bridge: ping coalesce failed (best-effort): {e}", "LOG_DEBUG")

    def _trailing_events_ping(self, delay: float) -> None:
        try:
            time.sleep(max(0.0, delay))
            with self._ping_lock:
                self._last_ping_ts = self._now()
                self._ping_trailing_scheduled = False
            self._post(EVENTS_NOTIFICATION)
        except Exception:  # noqa: BLE001
            pass

    def _post_link_events_ping(self) -> None:
        """Post link events immediately, bypassing announce coalescing."""
        try:
            with self._ping_lock:
                self._last_ping_ts = self._now()
                self._ping_trailing_scheduled = False
            self._post(EVENTS_NOTIFICATION)
        except Exception:  # noqa: BLE001
            pass

    def publish(self, kind: str, payload: dict) -> None:
        """Append one non-announce event and best-effort post its drain ping."""
        if self._path is None:
            return
        with self._lock:
            self._open()
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?, ?, ?)",
                    (kind, json.dumps(payload), float(payload.get("t") or self._now())),
                )
                self._conn.commit()
            except Exception as e:  # noqa: BLE001
                self._log(f"rns_bridge: inbox append failed: {e}", "LOG_ERROR")
                return
        if kind in ("link_state", "link_packet", "link_identified"):
            self._post_link_events_ping()
        else:
            self._coalesced_events_ping()

    def queue_announce(self, payload: dict) -> None:
        """Buffer an announce for its current identity, flushing due batches."""
        try:
            key = payload.get("dest_hash") or ""
            batch = None
            with self._lock:
                path = self._path
                if path is None:
                    return
                generation = self._generation
                with self._announce_buf_lock:
                    buffered = self._announce_buf.setdefault(path, {})
                    buffered[key] = (generation, payload)
                    due = (
                        len(buffered) >= self._announce_flush_max
                        or self._now() - self._announce_last_flush >= self._announce_flush_interval
                    )
                    if due:
                        self._announce_last_flush = self._now()
                        batch = [
                            (path, dest, entry_generation, entry_payload)
                            for dest, (entry_generation, entry_payload) in buffered.items()
                        ]
                        del self._announce_buf[path]
            if batch is None:
                self._ensure_announce_flusher()
                return
            self._append_announces(batch, path, generation)
        except Exception as e:  # noqa: BLE001
            self._log(f"rns_bridge: announce queue failed: {e}", "LOG_ERROR")

    def _ensure_announce_flusher(self) -> None:
        with self._announce_buf_lock:
            if self._announce_flusher_started:
                return
            self._announce_flusher_started = True
        threading.Thread(
            target=self._announce_flusher_loop, name="announce-flush", daemon=True
        ).start()

    def _announce_flusher_loop(self) -> None:
        while True:
            try:
                time.sleep(1.0)
                if self._announce_buf and (
                    self._now() - self._announce_last_flush >= self._announce_flush_interval
                ):
                    self.flush()
            except Exception:  # noqa: BLE001
                pass

    def flush(self) -> None:
        """Flush buffered announces belonging to the active identity."""
        with self._lock:
            path = self._path
            if path is None:
                return
            generation = self._generation
            with self._announce_buf_lock:
                buffered = self._announce_buf.get(path)
                if not buffered:
                    return
                self._announce_last_flush = self._now()
                batch = [
                    (path, dest, entry_generation, entry_payload)
                    for dest, (entry_generation, entry_payload) in buffered.items()
                ]
                del self._announce_buf[path]
        self._append_announces(batch, path, generation)

    def _append_announces(self, batch, path: str, generation: int) -> None:
        """Append a batch only while its originating database is owned."""
        if not batch:
            return
        written = False
        with self._lock:
            owned = (
                self._path == path
                and self._generation == generation
                and all(
                    entry_path == path and entry_generation == generation
                    for entry_path, _, entry_generation, _ in batch
                )
            )
            if owned:
                self._open()
                owned = self._conn is not None and self._bound_path == path
            if owned:
                try:
                    self._conn.executemany(
                        "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?, ?, ?)",
                        [
                            ("announce", json.dumps(p), float(p.get("t") or self._now()))
                            for _, _, _, p in batch
                        ],
                    )
                    self._conn.execute(
                        "DELETE FROM ne_inbox WHERE kind = 'announce' AND seq <= ("
                        " SELECT seq FROM ne_inbox WHERE kind = 'announce'"
                        " ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                        (self._announce_rows_max,),
                    )
                    self._conn.execute(
                        "DELETE FROM ne_inbox WHERE seq <= ("
                        " SELECT seq FROM ne_inbox ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                        (self._inbox_rows_max,),
                    )
                    self._conn.commit()
                    written = True
                except Exception as e:  # noqa: BLE001
                    try:
                        self._conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    self._log(f"rns_bridge: inbox append failed: {e}", "LOG_ERROR")
        if not written:
            self._retain_announces(batch)
            return
        self._coalesced_events_ping()

    def _retain_announces(self, batch) -> None:
        """Return an unowned or failed batch without replacing newer entries."""
        with self._lock:
            with self._announce_buf_lock:
                for path, dest, generation, payload in batch:
                    buffered = self._announce_buf.setdefault(path, {})
                    if dest in buffered:
                        continue
                    if self._path == path:
                        generation = self._generation
                    buffered[dest] = (generation, payload)

    def _quarantine_inbox_event(self, seq: int, reason: str) -> dict:
        """Preserve an unreadable/oversized row without loading its payload."""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ne_inbox_quarantine ("
            "seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, "
            "reason TEXT NOT NULL)"
        )
        with self._conn:
            if not self._conn.execute(
                "SELECT 1 FROM ne_inbox_quarantine WHERE seq=?", (seq,)
            ).fetchone():
                with self._conn.blobopen("ne_inbox", "payload", seq, readonly=True) as src:
                    oversized = len(src) > self._batch_bytes
                    self._conn.execute(
                        "INSERT INTO ne_inbox_quarantine(seq,kind,payload,reason) "
                        "SELECT seq,kind,?,? FROM ne_inbox WHERE seq=?",
                        ("" if oversized else src.read().decode("utf-8", "replace"), reason, seq),
                    )
                    if oversized:
                        self._conn.execute(
                            "CREATE TABLE IF NOT EXISTS ne_inbox_quarantine_chunks ("
                            "seq INTEGER, offset INTEGER, bytes BLOB NOT NULL, "
                            "PRIMARY KEY(seq, offset)) WITHOUT ROWID"
                        )
                        while chunk := src.read(64 * 1024):
                            self._conn.execute(
                                "INSERT INTO ne_inbox_quarantine_chunks VALUES(?,?,?)",
                                (seq, src.tell() - len(chunk), chunk),
                            )
        self._log(f"rns_bridge: inbox row {seq} quarantined: {reason}", "LOG_WARNING")
        return {"kind": "inbox_error", "t": 0, "seq": seq, "reason": reason}

    def drain(self) -> list[dict]:
        """Return an ordered, bounded page without advancing the cursor."""
        with self._lock:
            self._open()
            if self._conn is None:
                return []
            try:
                rows = self._conn.execute(
                    "SELECT seq FROM ne_inbox ORDER BY seq ASC LIMIT ?",
                    (self._batch_rows,),
                ).fetchall()
                out = []
                wire_bytes = 2
                for (seq,) in rows:
                    with self._conn.blobopen("ne_inbox", "payload", seq, readonly=True) as blob:
                        payload = blob.read() if len(blob) <= self._batch_bytes else None
                    if payload is None:
                        event = self._quarantine_inbox_event(seq, "payload exceeds replay byte limit")
                    else:
                        try:
                            event = json.loads(payload)
                            if not isinstance(event, dict):
                                raise ValueError("event must be an object")
                            event["seq"] = seq
                        except (ValueError, TypeError, RecursionError):
                            event = self._quarantine_inbox_event(seq, "invalid event JSON")
                    try:
                        event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                    except (ValueError, TypeError, RecursionError):
                        event = self._quarantine_inbox_event(seq, "event cannot be encoded")
                        event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                    if event_bytes + 2 > self._batch_bytes:
                        event = self._quarantine_inbox_event(seq, "encoded event exceeds replay byte limit")
                        event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                    added_bytes = event_bytes + (2 if out else 0)
                    if wire_bytes + added_bytes > self._batch_bytes:
                        break
                    out.append(event)
                    wire_bytes += added_bytes
                return out
            except Exception as e:  # noqa: BLE001
                self._log(f"rns_bridge: inbox drain failed: {e}", "LOG_ERROR")
                return []

    def ack(self, max_seq: int) -> bool:
        """Delete rows through ``max_seq`` and report whether the commit succeeded."""
        with self._lock:
            self._open()
            if self._conn is None:
                return False
            try:
                self._conn.execute("DELETE FROM ne_inbox WHERE seq <= ?", (int(max_seq),))
                self._conn.commit()
                return True
            except Exception as e:  # noqa: BLE001
                self._conn.rollback()
                self._log(f"rns_bridge: inbox ack failed: {e}", "LOG_ERROR")
                return False
