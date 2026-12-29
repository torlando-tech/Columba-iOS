"""rns_bridge — Python-side glue for Columba iOS PoC.

The Swift `PythonBridge` calls these module-level functions over the C-API
(via PyImport_ImportModule + PyObject_CallObject). Callbacks from Reticulum and
LXMF run on the RNS worker threads; rather than wire C-callable function pointers
across the Swift/Python boundary, we drop events onto a thread-safe queue that
Swift drains on a timer. Single-threaded simple, no GIL juggling for callbacks.

Scope: TCPClientInterface only, opportunistic LXMF only. Announces are tracked
for all aspects in `_TRACKED_ASPECTS` (lxmf.delivery, lxmf.propagation,
lxst.telephony, nomadnetwork.node) via one per-aspect RNS announce handler each
— do NOT narrow this to lxmf.delivery: Swift relies on the emitted aspect as the
sole signal for typing peers vs relays vs audio vs sites.
"""

from __future__ import annotations

import copy
from array import array
from collections import deque
import gc
import hashlib
import json
import math
import mmap
import os
import queue
import re
import resource
import sqlite3
import threading
import time
import tracemalloc
import types
from typing import Any

if __package__:
    from . import heap_sampler
else:
    import heap_sampler

import importlib
import platform as _platform
import sys

# Redirect Python stdout/stderr to NSLog via os.write to the simulator's stderr fd,
# which Xcode captures and `simctl spawn log stream` surfaces. Without this, RNS.log()
# output goes to a logfile inside the sandbox that's awkward to tail mid-run.
class _SysLogStream:
    def __init__(self, prefix: str):
        self.prefix = prefix
        self.buf = ""
    def write(self, s: str) -> int:
        if not isinstance(s, str): s = str(s)
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            sys.__stderr__.write(f"[{self.prefix}] {line}\n")
            sys.__stderr__.flush()
        return len(s)
    def flush(self) -> None:
        if self.buf:
            sys.__stderr__.write(f"[{self.prefix}] {self.buf}\n")
            sys.__stderr__.flush()
            self.buf = ""

# Importing this module must be safe for host-side Python tests and tools.  The
# iOS stdout and platform patches, and the RNS/LXMF imports, belong to runtime
# startup rather than module import.  In particular, importing RNS on iOS can
# call platform.system(), which is not safe before the Darwin compatibility
# patch has been installed.
RNS = None
LXMF = None


def initialize_ios_runtime() -> None:
    """Install iOS process compatibility and load the network runtime.

    Swift's bridge dispatcher calls this explicitly after importing the module;
    direct Python users of ``start()`` get the same initialization there.  Keep
    this separate from import so business logic and persistence helpers can be
    exercised on Linux without UIKit or an RNS installation.
    """
    global RNS, LXMF
    if RNS is not None and LXMF is not None:
        return

    sys.stdout = _SysLogStream("py-stdout")
    # stderr is left raw so Python tracebacks remain unfiltered.

    # RNS.Interfaces.util.netinfo branches on `platform.system() == "Darwin" or
    # "BSD" in platform.system()` to pick the right sockaddr ctypes struct
    # layout. iOS' Python returns `platform.system() == "iOS"`, so netinfo
    # falls through to the Linux layout (sa_family at offset 0, 2 bytes wide)
    # and misreads every address. iOS is Darwin under the hood (sa_len at
    # byte 0, sa_family at byte 1, confirmed via raw getifaddrs probe), so the
    # Darwin path is the correct one — we just have to make netinfo take it.
    # No upstream RNS code branches on "iOS" specifically, so nothing else
    # cares about this rename.
    #
    # The replacement is UNCONDITIONAL and must never call the real
    # platform.system(): on a real device (unlike the simulator) the bundled
    # CPython's `platform.uname()` -> `ios_ver()` -> `_ios_support.get_platform_ios()`
    # raises `AttributeError: 'NoneType' object has no attribute 'decode'`
    # inside the C helper, so delegating to the original would crash the
    # import chain on every device start. It also makes the patch idempotent:
    # a failed runtime initialization leaves this lambda installed, and the NE's
    # start-retry loop re-executes the initialization - a delegating wrapper
    # would wrap itself once per retry (observed: 118-deep lambda recursion).
    _platform.system = lambda *a, **kw: "Darwin"
    RNS = importlib.import_module("RNS")
    LXMF = importlib.import_module("LXMF")


# Native hash search only. RNS owns workblock derivation, targets, validation,
# and Python job cancellation; Swift owns parallel hashing behind signed C ABI
# entry points resolved from the statically linked executable.
import ctypes

try:
    _columba_lib = ctypes.CDLL(None)
except OSError:
    _columba_lib = None


def _bind_stamp_fn(symbol: str, argtypes: list[Any], restype: Any = ctypes.c_int32):
    if _columba_lib is None:
        return None
    try:
        fn = getattr(_columba_lib, symbol)
    except AttributeError:
        return None
    fn.argtypes = argtypes
    fn.restype = restype
    return fn


# Native stamp jobs keep executable work and cancellation state in Swift. Python
# only calls signed C-ABI functions. In particular, never pass a ctypes callback
# into native code: executable callback trampolines can violate hardened iOS
# code-signing policy and terminate the process with an invalid-page error.
_stamp_job_start_fn = _bind_stamp_fn(
    "columba_stamp_job_start",
    [
        ctypes.c_char_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_int32,
        ctypes.c_int32,
    ],
    ctypes.c_uint64,
)
_stamp_job_poll_fn = _bind_stamp_fn(
    "columba_stamp_job_poll",
    [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint64)],
)
_stamp_job_cancel_fn = _bind_stamp_fn(
    "columba_stamp_job_cancel",
    [ctypes.c_uint64],
)
_stamp_job_release_fn = _bind_stamp_fn(
    "columba_stamp_job_release",
    [ctypes.c_uint64],
)
_stamp_jobs_cancel_all_fn = _bind_stamp_fn(
    "columba_stamp_jobs_cancel_all",
    [],
)
_key_stamp_job_start_fn = _bind_stamp_fn(
    "columba_key_stamp_job_start",
    [ctypes.c_char_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_int32],
    ctypes.c_uint64,
)

# NE-only offload: a link's key stamp inside the Network Extension measured
# 39.4k rounds/s (about one efficiency core) against 32.8k rounds/s per
# performance core in the app, so a cost-18 stamp took ~7s and page fetches ran
# into the 20s link timeout. The app answers over the App-Group seam; zero from
# `_host_key_stamp_job_start_fn` means no host is listening (the app is not
# running, or this process is the app itself) and the in-process kernel runs.
_host_key_stamp_job_start_fn = _bind_stamp_fn(
    "columba_host_key_stamp_job_start",
    [ctypes.c_char_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_int32],
    ctypes.c_uint64,
)
_host_key_stamp_job_poll_fn = _bind_stamp_fn(
    "columba_host_key_stamp_job_poll",
    [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint64)],
)
_host_key_stamp_job_cancel_fn = _bind_stamp_fn(
    "columba_host_key_stamp_job_cancel",
    [ctypes.c_uint64],
)
_host_key_stamp_job_release_fn = _bind_stamp_fn(
    "columba_host_key_stamp_job_release",
    [ctypes.c_uint64],
)


def _native_stamp_jobs_available() -> bool:
    return all(
        fn is not None
        for fn in (
            _stamp_job_start_fn,
            _stamp_job_poll_fn,
            _stamp_job_cancel_fn,
            _stamp_job_release_fn,
            _stamp_jobs_cancel_all_fn,
        )
    )


def _native_key_stamp_jobs_available() -> bool:
    return all(
        fn is not None
        for fn in (
            _key_stamp_job_start_fn,
            _stamp_job_poll_fn,
            _stamp_job_cancel_fn,
            _stamp_job_release_fn,
            _stamp_jobs_cancel_all_fn,
        )
    )


def _native_stamp_search(workblock, target, size, stop_check):
    """Search RNS's exact target without moving its job lifecycle into Python."""
    if size <= 0 or size > 0x7FFFFFFF or len(workblock) > 0x7FFFFFFF:
        stamp, rounds, found = RNS.Stamps._loop_hash(workblock, target, size, stop_check)
        return (stamp if found else None), rounds
    if _runtime_teardown_requested.is_set():
        return None, 0

    payload = bytes(workblock)
    target_bytes = min(target, (1 << 256) - 1).to_bytes(32, "big")
    job_id = int(_stamp_job_start_fn(payload, len(payload), target_bytes, 32, size))
    if job_id == 0:
        return None, 0

    try:
        output = ctypes.create_string_buffer(size)
        rounds = ctypes.c_uint64()
        while True:
            if _runtime_teardown_requested.is_set() or stop_check():
                _stamp_job_cancel_fn(job_id)

            status = int(_stamp_job_poll_fn(job_id, output, size, ctypes.byref(rounds)))
            if status == size:
                # Cancellation can arrive while the completed proof is polled.
                if _runtime_teardown_requested.is_set() or stop_check():
                    _stamp_job_cancel_fn(job_id)
                    return None, rounds.value
                return output.raw[:status], rounds.value
            if status < 0:
                return None, rounds.value
            if status != 0:
                RNS.log(
                    f"native stamp search: unexpected poll status {status}",
                    RNS.LOG_WARNING,
                )
                return None, rounds.value
            time.sleep(0.01)
    finally:
        _stamp_job_release_fn(job_id)


def _host_key_stamp_jobs_available() -> bool:
    return all(
        fn is not None
        for fn in (
            _host_key_stamp_job_start_fn,
            _host_key_stamp_job_poll_fn,
            _host_key_stamp_job_cancel_fn,
            _host_key_stamp_job_release_fn,
        )
    )


def _note_key_stamp_failure() -> None:
    """Record that our own key-stamp proof missed the link's deadline.

    Its own latch, not `_lock`: the search runs on an RNS link thread while
    `_lock` may be held elsewhere, and a plain Lock would deadlock there."""
    with _stamp_failure_lock:
        _state["key_stamp_failures"] = _state.get("key_stamp_failures", 0) + 1


def _native_key_search(material, target, stop_check):
    """Search RNS's exact key-stamp target without moving job state into Python."""
    if len(material) > 0x7FFFFFFF:
        keypair, rounds, _ = RNS.Stamps._loop_key(material, target, stop_check)
        return keypair, rounds
    if _runtime_teardown_requested.is_set():
        return None, 0

    payload = bytes(material)
    target_bytes = min(target, (1 << 256) - 1).to_bytes(32, "big")
    started = time.time()
    via = "local"
    job_id = 0
    if _host_key_stamp_jobs_available():
        job_id = int(_host_key_stamp_job_start_fn(payload, len(payload), target_bytes, 32))
        if job_id:
            via = "app"
    if job_id:
        poll_fn = _host_key_stamp_job_poll_fn
        cancel_fn = _host_key_stamp_job_cancel_fn
        release_fn = _host_key_stamp_job_release_fn
    else:
        poll_fn = _stamp_job_poll_fn
        cancel_fn = _stamp_job_cancel_fn
        release_fn = _stamp_job_release_fn
        job_id = int(_key_stamp_job_start_fn(payload, len(payload), target_bytes, 32))
    if job_id == 0:
        _diag_append("[STAMP-KEY] start rejected")
        _note_key_stamp_failure()
        return None, 0

    host_job = via == "app"
    try:
        output = ctypes.create_string_buffer(64)
        rounds = ctypes.c_uint64()
        while True:
            if _runtime_teardown_requested.is_set() or stop_check():
                cancel_fn(job_id)

            status = int(poll_fn(job_id, output, 64, ctypes.byref(rounds)))
            if host_job and status == -4:
                # The host stopped reporting progress: it is suspended, so its
                # search is frozen. Run here rather than waiting out the link's
                # 15s deadline; a suspended app spends no CPU on the abandoned
                # job either.
                _diag_append(
                    f"[STAMP-KEY] host stalled rounds={rounds.value}; searching in-process"
                )
                release_fn(job_id)
                via = "local-after-stall"
                job_id = int(_key_stamp_job_start_fn(payload, len(payload), target_bytes, 32))
                if job_id == 0:
                    _diag_append("[STAMP-KEY] start rejected")
                    _note_key_stamp_failure()
                    return None, 0
                poll_fn = _stamp_job_poll_fn
                cancel_fn = _stamp_job_cancel_fn
                release_fn = _stamp_job_release_fn
                host_job = False
                continue
            if status == 64:
                if _runtime_teardown_requested.is_set() or stop_check():
                    cancel_fn(job_id)
                    return None, rounds.value
                raw = output.raw[:status]
                _diag_append(
                    f"[STAMP-KEY] rounds={rounds.value} ms={int((time.time() - started) * 1000)} "
                    f"via={via} pid={os.getpid()}"
                )
                return ((raw[:32], raw[32:]), rounds.value)
            if status < 0:
                _diag_append(
                    f"[STAMP-KEY] failed status={status} rounds={rounds.value} "
                    f"ms={int((time.time() - started) * 1000)} via={via} pid={os.getpid()}"
                )
                _note_key_stamp_failure()
                return None, rounds.value
            if status != 0:
                RNS.log(
                    f"native key stamp search: unexpected poll status {status}",
                    RNS.LOG_WARNING,
                )
                return None, rounds.value
            time.sleep(0.01)
    finally:
        release_fn(job_id)


def _install_native_stamp_search() -> bool:
    """Install the RNS hash-search seam only after runtime startup."""
    if not _native_stamp_jobs_available():
        RNS.log(
            "native stamp search: required native job symbols not found; "
            "stamp generation will fail on iOS",
            RNS.LOG_ERROR,
        )
        return False
    if not hasattr(RNS.Stamps, "native_stamp_search"):
        RNS.log(
            "native stamp search: RNS.Stamps.native_stamp_search is missing",
            RNS.LOG_ERROR,
        )
        return False
    RNS.Stamps.native_stamp_search = _native_stamp_search
    RNS.log("native stamp search registered", RNS.LOG_INFO)
    if _native_key_stamp_jobs_available() and hasattr(RNS.Stamps, "native_key_search"):
        RNS.Stamps.native_key_search = _native_key_search
        RNS.log("native key stamp search registered", RNS.LOG_INFO)
    else:
        RNS.log(
            "native key stamp search: unavailable; key stamps stay on the Python loop",
            RNS.LOG_WARNING,
        )
    # RNS.log at this level never reaches diag.log, and which hook wins is the
    # one fact needed to attribute slow link stamps, so record it there too.
    _diag_append(
        "[STAMP-HOOK] hash={} key={} cpus={} pid={}".format(
            "native" if RNS.Stamps.native_stamp_search is not None else "python",
            "native" if getattr(RNS.Stamps, "native_key_search", None) is not None else "python",
            os.cpu_count(),
            os.getpid(),
        )
    )
    return True


def _uninstall_native_stamp_search() -> None:
    """Detach the hook and cancel RNS jobs before draining native work."""
    RNS.Stamps.native_stamp_search = None
    RNS.Stamps.native_key_search = None
    try:
        # RNS's cancellation state outlives the teardown event, so a search
        # paused before native start cannot escape a completed stop().
        for message_id in list(RNS.Stamps.active_jobs):
            try:
                RNS.Stamps.cancel_work(message_id)
            except Exception as e:  # noqa: BLE001
                RNS.log(f"native stamp search: RNS cancellation failed: {e}", RNS.LOG_DEBUG)
    finally:
        try:
            if _stamp_jobs_cancel_all_fn is not None:
                _stamp_jobs_cancel_all_fn()
        except Exception as e:  # noqa: BLE001
            RNS.log(f"native stamp search: cancel-all failed: {e}", RNS.LOG_DEBUG)


def _install_native_stamp_search_unless_stopping() -> bool:
    """Install only while this startup still owns the runtime lifecycle."""
    if _runtime_teardown_requested.is_set():
        return False
    installed = _install_native_stamp_search()
    # Teardown may have begun during registration while waiting for `_lock`.
    if _runtime_teardown_requested.is_set():
        _uninstall_native_stamp_search()
        return False
    return installed


# Per-stage startup timings in milliseconds, recorded by start() and read back
# by Swift via startup_timing() for the [STARTUP] ext-diag markers
# (issue #229: localize the import/GC stall on low-RAM devices).
STARTUP_TIMING: dict[str, float] = {}


def startup_timing() -> dict[str, float]:
    """Return the per-stage startup timings recorded by start()."""
    return dict(STARTUP_TIMING)

_lock = threading.Lock()
_stamp_failure_lock = threading.Lock()
_propagation_sync_cancellation_lock = threading.Condition()
_active_propagation_sync_cancellation: threading.Event | None = None
# Teardown publishes intent without waiting for `_lock`, allowing a start that
# already owns it to reject or undo process-global callback registration.
_runtime_teardown_requested = threading.Event()
_runtime_teardown_lock = threading.Lock()
_runtime_teardown_count = 0


def _begin_runtime_teardown() -> None:
    global _runtime_teardown_count
    with _runtime_teardown_lock:
        _runtime_teardown_count += 1
        _runtime_teardown_requested.set()


def _end_runtime_teardown() -> None:
    global _runtime_teardown_count
    with _runtime_teardown_lock:
        _runtime_teardown_count = max(0, _runtime_teardown_count - 1)
        if _runtime_teardown_count == 0:
            _runtime_teardown_requested.clear()


def _balanced_runtime_teardown(function):
    """Balance teardown publication even if cleanup raises unexpectedly."""
    def wrapped(*args, **kwargs):
        _begin_runtime_teardown()
        try:
            return function(*args, **kwargs)
        finally:
            _end_runtime_teardown()
    return wrapped
# Bumped on every start()/stop()/reset_identity() so the post-start delayed
# re-announce daemon thread can detect it has been superseded (by a teardown
# or a restart) and bail before announcing a dead / previous-session
# destination.
_announce_generation = 0
_events: "queue.Queue[dict]" = queue.Queue()
_state: dict[str, Any] = {
    "started": False,
    "key_stamp_failures": 0,
    "reticulum": None,
    "router": None,
    "identity": None,
    "destination": None,
    "handler": None,
    "config_dir": None,
}


def _put(kind: str, **payload: Any) -> None:
    payload["kind"] = kind
    payload["t"] = time.time()
    if _durable_mode:
        # Background hosting (NE): inbound is handled DIRECTLY at the delivery callback
        # (persisted to the shared GRDB store + banner + `newMessage` ping), so it
        # is NOT enqueued here - the app reads it from the store via
        # `NodeInboundReplay`. Every other event kind (announce / delivery /
        # state / link) is appended to the durable shared inbox + the app drains it
        # on the ping (immediately while open) or on launch / foreground (catch-up),
        # feeding the `backend.events` stream (path table, proof checkmarks, ...).
        # No poll. Best-effort: a failure must never crash the RNS/LXMF callback.
        if kind == "announce":
            # Announces are the flood: a hub mesh delivers ~1/s, and EVERY one
            # used to get its own row + WAL commit. Measured on the real bridge
            # (40 announces at 0.6/s): 12.5 kB written per announce, i.e. ~7.5
            # kB/s at that rate — over half of iOS' 12.43 kB/s disk-writes
            # budget before the extension's own storage writes are counted. On
            # device the NE wrote 2136 MB in 12 h. Buffer instead: only the
            # newest announce per destination is kept, and the buffer is flushed
            # in ONE transaction per _ANNOUNCE_FLUSH_INTERVAL.
            _queue_announce(payload)
        elif kind != "inbound":
            _publish_durable(kind, payload)
    else:
        # In-process backend (Python runtime): in-memory queue drained directly by
        # the same-process drainer. Unchanged legacy path (inbound included, since
        # the app's `handlePythonEvent` persists it in-process).
        _events.put(payload)


# ── Shared durable inbox (NE → app event bus, cross-process) ──
#
# The NE owns RNS in-process in background hosting; the app can't observe delivery directly.
# Instead of the app polling the NE over IPC, the NE durably appends each event
# to this shared App-Group SQLite store and posts a Darwin notification. The app
# drains the store in response to the ping (or on launch / foreground) and feeds
# the same `backend.events` stream the in-process path uses, so the app consumer
# (persistInboundFromPython / applyDeliveryProof) is unchanged. The store is the
# durable event log: rows persist while the app is suspended and are caught up on
# the next drain, so nothing is lost to a missed ping.
_inbox_path: str | None = None
_inbox_conn: "sqlite3.Connection | None" = None
# The path the live inbox connection is bound to. When an in-NE identity switch
# re-points `_inbox_path`, `_open_inbox` compares this to detect a stale (old
# identity's) connection and re-binds, instead of keeping the old conn and
# writing the new identity's events into the old identity's store.
_inbox_bound_path: str | None = None
_inbox_lock = threading.Lock()
# The Darwin notification name the app's ProxyRnsBackend / NotificationObserver
# observe (must match `network.columba.newMessage` in NotificationObserver.swift).
_DARWIN_NEW_MESSAGE = "network.columba.newMessage"
# Durable mode is used only for the NE in background hosting: events go to the shared inbox and
# the Darwin ping is posted. The in-process backend (Python runtime) leaves this
# off and keeps the in-memory `_events` queue.
_durable_mode = False
# Distinct ping for the non-inbound IPC drain (announce → path table → Network
# screen, delivery proofs, state, link). Kept SEPARATE from `newMessage` because
# `newMessage` is observed by ChatsViewModel to reload the Chats list - announces
# must NOT reload the Chats list (they belong to the Contacts → Network screen,
# which reads the path table via pathUpdates and never uses `newMessage`). The
# delivery callback posts `newMessage` directly only for a real inbound message.
_DARWIN_EVENTS = "network.columba.events"
# Cached CoreFoundation handle (loaded once; the NE's sandbox permits it - the
# app already uses the same mechanism).
_cf_handle: Any = None


def _set_inbox_path(path: str) -> None:
    """Point the durable inbox at `path` (the shared per-identity dir) and switch
    to durable mode. Called from start() once the config dir is known. Idempotent."""
    global _inbox_path, _inbox_conn, _durable_mode
    with _inbox_lock:
        _inbox_path = path
        _durable_mode = True
        _open_inbox()


def _open_inbox() -> None:
    """Open + migrate the inbox store (WAL for cross-process app/NE access).

    Re-binds (closes the old connection and opens the new file) when `_inbox_path`
    was re-pointed since the last open, so an in-NE identity switch (A -> B, same
    process) stops writing into the old identity's store. Called from
    `_set_inbox_path` (which re-points the path first), and from `_publish_durable`
    / `drain_inbox` (which re-open if the path was set in a prior incarnation)."""
    global _inbox_conn, _inbox_bound_path
    if _inbox_path is None:
        return
    if _inbox_conn is not None:
        if _inbox_bound_path != _inbox_path:
            # Path changed under a live connection: rebind.
            try:
                _inbox_conn.close()
            except Exception:  # noqa: BLE001
                pass
            _inbox_conn = None
            _inbox_bound_path = None
        else:
            return
    try:
        conn = sqlite3.connect(_inbox_path, check_same_thread=False)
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
        _inbox_conn = conn
        _inbox_bound_path = _inbox_path
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: inbox open failed: {e}", RNS.LOG_ERROR)


def _post_darwin(name: str) -> None:
    """Post a system-wide Darwin notification of `name`. Used for both the
    `newMessage` ping (app drains the store / inbox) and the `inboundBanner` ping
    (NE Swift posts the user banner). No-op when CoreFoundation can't be loaded.
    Never raises."""
    global _cf_handle
    try:
        if _cf_handle is None:
            _cf_handle = ctypes.CDLL(
                "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
            )
        cf = _cf_handle
        kCFStringEncodingUTF8 = 0x08000100
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFNotificationCenterGetDarwinNotifyCenter.restype = ctypes.c_void_p
        cf.CFNotificationCenterGetDarwinNotifyCenter.argtypes = []
        cf.CFNotificationCenterPostNotification.restype = None
        cf.CFNotificationCenterPostNotification.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool
        ]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        center = cf.CFNotificationCenterGetDarwinNotifyCenter()
        name_cf = cf.CFStringCreateWithCString(None, name.encode("utf-8"), kCFStringEncodingUTF8)
        try:
            cf.CFNotificationCenterPostNotification(center, name_cf, None, None, True)
        finally:
            cf.CFRelease(name_cf)
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: darwin post failed (best-effort): {e}", RNS.LOG_DEBUG)


# ── Ping coalescing (anti-flood) ─────────────────────────────────────────────
# The NE posts a `newMessage` ping on every non-inbound event (announce,
# delivery, state, link). A hub mesh floods ~1+ announce/sec, so an unthrottled
# ping means the app drains + refreshes its lists every second - a visible
# flicker (worse than the 2.5s poller this replaced). Coalesce the
# non-inbound pings to at most one per _PING_COALESCE_S using a trailing-edge
# throttle: a quiet event posts immediately; a burst settles to exactly one
# trailing post. Inbound messages are unaffected - the delivery callback posts
# its own ping directly (immediately), so a real message never waits for the
# throttle. (Announce/delivery/state events arriving ≤1.2s late is strictly
# better than the old 2.5s poller.)
_PING_COALESCE_S = 1.2
_ping_lock = threading.Lock()
_last_ping_ts = 0.0
_ping_trailing_scheduled = False


def _coalesced_events_ping() -> None:
    """Trailing-edge throttle around the `events` drain ping. At most one ping per
    _PING_COALESCE_S, and the last event in a burst is always posted (the
    trailing post). Called from `_publish_durable` for every non-inbound event
    (announce / delivery / state / link). Never raises. This posts
    `_DARWIN_EVENTS`, NOT `newMessage` - so it wakes the IPC drain (path table →
    Network screen) without reloading the Chats list."""
    global _last_ping_ts, _ping_trailing_scheduled
    try:
        now = time.time()
        with _ping_lock:
            elapsed = now - _last_ping_ts
            if elapsed >= _PING_COALESCE_S:
                # Quiet enough: post immediately.
                _last_ping_ts = now
                _ping_trailing_scheduled = False
                _post_darwin(_DARWIN_EVENTS)
                return
            if not _ping_trailing_scheduled:
                _ping_trailing_scheduled = True
                delay = _PING_COALESCE_S - elapsed
                threading.Thread(target=_trailing_events_ping, args=(delay,), daemon=True).start()
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: ping coalesce failed (best-effort): {e}", RNS.LOG_DEBUG)


def _trailing_events_ping(delay: float) -> None:
    """Fire the coalesced `events` drain ping at the trailing edge of the throttle
    window. If more events arrive after this fires, they start a new window."""
    global _last_ping_ts, _ping_trailing_scheduled
    try:
        time.sleep(max(0.0, delay))
        with _ping_lock:
            _last_ping_ts = time.time()
            _ping_trailing_scheduled = False
        _post_darwin(_DARWIN_EVENTS)
    except Exception:  # noqa: BLE001
        pass


def _post_link_events_ping() -> None:
    """Immediate drain ping for voice link events (link_state / link_packet /
    link_identified). Bypasses the trailing-edge coalesce so inbound audio frames
    are delivered with minimal latency - the 1.2s coalesce window would batch a
    whole second of voice into one drain, producing an unusable echo. Posts
    `_DARWIN_EVENTS` (NOT `newMessage`), so it wakes the IPC drain without
    reloading the Chats list. Updates `_last_ping_ts` so a coalesced announce that
    follows restarts its own window instead of firing an immediate extra ping.
    Never raises. The APP side already burst-coalesces its drains, so a stream of
    per-frame pings collapses into one in-flight drain + trailing re-drain."""
    global _last_ping_ts, _ping_trailing_scheduled
    try:
        with _ping_lock:
            _last_ping_ts = time.time()
            _ping_trailing_scheduled = False
        _post_darwin(_DARWIN_EVENTS)
    except Exception:  # noqa: BLE001
        pass


def _publish_durable(kind: str, payload: dict) -> None:
    """Append `payload` (kind + t included) to the durable inbox + post the ping.
    Best-effort; never raises (the caller is an RNS/LXMF callback thread)."""
    if _inbox_path is None:
        return
    with _inbox_lock:
        _open_inbox()
        if _inbox_conn is None:
            return
        try:
            _inbox_conn.execute(
                "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?, ?, ?)",
                (kind, json.dumps(payload), float(payload.get("t") or time.time())),
            )
            _inbox_conn.commit()
        except Exception as e:  # noqa: BLE001
            RNS.log(f"rns_bridge: inbox append failed: {e}", RNS.LOG_ERROR)
            return
    # Coalesce the drain ping: a hub mesh floods ~1 announce/sec. Posting one
    # ping per event made the app drain every second. Posts `_DARWIN_EVENTS` (not
    # `newMessage`), so it wakes the IPC drain (path table → Network screen)
    # WITHOUT reloading the Chats list. Inbound messages post their own
    # `newMessage` ping directly (immediate), so a real message never waits.
    #
    # Voice link events (link_state / link_packet / link_identified) bypass the
    # coalesce and post an IMMEDIATE ping: the 1.2s trailing-edge window would
    # batch a full second of inbound audio into one drain, producing an
    # unusable echo. The app's drain is itself burst-coalesced, so the per-frame
    # pings collapse into one in-flight drain + a trailing re-drain.
    if kind in ("link_state", "link_packet", "link_identified"):
        _post_link_events_ping()
    else:
        _coalesced_events_ping()


# ── Announce event coalescing (NE write budget) ──────────────────────────────
#
# A hub-connected leaf receives ~1 announce/s. `_publish_durable` appends one row
# with its own WAL commit per event; a suspended app then lets those rows pile up
# (20k+ over a night) and every checkpoint rewrites the grown b-tree. Measured
# against the real functions: 12.5 kB written per announce, versus ~0.4 kB for a
# batched row. The NE's disk counter (its own rusage) read 2136 MB over 12 h,
# about 4x iOS' ~1 GB/day disk-writes budget.
#
# So announces are coalesced, batched and bounded:
#   * one entry per destination (the Network tab only ever shows the newest
#     announce for a destination, and the app dedups by destination+time anyway),
#   * ONE transaction per _ANNOUNCE_FLUSH_INTERVAL instead of one per announce,
#   * at most _ANNOUNCE_ROWS_MAX rows retained, so a suspended app cannot grow
#     the store without bound (the RNS path table remains the source of truth).
_ANNOUNCE_FLUSH_INTERVAL = 10.0   # seconds between batched announce commits
_ANNOUNCE_FLUSH_MAX = 512         # buffered destinations that force an early flush
_ANNOUNCE_ROWS_MAX = 1024         # announce rows retained in `ne_inbox`
# Backstop for every OTHER kind (delivery / state / link_*): those are drained by
# the app, but a long suspension must not grow the store without bound. Sized well
# above the announce cap so ordinary announce volume never evicts an unread event.
_INBOX_ROWS_MAX = 8192
_announce_buf: "dict[str, dict]" = {}
_announce_buf_lock = threading.Lock()
_announce_last_flush = 0.0
_announce_flusher_started = False


def _queue_announce(payload: dict) -> None:
    """Buffer one announce event, flushing coalesced rows when due.

    Called from RNS' announce-handler threads (one per announce), so it must stay
    cheap: the JSON encoding and the SQLite work happen in `_append_announces`,
    outside this lock. Never raises."""
    global _announce_last_flush
    try:
        key = payload.get("dest_hash") or ""
        batch = None
        with _announce_buf_lock:
            _announce_buf[key] = payload
            due = (
                len(_announce_buf) >= _ANNOUNCE_FLUSH_MAX
                or time.time() - _announce_last_flush >= _ANNOUNCE_FLUSH_INTERVAL
            )
            if due:
                _announce_last_flush = time.time()
                batch = list(_announce_buf.values())
                _announce_buf.clear()
        # Arm the trailing flush OUTSIDE the buffer lock: it takes the same
        # lock, and a plain Lock is not reentrant - arming while holding it
        # wedged the announce-handler thread and stalled every announce.
        if batch is None:
            _ensure_announce_flusher()
            return
        _append_announces(batch)
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: announce queue failed: {e}", RNS.LOG_ERROR)


def _ensure_announce_flusher() -> None:
    """Start the single trailing-flush timer thread (once). Without it, the tail
    announce of a burst would sit in the buffer until the NEXT announce arrives."""
    global _announce_flusher_started
    with _announce_buf_lock:
        if _announce_flusher_started:
            return
        _announce_flusher_started = True
    threading.Thread(
        target=_announce_flusher_loop, name="announce-flush", daemon=True
    ).start()


def _announce_flusher_loop() -> None:
    """Flush the buffered announce batch once its window has elapsed.

    1 s tick only; the batch itself is at most _ANNOUNCE_FLUSH_MAX destinations,
    so this never competes with delivery work."""
    while True:
        try:
            time.sleep(1.0)
            if _announce_buf and (
                time.time() - _announce_last_flush >= _ANNOUNCE_FLUSH_INTERVAL
            ):
                _flush_announces()
        except Exception:  # noqa: BLE001
            pass


def _flush_announces() -> None:
    """Flush any buffered announces. Called on stop() so a clean teardown does not
    drop the newest announce batch."""
    global _announce_last_flush
    with _announce_buf_lock:
        if not _announce_buf:
            return
        _announce_last_flush = time.time()
        batch = list(_announce_buf.values())
        _announce_buf.clear()
    _append_announces(batch)


def _append_announces(batch: "list[dict]") -> None:
    """Append a batch of announce events in one transaction, then bound retention."""
    if _inbox_path is None or not batch:
        return
    with _inbox_lock:
        _open_inbox()
        if _inbox_conn is None:
            return
        try:
            _inbox_conn.executemany(
                "INSERT INTO ne_inbox (kind, payload, created_at) VALUES (?, ?, ?)",
                [
                    ("announce", json.dumps(p), float(p.get("t") or time.time()))
                    for p in batch
                ],
            )
            # Bound retention in the SAME transaction: no extra commit, no extra
            # WAL frame. A NULL subquery (fewer rows than the cap) deletes nothing,
            # because `seq <= NULL` is NULL.
            #
            # The announce cap is kind-scoped on BOTH sides. With the outer
            # predicate left as `seq <= <announce cutoff>` over every row, a busy
            # mesh (1024 announces ~ 18 min at hub rates) deleted unread
            # delivery / state / link events the app had not drained yet, so a
            # delivery update that arrived during a suspend could vanish before
            # the app ever saw it.
            _inbox_conn.execute(
                "DELETE FROM ne_inbox WHERE kind = 'announce' AND seq <= ("
                " SELECT seq FROM ne_inbox WHERE kind = 'announce'"
                " ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                (_ANNOUNCE_ROWS_MAX,),
            )
            # Disk backstop across all kinds, oldest first.
            _inbox_conn.execute(
                "DELETE FROM ne_inbox WHERE seq <= ("
                " SELECT seq FROM ne_inbox ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                (_INBOX_ROWS_MAX,),
            )
            _inbox_conn.commit()
        except Exception as e:  # noqa: BLE001
            RNS.log(f"rns_bridge: inbox append failed: {e}", RNS.LOG_ERROR)
            return
    # One ping per batch (still trailing-edge coalesced inside).
    _coalesced_events_ping()


# Bound both Python objects and the JSON copied/decoded across the NE/app seam.
_INBOX_BATCH_ROWS = 128
_INBOX_BATCH_BYTES = 256 * 1024


def _quarantine_inbox_event(seq: int, reason: str) -> dict:
    """Preserve an unreadable/oversized row on disk, without loading its payload.

    Return a small cursor-bearing marker. Normal ack removes the inbox copy;
    the original remains in ne_inbox_quarantine for recovery/inspection.
    """
    _inbox_conn.execute(
        "CREATE TABLE IF NOT EXISTS ne_inbox_quarantine ("
        "seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, "
        "reason TEXT NOT NULL)"
    )
    # Even INSERT ... SELECT payload (and some zeroblob layouts) can
    # allocate the whole row. Keep small records in the existing schema.
    # Oversized rows have an empty payload and ordered, lossless byte chunks.
    with _inbox_conn:
        if not _inbox_conn.execute(
            "SELECT 1 FROM ne_inbox_quarantine WHERE seq=?", (seq,)
        ).fetchone():
            with _inbox_conn.blobopen("ne_inbox", "payload", seq, readonly=True) as src:
                oversized = len(src) > _INBOX_BATCH_BYTES
                _inbox_conn.execute(
                    "INSERT INTO ne_inbox_quarantine(seq,kind,payload,reason) "
                    "SELECT seq,kind,?,? FROM ne_inbox WHERE seq=?",
                    ("" if oversized else src.read().decode("utf-8", "replace"), reason, seq),
                )
                if oversized:
                    _inbox_conn.execute(
                        "CREATE TABLE IF NOT EXISTS ne_inbox_quarantine_chunks ("
                        "seq INTEGER, offset INTEGER, bytes BLOB NOT NULL, "
                        "PRIMARY KEY(seq, offset)) WITHOUT ROWID"
                    )
                    while chunk := src.read(64 * 1024):
                        _inbox_conn.execute(
                            "INSERT INTO ne_inbox_quarantine_chunks VALUES(?,?,?)",
                            (seq, src.tell() - len(chunk), chunk),
                        )
    RNS.log(f"rns_bridge: inbox row {seq} quarantined: {reason}", RNS.LOG_WARNING)
    return {"kind": "inbox_error", "t": 0, "seq": seq, "reason": reason}


def drain_inbox() -> list:
    """Read an ordered, bounded page WITHOUT advancing the durable cursor.

    The app acknowledges the highest seq after yielding the page, then requests
    another page until empty. Lost replies and app death leave rows replayable.
    Count default json.dumps wire bytes, including ASCII escaping, array brackets
    and separators. Inspect sizes in SQLite before fetching payloads so a single
    oversized row cannot recreate the startup memory spike. Poison rows are
    preserved in quarantine and represented by small ackable error markers.
    """
    with _inbox_lock:
        _open_inbox()
        if _inbox_conn is None:
            return []
        try:
            rows = _inbox_conn.execute(
                "SELECT seq FROM ne_inbox "
                "ORDER BY seq ASC LIMIT ?", (_INBOX_BATCH_ROWS,)
            ).fetchall()
            out = []
            wire_bytes = 2  # JSON array brackets
            for (seq,) in rows:
                # blobopen works on TEXT, measures bytes without a CAST and
                # does not require a particular iOS SQLite octet_length build.
                with _inbox_conn.blobopen("ne_inbox", "payload", seq, readonly=True) as blob:
                    payload = blob.read() if len(blob) <= _INBOX_BATCH_BYTES else None
                if payload is None:
                    event = _quarantine_inbox_event(seq, "payload exceeds replay byte limit")
                else:
                    try:
                        event = json.loads(payload)
                        if not isinstance(event, dict):
                            raise ValueError("event must be an object")
                        event["seq"] = seq
                    except (ValueError, TypeError, RecursionError):
                        event = _quarantine_inbox_event(seq, "invalid event JSON")
                try:
                    event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                except (ValueError, TypeError, RecursionError):
                    event = _quarantine_inbox_event(seq, "event cannot be encoded")
                    event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                if event_bytes + 2 > _INBOX_BATCH_BYTES:
                    event = _quarantine_inbox_event(seq, "encoded event exceeds replay byte limit")
                    event_bytes = len(json.dumps(event, allow_nan=False).encode("utf-8"))
                added_bytes = event_bytes + (2 if out else 0)
                if wire_bytes + added_bytes > _INBOX_BATCH_BYTES:
                    break
                out.append(event)
                wire_bytes += added_bytes
            return out
        except Exception as e:  # noqa: BLE001
            RNS.log(f"rns_bridge: inbox drain failed: {e}", RNS.LOG_ERROR)
            return []


def ack_inbox(max_seq: int) -> bool:
    """Advance the inbox cursor; return True only after a successful commit.

    Called by the app over IPC AFTER it has processed a drained batch (the
    highest `_seq` in that batch is the cursor). Rows above the cursor - i.e.
    events appended after the drain or a later batch not yet acked - are left
    intact. Idempotent and safe below the floor (re-acking an already-deleted
    cursor deletes nothing). Contract §5: durable changes advance by explicit
    ack/cursor, not by a destructive read."""
    with _inbox_lock:
        _open_inbox()
        if _inbox_conn is None:
            return False
        try:
            _inbox_conn.execute(
                "DELETE FROM ne_inbox WHERE seq <= ?", (int(max_seq),)
            )
            _inbox_conn.commit()
            return True
        except Exception as e:  # noqa: BLE001
            _inbox_conn.rollback()
            RNS.log(f"rns_bridge: inbox ack failed: {e}", RNS.LOG_ERROR)
            return False


# ── Shared GRDB message store (NE → app, background hosting) ──
#
# The NE owns LXMF delivery in-process. On each inbound message it persists the
# row DIRECTLY into the shared App-Group GRDB store (`lxmf-swift.db`, the same
# file the app's UI reads via `LXMFSwift.LXMFDatabase`), mirroring the exact
# write `LXMFSwift.MessageRecord(from:)` + `LXMFDatabase.updateConversationForMessage`
# perform. The app's `NodeInboundReplay` then scans this store on the Darwin
# `newMessage` ping (immediately while the app is open) and on start (catch-up
# for anything delivered while suspended / before launch), running the field
# side channels. This is the durable "shared db" the NE writes and the app
# reads - the source of truth for inbound messages.
#
# Cross-process safety: the store is WAL-mode with a busy_timeout (the app's
# `LXMFDatabase` is configured the same way, "for concurrent access between app
# and Network Extension"). The NE holds a single writer connection; the app's
# GRDB pool reads it fine.
_grdb_path: str | None = None
_grdb_conn: "sqlite3.Connection | None" = None
# The path the live GRDB connection is bound to. Mirrors `_inbox_bound_path`:
# an in-NE identity switch re-points `_grdb_path`, and `_open_grdb` re-binds the
# connection so the new identity's inbound is not written into the old
# identity's message store.
_grdb_bound_path: str | None = None
_grdb_lock = threading.Lock()
# The `block_unknown_senders` privacy toggle, mirrored into the AppGroup suite by
# the app and passed to `start()` (the NE can't read the app's standard
# UserDefaults). When on, inbound from a sender with no existing (favorited)
# conversation is dropped BEFORE persisting, matching the app's
# `IncomingMessageHandler` filter.
_block_unknown_senders = False
# Darwin ping the NE Swift observer listens for to post the user-facing banner
# (kept distinct from `newMessage` so the app's replay observer and the NE's
# banner observer don't fire each other).
_DARWIN_INBOUND_BANNER = "network.columba.inboundBanner"
# Inbound state byte: the GRDB store has no inbound-specific state; the app maps
# `RNSAPI .received` → GRDB `.delivered` (0x08) and the `incoming` column carries
# the inbound distinction. Must be a valid LXMFSwift.LXMessageState rawValue so
# the app's `toLXMessage()` (which round-trips state) doesn't throw.
_GRDB_STATE_DELIVERED = 0x08


def _set_grdb_store(path: str, block_unknown_senders: bool = False) -> None:
    """Point the NE at the shared GRDB store and set the privacy filter. Called
    from `start()` once `config_dir` is known (the store is
    `<config_dir>/lxmf-swift.db`). Idempotent; best-effort open."""
    global _grdb_path, _grdb_conn, _block_unknown_senders
    with _grdb_lock:
        _grdb_path = path
        _block_unknown_senders = bool(block_unknown_senders)
        _open_grdb()


def set_block_unknown_senders(block_unknown_senders: bool = False) -> bool:
    """Live-refresh the `block_unknown_senders` privacy filter on a RUNNING node
    (Issue 3). The app mirrors the toggle into the AppGroup suite and posts a
    Darwin ping when the user flips it in Settings; the NE observes the ping and
    calls this through the Python bridge. Without it the running node keeps
    filtering with the value it captured at `start()` until a restart. Takes the
    same lock `_set_grdb_store` uses so the flip is atomic w.r.t. the delivery
    callback reading the flag. Returns True on success (the bridge wraps this in
    the ok/result envelope)."""
    global _block_unknown_senders
    with _grdb_lock:
        _block_unknown_senders = bool(block_unknown_senders)
    return True


def _open_grdb() -> None:
    """Open the shared GRDB store (WAL, busy_timeout) if it exists yet. The app
    creates + migrates it on launch; the NE only writes when it's already there,
    so a missing/empty store simply means "app hasn't launched yet" and inbound
    is held in the durable ingress-retry file (re-projected by
    `_retry_pending_ingress` once the store is reachable) rather than losing the
    row.

    Re-binds (closes the old connection and opens the new file) when `_grdb_path`
    was re-pointed since the last open, so an in-NE identity switch (A -> B, same
    process) stops writing the new identity's inbound into the old identity's
    message store."""
    global _grdb_conn, _grdb_bound_path
    if _grdb_path is None:
        return
    if _grdb_conn is not None:
        if _grdb_bound_path != _grdb_path:
            # Path changed under a live connection: rebind.
            try:
                _grdb_conn.close()
            except Exception:  # noqa: BLE001
                pass
            _grdb_conn = None
            _grdb_bound_path = None
        else:
            return
    if not os.path.isfile(_grdb_path):
        return
    try:
        conn = sqlite3.connect(_grdb_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA cache_size=-1024")
        conn.execute("PRAGMA foreign_keys=ON")
        # One-time repair (idempotent): earlier inbound INSERTs (559eccb4)
        # bound an explicit NULL into `is_pinned`. The app's ConversationRecord
        # decodes it as a non-optional Int, so a NULL row throws the whole
        # getConversations() and freezes the Chats list. Backfill to the schema
        # default 0; no-op once fixed.
        conn.execute("UPDATE conversations SET is_pinned = 0 WHERE is_pinned IS NULL")
        conn.commit()
        _grdb_conn = conn
        _grdb_bound_path = _grdb_path
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: grdb open failed: {e}", RNS.LOG_ERROR)


# ── Inbound ingress retry (P1 #4) ─────────────────────────────────────────────
#
# When the shared GRDB store is not yet available (the app has not launched /
# migrated it) an inbound write fails. The legacy failure branch dropped the
# message ("lost until the peer re-sends"). Instead we retain the raw artifact
# durably in a NE-owned JSONL file next to the store, and re-project it into the
# store as soon as the store is reachable again. The file is NE-owned (the app's
# `drain_inbox` never touches it), and the projection is idempotent (the message
# row is INSERT OR REPLACE by message_id), so a retried message is not
# double-inserted.
_ingress_retry_lock = threading.Lock()
# True while `_retry_pending_ingress` is projecting retained artifacts, so the
# per-artifact `_write_inbound_to_grdb` call does not re-enter the retry (or
# re-store a just-failed artifact as a new one).
_retrying_ingress = False
# Bumped on start()/stop() so a running ingress-retry loop (P1 #9) detects a
# (re)start / teardown and stops itself. Mirrors `_announce_generation`.
_ingress_retry_generation = 0


def _has_pending_ingress() -> bool:
    """True when the NE-owned ingress-retry file exists and is non-empty."""
    path = _ingress_retry_path()
    if path is None:
        return False
    try:
        with _ingress_retry_lock:
            return os.path.isfile(path) and os.path.getsize(path) > 0
    except Exception:  # noqa: BLE001
        return False


def _ingress_retry_loop(generation: int) -> None:
    """P1 #9: periodically re-project retained inbound artifacts into the GRDB
    store while the node is up, so a message whose store was unavailable when it
    arrived is persisted the moment the store becomes reachable (the app creates
    it on launch) - NOT only when the next inbound delivery happens to succeed.
    A daemon thread that bails on each generation change (start/stop bump
    `_ingress_retry_generation`), so it never outlives the node it is retrying
    for and never survives a stop->start restart into the new node."""
    while _ingress_retry_generation == generation:
        # Only touch the store when something is actually retained; an empty
        # (or missing) file makes this a no-op and we just sleep.
        if _has_pending_ingress():
            # Issue 3: projecting retained mail alone is not enough - the app's
            # Chats list and NodeInboundReplay only re-scan the store when they
            # see the `newMessage` ping. A normal inbound delivery posts it (line
            # ~1535), but a recovery here (a message retained while the store was
            # unavailable, projected now that the app launched and created the
            # store) would otherwise stay HIDDEN until the next real message or
            # app relaunch. Post the ping ONLY when this pass actually recovered
            # at least one message (projected > 0), so a no-op pass does not
            # trigger a redundant reload. No banner is posted: the user is not
            # being paged for a live arrival, and a repeated banner per 5s pass
            # would be worse than silent; the newMessage reload surfaces the row.
            projected = _retry_pending_ingress()
            if projected > 0:
                RNS.log(
                    f"rns_bridge: ingress retry recovered {projected} retained message(s); posting newMessage",
                    RNS.LOG_DEBUG,
                )
                _post_darwin(_DARWIN_NEW_MESSAGE)
        # 5s cadence: short enough that a freshly-launched app (store appears
        # within seconds) picks up retained mail promptly; cheap when nothing is
        # pending (a single os.stat under the lock).
        time.sleep(5.0)


def _ingress_retry_path() -> str | None:
    """The durable NE-owned artifact file, next to the GRDB store. None when the
    store path is unset (in-process backend, where inbound uses the legacy path)."""
    if _grdb_path is None:
        return None
    try:
        directory = os.path.dirname(_grdb_path)
        if not directory:
            return None
        return os.path.join(directory, "ingress-retry.jsonl")
    except Exception:  # noqa: BLE001
        return None


# Retained wires at or below this size stay inline as hex in the JSONL
# artifact; larger wires are written to a file sidecar so retention never
# materialises a payload-sized bytes/hex copy.
_INGRESS_RETRY_PACKED_HEX_LIMIT = 65_536

# Above this size the packed wire lives in an App-Group file sidecar and the
# messages.packed_lxmf column holds a small marker naming that file. Binding or
# incrementally writing a multi-megabyte blob in SQLite keeps payload-sized
# dirty pages in memory (and writes the payload multiple times), which kills
# the NE near its jetsam ceiling; moving LXMF's mmap-backed resource file is a
# zero-copy metadata operation.
_GRDB_LARGE_WIRE_THRESHOLD = 65_536
_GRDB_LARGE_WIRE_CHUNK = 65_536
_NE_WIRE_MARKER_PREFIX = b"NE-WIRE-V1:"
_NE_WIRE_DIRECTORY_NAME = "ne-wire"


def _packed_blob_view(message: Any) -> tuple[Any, Any, Any]:
    """Return `(view, owned_mmap, owned_file)` for a message's packed wire.

    A message that already carries `packed` (an ordinary LXMF message, whose
    mmap lifecycle belongs to LXMF) yields a zero-copy memoryview and no owned
    handles. A message that only carries `packed_file_path` (reconstructed retry
    artifacts) yields a read-only mmap + view; the caller closes the returned
    `owned_mmap`/`owned_file` after releasing the view.
    """
    packed = getattr(message, "packed", None)
    if packed:
        return memoryview(packed), None, None
    packed_file_path = getattr(message, "packed_file_path", None)
    if not packed_file_path:
        return None, None, None
    fh = open(packed_file_path, "rb")
    try:
        mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    except Exception:
        fh.close()
        raise
    return memoryview(mapping), mapping, fh


def _close_packed_blob_view(view: Any, owned_mmap: Any, owned_file: Any) -> None:
    """Release a view and close only the mapping/file handles the helper opened."""
    if view is not None:
        try:
            view.release()
        except Exception:  # noqa: BLE001
            pass
    if owned_mmap is not None:
        try:
            owned_mmap.close()
        except Exception:  # noqa: BLE001
            pass
    if owned_file is not None:
        try:
            owned_file.close()
        except Exception:  # noqa: BLE001
            pass


def _ne_wire_directory() -> str | None:
    """Directory holding durable inbound wire sidecars both app and NE can read.

    Production GRDB path is `<App-Group container>/Columba/python-<id>/lxmf-swift.db`;
    sidecars live at `<App-Group container>/Library/ne-wire/`, matching
    `AppGroupPaths.inboundWireDirectoryURL` / `MessageWireStore` on the Swift side.
    Tests/legacy layouts without the Columba wrapper keep the sidecars beside
    the DB directory.
    """
    if not _grdb_path:
        return None
    db_dir = os.path.dirname(_grdb_path)
    columba_dir = os.path.dirname(db_dir)
    if os.path.basename(columba_dir) == "Columba":
        container = os.path.dirname(columba_dir)
        directory = os.path.join(container, "Library", _NE_WIRE_DIRECTORY_NAME)
    else:
        directory = os.path.join(db_dir, _NE_WIRE_DIRECTORY_NAME)
    try:
        os.makedirs(directory, exist_ok=True)
    except Exception:  # noqa: BLE001
        return None
    return directory


def _ne_wire_filename(message_id: bytes) -> str:
    return f"{message_id.hex()}.lxmf"


def _is_ne_wire_filename(name: str) -> bool:
    if not isinstance(name, str) or not name.endswith(".lxmf"):
        return False
    stem = name[:-len(".lxmf")]
    if len(stem) != 64:
        return False
    return all(char in "0123456789abcdefABCDEF" for char in stem)


def _ne_wire_filename_from_marker(marker: bytes) -> str | None:
    if not marker.startswith(_NE_WIRE_MARKER_PREFIX):
        return None
    try:
        name = marker[len(_NE_WIRE_MARKER_PREFIX):].decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
    return name if _is_ne_wire_filename(name) else None


def _identity_store_dirs_for_ne_wire() -> list[str] | None:
    """Per-identity GRDB directories sharing the App-Group ne-wire directory.

    Production stores live under `<container>/Columba/python-<hash>/`. When the
    path is not wrapped in an App-Group `Columba/` directory (tests/legacy), the
    current store directory is the only identity. Returns None when the shared
    identity root cannot be listed, meaning durable wire GC must be skipped.
    """
    if not _grdb_path:
        return []
    db_dir = os.path.dirname(_grdb_path)
    columba_dir = os.path.dirname(db_dir)
    if os.path.basename(columba_dir) != "Columba":
        return [db_dir]
    try:
        dirs: list[str] = []
        for name in os.listdir(columba_dir):
            entry = os.path.join(columba_dir, name)
            if not os.path.isdir(entry):
                continue
            if (os.path.isfile(os.path.join(entry, "lxmf-swift.db"))
                    or os.path.isfile(os.path.join(entry, "ingress-retry.jsonl"))):
                dirs.append(entry)
        if db_dir not in dirs:
            dirs.append(db_dir)
        return dirs
    except Exception:  # noqa: BLE001
        return None


def _committed_wire_references(conn: sqlite3.Connection) -> set[str]:
    """Read only fixed-size sidecar markers, including on pre-sidecar stores.

    SQLite materializes the entire BLOB for substr(), even for an 11-byte
    prefix. length(BLOB) can use the record header without loading the wire.
    Validate each candidate before keeping it and let errors abort wire GC.
    """
    marker_size = len(_ne_wire_marker(_ne_wire_filename(bytes(32))))
    refs = set()
    for (blob,) in conn.execute(
        "SELECT packed_lxmf FROM messages WHERE length(packed_lxmf) = ?",
        (marker_size,),
    ):
        name = _ne_wire_filename_from_marker(bytes(blob))
        if name is not None:
            refs.add(name)
    return refs


def _collect_sibling_wire_references(current_db_dir: str) -> set[str] | None:
    """Wire filenames referenced by other identities' stores or retry queues.

    `Library/ne-wire` is shared across identities, so startup cleanup for one
    identity must not sweep files referenced by another identity's committed
    message markers or pending retry records. Returns None when any sibling
    store/queue cannot be inspected, so the sweep can skip durable wire GC.
    """
    dirs = _identity_store_dirs_for_ne_wire()
    if dirs is None:
        return None
    current_abs = os.path.abspath(current_db_dir)
    refs: set[str] = set()
    for directory in dirs:
        if os.path.abspath(directory) == current_abs:
            continue
        db_path = os.path.join(directory, "lxmf-swift.db")
        if os.path.isfile(db_path):
            conn = None
            try:
                conn = sqlite3.connect(db_path, timeout=1)
                conn.execute("PRAGMA query_only=ON")
                has_messages = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
                ).fetchone()
                if has_messages is not None:
                    refs.update(_committed_wire_references(conn))
            except Exception:  # noqa: BLE001
                return None
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
        queue_path = os.path.join(directory, "ingress-retry.jsonl")
        if os.path.isfile(queue_path):
            try:
                with open(queue_path, "r", encoding="utf-8") as fh:
                    for raw_line in _retry_lines(fh):
                        line = raw_line.strip()
                        if not line:
                            continue
                        record = json.loads(line)
                        if not isinstance(record, dict):
                            return None
                        wire_file = record.get("wire_file")
                        if wire_file:
                            refs.add(os.path.basename(str(wire_file)))
                        if record.get("packed_file"):
                            mid = bytes.fromhex(record.get("message_id_hex") or "")
                            refs.add(_ne_wire_filename(mid))
            except Exception:  # noqa: BLE001
                return None
    return refs


def _ne_wire_path(filename: str) -> str | None:
    directory = _ne_wire_directory()
    if directory is None:
        return None
    filename = os.path.basename(str(filename))
    if not filename or filename in (".", ".."):
        return None
    return os.path.join(directory, filename)


def _ne_wire_marker(filename: str) -> bytes:
    return _NE_WIRE_MARKER_PREFIX + filename.encode("utf-8")


def _write_view_to_file(view: Any, path: str) -> None:
    """Write a mmap-backed memoryview to `path` in bounded chunks, atomically."""
    temp_path = path + ".tmp-" + os.urandom(8).hex()
    try:
        with open(temp_path, "wb", buffering=0) as fh:
            offset = 0
            total = len(view)
            while offset < total:
                end = min(offset + _GRDB_LARGE_WIRE_CHUNK, total)
                chunk = view[offset:end]
                try:
                    # Raw (buffering=0) write may accept fewer bytes than asked;
                    # keep writing the remainder so a short write never truncates
                    # a persisted attachment sidecar.
                    written = 0
                    while written < len(chunk):
                        n = fh.write(chunk[written:])
                        if not isinstance(n, int) or n <= 0:
                            raise OSError("short write while persisting inbound wire")
                        written += n
                finally:
                    chunk.release()
                offset = end
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except Exception:  # noqa: BLE001
            pass
        raise


def _persist_ne_wire(message: Any, view: Any, message_id: bytes) -> str | None:
    """Materialise the durable wire sidecar for a large inbound message.

    The concluded LXMF delivery resource is already an App-Group file mapped by
    `message.packed`; rename it into `Library/ne-wire/` so persisting the message
    costs no payload copy, no extra disk write, and no payload-sized memory. If
    the source is unavailable (e.g. a non-mapped message), stream `view` chunks
    into a temp file and atomically replace the destination.
    """
    filename = _ne_wire_filename(message_id)
    destination = _ne_wire_path(filename)
    if destination is None:
        return None
    source = getattr(message, "packed_file_path", None)
    if source:
        try:
            source_abs = os.path.abspath(str(source))
            dest_abs = os.path.abspath(destination)
            if source_abs != dest_abs and os.path.isfile(source):
                try:
                    os.replace(source, destination)
                except OSError:
                    _write_view_to_file(view, destination)
                    try:
                        os.unlink(source)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    message.packed_file_path = destination
                except Exception:  # noqa: BLE001
                    pass
                return filename
        except Exception:  # noqa: BLE001
            pass
    try:
        if os.path.isfile(destination) and os.path.getsize(destination) == len(view):
            return filename
    except Exception:  # noqa: BLE001
        pass
    _write_view_to_file(view, destination)
    try:
        message.packed_file_path = destination
    except Exception:  # noqa: BLE001
        pass
    return filename


def _ingress_retry_sidecar_dir() -> str | None:
    """Directory holding file sidecars for large retained packed wires."""
    path = _ingress_retry_path()
    if path is None:
        return None
    return os.path.join(os.path.dirname(path), "ingress-retry-packed")


def _ingress_retry_sidecar_path(fields: dict) -> str | None:
    """Resolve a retained artifact's `packed_file` against the sidecar directory."""
    packed_file = fields.get("packed_file")
    if not packed_file:
        return None
    directory = _ingress_retry_sidecar_dir()
    if directory is None:
        return None
    return os.path.join(directory, os.path.basename(str(packed_file)))


def _delete_ingress_retry_sidecar(fields: dict) -> None:
    path = _ingress_retry_sidecar_path(fields)
    if path is None:
        return
    try:
        os.unlink(path)
    except Exception:  # noqa: BLE001
        pass


def _wire_file_is_referenced(filename: str) -> bool:
    """True when any retained ingress artifact points at `filename`."""
    path = _ingress_retry_path()
    if path is None or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in _retry_lines(fh):
                try:
                    record = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if record.get("wire_file") == filename:
                    return True
    except Exception:  # noqa: BLE001
        # Cannot prove the wire is unreferenced; preserve it rather than drop a
        # shared sidecar an earlier retry record still needs.
        return True
    return False


def _delete_retained_wire(fields: dict) -> None:
    filename = fields.get("wire_file")
    if not filename:
        _delete_ingress_retry_sidecar(fields)
        return
    filename = os.path.basename(str(filename))
    # Durable wire files share `<message_id>.lxmf` across duplicate retries;
    # never delete one that an earlier retained artifact still references.
    with _ingress_retry_lock:
        if _wire_file_is_referenced(filename):
            return
        path = _ne_wire_path(filename)
        if path is None:
            return
        try:
            os.unlink(path)
        except Exception:  # noqa: BLE001
            pass


def _cleanup_resource_staging(config_dir: str) -> None:
    """Remove orphaned resource-transfer files before a fresh node starts.

    Every file under `<config_dir>/storage/resources` belongs to an in-flight
    incoming transfer and is unlinked when its callback completes or the
    transfer is rejected. A jetsam kill or previous version leaves partial
    payloads (and legacy `.ct`/`.meta` companions) that are unrecoverable, so
    clear the directory before RNS starts new transfers. Best-effort; never
    raises.
    """
    try:
        resource_dir = os.path.join(config_dir, "storage", "resources")
        if not os.path.isdir(resource_dir):
            return
        removed = 0
        for name in os.listdir(resource_dir):
            path = os.path.join(resource_dir, name)
            if os.path.isfile(path):
                os.unlink(path)
                removed += 1
        if removed:
            RNS.log(f"rns_bridge: removed {removed} orphaned resource staging file(s)", RNS.LOG_DEBUG)
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: resource staging cleanup failed: {e}", RNS.LOG_WARNING)


# Above the normal 128 KiB inline hex maximum, with room for metadata.
# A failed conversion must never fall back to an unbounded read on retry.
_RETRY_LINE_LIMIT = 512 * 1024


def _retry_line(src):
    line = src.readline(_RETRY_LINE_LIMIT + 1)
    if len(line) > _RETRY_LINE_LIMIT:
        raise ValueError("oversized ingress retry record needs migration")
    return line


def _retry_lines(src):
    while line := _retry_line(src):
        yield line


def _extract_legacy_wire(src, first: bytes, directory: str, staged: list) -> bytes:
    """Decode the old json.dumps packed_hex field without parsing its full string."""
    import re
    match = re.search(rb'"packed_hex"\s*:\s*"', first)
    if not match:
        raise ValueError("unsupported oversized ingress record")
    prefix = first[:match.start()]
    src.seek(match.end() - len(first), os.SEEK_CUR)
    os.makedirs(directory, exist_ok=True)
    name = os.urandom(16).hex() + ".lxmf"
    path = os.path.join(directory, name)
    with open(path, "xb") as dst:
        staged.append(path)
        while True:
            chunk = src.readline(64 * 1024)
            if not chunk or b"\n" in chunk and b'"' not in chunk:
                raise ValueError("truncated legacy wire")
            digits, end, rest = chunk.partition(b'"')
            dst.write(bytes.fromhex(digits.decode("ascii")))
            if end:
                break
        size = dst.tell()
        dst.flush()
        os.fsync(dst.fileno())
    # Restore the cursor to immediately after the closing quote. The tail
    # contains the message ID in 0.2.11, where packed_hex was the first key.
    src.seek(-len(rest), os.SEEK_CUR)
    record = json.loads(prefix + b'"packed_hex":""' + _retry_line(src))
    if record.pop("packed_hex") or "packed_file" in record or "wire_file" in record:
        raise ValueError("ambiguous legacy wire")
    record.update(packed_file=name, packed_size=size)
    result = (json.dumps(record) + "\n").encode()
    if len(result) > _RETRY_LINE_LIMIT:
        raise ValueError("oversized ingress metadata")
    return result


def _migrate_legacy_wires(path: str) -> None:
    """Caller holds the queue lock. Publish sidecars before replacing JSONL.

    Leave the original intact on any failure. Startup GC collects abandoned
    sidecars after the next successful reconciliation.
    """
    if not os.path.isfile(path) or os.path.getsize(path) <= _RETRY_LINE_LIMIT:
        return
    with open(path, "rb") as src:
        while first := src.readline(_RETRY_LINE_LIMIT + 1):
            if len(first) > _RETRY_LINE_LIMIT:
                break
        else:
            return
        src.seek(0)
        temp = path + ".tmp-" + os.urandom(8).hex()
        staged = []
        try:
            with open(temp, "xb") as dst:
                while first := src.readline(_RETRY_LINE_LIMIT + 1):
                    if len(first) > _RETRY_LINE_LIMIT:
                        first = _extract_legacy_wire(src, first, _ingress_retry_sidecar_dir(), staged)
                    dst.write(first)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(temp, path)
        except Exception:
            for artifact in [temp, *staged]:
                try:
                    os.unlink(artifact)
                except OSError:
                    pass
            raise


def _reconcile_ingress_cleanup_record(record: dict, db_ready: bool, conn: Any) -> bool:
    """Return False when the record's message is already committed; otherwise
    mutate legacy `packed_file` records to `wire_file` when their sidecar was
    moved into `ne-wire/` before a prior queue rewrite completed.

    Best-effort; never raises. Does not touch the queue.
    """
    if db_ready:
        try:
            mid = bytes.fromhex(record.get("message_id_hex") or "")
            committed = conn.execute(
                "SELECT 1 FROM messages WHERE message_id = ? LIMIT 1",
                (mid,),
            ).fetchone() is not None
        except Exception:  # noqa: BLE001
            committed = False
        if committed:
            return False
    packed_file = record.get("packed_file")
    if packed_file:
        legacy_path = _ingress_retry_sidecar_path(record)
        legacy_exists = bool(legacy_path and os.path.isfile(legacy_path))
        try:
            mid = bytes.fromhex(record.get("message_id_hex") or "")
            candidate = _ne_wire_filename(mid)
            candidate_path = _ne_wire_path(candidate)
            if candidate_path and os.path.isfile(candidate_path) and not legacy_exists:
                expected = int(record.get("packed_size") or 0)
                actual = os.path.getsize(candidate_path)
                if expected <= 0 or actual == expected:
                    record.pop("packed_file", None)
                    record["wire_file"] = candidate
                    record["packed_size"] = actual
        except Exception:  # noqa: BLE001
            pass
    return True


def _cleanup_ingress_retry_store() -> None:
    """Reconcile the retained ingress queue and its sidecar files on startup.

    Runs from `start()` in NE mode before delivery callbacks are armed. It drops
    JSONL records whose message row is already committed, recovers legacy
    `packed_file` records whose sidecar was moved into `ne-wire/` before the
    queue rewrite completed, removes unreferenced legacy `ingress-retry-packed`
    files, and removes unreferenced durable `ne-wire/*.lxmf` files plus temp
    leftovers once the committed message markers prove they are unused.
    Reads the queue one JSONL record at a time, rewrites only when a record must
    be dropped or converted, and removes stale queue temp files first, so an
    oversized retained queue cannot blow the NE's memory limit during startup.
    Best-effort; never raises.
    """
    global _retrying_ingress
    if _grdb_path is None or _retrying_ingress:
        return
    path = _ingress_retry_path()
    if path is None:
        return
    try:
        with _ingress_retry_lock:
            # On upgrade there may be years of inline messages and no
            # sidecars at all. Queue reconciliation still runs in that case.
            wire_dir = _ne_wire_directory()
            has_wires = False
            if wire_dir:
                with os.scandir(wire_dir) as entries:
                    has_wires = any(_is_ne_wire_filename(entry.name) for entry in entries)
            committed_wires: set[str] = set()
            shared_refs: set[str] = set()
            shared_scan_ok = False
            db_ready = False
            conn = None
            try:
                with _grdb_lock:
                    _open_grdb()
                    conn = _grdb_conn
                    if conn is not None:
                        if has_wires:
                            committed_wires = _committed_wire_references(conn)
                        db_ready = True
            except Exception as e:  # noqa: BLE001
                RNS.log(f"rns_bridge: ingress-retry cleanup db query failed: {e}", RNS.LOG_ERROR)

            queue_dir = os.path.dirname(path)
            queue_tmp_prefix = os.path.basename(path) + ".tmp-"
            if queue_dir and os.path.isdir(queue_dir):
                try:
                    for name in os.listdir(queue_dir):
                        if not name.startswith(queue_tmp_prefix):
                            continue
                        full = os.path.join(queue_dir, name)
                        if os.path.isfile(full):
                            try:
                                os.unlink(full)
                            except Exception:  # noqa: BLE001
                                pass
                except Exception:  # noqa: BLE001
                    pass

            _migrate_legacy_wires(path)
            pending_wires: set[str] = set()
            pending_legacy: set[str] = set()
            changed = False
            temp_path = None
            try:
                if os.path.isfile(path):
                    # First pass: reconcile each record without copying unchanged
                    # queues. Collect sidecar references while streaming.
                    with open(path, "r", encoding="utf-8") as src:
                        for raw_line in _retry_lines(src):
                            line = raw_line.strip()
                            if not line:
                                continue
                            try:
                                record = json.loads(line)
                            except Exception:  # noqa: BLE001
                                changed = True
                                continue
                            if not isinstance(record, dict):
                                changed = True
                                continue
                            had_packed = bool(record.get("packed_file"))
                            if not _reconcile_ingress_cleanup_record(record, db_ready, conn):
                                changed = True
                                continue
                            if had_packed and not record.get("packed_file"):
                                changed = True

                            wire_file = record.get("wire_file")
                            if wire_file:
                                pending_wires.add(os.path.basename(str(wire_file)))
                            packed_file = record.get("packed_file")
                            if packed_file:
                                pending_legacy.add(os.path.basename(str(packed_file)))
                                try:
                                    mid = bytes.fromhex(record.get("message_id_hex") or "")
                                    candidate = _ne_wire_filename(mid)
                                    candidate_path = _ne_wire_path(candidate)
                                    if candidate_path and os.path.isfile(candidate_path):
                                        pending_wires.add(candidate)
                                except Exception:  # noqa: BLE001
                                    pass

                    if changed:
                        temp_path = path + ".tmp-" + os.urandom(8).hex()
                        with open(path, "r", encoding="utf-8") as src, open(temp_path, "w", encoding="utf-8") as dst:
                            for raw_line in _retry_lines(src):
                                line = raw_line.strip()
                                if not line:
                                    continue
                                try:
                                    record = json.loads(line)
                                except Exception:  # noqa: BLE001
                                    continue
                                if not isinstance(record, dict):
                                    continue
                                if not _reconcile_ingress_cleanup_record(record, db_ready, conn):
                                    continue
                                dst.write(json.dumps(record) + "\n")
                            dst.flush()
                            os.fsync(dst.fileno())
                        os.replace(temp_path, path)
                        temp_path = None
            except Exception as e:  # noqa: BLE001
                RNS.log(f"rns_bridge: ingress-retry cleanup read/rewrite failed: {e}", RNS.LOG_ERROR)
                if temp_path:
                    try:
                        os.unlink(temp_path)
                    except Exception:  # noqa: BLE001
                        pass
                return

            if db_ready and has_wires:
                sibling_refs = _collect_sibling_wire_references(os.path.dirname(_grdb_path))
                if sibling_refs is not None:
                    shared_refs = sibling_refs
                    shared_scan_ok = True

            legacy_dir = _ingress_retry_sidecar_dir()
            if legacy_dir and os.path.isdir(legacy_dir):
                try:
                    for name in os.listdir(legacy_dir):
                        full = os.path.join(legacy_dir, name)
                        if os.path.isfile(full) and name not in pending_legacy:
                            try:
                                os.unlink(full)
                            except Exception:  # noqa: BLE001
                                pass
                except Exception:  # noqa: BLE001
                    pass

            if wire_dir and os.path.isdir(wire_dir):
                preserve = pending_wires | committed_wires | shared_refs
                try:
                    for name in os.listdir(wire_dir):
                        full = os.path.join(wire_dir, name)
                        if not os.path.isfile(full):
                            continue
                        if ".tmp-" in name:
                            try:
                                os.unlink(full)
                            except Exception:  # noqa: BLE001
                                pass
                        elif (_is_ne_wire_filename(name) and db_ready
                              and shared_scan_ok and name not in preserve):
                            try:
                                os.unlink(full)
                            except Exception:  # noqa: BLE001
                                pass
                except Exception:  # noqa: BLE001
                    pass
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: ingress-retry startup cleanup failed: {e}", RNS.LOG_ERROR)


def _ingress_retry_fields(message: Any) -> dict | None:
    """Extract the fields `_write_inbound_to_grdb` needs, in JSONL-serializable
    form. Returns None when the store/retry path is not configured, or when the
    message has no persistable row (no packed wire or no hashes) - nothing to
    retain. Best-effort; never raises.

    Large packed wires are moved to the durable `Library/ne-wire/` sidecar (no
    bytes/hex copy); smaller wires stay inline as `packed_hex`."""
    if _grdb_path is None:
        return None
    retry_path = _ingress_retry_path()
    if retry_path is None:
        return None
    view = None
    owned_mmap = None
    owned_file = None
    try:
        view, owned_mmap, owned_file = _packed_blob_view(message)
        if view is None:
            return None
        packed_size = len(view)
        if packed_size == 0:
            return None
        message_id = bytes(getattr(message, "hash", None) or b"")
        source_hash = bytes(getattr(message, "source_hash", None) or b"")
        destination_hash = bytes(getattr(message, "destination_hash", None) or b"")
        if not (message_id and source_hash and destination_hash):
            return None
        stamp = getattr(message, "stamp", None)
        stamp_b = bytes(stamp) if stamp is not None else None
        fields = {
            "message_id_hex": message_id.hex(),
            "source_hash_hex": source_hash.hex(),
            "destination_hash_hex": destination_hash.hex(),
            "title_hex": bytes(getattr(message, "title", None) or b"").hex(),
            "content_hex": bytes(getattr(message, "content", None) or b"").hex(),
            "signature_hex": bytes(getattr(message, "signature", None) or b"").hex(),
            "stamp_hex": stamp_b.hex() if stamp_b else None,
            "timestamp": float(getattr(message, "timestamp", None) or time.time()),
            "method": int(getattr(message, "method", None) or 0),
            "rssi": getattr(message, "rssi", None),
            "snr": getattr(message, "snr", None),
            "q": getattr(message, "q", None),
            "skip_conversation": _is_telemetry_only_inbound(message),
        }
        if packed_size <= _INGRESS_RETRY_PACKED_HEX_LIMIT:
            fields["packed_hex"] = bytes(view).hex()
        else:
            filename = _persist_ne_wire(message, view, message_id)
            if filename is None:
                return None
            fields["wire_file"] = filename
            fields["packed_size"] = packed_size
        return fields
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: ingress-retry field capture failed: {e}", RNS.LOG_ERROR)
        return None
    finally:
        _close_packed_blob_view(view, owned_mmap, owned_file)


def _store_ingress_retry_artifact(fields: dict) -> None:
    """Append one retained inbound artifact to the durable JSONL file. Best-effort;
    never raises (called from the LXMF delivery callback). Deletes the retained
    wire if the JSONL append fails so an orphaned sidecar is not left behind."""
    path = _ingress_retry_path()
    if path is None:
        _delete_retained_wire(fields)
        return
    try:
        with _ingress_retry_lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(fields) + "\n")
        RNS.log(f"rns_bridge: inbound retained for ingress retry id={fields['message_id_hex'][:8]}", RNS.LOG_ERROR)
    except Exception as e:  # noqa: BLE001
        _delete_retained_wire(fields)
        RNS.log(f"rns_bridge: ingress-retry store failed: {e}", RNS.LOG_ERROR)


def _reconstruct_ingress_message(fields: dict) -> Any:
    """Rebuild a message-like object from a retained artifact so
    `_write_inbound_to_grdb` can re-project it. A minimal holder exposing the
    attributes `_write_inbound_to_grdb` reads via `getattr`. Supports either an
    inline `packed_hex` wire or a file-sidecar `packed_file` wire."""
    wire_file = fields.get("wire_file")
    packed_file_path = None
    packed = None
    if wire_file:
        packed_file_path = _ne_wire_path(os.path.basename(str(wire_file)))
    elif fields.get("packed_file"):
        packed_file_path = _ingress_retry_sidecar_path(fields)
    else:
        packed = bytes.fromhex(fields.get("packed_hex") or "")
    return types.SimpleNamespace(
        packed=packed,
        packed_file_path=packed_file_path,
        wire_file=wire_file,
        packed_size=int(fields.get("packed_size") or len(packed or b"")),
        hash=bytes.fromhex(fields["message_id_hex"]),
        source_hash=bytes.fromhex(fields["source_hash_hex"]),
        destination_hash=bytes.fromhex(fields["destination_hash_hex"]),
        title=bytes.fromhex(fields.get("title_hex") or ""),
        content=bytes.fromhex(fields.get("content_hex") or ""),
        signature=bytes.fromhex(fields.get("signature_hex") or ""),
        stamp=bytes.fromhex(fields["stamp_hex"]) if fields.get("stamp_hex") else None,
        timestamp=float(fields.get("timestamp") or time.time()),
        method=int(fields.get("method") or 0),
        # Preserve the recorded skip_conversation decision (P1 #10): a retried
        # location-only share must NOT be re-derived as a chat message (the
        # reconstructed holder has no field-map to re-run the telemetry
        # predicate against), which would create an empty chat + bump unread.
        # Absent (older artifact) -> None -> the write re-derives from the holder.
        skip_conversation=fields.get("skip_conversation"),
        rssi=fields.get("rssi"),
        snr=fields.get("snr"),
        q=fields.get("q"),
    )


def _retry_pending_ingress() -> int:
    """Project retained inbound artifacts into the GRDB store now that it is
    reachable. Idempotent (INSERT OR REPLACE by message_id). Returns the number
    successfully projected. Best-effort; never raises.

    P1 #8: the rewrite is MERGE-AWARE. We snapshot the file size (under the lock)
    and stream it line-by-line, projecting each record and hashing canonical
    line keys instead of retaining payloads. When any snapshot record projected
    or invalid line was dropped, we re-read the snapshot and append any line
    added after `snapshot_end` (a delivery that FAILED during our pass and
    appended while we held the flag). A naive "write only remaining" would drop
    that just-appended failure and could also erase an artifact appended between
    our read and rewrite. The union keeps new failures saved until they reach
    the store, and drops only the ones that successfully projected. If nothing
    projected or was dropped, the on-disk queue is left untouched."""
    global _retrying_ingress
    if _retrying_ingress:
        return 0
    path = _ingress_retry_path()
    if path is None or not os.path.isfile(path):
        return 0
    try:
        with _ingress_retry_lock:
            if not os.path.isfile(path):
                return 0
            snapshot_end = os.path.getsize(path)
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: ingress-retry read failed: {e}", RNS.LOG_ERROR)
        return 0
    if snapshot_end <= 0:
        return 0
    # Canonical digest per line (json round-trip, sorted keys) so a line appended
    # with the same content as one we read is deduped without retaining payload
    # strings. Hashing bounds the dedupe sets' memory independently of wire size.
    def _key(line: str) -> bytes:
        try:
            canonical = json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"))
        except Exception:  # noqa: BLE001
            canonical = line
        return hashlib.sha256(canonical.encode("utf-8")).digest()
    _retrying_ingress = True
    try:
        projected = 0
        snapshot_keys: set[bytes] = set()
        drop_keys: set[bytes] = set()
        dropped_invalid = False
        completed: list[dict] = []
        try:
            with open(path, "rb") as src:
                while src.tell() < snapshot_end:
                    raw = _retry_line(src)
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        dropped_invalid = True
                        continue
                    key = _key(line)
                    snapshot_keys.add(key)
                    try:
                        fields = json.loads(line)
                    except Exception:  # noqa: BLE001
                        dropped_invalid = True
                        drop_keys.add(key)
                        continue
                    try:
                        # A prior attempt may have moved the legacy wire before
                        # its database write failed. Resolve the same validated
                        # destination as startup cleanup, without rewriting the
                        # durable record until the projection commits.
                        if fields.get("packed_file"):
                            _reconcile_ingress_cleanup_record(fields, db_ready=False, conn=None)
                        projected_ok = _write_inbound_to_grdb_impl(_reconstruct_ingress_message(fields))
                    except Exception:  # noqa: BLE001
                        projected_ok = False
                    if projected_ok:
                        projected += 1
                        drop_keys.add(key)
                        # Keep only the sidecar descriptor; a full fields dict can
                        # carry a payload-sized packed_hex string.
                        if fields.get("packed_file"):
                            completed.append({"packed_file": fields.get("packed_file")})
        except Exception as e:  # noqa: BLE001
            RNS.log(f"rns_bridge: ingress-retry read failed: {e}", RNS.LOG_ERROR)
            return 0
        if projected == 0 and not dropped_invalid:
            # Every snapshot record is still pending and no line was dropped;
            # the queue on disk (including concurrent appends) is unchanged.
            # Skipping the rewrite avoids repeated 32 MB temp-file churn every
            # 5s for a queue whose store rejects all records.
            return 0
        failure_path = path + ".tmp-" + os.urandom(8).hex()
        rewrite_ok = False
        try:
            with _ingress_retry_lock:
                with open(path, "rb") as src, open(failure_path, "w", encoding="utf-8") as out_fh:
                    # Stream the snapshot again to copy only retained failures.
                    while src.tell() < snapshot_end:
                        raw = _retry_line(src)
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        if _key(line) in drop_keys:
                            continue
                        out_fh.write(line + "\n")
                    # Append any NEW line appended since the snapshot (a concurrent
                    # delivery that failed while we were projecting). Duplicates of
                    # snapshot lines are already accounted for and skipped.
                    try:
                        with open(path, "rb") as disk_fh:
                            disk_fh.seek(snapshot_end)
                            while True:
                                raw = _retry_line(disk_fh)
                                if not raw:
                                    break
                                line = raw.decode("utf-8", errors="replace").strip()
                                if not line:
                                    continue
                                if _key(line) in snapshot_keys:
                                    continue  # already accounted for in the snapshot
                                out_fh.write(line + "\n")
                    except Exception as e:  # noqa: BLE001
                        raise RuntimeError("ingress retry tail unreadable") from e
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                # Rewrite the queue atomically before deleting obsolete legacy
                # sidecars: a crash mid-rewrite must not leave a queue record whose
                # sidecar has already been removed, and a failed rewrite keeps the
                # old queue (and sidecars) intact for the next retry pass.
                os.replace(failure_path, path)
            rewrite_ok = True
        except Exception as e:  # noqa: BLE001
            RNS.log(f"rns_bridge: ingress-retry rewrite failed: {e}", RNS.LOG_ERROR)
            try:
                os.unlink(failure_path)
            except Exception:  # noqa: BLE001
                pass
        if not rewrite_ok:
            return projected
        for fields in completed:
            _delete_ingress_retry_sidecar(fields)
        return projected
    finally:
        _retrying_ingress = False


def _grdb_is_known_sender(source_hash: bytes) -> bool:
    """True when the sender is a known (FAVORITED) contact, matching the app's
    `IncomingMessageHandler` filter exactly: a known contact is an existing
    conversation with `is_favorite != 0` (Favorites.swift). "Conversation
    exists" alone is NOT enough - a prior conversation with an *unfavorited*
    sender would otherwise let their new message past the NE's `block_unknown_
    senders` filter even though the app would drop it (Issue 4). Fail OPEN on
    any read error — better to surface a message than silently drop mail."""
    try:
        with _grdb_lock:
            _open_grdb()
            if _grdb_conn is None:
                return True
            row = _grdb_conn.execute(
                "SELECT is_favorite FROM conversations WHERE destination_hash = ?",
                (source_hash,),
            ).fetchone()
        # No conversation row => unknown. Present => known only if favorited
        # (is_favorite != 0), mirroring `conversation != nil && isFavorite != 0`.
        return row is not None and int(row[0] or 0) != 0
    except Exception:  # noqa: BLE001
        return True


def _write_inbound_to_grdb_impl(message: Any) -> bool:
    """Persist one inbound message to the shared GRDB store, mirroring
    `MessageRecord(from:)` + `updateConversationForMessage`. Returns True on
    success. Best-effort; never raises (called from the LXMF delivery callback).
    This is the implementation; the ingress-retry wrapper
    (`_write_inbound_to_grdb`) adds durable retention on failure.

    Above `_GRDB_LARGE_WIRE_THRESHOLD` the wire is moved to the durable App-Group
    sidecar and the row stores only a small marker naming it; SQLite blob bind /
    incremental writes are avoided entirely (they keep payload-sized dirty pages
    and write the payload multiple times). Small wires stay inline bytes."""
    view = None
    owned_mmap = None
    owned_file = None
    try:
        with _grdb_lock:
            _open_grdb()
            conn = _grdb_conn
            if conn is None:
                return False
            message_id = bytes(getattr(message, "hash", None) or b"")
            source_hash = bytes(getattr(message, "source_hash", None) or b"")
            destination_hash = bytes(getattr(message, "destination_hash", None) or b"")
            if not (message_id and source_hash and destination_hash):
                return False
            wire_file = getattr(message, "wire_file", None)
            if wire_file:
                filename = os.path.basename(str(wire_file))
                wire_path = _ne_wire_path(filename)
                if wire_path is None or not os.path.isfile(wire_path):
                    return False
                expected_size = int(getattr(message, "packed_size", 0) or 0)
                try:
                    actual_size = os.path.getsize(wire_path)
                except Exception:  # noqa: BLE001
                    return False
                if expected_size > 0 and actual_size != expected_size:
                    return False
                stored_packed = _ne_wire_marker(filename)
            else:
                view, owned_mmap, owned_file = _packed_blob_view(message)
                if view is None or len(view) == 0:
                    return False  # the app requires a non-empty packed_lxmf
                if len(view) > _GRDB_LARGE_WIRE_THRESHOLD:
                    filename = _persist_ne_wire(message, view, message_id)
                    if filename is None:
                        return False
                    stored_packed = _ne_wire_marker(filename)
                else:
                    stored_packed = bytes(view)
            title = bytes(getattr(message, "title", None) or b"")
            content = bytes(getattr(message, "content", None) or b"")
            signature = bytes(getattr(message, "signature", None) or b"")
            stamp = getattr(message, "stamp", None)
            stamp_b = bytes(stamp) if stamp is not None else None
            timestamp = float(getattr(message, "timestamp", None) or time.time())
            method = int(getattr(message, "method", None) or 0)
            # Inbound conversation is keyed by the SOURCE hash (the peer we're
            # talking to), matching `updateConversationForMessage`.
            conversation_hash = source_hash
            now = time.time()
            rssi = getattr(message, "rssi", None)
            snr = getattr(message, "snr", None)
            q = getattr(message, "q", None)

            # Telemetry-only location shares must NOT bump the conversation's
            # unread count / preview / recency: the app's chat view already
            # filters these rows out of display (MessagingViewModel.swift:297),
            # so counting them inflates the chats badge (SUM(unread_count)) and
            # can surface a ghost conversation with no visible messages. The
            # location maps from the MESSAGE row (the app's handleInbound
            # telemetry side-channel reads the packed wire), not the
            # conversation row, so we still persist the message below and only
            # skip the conversation upsert here. Mirrors the app-side
            # `isUserNotifiableMessage` / chat-view telemetry predicate.
            # P1 #10: a RETRIED message carries its recorded decision on the
            # holder (the reconstructed holder has no field-map to re-derive
            # from), so honor it when present; otherwise derive from the holder.
            recorded_skip = getattr(message, "skip_conversation", None)
            skip_conversation = (
                recorded_skip if recorded_skip is not None
                else _is_telemetry_only_inbound(message)
            )

            # P1 #11: idempotency across retry re-projection. The message row is
            # `INSERT OR REPLACE` (idempotent), but the conversation upsert below
            # increments unread_count on EVERY call. If the extension stops after a
            # retry commits the message row but before it clears the retained
            # artifact, the next retry re-projects the SAME message: the row is
            # replaced, but the conversation's unread count would be raised a second
            # time. Guard: if this message_id is already stored, it was already
            # counted when first persisted, so skip the conversation upsert (the
            # message row is still refreshed below).
            already_stored = conn.execute(
                "SELECT 1 FROM messages WHERE message_id = ? LIMIT 1",
                (message_id,),
            ).fetchone() is not None

            # A re-projected duplicate keeps its original receipt time:
            # `created_at` is the app's message-details "Received" timestamp
            # (issue #204), so only `updated_at` moves on a refresh.
            stored_created_at = now
            if already_stored:
                prev = conn.execute(
                    "SELECT created_at FROM messages WHERE message_id = ? LIMIT 1",
                    (message_id,),
                ).fetchone()
                if prev is not None and prev[0] is not None:
                    stored_created_at = float(prev[0])

            try:
                # 1. Conversation upsert (foreign key requires it first). Mirrors
                #    LXMFSwift: set preview/timestamp if newer, increment unread if
                #    inbound. Skipped for telemetry-only location shares (see above)
                #    and for an already-stored message (idempotency, see P1 #11).
                if not skip_conversation and not already_stored:
                    cur = conn.execute(
                        "SELECT destination_hash, last_message_timestamp, unread_count "
                        "FROM conversations WHERE destination_hash = ?",
                        (conversation_hash,),
                    )
                    conv = cur.fetchone()
                    preview = None
                    try:
                        preview = content.decode("utf-8")[:100] if content else None
                    except Exception:  # noqa: BLE001
                        preview = None
                    if conv is None:
                        # `is_pinned` is omitted from the column list on purpose so
                        # the schema DEFAULT 0 applies - binding an explicit NULL
                        # would store NULL and the app's ConversationRecord (a
                        # non-optional Int) then fails to decode the whole row,
                        # throwing every getConversations() and freezing the Chats
                        # list (see 559eccb4 inbound regression).
                        conn.execute(
                            "INSERT INTO conversations "
                            "(destination_hash, display_name, last_message_timestamp, "
                            " last_message_preview, unread_count, is_unread, is_favorite, "
                            " icon_name, icon_fg_color, icon_bg_color, "
                            " created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?,0,NULL,NULL,NULL,?,?)",
                            (conversation_hash, None, timestamp, preview, 1, 1, now, now),
                        )
                    else:
                        _, last_ts, unread = conv
                        if timestamp >= (last_ts or 0):
                            conn.execute(
                                "UPDATE conversations SET last_message_timestamp=?, "
                                "last_message_preview=COALESCE(?, last_message_preview), "
                                "unread_count=?, is_unread=1, updated_at=? "
                                "WHERE destination_hash=?",
                                (timestamp, preview, int(unread or 0) + 1, now, conversation_hash),
                            )
                        else:
                            conn.execute(
                                "UPDATE conversations SET unread_count=?, is_unread=1, "
                                "updated_at=? WHERE destination_hash=?",
                                (int(unread or 0) + 1, now, conversation_hash),
                            )

                # 2. Message row (insert or replace by message_id). Mirrors
                #    MessageRecord(from:) column-for-column. `fields` column is left
                #    NULL (the app stores the wire in packed_lxmf and ignores the
                #    separate fields column for wire rows).
                conn.execute(
                    "INSERT OR REPLACE INTO messages "
                    "(message_id, conversation_hash, destination_hash, source_hash, "
                    " signature, timestamp, title, content, fields, stamp, state, "
                    " method, delivery_attempts, progress, incoming, rssi, snr, q, "
                    " ratchet_id, packed_lxmf, receiving_interface, reply_to_id, "
                    " reactions_json, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        message_id, conversation_hash, destination_hash, source_hash,
                        signature, timestamp, title, content, None, stamp_b,
                        _GRDB_STATE_DELIVERED, method, 0, 0.0, 1,
                        float(rssi) if rssi is not None else None,
                        float(snr) if snr is not None else None,
                        float(q) if q is not None else None,
                        None, stored_packed,
                        None, None, None, stored_created_at, now,
                    ),
                )
                conn.commit()
            except Exception:
                # Release the write lock and undo the unread increment before
                # another callback or retry can reuse this connection.
                conn.rollback()
                raise
        RNS.log(f"rns_bridge: inbound persisted to grdb id={message_id.hex()[:8]}", RNS.LOG_DEBUG)
        return True
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: grdb write failed: {e}", RNS.LOG_ERROR)
        return False
    finally:
        _close_packed_blob_view(view, owned_mmap, owned_file)


def _write_inbound_to_grdb(message: Any) -> bool:
    """Public inbound-persist entry point. Attempts the GRDB write; on failure it
    durably retains the raw artifact (`ingress-retry.jsonl`, NE-owned) so the
    message is not lost until the peer re-sends, and `_retry_pending_ingress`
    projects it into the store once the store is reachable again (P1 #4).

    P1 #8: a failing delivery is ALWAYS retained, including one that fails while
    an ingress-retry pass is running (previously `and not _retrying_ingress`
    suppressed the save, so a message that failed during the retry window was
    dropped entirely). The retry pass's merge-aware rewrite (`_retry_pending_
    ingress`) is safe against this: it re-reads the file after projecting and
    keeps any line appended since its snapshot, so a just-appended failure is
    picked up on the next pass rather than lost."""
    ok = _write_inbound_to_grdb_impl(message)
    if not ok:
        fields = _ingress_retry_fields(message)
        if fields is not None:
            _store_ingress_retry_artifact(fields)
    return ok


def _is_telemetry_only_inbound(message: Any) -> bool:
    """True for an inbound LXMF message that is a location share: empty content
    AND the field map contains FIELD_TELEMETRY (0x02). Mirrors the app-side
    `isUserNotifiableMessage` check (IncomingMessageHandler.swift:194) and the
    chat-view filter (MessagingViewModel.swift:297) - the same predicate that
    suppresses the message bubble. These messages must NOT produce a user-facing
    notification banner; the row is still persisted so the location maps."""
    try:
        content = message.content_as_string() or ""
    except Exception:  # noqa: BLE001
        return False
    if content:
        return False
    try:
        fields = getattr(message, "fields", None)
    except Exception:  # noqa: BLE001
        return False
    if not fields:
        return False
    try:
        for key in fields.keys():
            # Field keys may be bytes (b"\x02") or int (2) depending on the
            # LXMF Python version / msgpack unpacking path.
            if isinstance(key, (bytes, bytearray)):
                value = key[0]
            elif isinstance(key, int):
                value = key
            else:
                value = bytes(key)[0]
            if value == 0x02:  # FIELD_TELEMETRY
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _publish_inbound_banner(message: Any) -> None:
    """Write a small banner payload file (sender-hash prefix + preview + thread id)
    into the shared dir and post the distinct Darwin `inboundBanner` ping so the
    NE's Swift observer posts the user-facing UNUserNotification. The NE posts it
    (not the app) so the banner shows even when the app is suspended or
    terminated - the NE process is still running. Best-effort; never raises."""
    try:
        if _grdb_path is None:
            return
        directory = os.path.dirname(_grdb_path)
        source_hash = bytes(getattr(message, "source_hash", None) or b"")
        prefix = source_hash[:4].hex() if source_hash else "0000"
        content = bytes(getattr(message, "content", None) or b"")
        try:
            text = content.decode("utf-8")
        except Exception:  # noqa: BLE001
            text = ""
        preview = (text[:80] + "…") if len(text) > 80 else text
        thread_id = source_hash.hex()
        # Resolve the sender's display name from the conversation (the app populates
        # it from announces); NULL for a new/unknown peer → the NE Swift falls back
        # to "Peer <prefix>" (matching the app's `persistInboundFromPython` naming).
        display_name = None
        try:
            with _grdb_lock:
                if _grdb_conn is not None:
                    row = _grdb_conn.execute(
                        "SELECT display_name FROM conversations WHERE destination_hash = ?",
                        (source_hash,),
                    ).fetchone()
                    if row and row[0]:
                        display_name = row[0]
        except Exception:  # noqa: BLE001
            display_name = None
        payload = {
            "senderPrefix": prefix,
            "displayName": display_name,
            "preview": preview,
            "threadId": thread_id,
        }
        payload_path = os.path.join(directory, "inbound-banner.json")
        with open(payload_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        _post_darwin(_DARWIN_INBOUND_BANNER)
        RNS.log(f"rns_bridge: inbound banner posted from={prefix}", RNS.LOG_DEBUG)
    except Exception as e:  # noqa: BLE001
        RNS.log(f"rns_bridge: inbound banner failed: {e}", RNS.LOG_DEBUG)


class _AspectAnnounceHandler:
    """Per-aspect announce handler. RNS lets you register multiple of these,
    each scoped to one `aspect_filter` — we register one for each of the four
    aspects the Columba UI surfaces (LXMF delivery, LXMF propagation,
    NomadNet node, LXST telephony) so the Network tab can show all of them
    side-by-side with the right badge / filter chip."""

    receive_path_responses = True

    def __init__(self, aspect: str):
        self.aspect_filter = aspect
        self._aspect = aspect

    def received_announce(
        self,
        destination_hash: bytes,
        announced_identity: "RNS.Identity",
        app_data: bytes | None,
    ) -> None:
        # Surface every handler invocation so we can tell aspect-filter
        # mismatches apart from "handler never ran". Goes to stdout which
        # rns_bridge redirects to NSLog; AppServices picks it up as
        # [py-stdout] lines.
        try:
            print(f"[announce-handler] aspect={self._aspect} dest={destination_hash.hex()[:16]}", flush=True)
        except Exception:
            pass
        # Pass the raw announce app_data straight up; Swift decodes the
        # display name (aspect-specific layout knowledge lives there, in
        # AppDataParser / PropagationNodeInfo, not in this thin bridge).
        app_data_hex = app_data.hex() if app_data else ""
        public_keys_hex = ""
        try:
            pub = getattr(announced_identity, "get_public_key", None)
            if callable(pub):
                public_keys_hex = pub().hex()
        except Exception:
            pass
        # Look up the receiving interface and hop count for this announce.
        # RNS stores both on the path_table entry immediately after the
        # announce is processed (Transport.py:1999):
        #   entry = [now, received_from, announce_hops, expires,
        #            random_blobs, receiving_interface, packet_hash]
        # So index 2 is `announce_hops` (number of network hops the
        # announce traversed; 0 = direct neighbor, 1+ = transit through
        # transport nodes). Index 5 is the receiving Interface object.
        interface_name = ""
        hops = 0
        try:
            entry = RNS.Transport.path_table.get(destination_hash)
            if entry:
                if len(entry) > 5 and entry[5] is not None:
                    interface_name = getattr(entry[5], "name", None) or str(entry[5])
                if len(entry) > 2 and entry[2] is not None:
                    hops = int(entry[2])
        except Exception:
            pass
        _put(
            "announce",
            dest_hash=destination_hash.hex(),
            app_data=app_data_hex,
            aspect=self._aspect,
            public_keys=public_keys_hex,
            interface_name=interface_name,
            hops=hops,
        )


# Aspects the Columba UI surfaces. Order matters: when the same destination
# announces under multiple aspects we'll emit one event per aspect.
_TRACKED_ASPECTS = (
    "lxmf.delivery",
    "lxmf.propagation",
    "nomadnetwork.node",
    "lxst.telephony",
)


def _canonical_inbound_hash(message: Any) -> bytes | None:
    """Return the wire LXMF hash, recovering it from the packed LXM if needed."""
    canonical = getattr(message, "hash", None) or getattr(message, "message_id", None)
    if canonical:
        return bytes(canonical)

    # LXMF sets both hash fields in unpack_from_bytes() before routing a valid
    # inbound message. Keep this fallback for alternate router versions that
    # retain the original packed LXM but do not expose one of those aliases.
    packed = getattr(message, "packed", None)
    if packed:
        try:
            recovered = LXMF.LXMessage.unpack_from_bytes(bytes(packed))
            recovered_hash = getattr(recovered, "hash", None)
            if recovered_hash:
                return bytes(recovered_hash)
        except Exception:
            pass
    return None


def _inbound_delivery_method_name(message: Any) -> str:
    """Map the received LXMF method to the shared persistence vocabulary."""
    method = getattr(message, "method", None)
    for attribute, name in (
        ("OPPORTUNISTIC", "opportunistic"),
        ("DIRECT", "direct"),
        ("PROPAGATED", "propagated"),
        ("PAPER", "paper"),
    ):
        if method == getattr(LXMF.LXMessage, attribute, None):
            return name
    return ""


def _receiving_interface(message: Any) -> Any | None:
    """Resolve the `RNS.Interface` a message arrived on, best-effort.

    Two sources in priority order (mirrors Columba Android's event_bridge):
      1. The torlando-tech LXMF fork sets `message.receiving_interface` on
         inbound opportunistic messages. Upstream LXMF leaves it off entirely,
         so getattr-guard.
      2. Fallback to `RNS.Transport.path_table[source_hash][5]` for
         link-based (DIRECT) deliveries and any case where the LXMF annotation
         didn't fire — every reachable destination has a path_table entry
         whose index 5 is the receiving Interface object.

    Returns `None` when neither source yields an interface; the caller treats
    that as "no signal metrics available" and omits them from the event.
    """
    recv_iface = getattr(message, "receiving_interface", None)
    if recv_iface is not None:
        return recv_iface
    source_hash_bytes = getattr(message, "source_hash", None)
    if source_hash_bytes is None:
        return None
    try:
        path_entry = RNS.Transport.path_table.get(source_hash_bytes)
        if path_entry is not None and len(path_entry) > 5:
            return path_entry[5]
    except Exception as e:  # noqa: BLE001 — fallback is best-effort
        RNS.log(f"rns_bridge: path_table fallback failed: {e}", RNS.LOG_DEBUG)
    return None


def _signal_metrics(interface_obj: Any) -> tuple[int | None, float | None]:
    """Extract (rssi, snr) from a receiving `RNS.Interface` at delivery time.

    Mirrors Columba Android's event_bridge `_signal_metrics` plus the legacy
    `signal_quality.extract_signal_metrics` BLE peer-interface fallback:
    RNode-class interfaces expose `get_rssi()` + `get_snr()`; TCP / Auto /
    Backbone interfaces don't, so the result is `(None, None)` for those. BLE
    peer sub-interfaces (`ble_reticulum.BLEPeerInterface`) don't expose
    `get_rssi` themselves but carry a `parent_interface` that does, so we try
    the object itself and then its parent. BLE has no SNR on any platform.

    Best-effort: any attribute-access / call exception falls back to `None`,
    because a signal-metrics failure must never wedge inbound message delivery.
    The values are interface-wide "latest received" stats captured at delivery
    time, not per-packet (same semantics as Android).
    """
    rssi = None
    snr = None
    if interface_obj is None:
        return rssi, snr
    candidates = [interface_obj]
    parent = getattr(interface_obj, "parent_interface", None)
    if parent is not None:
        candidates.append(parent)
    for candidate in candidates:
        if rssi is None:
            get_rssi = getattr(candidate, "get_rssi", None)
            if callable(get_rssi):
                try:
                    v = get_rssi()
                    if v is not None:
                        rssi = int(v)
                except Exception as e:  # noqa: BLE001
                    RNS.log(f"rns_bridge: get_rssi failed: {e}", RNS.LOG_DEBUG)
        if snr is None:
            get_snr = getattr(candidate, "get_snr", None)
            if callable(get_snr):
                try:
                    v = get_snr()
                    if v is not None:
                        snr = float(v)
                except Exception as e:  # noqa: BLE001
                    RNS.log(f"rns_bridge: get_snr failed: {e}", RNS.LOG_DEBUG)
        if rssi is not None and snr is not None:
            break
    return rssi, snr


def _delivery_callback(message: "LXMF.LXMessage") -> None:
    """Fires for every inbound LXMF message routed to our delivery destination."""
    try:
        content = message.content_as_string()
    except Exception:
        content = ""
    try:
        title = message.title_as_string()
    except Exception:
        title = ""
    src = message.source_hash.hex() if message.source_hash else ""
    # Preserve the canonical LXMF hash. Reactions identify their target by this
    # exact hash; synthesising a different app-local id makes peers receive the
    # reaction frame but fail to find the target message.
    canonical_hash = _canonical_inbound_hash(message)
    if canonical_hash is None:
        # Preserve the delivered content and fields even when an alternate or
        # malformed LXMF producer omitted the canonical wire hash. Swift assigns
        # a namespaced local persistence ID and keeps it out of reaction/reply
        # targeting; dropping the callback here would lose the whole message.
        RNS.log("Inbound LXMF message has no recoverable wire hash", RNS.LOG_ERROR)
    message_hash = canonical_hash.hex() if canonical_hash is not None else ""
    # Signal metrics for the receiving interface (RNode: RSSI + SNR; BLE: RSSI
    # only, and only for the central role that has an RSSI to report; TCP /
    # Auto / propagated: none). Best-effort — a failure here must not lose the
    # message, so both fall back to None when the interface is unknown or the
    # metric is unavailable. Mirrors Columba Android's event_bridge delivery
    # payload. `receiving_interface`/`receiving_hops` resolution lives in
    # `_receiving_interface`; the metric extraction lives in `_signal_metrics`.
    rssi, snr = _signal_metrics(_receiving_interface(message))
    # Background hosting (NE, durable mode): the NE owns LXMF delivery, so persist the inbound
    # row DIRECTLY into the shared App-Group GRDB store the app's UI reads, post the
    # user-facing banner (the NE posts it so it shows even when the app is
    # suspended/terminated - the NE process keeps running), and post the `newMessage`
    # ping so the app's `NodeInboundReplay` scans the store (immediately while
    # open, catch-up on start). The `block_unknown_senders` privacy filter is
    # applied BEFORE persisting (the app can't drop a row it never sees). In-process
    # backend (non-durable) leaves the legacy `_put("inbound")` path intact.
    if _durable_mode:
        try:
            message.rssi = rssi
            message.snr = snr
        except Exception:  # noqa: BLE001
            pass
        if _block_unknown_senders and not _grdb_is_known_sender(bytes.fromhex(src) if src else b""):
            RNS.log(f"rns_bridge: inbound BLOCKED source={src[:8]} (block_unknown_senders)", RNS.LOG_DEBUG)
            return
        # GATE THE SUCCESS PATH ON THE WRITE (Issue 5): if the shared GRDB write
        # fails (store missing/locked), the message is NOT persisted, so we must
        # not post the banner or the `newMessage` ping that would tell the user
        # it arrived. The write wrapper has already retained the raw artifact
        # durably (ingress-retry.jsonl, P1 #4), so the content is not lost - it is
        # re-projected into the store by `_retry_pending_ingress` as soon as the
        # store is reachable again (a later successful inbound write, or start).
        persisted = _write_inbound_to_grdb(message)
        if not persisted:
            RNS.log(
                f"rns_bridge: inbound NOT persisted (grdb write failed) source={src[:8]} "
                f"hash={message_hash[:8]} - no banner posted (artifact retained for ingress retry)",
                RNS.LOG_ERROR,
            )
            return
        # The store is reachable now (this write succeeded), so project any
        # previously-retained inbound artifacts into it (P1 #4 retry projection).
        # Idempotent + best-effort; a no-op when nothing is retained.
        _retry_pending_ingress()
        # Telemetry-only location shares (empty body + only FIELD_TELEMETRY 0x02)
        # must NOT post a notification banner - the empty preview would render as
        # the generic "New message" and spam the user while location is shared.
        # The GRDB write above + the newMessage ping below still run, so the
        # location persists and maps on the peer's screen; only the banner is
        # suppressed. (The app's NodeInboundReplay runs with
        # suppressUserNotifications, so this NE banner is the only notification.)
        if not _is_telemetry_only_inbound(message):
            _publish_inbound_banner(message)
        _post_darwin(_DARWIN_NEW_MESSAGE)
        return
    # Legacy in-process path only: carry the inbound LXMF field map (telemetry /
    # attachments / reactions / replies / icon / cease) to Swift as
    # MessagePack-packed hex. Swift decodes it via LxmfFieldCodec →
    # IncomingMessageHandler. Empty when there are no fields or packing fails
    # (graceful — content/title still flow). Durable mode persists the wire
    # (or its ne-wire sidecar) directly and never reads fields_hex, so it must
    # not pay a full field-map pack/hex pass in the memory-limited NE.
    fields_hex = ""
    try:
        if getattr(message, "fields", None):
            from RNS.vendor import umsgpack
            fields_hex = umsgpack.packb(message.fields).hex()
    except Exception:
        fields_hex = ""
    _put(
        "inbound",
        source_hash=src,
        message_hash=message_hash,
        content=content,
        title=title,
        fields_hex=fields_hex,
        method=_inbound_delivery_method_name(message),
        rssi=rssi,
        snr=snr,
    )


# [MEM-LIMITS] Bound peer-cache occupancy without overriding RNS's
# interface-dependent path expiry policy. These are Transport class attributes,
# not reticulum.conf options; unsupported attributes are reported as inert.
# The unused-path pool only bounds never-used paths, not all retained routes.
_MEMORY_LIMITS: tuple[tuple[str, int], ...] = (
    # Unused path-table entries retained before the pool cull kicks in
    # (default 2048; each entry drags a known_destinations record with it).
    ("PATH_POOL_UNUSED_TARGET", 512),   # RNS >= 1.6.0
    # Announce random blobs kept per destination (default 64 in memory / 32
    # persisted). They are a dedupe window plus a max() timebase, so trimming to
    # the most recent 16 keeps both properties and cuts the largest per-peer
    # term (~10 B each, up to ~640 B per repeat announcer).
    ("MAX_RANDOM_BLOBS", 16),
    ("PERSIST_RANDOM_BLOBS", 16),
    # Duplicate-packet filter window (default 1 000 000 hashes, swapped at half).
    # 1.6.0 stores them densely (16 B each) so the default still means ~16 MB;
    # 1.4.2 keeps a plain `set` of bytes, i.e. ~90 B each, so the same default is
    # ~90 MB and jetsams long before the swap. Both layouts read the attribute at
    # swap time, so the override bounds them alike. 100k at the observed ~400
    # packets/min is a ~2 h window per generation - retransmits live in seconds,
    # and announce replay is guarded by the random-blob timebase, not this list.
    ("hashlist_maxsize", 100_000),
)

# Set COLUMBA_RNS_UNCAPPED=1 to run the uncapped defaults (A/B measurement).
_MEMORY_LIMITS_DISABLED_ENV = "COLUMBA_RNS_UNCAPPED"


def _apply_memory_limits() -> dict[str, int]:
    """Apply supported cache caps without changing path expiration policy.

    Set before runtime startup so the caps cover initial traffic. Attributes
    are process-global and are not reset on stop().
    """
    import os as _os
    if _os.environ.get(_MEMORY_LIMITS_DISABLED_ENV, "") not in ("", "0", "false"):
        return {}
    applied: dict[str, int] = {}
    for name, value in _MEMORY_LIMITS:
        try:
            if not hasattr(RNS.Transport, name):
                continue
            setattr(RNS.Transport, name, int(value))
            applied[name] = int(value)
        except Exception:
            pass
    return applied


# [MEM] Periodic table census. The NE's footprint curve alone cannot say WHICH
# table holds the bytes; this writes the counts next to the footprint ring so a
# jetsam kill is attributable after the fact.
#
# Output goes to the NE's `ext-diag.log` (App-Group `Library/`), the file the app
# mirrors into `Documents/ext-diag.log` every ~2 s and which is pullable with
# `devicectl device copy from --domain-type appDataContainer`. PII-free: counts
# only, no hashes, no paths.
_CENSUS_EVERY_SECONDS = 60.0
_CENSUS_STARTED = [False]
_MEMORY_ATTRIBUTION_ENV = "COLUMBA_MEMORY_ATTRIBUTION"
_MEMORY_ATTRIBUTION_SECONDS = 300.0
_MEMORY_SAMPLE_SECONDS = 0.100
_PYMALLOC_BUFFER_BYTES = 8192


def _parse_pymalloc_stats(raw: bytes, *, truncated=False) -> dict:
    """Accept only the verified 3.13 pymalloc labels; never return report text."""
    if type(raw) is not bytes:
        return {"status": "unavailable"}
    if truncated or len(raw) >= _PYMALLOC_BUFFER_BYTES:
        return {"status": "truncated"}
    try:
        def number(value):
            if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", value):
                raise ValueError("unsupported numeric format")
            return int(value.replace(",", ""))

        text = raw.decode("ascii")
        patterns = {
            "arenas_current": r"# arenas allocated current\s*=\s*([0-9,]+)",
            "allocated_block_bytes": r"# bytes in allocated blocks\s*=\s*([0-9,]+)",
            "available_block_bytes": r"# bytes in available blocks\s*=\s*([0-9,]+)",
        }
        metrics = {}
        for name, pattern in patterns.items():
            matches = re.findall(r"^" + pattern + r"$", text, re.MULTILINE)
            if len(matches) != 1:
                return {"status": "unavailable"}
            metrics[name] = number(matches[0])
        arenas = re.findall(
            r"^([0-9,]+) arenas \* ([0-9,]+) bytes/arena\s*=\s*([0-9,]+)$",
            text, re.MULTILINE)
        pools = re.findall(
            r"^([0-9,]+) unused pools \* ([0-9,]+) bytes\s*=\s*([0-9,]+)$",
            text, re.MULTILINE)
        if len(arenas) != 1 or len(pools) != 1:
            return {"status": "unavailable"}
        arena_count, arena_size, arena_bytes = (number(value) for value in arenas[0])
        unused_pools, pool_size, pool_bytes = (number(value) for value in pools[0])
        if (arena_count != metrics["arenas_current"] or arena_size <= 0 or pool_size <= 0
                or arena_count * arena_size != arena_bytes
                or unused_pools * pool_size != pool_bytes
                or (metrics["allocated_block_bytes"] + metrics["available_block_bytes"]
                    + pool_bytes > arena_bytes)):
            return {"status": "unavailable"}
        metrics.update(arena_bytes=arena_bytes, arena_size=arena_size,
                       unused_pools=unused_pools, unused_pool_bytes=pool_bytes,
                       pool_size=pool_size, status="complete")
        return metrics
    except (UnicodeError, ValueError, TypeError, OverflowError):
        return {"status": "unavailable"}


def _pymalloc_stats() -> dict:
    """3.13's int _PyObject_DebugMallocStats(FILE*), with the GIL held.

    This is an allocator pool scan, not a heap walk; its runtime is not capped.
    Fixed memory FILE only: no stderr redirection, disk file, or private structs.
    Arena bytes include allocated/free blocks and pools, not additional memory.
    """
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 13):
        return {"status": "unavailable"}
    stream = None
    try:
        report = ctypes.pythonapi._PyObject_DebugMallocStats
        report.argtypes = [ctypes.c_void_p]
        report.restype = ctypes.c_int
        libc = ctypes.CDLL(None)
        libc.fmemopen.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
        libc.fmemopen.restype = ctypes.c_void_p
        libc.fflush.argtypes = [ctypes.c_void_p]
        libc.fflush.restype = ctypes.c_int
        libc.ftell.argtypes = [ctypes.c_void_p]
        libc.ftell.restype = ctypes.c_long
        libc.fclose.argtypes = [ctypes.c_void_p]
        libc.fclose.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(_PYMALLOC_BUFFER_BYTES)
        stream = libc.fmemopen(buffer, len(buffer), b"w")
        if not stream:
            return {"status": "unavailable"}
        supported = report(stream)  # PyDLL keeps the GIL across the private call.
        flushed = libc.fflush(stream)
        length = libc.ftell(stream)
        if not supported:
            return {"status": "unavailable"}
        if flushed != 0 or length < 0 or length >= len(buffer) - 1:
            return {"status": "truncated"}
        return _parse_pymalloc_stats(buffer.raw[:length])
    except (AttributeError, OSError, TypeError, ValueError):
        return {"status": "unavailable"}
    finally:
        if stream:
            libc.fclose(stream)


def _memory_attribution_roots() -> list:
    """Capture only fixed, inspected tables; never hold _lock during sizing."""
    roots = []
    with _lock:
        tr = getattr(RNS, "Transport", None)
        for name in ("path_table", "path_states", "held_announces", "reverse_table",
                     "link_table", "tunnels", "path_requests", "announce_table"):
            roots.append(("rns_" + name, getattr(tr, name, None)))
        roots.append(("rns_known_destinations",
                      getattr(getattr(RNS, "Identity", None), "known_destinations", None)))
        # Pinned RNS.Storage uses dense backing buffers, not built-in tables.
        hashes = getattr(tr, "packet_hashlist", None)
        roots.extend((("rns_hash_current", getattr(hashes, "_cur", None)),
                      ("rns_hash_previous", getattr(hashes, "_prv", None))))
        rates = getattr(tr, "announce_rate_table", None)
        for label, field in (("index", "_index"), ("keys", "_keys"),
                             ("last", "_last"), ("blocked", "_blocked"),
                             ("violations", "_viol"), ("timestamps", "_ts"),
                             ("lengths", "_ts_len"), ("heads", "_ts_head")):
            roots.append(("rns_rate_" + label, getattr(rates, field, None)))
        router = _state.get("router")
        # Pinned LXMRouter initializes these as dict/list containers. Message
        # instances inside pending queues deliberately remain opaque.
        for name in ("outbound_stamp_costs", "available_tickets", "pending_inbound",
                     "pending_outbound", "pending_deferred_stamps"):
            roots.append(("lxmf_" + name, getattr(router, name, None)))
        # Queue.queue is the standard queue.Queue deque; no copy or drain.
        roots.append(("bridge_events", _events.queue))
    return roots


def _memory_attribution_lines() -> list[str]:
    """Fixed names + numbers/status only; reachable estimates are non-additive."""
    wall_ms, pid = int(time.time() * 1000), os.getpid()
    prefix = f"[PYMEM] wall_ms={wall_ms} pid={pid}"
    try:
        blocks = int(sys.getallocatedblocks())
    except (AttributeError, ValueError):
        blocks = -1
    scan_start = time.monotonic()
    allocator = _pymalloc_stats()
    elapsed_ms = int((time.monotonic() - scan_start) * 1000)
    lines = [f"{prefix} category=allocator allocated_blocks={blocks} elapsed_ms={elapsed_ms} " +
             " ".join(f"{key}={value}" for key, value in allocator.items())]
    roots = _memory_attribution_roots()
    graph_start = time.monotonic()
    deadline = graph_start + _MEMORY_SAMPLE_SECONDS
    for category, root in roots:
        metrics = ({"status": "unavailable"} if root is None else
                   heap_sampler.sample(root, deadline=deadline))
        lines.append(f"{prefix} category={category} " +
                     " ".join(f"{key}={value}" for key, value in metrics.items()))
    lines.append(f"{prefix} category=sample "
                 f"graph_elapsed_ms={int((time.monotonic() - graph_start) * 1000)} "
                 f"elapsed_ms={int((time.monotonic() - scan_start) * 1000)}")
    return lines


def _ne_diag_path() -> str | None:
    """Resolve the NE diagnostic log to append to, once per session.

    `<config_dir>` is the per-identity RNS dir (AppGroupPaths: app-group root /
    `Columba` / `python-<hash>`), so the App-Group root is two levels up and the
    NE log the host app mirrors is `<root>/Library/ext-diag.log`. Fall back to a
    sibling `mem-diag.log` when that Library dir is absent (in-process backend,
    simulator) so census lines are still retrievable next to the config.
    """
    cfg = _state.get("config_dir")
    if not cfg:
        return None
    if not _DIAG_PATH:
        library = os.path.join(os.path.dirname(os.path.dirname(cfg)), "Library")
        if os.path.isdir(library):
            _DIAG_PATH.append(os.path.join(library, "ext-diag.log"))
        else:
            _DIAG_PATH.append(os.path.join(cfg, "mem-diag.log"))
    return _DIAG_PATH[0]


_DIAG_PATH: list[str] = []


def _diag_append(line: str) -> bool:
    """Append one line to the NE diagnostic log. Never raises."""
    path = _ne_diag_path()
    if not path:
        return False
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S', time.localtime())}] {line}\n")
        return True
    except Exception:
        return False


def _startup_checkpoint(stage: str) -> None:
    """The app exports fixed stage names only. pid links these to NE memory samples."""
    _diag_append(f"[NODE-BOOT] pid={os.getpid()} wall_ms={int(time.time() * 1000)} stage={stage}")


def _table_census() -> dict[str, int]:
    """Count the entries in every per-peer RNS table. Never raises."""
    counts: dict[str, int] = {}
    tr = getattr(RNS, "Transport", None)
    if tr is None:
        return counts

    def _count(key: str, name: str, fn=None) -> None:
        try:
            source = getattr(tr, key, None)
            if source is None:
                return
            counts[name] = int(fn(source)) if fn else len(source)
        except Exception:
            pass

    _count("path_table", "pt")
    # `used` is IDX_PT_USED (7) only on RNS >= 1.6.0; older entries are 7 long
    # and have no used marker, i.e. they have never been used.
    try:
        counts["ptu"] = sum(1 for e in tr.path_table.values() if len(e) <= 7 or not e[7])
    except Exception:
        pass
    # `known_destinations` lives on RNS.Identity (which owns its cull at
    # Identity.py:404); its entries are [last_announce, packet_hash,
    # public_key, app_data, used, ...] - the announce random-blob list is NOT
    # there, it is path_table[IDX_PT_RANDBLOBS] (Transport.py:2331).
    try:
        counts["kd"] = len(RNS.Identity.known_destinations)
    except Exception:
        pass
    try:
        counts["blobs"] = sum(
            len(e[4]) for e in tr.path_table.values()
            if len(e) > 4 and isinstance(e[4], list)
        )
    except Exception:
        pass
    _count("path_states", "ps")
    _count("announce_rate_table", "art")
    _count("packet_hashlist", "phl")
    _count("held_announces", "ha")
    _count("reverse_table", "rt")
    _count("link_table", "lt")
    _count("tunnels", "tuns")
    _count("path_requests", "preq")
    _count("announce_table", "at")
    _count("interfaces", "ifs")
    return counts


def _census_line(counts: dict[str, int]) -> str:
    return "[MEM] " + " ".join(f"{k}={v}" for k, v in counts.items())


def _start_census_thread(applied_limits: dict[str, int]) -> None:
    """Emit a `[MEM]` census line every minute. Idempotent per process."""
    if _CENSUS_STARTED[0]:
        return
    _CENSUS_STARTED[0] = True
    version = getattr(RNS, "__version__", None) or "unknown"
    skipped = [name for name, _ in _MEMORY_LIMITS if name not in applied_limits]
    parts = [f"rns={version}"]
    parts += [f"{k}={v}" for k, v in applied_limits.items()]
    if skipped:
        parts.append("inert=" + ",".join(skipped))
    limits_line = "[MEM] limits " + " ".join(parts)
    if not applied_limits:
        limits_line = f"[MEM] limits rns={version} uncapped ({_MEMORY_LIMITS_DISABLED_ENV} set)"
    print(limits_line, flush=True)
    _diag_append(limits_line)

    def _loop() -> None:
        next_attribution = 0.0
        while True:
            if (os.environ.get(_MEMORY_ATTRIBUTION_ENV) == "1"
                    and time.monotonic() >= next_attribution):
                try:
                    attribution = "\n".join(_memory_attribution_lines())
                    print(attribution, flush=True)
                    _diag_append(attribution)
                except Exception:
                    # No exception text: it may contain keys, paths, or reprs.
                    line = (f"[PYMEM] wall_ms={int(time.time() * 1000)} pid={os.getpid()} "
                            "category=sample status=unavailable")
                    print(line, flush=True)
                    _diag_append(line)
                finally:
                    next_attribution = time.monotonic() + _MEMORY_ATTRIBUTION_SECONDS
            time.sleep(_CENSUS_EVERY_SECONDS)
            try:
                counts = _table_census()
                if not counts:
                    continue
                line = _census_line(counts)
                print(line, flush=True)
                _diag_append(line)
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True, name="rns-mem-census").start()


_STEP_WATCHDOG_INTERVAL = 5.0
_STEP_THRESHOLD_BYTES = 3 * 1024 * 1024
_STEP_TOP_TYPES = 6
_TRACE_ALLOC_ENV = "COLUMBA_TRACE_ALLOC"
# Module-level, NOT in `_state`: `stop()` rebuilds `_state` from scratch, so
# `start()` runs its whole body again on every reconnect and a flag inside it
# would reset with the dict. Same reason `_CENSUS_STARTED` lives here.
_STEP_WATCHDOG_STARTED = [False]


def _peak_rss_bytes() -> int:
    """This process's peak resident size in bytes (Darwin reports bytes, not KB).

    RSS is not the jetsam metric (phys_footprint is); its lifetime peak only
    signals that a resident high-water mark changed, possibly before this poll.
    Never raises; without getrusage it reports 0 and the watchdog idles.
    """
    try:
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        return 0


def _heap_top_types() -> tuple[list[tuple[str, int]], int]:
    """`(top, total)`: the most numerous gc-visible types, and how many were seen.

    A full heap walk (~100 ms plus a list as long as the heap), so it belongs on
    the step path only, never the sampling path. Untracked bytes/str and payload
    growth inside existing containers are invisible to type counts. Flat counts
    cannot distinguish Python payloads, allocator slack, or native/mapped memory.
    """
    try:
        counts: dict[str, int] = {}
        objects = gc.get_objects()
        try:
            for obj in objects:
                name = type(obj).__name__
                counts[name] = counts.get(name, 0) + 1
        finally:
            del objects
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:_STEP_TOP_TYPES]
        return top, sum(counts.values())
    except Exception:
        return [], 0


def _trace_top_sites() -> list[str]:
    """Top allocation sites, but only when the operator armed tracemalloc.

    Off unless `COLUMBA_TRACE_ALLOC` names a frame depth: the trace tables cost
    tens of megabytes in a process whose entire problem is a ~50 MB ceiling, so
    line-level attribution is something a diagnostic build asks for explicitly.
    """
    try:
        if not tracemalloc.is_tracing():
            return []
        return [str(stat).replace("\n", " ")
                for stat in tracemalloc.take_snapshot().statistics("lineno")[:3]]
    except Exception:
        return []


def _step_line(rss: int, delta: int) -> str:
    """One `[STEP]` line: the new peak, what is on the heap, what the tables hold."""
    top, total = _heap_top_types()
    parts = [f"[STEP] rss={rss / 1e6:.1f}MB +{delta / 1e6:.1f}MB objs={total}"]
    if top:
        parts.append(" ".join(f"{name}={count}" for name, count in top))
    counts = _table_census()
    if counts:
        parts.append(" ".join(f"{key}={value}" for key, value in counts.items()))
    sites = _trace_top_sites()
    if sites:
        parts.append(" | ".join(sites))
    return " ".join(parts)


def _arm_alloc_trace() -> bool:
    """Start tracemalloc when `COLUMBA_TRACE_ALLOC` names a frame depth."""
    depth = os.environ.get(_TRACE_ALLOC_ENV)
    if not depth:
        return False
    try:
        tracemalloc.start(max(1, int(depth)))
        return True
    except Exception:
        return False


def _step_poll(high: int) -> tuple[int, str]:
    """One watchdog tick: `(baseline, report)`, with `report` empty by default.

    The baseline only moves when a step is reported, so a drift of 2 MB per tick
    still trips the threshold on the second tick instead of hiding in the noise.
    It is re-read AFTER the heap walk, because the list that walk builds is
    itself megabytes - reporting it would blame the instrument for the leak.
    """
    rss = _peak_rss_bytes()
    delta = rss - high
    if delta < _STEP_THRESHOLD_BYTES:
        return high, ""
    try:
        report = _step_line(rss, delta)
    except Exception:
        report = ""
    return _peak_rss_bytes(), report


def _start_step_watchdog() -> None:
    """Log a `[STEP]` line every time this process raises its RSS peak by 3 MB.

    One watcher per process: `stop()` rebuilds `_state`, so `start()` runs its
    whole body again after every reconnect and would otherwise stack a polling
    thread (and repeat the heap walk once per watcher) for each disconnect.

    WHY: with the RNS tables capped the footprint plateaus (34 MB, flat for
    hours) and the kills now come from one-second jumps of 3-11 MB that never
    come back down. The 60 s census cannot see a 1 s event, and by the next
    minute the culprit is gone. Peak RSS is a syscall that allocates nothing, so
    it is cheap to poll every 5 s; the expensive heap walk runs only on a peak.
    """
    if _STEP_WATCHDOG_STARTED[0]:
        return
    _STEP_WATCHDOG_STARTED[0] = True
    traced = _arm_alloc_trace()
    # The starting peak goes on the log because a wrong unit assumption has to be
    # visible: `ru_maxrss` is bytes on Darwin and kilobytes on Linux, and reading
    # it wrong would leave the threshold permanently unreachable in silence.
    baseline = _peak_rss_bytes()
    line = ("[STEP] watchdog interval="
            f"{_STEP_WATCHDOG_INTERVAL:.0f}s threshold="
            f"{_STEP_THRESHOLD_BYTES // (1024 * 1024)}MB "
            f"tracemalloc={'on' if traced else 'off'} "
            f"peak={baseline / 1e6:.1f}MB")
    print(line, flush=True)
    _diag_append(line)

    def _loop() -> None:
        high = baseline
        while True:
            time.sleep(_STEP_WATCHDOG_INTERVAL)
            high, report = _step_poll(high)
            if report:
                print(report, flush=True)
                _diag_append(report)

    threading.Thread(target=_loop, daemon=True, name="rns-mem-step").start()


def start(
    config_dir: str,
    identity_path: str,
    display_name: str,
    identity_bytes: bytes | None = None,
    block_unknown_senders: bool = False,
    host_persistence: str = "in_process",
    incoming_message_size_limit_kb: int | None = None,
) -> dict[str, str]:
    """Initialize Reticulum + LXMRouter. Idempotent — returns local_info if already up.

    The RNS config file at `<config_dir>/config` must already exist — Swift
    writes it from the user's `InterfaceEntity` records before calling
    `start()`. See `PythonConfigWriter.swift`. If the config file is missing,
    Reticulum will fall back to its default behavior (create a default
    config and try to auto-discover interfaces).

    Identity precedence (highest first):
      1. `identity_bytes` — raw 64-byte private key blob (preferred path for iOS;
         Swift reads it from Keychain and hands it over). Identity is loaded via
         RNS.Identity.from_bytes() and never touches the filesystem.
      2. `identity_path` — existing file on disk; loaded via RNS.Identity.from_file().
      3. Neither — generate a fresh identity and persist to `identity_path` (PoC
         and CLI use; iOS production should never hit this branch since the
         Keychain entry is created on first launch by Swift)."""
    initialize_ios_runtime()

    # Clear stale native work outside the bridge lock before a new startup.
    with _lock:
        if _state["started"]:
            return _local_info()
    _uninstall_native_stamp_search()

    with _lock:
        # A concurrent start may have completed while cancellation ran.
        if _state["started"]:
            return _local_info()

        os.makedirs(config_dir, exist_ok=True)
        _state["config_dir"] = config_dir
        # A restart can key a different per-identity dir; re-resolve the diag log.
        _DIAG_PATH.clear()
        _startup_checkpoint("storage")
        _cleanup_resource_staging(config_dir)

        # Durable NE-only persistence (background hosting): the NE runs Python in a Network
        # Extension process whose App-Group config dir is shared with the app, so
        # the app can't observe delivery directly. The NE points the durable inbox
        # at the shared per-identity dir (next to lxmf-swift.db) so the app can
        # drain it cross-process, and points the GRDB store the app's UI reads
        # (`lxmf-swift.db`, opened via `AppGroupPaths.lxmfDatabaseURL`) - inbound
        # is persisted there by `_delivery_callback` and scanned by the app's
        # `NodeInboundReplay`. The `block_unknown_senders` privacy toggle
        # (mirrored into the AppGroup suite by the app, passed in by the NE)
        # filters inbound before persisting. Idempotent across restarts.
        #
        # This is an EXPLICIT opt-in at the Python API boundary: callers that
        # omit `host_persistence` (default "in_process") keep the established
        # in-process inbound path and leave `_durable_mode` off. The iOS app
        # does not use that default: both hosting modes dispatch through the
        # shared `PythonNodeEngine`, use the shared App-Group config directory,
        # and pass `host_persistence: "ne"`; the app also starts
        # `NodeInboundReplay` without checking the hosting mode. Only standalone
        # Python API callers running a non-app in-process node should rely on
        # durable mode staying off.
        if host_persistence == "ne":
            _set_inbox_path(os.path.join(config_dir, "ne-inbox.db"))
            _set_grdb_store(
                os.path.join(config_dir, "lxmf-swift.db"),
                block_unknown_senders=block_unknown_senders,
            )
            # Reconcile retained inbound artifacts and sidecars before the router
            # can deliver new messages into the same queue/directories.
            _startup_checkpoint("ingress")
            _cleanup_ingress_retry_store()

        # Both RNS.Reticulum.__init__ and LXMF.LXMRouter.__init__ call signal.signal()
        # for SIGINT/SIGTERM. That requires Python's main thread; we're on a Swift
        # dispatch queue, so the call raises ValueError. iOS apps don't receive these
        # signals (UIKit handles app lifecycle), so stubbing them is safe.
        import signal as _signal
        _orig_signal = _signal.signal
        _signal.signal = lambda *_a, **_kw: None
        try:
            _t0 = time.perf_counter()
            # Apply cache limits before the runtime starts receiving traffic.
            applied_limits = _apply_memory_limits()
            _startup_checkpoint("reticulum")
            reticulum = RNS.Reticulum(config_dir)
            _state["reticulum"] = reticulum
            STARTUP_TIMING["reticulum_ms"] = (time.perf_counter() - _t0) * 1000

            _t0 = time.perf_counter()
            if identity_bytes is not None and len(identity_bytes) > 0:
                identity = RNS.Identity.from_bytes(identity_bytes)
                if identity is None:
                    raise RuntimeError("Failed to load identity from supplied bytes")
            elif os.path.isfile(identity_path):
                identity = RNS.Identity.from_file(identity_path)
                if identity is None:
                    raise RuntimeError(f"Failed to load identity at {identity_path}")
            else:
                identity = RNS.Identity()
                identity.to_file(identity_path)
            _state["identity"] = identity
            STARTUP_TIMING["identity_ms"] = (time.perf_counter() - _t0) * 1000

            _t0 = time.perf_counter()
            storage_path = os.path.join(config_dir, "lxmf-storage")
            os.makedirs(storage_path, exist_ok=True)
            bounded_limit_kb = _bounded_incoming_message_size_limit_kb(incoming_message_size_limit_kb)
            _startup_checkpoint("router")
            router = LXMF.LXMRouter(identity=identity, storagepath=storage_path, delivery_limit=bounded_limit_kb)
            # Match RNS's low-memory receive mode: NE background hosting uses the
            # metadata-only LXMF unpack path; foreground hosting keeps full unpack.
            router.lightweight_delivery = getattr(RNS.Resource, "LOW_MEMORY_MODE", False)
            router.register_delivery_callback(_delivery_callback)
            _state["router"] = router
            # DIAG(router-health): `jobs()` runs on the router's job thread;
            # stamping its start time lets `drain_events` report jobloop
            # staleness to the app over the event bus. A stalled tick (e.g.
            # process_outbound blocked in a half-open propagation socket)
            # shows as a monotonically growing age.
            _job_hb: dict[str, float] = {"t": time.time()}
            _state["job_hb"] = _job_hb
            _orig_jobs = router.jobs
            def _jobs_with_heartbeat(_orig=_orig_jobs, _hb=_job_hb):
                _hb["t"] = time.time()
                return _orig()
            router.jobs = _jobs_with_heartbeat
            STARTUP_TIMING["router_ms"] = (time.perf_counter() - _t0) * 1000
        finally:
            _signal.signal = _orig_signal

        _t0 = time.perf_counter()
        delivery_destination = router.register_delivery_identity(
            identity, display_name=display_name
        )
        if delivery_destination is None:
            raise RuntimeError("register_delivery_identity returned None")
        _state["destination"] = delivery_destination

        handlers = []
        for aspect in _TRACKED_ASPECTS:
            h = _AspectAnnounceHandler(aspect)
            RNS.Transport.register_announce_handler(h)
            handlers.append(h)
        # NOTE: no wildcard (aspect_filter=None) handler. One used to be
        # registered here as a diagnostic, but it surfaced every announce the
        # node heard — including aspects Columba doesn't display — as phantom
        # "*"/Peer cards (e.g. a propagation announce whose bool-first app_data
        # rendered as the display name "False"), and could clobber a
        # correctly-typed announce since path entries are keyed by destination
        # hash (last write wins). Only the four tracked aspects above feed the
        # network list now.
        _state["handler"] = handlers  # list now, was singleton — stop() handles both
        STARTUP_TIMING["register_ms"] = (time.perf_counter() - _t0) * 1000

        # Register the lxst.telephony destination on our identity so
        # incoming voice calls have somewhere to land. Inbound RNS.Link
        # establishment on this destination emits a `link_state` event
        # tagged with a fresh link_id; the Swift side (CallManager →
        # lxst-swift Telephone) takes over from there.
        global _telephony_destination
        try:
            _telephony_destination = RNS.Destination(
                identity, RNS.Destination.IN, RNS.Destination.SINGLE,
                "lxst", "telephony"
            )

            def _on_inbound_link(link: Any) -> None:
                link_id = _alloc_link_id()
                with _lock:
                    _links[link_id] = link
                _wire_link_callbacks(link, link_id)
                # The "established" callback fires only on outbound
                # links — inbound links arrive already established, so
                # synthesize the event manually so the Swift side sees
                # one matching state transition either way.
                _put("link_state", link_id=link_id, state="established", inbound=True)

            _telephony_destination.set_link_established_callback(_on_inbound_link)
            _state["telephony_destination"] = _telephony_destination
        except Exception as e:
            _put("state", value=f"telephony-register-failed: {e}")

        # Announce ourselves so the network knows where we are. We re-announce
        # after a short delay because the TCP interface needs ~1-2s to come
        # online; the first announce can be dropped if the interface isn't
        # connected yet.
        delivery_destination.announce()

        global _announce_generation
        _announce_generation += 1
        _reannounce_gen = _announce_generation

        def _delayed_reannounce() -> None:
            for delay in (2, 5, 15, 30):
                time.sleep(delay)
                # stop()/reset_identity()/a restart bumps the generation; bail
                # so we never re-announce a torn-down destination — or the
                # previous session's destination after a stop->start restart.
                if _announce_generation != _reannounce_gen:
                    return
                try:
                    delivery_destination.announce()
                except Exception:
                    pass

        threading.Thread(target=_delayed_reannounce, daemon=True).start()

        # Install only after startup has fully assembled all state, so an
        # exception during partial startup cannot retain a global callback.
        _install_native_stamp_search_unless_stopping()
        _startup_checkpoint("ready")
        _state["started"] = True
        # P1 #9: in NE mode (durable ingress-retry file), arm the periodic
        # retry loop so retained inbound mail is projected into the GRDB store
        # the moment the store becomes reachable (the app creates it on launch)
        # instead of only on the next successful delivery. Generation-gated so a
        # stop() bails it; NE-only (in-process has no ingress-retry file).
        if host_persistence == "ne":
            global _ingress_retry_generation
            _ingress_retry_generation += 1
            _ingress_retry_gen = _ingress_retry_generation
            threading.Thread(
                target=_ingress_retry_loop, args=(_ingress_retry_gen,),
                daemon=True,
            ).start()
        _put("state", value="connected")
        info = _local_info()
    # Diagnostics may traverse/log; startup must release the bridge lock first.
    _start_census_thread(applied_limits)
    _start_step_watchdog()
    return info


def set_propagation_node(dest_hash_hex: str, stamp_cost: int = 0) -> dict[str, Any]:
    """Configure which LXMF propagation node this client uses for store-and-
    forward retrieval. `dest_hash_hex` must be the destination hash of an
    `lxmf.propagation` announce we've already received (or empty string to
    clear the selection)."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        router = _state["router"]
        if router is None:
            return {"ok": False, "reason": "no-router"}
        try:
            if dest_hash_hex:
                dest_hash = bytes.fromhex(dest_hash_hex)
                router.set_outbound_propagation_node(dest_hash)
                if hasattr(router, "set_propagation_node_stamp_cost"):
                    router.set_propagation_node_stamp_cost(int(stamp_cost))
            else:
                # Clear selection — pass None / 0 to drop both the node
                # and the stamp cost.
                router.set_outbound_propagation_node(None)
                if hasattr(router, "set_propagation_node_stamp_cost"):
                    router.set_propagation_node_stamp_cost(0)
        except Exception as e:
            return {"ok": False, "reason": f"set-failed: {e}"}
        return {"ok": True, "reason": "ok"}


_INCOMING_SIZE_LIMIT_DEFAULT_KB = 1024
_INCOMING_SIZE_LIMIT_MIN_KB = 512
_INCOMING_SIZE_LIMIT_MAX_KB = 131072


def _bounded_incoming_message_size_limit_kb(limit_kb: Any) -> int:
    """Normalize an incoming packed-message limit in KB. None or invalid input
    yields the 1024 KB default; valid integers clamp to 512..131072 KB."""
    if limit_kb is None:
        return _INCOMING_SIZE_LIMIT_DEFAULT_KB
    try:
        value = int(limit_kb)
    except (TypeError, ValueError, OverflowError):
        return _INCOMING_SIZE_LIMIT_DEFAULT_KB
    return max(_INCOMING_SIZE_LIMIT_MIN_KB, min(value, _INCOMING_SIZE_LIMIT_MAX_KB))


def set_incoming_message_size_limit_kb(limit_kb: int) -> dict[str, Any]:
    """Set LXMRouter.delivery_per_transfer_limit in KB.

    This single router property drives both the delivery_resource_advertised
    transfer limit and the propagation WANT transfer limit. It must be applied
    on a running router; callers should treat not-started/no-router as errors.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        router = _state["router"]
        if router is None:
            return {"ok": False, "reason": "no-router"}
        bounded = _bounded_incoming_message_size_limit_kb(limit_kb)
        try:
            router.delivery_per_transfer_limit = bounded
        except Exception as e:
            return {"ok": False, "reason": f"set-failed: {e}"}
        return {"ok": True, "reason": "ok", "limit_kb": bounded}


def _cancel_router_propagation_request(router: Any) -> bool:
    """Synchronously tear down one router-owned propagation request."""
    if router is None:
        return False
    cancel = getattr(router, "cancel_propagation_node_requests", None)
    if not callable(cancel):
        return False
    try:
        cancel()
        return True
    except Exception:
        return False


def propagation_sync(timeout: float = 60.0) -> dict[str, Any]:
    """Block until the current LXMF propagation-node sync finishes (or
    times out). Returns `{ok, state, received_messages, reason}`.

    `state` mirrors LXMRouter.PR_* (e.g. `complete`, `no_path`,
    `transfer_failed`, `path_requested`, `link_established`,
    `receiving`). `received_messages` is the count of new inbound
    LXMessages that landed on the local delivery destination during
    this sync.

    Requires set_propagation_node() to have been called with a valid
    `lxmf.propagation` destination first."""
    cancellation = threading.Event()
    global _active_propagation_sync_cancellation
    with _propagation_sync_cancellation_lock:
        while (
            _active_propagation_sync_cancellation is not None
            and _active_propagation_sync_cancellation.is_set()
        ):
            _propagation_sync_cancellation_lock.wait()
        if _active_propagation_sync_cancellation is not None:
            return {"ok": False, "state": "transfer-failed", "received_messages": 0, "reason": "sync-in-progress"}
        _active_propagation_sync_cancellation = cancellation

    try:
        with _lock:
            if not _state["started"]:
                return {"ok": False, "state": "not-started", "received_messages": 0, "reason": "not-started"}
            router = _state["router"]
            identity = _state["identity"]
            if router is None or identity is None:
                return {"ok": False, "state": "no-router", "received_messages": 0, "reason": "no-router"}
            outbound = getattr(router, "outbound_propagation_node", None)
            if outbound is None:
                return {"ok": False, "state": "no-node", "received_messages": 0, "reason": "no-node-selected"}

        # Uploads and downloads share one propagation link. LXMF does not start
        # a download or reset its previous result when that link is pending.
        # Wait for it here, then explicitly request the download once active.
        deadline = time.monotonic() + timeout
        last_seen_state: Any = None
        terminal_reached = False
        request_started = False
        pending_link: Any = None
        terminal_states = {
            getattr(LXMF.LXMRouter, "PR_COMPLETE", 0x07),
            getattr(LXMF.LXMRouter, "PR_NO_PATH", 0xF0),
            getattr(LXMF.LXMRouter, "PR_LINK_FAILED", 0xF1),
            getattr(LXMF.LXMRouter, "PR_TRANSFER_FAILED", 0xF2),
            getattr(LXMF.LXMRouter, "PR_NO_IDENTITY_RCVD", 0xF3),
            getattr(LXMF.LXMRouter, "PR_NO_ACCESS", 0xF4),
            getattr(LXMF.LXMRouter, "PR_FAILED", 0xFE),
        }
        while time.monotonic() < deadline:
            if cancellation.is_set():
                return {"ok": False, "state": "cancelled", "received_messages": 0, "reason": "cancelled"}
            if not request_started:
                with _lock:
                    if cancellation.is_set():
                        return {"ok": False, "state": "cancelled", "received_messages": 0, "reason": "cancelled"}
                    link = pending_link or getattr(router, "outbound_propagation_link", None)
                    if link is not None and link.status == RNS.Link.CLOSED:
                        if pending_link is not None:
                            last_seen_state = LXMF.LXMRouter.PR_LINK_FAILED
                            terminal_reached = True
                            break
                        # A retry must not wait for the router's periodic link
                        # cleaner to discard an already-closed previous link.
                        if router.outbound_propagation_link is link:
                            router.outbound_propagation_link = None
                        link = None
                    if link is None or link.status == RNS.Link.ACTIVE:
                        try:
                            router.propagation_transfer_state = LXMF.LXMRouter.PR_IDLE
                            router.propagation_transfer_last_result = None
                            router.request_messages_from_propagation_node(identity)
                        except Exception as e:
                            return {"ok": False, "state": "transfer-failed", "received_messages": 0, "reason": f"start-failed: {e}"}
                        request_started = True
                    else:
                        pending_link = link
                if not request_started:
                    time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                    continue
            try:
                state_val = getattr(router, "propagation_transfer_state", None)
                last_seen_state = state_val
                if state_val in terminal_states:
                    terminal_reached = True
                    break
            except Exception:
                pass
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

        if not terminal_reached:
            cancellation.set()
            _cancel_router_propagation_request(router)
            return {
                "ok": False,
                "state": "transfer_failed",
                "received_messages": 0,
                "reason": "timeout",
            }

        state_name = _propagation_state_name(last_seen_state)
        ok = state_name == "complete"
        received = 0
        if ok:
            try:
                received = int(getattr(router, "propagation_transfer_last_result", 0) or 0)
            except Exception:
                pass
        return {
            "ok": ok,
            "state": state_name,
            "received_messages": received,
            "reason": "ok" if ok else state_name,
        }
    finally:
        with _propagation_sync_cancellation_lock:
            if _active_propagation_sync_cancellation is cancellation:
                _active_propagation_sync_cancellation = None
                _propagation_sync_cancellation_lock.notify_all()


def cancel_propagation_sync() -> dict[str, Any]:
    """Cancel an active bounded propagation-node request and its polling loop."""
    with _propagation_sync_cancellation_lock:
        cancellation = _active_propagation_sync_cancellation
        if cancellation is None:
            return {"ok": True, "active": False, "router_cancelled": False}
        cancellation.set()
        # Keep the operation slot occupied until the router-wide cancellation has
        # finished. Otherwise a successor can publish its fresh event and start a
        # request while this call is still about to tear down router propagation.
        with _lock:
            router = _state.get("router")
        cancelled_router = _cancel_router_propagation_request(router)
        return {"ok": True, "active": True, "router_cancelled": cancelled_router}


def _propagation_state_name(val: Any) -> str:
    if val is None:
        return "idle"
    # LXMF.LXMRouter PR_* constants → lowercase names. Use getattr so the
    # mapping stays correct even if the upstream enum gets reordered.
    mapping = {
        getattr(LXMF.LXMRouter, "PR_IDLE", -1): "idle",
        getattr(LXMF.LXMRouter, "PR_PATH_REQUESTED", -2): "path_requested",
        getattr(LXMF.LXMRouter, "PR_LINK_ESTABLISHING", -3): "link_establishing",
        getattr(LXMF.LXMRouter, "PR_LINK_ESTABLISHED", -4): "link_established",
        getattr(LXMF.LXMRouter, "PR_REQUEST_SENT", -5): "request_sent",
        getattr(LXMF.LXMRouter, "PR_RECEIVING", -6): "receiving",
        getattr(LXMF.LXMRouter, "PR_RESPONSE_RECEIVED", -7): "response_received",
        getattr(LXMF.LXMRouter, "PR_COMPLETE", -8): "complete",
        getattr(LXMF.LXMRouter, "PR_NO_PATH", -9): "no_path",
        getattr(LXMF.LXMRouter, "PR_LINK_FAILED", -10): "link_failed",
        getattr(LXMF.LXMRouter, "PR_TRANSFER_FAILED", -11): "transfer_failed",
        getattr(LXMF.LXMRouter, "PR_NO_IDENTITY_RCVD", -12): "no_identity_received",
        getattr(LXMF.LXMRouter, "PR_NO_ACCESS", -13): "no_access",
        getattr(LXMF.LXMRouter, "PR_FAILED", -14): "failed",
    }
    return mapping.get(val, f"state_{val}")


# ────────────────────────────────────────────────────────────────────
# RNS.Link bridge — used by lxst-swift for voice calls.
#
# Audio frames stay on the Swift side end-to-end (capture / encode in
# AVAudioEngine + libopus, decode / playback symmetrically). Python's
# only job is to handle the underlying RNS.Link cryptography +
# framing + routing — opaque byte payloads flow in both directions via
# the event queue (link_packet) and `link_send`.
#
# Mirrors the lxst-kt Kotlin port that Columba Android uses on its
# native (non-Chaquopy) voice path. Swift is the LXST protocol owner;
# Python is just "Link as a pipe".
# ────────────────────────────────────────────────────────────────────

_links: dict[int, Any] = {}        # link_id -> RNS.Link
_next_link_id_counter = 0
# Dedicated lock for the counter, NOT the shared `_lock`: _alloc_link_id is
# called from both the bridge thread (outbound links) and RNS callback threads
# (inbound link-established), and some callers already hold `_lock`, so reusing
# it here would deadlock (threading.Lock is non-reentrant).
_link_id_lock = threading.Lock()
_telephony_destination: Any = None  # RNS.Destination for lxst.telephony aspect


def _alloc_link_id() -> int:
    global _next_link_id_counter
    # `+= 1` is a read-modify-write — without a lock two threads can read the
    # same value and hand out duplicate ids that overwrite live _links entries.
    with _link_id_lock:
        _next_link_id_counter += 1
        return _next_link_id_counter


def _wire_link_callbacks(link: Any, link_id: int) -> None:
    """Hook the standard set of Link callbacks (established / closed /
    packet / remote_identified) so the Swift side receives matching
    events on the drain queue."""
    def _on_established(_l: Any) -> None:
        _put("link_state", link_id=link_id, state="established")

    def _on_closed(l: Any) -> None:
        reason = ""
        try:
            tr = getattr(l, "teardown_reason", None)
            reason = str(tr) if tr is not None else ""
        except Exception:
            pass
        _put("link_state", link_id=link_id, state="closed", reason=reason)
        with _lock:
            _links.pop(link_id, None)

    def _on_packet(data: bytes, _packet: Any) -> None:
        try:
            _put("link_packet", link_id=link_id, data_hex=data.hex() if data else "")
        except Exception:
            pass

    def _on_remote_identified(_l: Any, identity: Any) -> None:
        try:
            # Carry the remote's 64-byte public key (X25519 || Ed25519) so the
            # app can compute the caller's <identity>.lxmf.delivery contact hash
            # (the same way the foreground in-process transport gets the full
            # Identity object). The identity hash alone is insufficient - the
            # delivery hash is derived from the full public-key blob.
            pub_key = ""
            if identity is not None:
                try:
                    pk = identity.get_public_key()
                    if pk:
                        pub_key = pk.hex()
                except Exception:
                    pass
            _put(
                "link_identified",
                link_id=link_id,
                identity_hash=identity.hash.hex() if identity is not None else "",
                public_key=pub_key,
            )
        except Exception:
            pass

    link.set_link_established_callback(_on_established)
    link.set_link_closed_callback(_on_closed)
    link.set_packet_callback(_on_packet)
    try:
        # RNS uses one of these two names depending on version
        link.set_remote_identified_callback(_on_remote_identified)
    except AttributeError:
        try:
            link.set_remote_identification_callback(_on_remote_identified)
        except AttributeError:
            pass


def open_link(
    dest_hash_hex: str,
    aspect: str = "lxst.telephony",
    identity_public_key_hex: str = "",
) -> dict[str, Any]:
    """Initiate an outbound RNS.Link to a destination with the given
    aspect (default `lxst.telephony` for voice). Returns a link_id
    Swift can use to send/teardown/identify on the link.

    Returns:
      {ok: bool, link_id: int, reason: str}

    Reasons:
      ok           — link initiated; subsequent link_state event will
                     fire `established` or `closed`
      not-started  — Python RNS hasn't been started yet
      bad-hash     — dest_hash_hex isn't a valid hex string
      no-path      — Identity hasn't been recalled; a request_path was
                     kicked off; caller should retry once we receive
                     an announce for `dest_hash`
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "link_id": 0, "reason": "not-started"}
    try:
        dest_hash = bytes.fromhex(dest_hash_hex)
    except ValueError:
        return {"ok": False, "link_id": 0, "reason": "bad-hash"}

    # Split the dotted aspect before resolving identity so a supplied public key
    # can be verified against the exact destination the caller requested.
    parts = aspect.split(".") if aspect else ["lxst", "telephony"]
    app_name = parts[0]
    aspects = parts[1:] if len(parts) > 1 else []

    peer_identity = RNS.Identity.recall(dest_hash)
    if peer_identity is None and identity_public_key_hex:
        try:
            supplied_public_key = bytes.fromhex(identity_public_key_hex)
            candidate = RNS.Identity(create_keys=False)
            candidate.load_public_key(supplied_public_key)
            candidate_dest = RNS.Destination(
                candidate,
                RNS.Destination.OUT,
                RNS.Destination.SINGLE,
                app_name,
                *aspects,
            )
            if candidate_dest.hash != dest_hash:
                return {"ok": False, "link_id": 0, "reason": "identity-mismatch"}
            peer_identity = candidate
        except Exception:
            return {"ok": False, "link_id": 0, "reason": "bad-identity"}
    # Identity and routing are separate concerns: a supplied public key is enough
    # to construct and verify the destination, but it does not prove that a
    # current path exists. Always perform a bounded path request before reporting
    # the telephone unreachable.
    try:
        has_path = bool(RNS.Transport.has_path(dest_hash))
    except Exception:
        has_path = False
    if not has_path:
        try:
            RNS.Transport.request_path(dest_hash)
        except Exception:
            pass
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                if RNS.Transport.has_path(dest_hash):
                    has_path = True
                    break
            except Exception:
                pass
            time.sleep(0.1)
    if not has_path:
        return {"ok": False, "link_id": 0, "reason": "no-path"}
    if peer_identity is None:
        peer_identity = RNS.Identity.recall(dest_hash)
    if peer_identity is None:
        return {"ok": False, "link_id": 0, "reason": "no-identity"}

    peer_dest = RNS.Destination(
        peer_identity, RNS.Destination.OUT, RNS.Destination.SINGLE,
        app_name, *aspects
    )
    try:
        link = RNS.Link(peer_dest)
    except Exception as e:
        return {"ok": False, "link_id": 0, "reason": f"link-init-failed: {e}"}

    link_id = _alloc_link_id()
    # Register the link in _links BEFORE wiring callbacks: _on_closed pops
    # _links[link_id], so if the link closes fast (route rejection / quick
    # timeout) before the entry exists, the pop misses and we'd later insert a
    # permanently-zombie entry. Same ordering the inbound path uses.
    with _lock:
        _links[link_id] = link
    _wire_link_callbacks(link, link_id)
    _put("link_state", link_id=link_id, state="establishing")
    return {"ok": True, "link_id": link_id, "reason": "ok"}


def link_send(link_id: int, data_hex: str) -> dict[str, Any]:
    """Send opaque bytes over an established Link. `data_hex` is the
    hex-encoded payload (Swift hex-encodes the byte buffer before
    calling). The bytes get wrapped in a single RNS.Packet.

    Returns {ok, reason}. Reasons: ok / not-started / no-link /
    not-established / bad-hex / send-failed."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        link = _links.get(int(link_id))
        if link is None:
            return {"ok": False, "reason": "no-link"}

    if not getattr(link, "status", None) == RNS.Link.ACTIVE:
        # Allow PENDING too if the caller knows what they're doing,
        # but reject CLOSED / FAILED.
        if getattr(link, "status", None) == RNS.Link.CLOSED:
            return {"ok": False, "reason": "closed"}

    try:
        data = bytes.fromhex(data_hex)
    except ValueError:
        return {"ok": False, "reason": "bad-hex"}

    try:
        # RNS.Packet(link, data).send() is the canonical way to send
        # opaque bytes over a Link — wraps them in a Link packet that
        # the remote receives via the Link's packet callback.
        packet = RNS.Packet(link, data)
        packet.send()
    except Exception as e:
        return {"ok": False, "reason": f"send-failed: {e}"}
    return {"ok": True, "reason": "ok"}


def link_identify(link_id: int) -> dict[str, Any]:
    """Reveal our identity on the given Link to the remote (so the
    remote's `link_identified` event fires with our identity hash).
    Mirrors `link.identify(local_identity)` from Python RNS."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        link = _links.get(int(link_id))
        local_identity = _state["identity"]
        if link is None:
            return {"ok": False, "reason": "no-link"}
        if local_identity is None:
            return {"ok": False, "reason": "no-identity"}
    try:
        link.identify(local_identity)
    except Exception as e:
        return {"ok": False, "reason": f"identify-failed: {e}"}
    return {"ok": True, "reason": "ok"}


def link_teardown(link_id: int) -> dict[str, Any]:
    """Tear down a Link from our side. The closed_callback will fire
    on both peers (which emits a `link_state=closed` event)."""
    with _lock:
        link = _links.pop(int(link_id), None)
    if link is None:
        return {"ok": False, "reason": "no-link"}
    try:
        link.teardown()
    except Exception:
        pass
    return {"ok": True, "reason": "ok"}


def announce(display_name: str = "") -> dict[str, Any]:
    """Re-broadcast the LXMF delivery destination's announce with optional
    display name update. Called from the Settings UI's manual "Announce"
    button and from the AutoAnnounceManager timer.

    Updates the delivery destination's display name and lets LXMF build the
    announce app_data via its own `get_announce_app_data` (installed as the
    destination's default-app-data callback), then calls
    `delivery_destination.announce()` — the canonical LXMF delivery announce,
    identical to what `LXMRouter.announce()` emits. Queues the announce packet
    for every online interface.

    Returns `{ok: bool, reason: str}`. `not-started` when Python hasn't
    booted yet, `no-destination` when register_delivery_identity failed
    earlier in start(), `ok` on success."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        destination = _state["destination"]
        router = _state["router"]
        if destination is None or router is None:
            return {"ok": False, "reason": "no-destination"}

        # Announce via LXMF's own delivery-destination machinery instead of
        # hand-rolling app_data. Update the display name, (re)install LXMF's
        # get_announce_app_data as the destination's default app_data, then call
        # delivery_destination.announce(): RNS invokes the callable to build the
        # canonical msgpack [display_name, stamp_cost] — the exact format
        # Sideband and Android Columba emit — and the SAME app_data is reused for
        # any RNS path-request re-announce. (We previously froze app_data to
        # static [name, 0] bytes here, diverging from the real LXMF format.)
        try:
            if display_name:
                destination.display_name = display_name

            def _get_app_data() -> bytes:
                return router.get_announce_app_data(destination.hash)
            destination.set_default_app_data(_get_app_data)

            destination.announce()
        except Exception as e:
            return {"ok": False, "reason": f"announce-error: {e}"}
        return {"ok": True, "reason": "ok"}


def announce_telephony(display_name: str = "") -> dict[str, Any]:
    """Re-broadcast the LXST telephony destination's announce so peers can
    discover us for voice calls. Mirrors `announce()` but targets the
    `_telephony_destination` instead of the LXMF delivery destination.

    The app data is the raw UTF-8 display name (no msgpack wrapper) — the
    AnnounceHandler on the Swift side decodes it as a plain string for the
    Network tab. Matches what Sideband / canonical LXST do."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        destination = _telephony_destination
        if destination is None:
            return {"ok": False, "reason": "no-telephony-destination"}

        try:
            destination.set_default_app_data(
                display_name.encode("utf-8", errors="replace")
            )
        except Exception as e:
            return {"ok": False, "reason": f"appdata-error: {e}"}

        try:
            destination.announce()
        except Exception as e:
            return {"ok": False, "reason": f"announce-error: {e}"}
        return {"ok": True, "reason": "ok"}


def _clear_transport_class_state() -> None:
    """Drain the RNS.Transport class-level state that exit_handler() leaves
    behind. RNS.Transport is a process-global: its destinations / interfaces /
    path tables / announce handlers / identities persist across a Reticulum
    exit_handler(), so a follow-on start() would raise "Attempt to register an
    already registered destination" (Transport.register_destination) and reuse
    stale interfaces/paths. BOTH stop() and reset_identity() must call this
    before the next start() — keeping it in one place stops the two paths from
    drifting (reset_identity previously omitted it and broke identity switch)."""
    for _attr, _empty in (
        ("destinations", []),
        ("interfaces", []),
        ("path_table", {}),
        ("destination_table", {}),
        ("announce_handlers", []),
        ("identities", {}),
    ):
        try:
            setattr(RNS.Transport, _attr, _empty)
        except Exception:
            pass
    # exit_handler() sets RNS.loglevel = LOG_NONE; restore it so the next init's
    # RNS.log() calls are visible again.
    try:
        RNS.loglevel = RNS.LOG_VERBOSE
    except Exception:
        pass


@_balanced_runtime_teardown
def stop() -> None:
    # Native cancellation must not participate in bridge lock ordering.
    _uninstall_native_stamp_search()
    # Persist the newest announce batch before teardown, or a clean stop drops
    # up to one flush window of announce events.
    try:
        _flush_announces()
    except Exception:  # noqa: BLE001
        pass
    with _lock:
        try:
            existing = _state["handler"]
            if existing is not None:
                handlers_to_drop = existing if isinstance(existing, list) else [existing]
                for h in handlers_to_drop:
                    try:
                        RNS.Transport.deregister_announce_handler(h)
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            if _state["router"] is not None:
                _state["router"].exit_handler()
        except Exception:
            pass
        try:
            if _state["reticulum"] is not None:
                _state["reticulum"].exit_handler()
        except Exception:
            pass

        # RNS.Reticulum is a singleton: its __init__ raises OSError("Attempt to
        # reinitialise Reticulum, when it was already running") if the class-level
        # __instance is still set. exit_handler() does not clear it, so
        # reconnect-after-disconnect explodes. Clear the mangled class attrs
        # ourselves. Same for the exit-handler flags so a fresh init re-runs them.
        try:
            RNS.Reticulum._Reticulum__instance = None
            RNS.Reticulum._Reticulum__exit_handler_ran = False
            RNS.Reticulum._Reticulum__interface_detach_ran = False
        except Exception:
            pass

        # Drain the Transport class-level state exit_handler() leaves behind so
        # the next start() sees a clean slate (shared with reset_identity).
        _clear_transport_class_state()

        # Tear down any open RNS.Links and forget the telephony
        # destination so a subsequent start() doesn't trip on stale
        # callbacks pointing at a freed RNS.Transport.
        global _telephony_destination
        # Snapshot the links and clear the dict INSIDE the lock, then tear them
        # down OUTSIDE it (below). link.teardown() can fire _on_closed
        # synchronously once exit_handler() has stopped the transport threads,
        # and _on_closed does `with _lock: _links.pop(...)` — holding the
        # non-reentrant _lock across teardown() would deadlock the bridge.
        links_to_teardown = list(_links.values())
        _links.clear()
        _telephony_destination = None

        # Drop registered BLE callbacks so a subsequent start() doesn't
        # invoke closures bound to the previous driver / Swift bridge.
        clear_ble_callbacks()
        global _ble_bridge_handle, _announce_generation
        _ble_bridge_handle = None
        # Supersede any in-flight delayed re-announce thread (see start()).
        _announce_generation += 1
        # P1 #9: also bail the periodic ingress-retry loop (start() arms it in NE
        # mode) so it stops re-projecting for a torn-down node.
        global _ingress_retry_generation
        _ingress_retry_generation += 1

        _state.update({
            "started": False,
            "reticulum": None,
            "router": None,
            "identity": None,
            "destination": None,
            "handler": None,
            "telephony_destination": None,
        })
        _put("state", value="disconnected")

    # Outside the lock: tear down the snapshotted links so a synchronous
    # _on_closed (which re-acquires _lock) can't deadlock.
    for link in links_to_teardown:
        try:
            link.teardown()
        except Exception:
            pass


def add_interface(name: str) -> dict[str, Any]:
    """Hot-attach a single interface to the *running* Reticulum stack — no restart.

    Delegates to RNS 1.5.5's public live-attach API `RNS.Reticulum.attach_interface`
    (the same primitive `rnstatus --attach` uses). It re-reads the `[[name]]`
    section fresh from the on-disk config (`Reticulum.configpath`) and synthesizes
    the interface onto the live `Transport` — so every interface type (TCP, Auto,
    RNode, and the external iOS BLE module) is handled by RNS's own logic rather
    than reimplemented here. `name` is the ConfigObj section name
    (PythonConfigWriter's sanitized "<display>-<id6>" form), which becomes the
    interface's `iface.name` — the key `status()` and the Swift status poll use
    to match an interface back to its `InterfaceEntity`.

    Swift's PythonConfigWriter has already rewritten the full config file (for
    cold-launch durability) before calling here, so `attach_interface` reads the
    fresh section. Idempotent — re-adding a live interface returns ok=True /
    "already-present". A failing interface construction is degraded to an error
    return (not a process crash) by swapping `RNS.panic` for an exception for the
    duration: the new API's `_synthesize_interface` still calls `RNS.panic()`
    (-> os._exit(255)) when an interface fails to construct, which at a cold
    startup aborts cleanly but on a *runtime* attach would take the whole
    process down.

    Returns {"ok": bool, "reason": str}.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        reticulum = _state["reticulum"]
        config_dir = _state["config_dir"]
        if reticulum is None or config_dir is None:
            return {"ok": False, "reason": "no-reticulum"}

        for iface in list(RNS.Transport.interfaces):
            if getattr(iface, "name", None) == name:
                return {"ok": True, "reason": "already-present"}

        # Pre-check the section exists so we can return an honest reason (the
        # public attach_interface collapses "no config entry" into a bare None).
        from RNS.vendor.configobj import ConfigObj
        config_path = os.path.join(config_dir, "config")
        try:
            cfg = ConfigObj(config_path)
        except Exception as e:
            return {"ok": False, "reason": f"config-read-failed: {e}"}
        if "interfaces" not in cfg or name not in cfg["interfaces"]:
            return {"ok": False, "reason": f"section-not-found: {name}"}

        # Stub signal.signal too: some interface constructors (RNode) install
        # handlers, which raises off the main thread (we're on the Swift bridge
        # queue). Safe because all bridge entry points are serialized under `_lock`.
        import signal as _signal
        orig_panic = RNS.panic
        orig_signal = _signal.signal

        def _raise_panic():
            raise RuntimeError("interface attach panicked (bad config or unreachable endpoint)")

        RNS.panic = _raise_panic
        _signal.signal = lambda *_a, **_kw: None
        try:
            attached = reticulum.attach_interface(name)
        except Exception as e:
            RNS.trace_exception(e)
            attached = False
        finally:
            RNS.panic = orig_panic
            _signal.signal = orig_signal

        for iface in RNS.Transport.interfaces:
            if getattr(iface, "name", None) == name:
                RNS.log(f"Hot-attached interface {name}", RNS.LOG_NOTICE)
                return {"ok": True, "reason": "attached"}
        if attached is None:
            return {"ok": False, "reason": f"no-config-entry: {name}"}
        return {"ok": False, "reason": "attach-failed"}


def remove_interface(name: str) -> dict[str, Any]:
    """Hot-detach an interface from the running Reticulum stack — no restart.

    Delegates to RNS 1.5.5's public live-detach API `RNS.Reticulum.detach_interface`
    (the same primitive `rnstatus --detach` uses). It tears the interface down off
    the live `Transport` — including any child interfaces it spawned (e.g. an
    AutoInterface's dynamically-spawned peer rows) — via the interface's own
    `detach()`. Since 1.5.5 `AutoInterface.detach()` releases its discovery /
    multicast sockets and daemon threads cleanly, so re-attaching the same
    interface mid-session no longer collides on the multicast bind — the failure
    mode that made the pre-1.5.5 path restart the whole stack instead of
    hot-swapping.

    RNS refuses to detach I2P and Local interfaces (returns False); Columba uses
    neither. Idempotent — detaching an interface that is already absent returns
    ok=True / "not-found" (the desired end state already holds), so a caller
    reconciling from a stale live-set does not treat it as a failure.

    Returns {"ok": bool, "reason": str}.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        reticulum = _state["reticulum"]
        if reticulum is None:
            return {"ok": False, "reason": "no-reticulum"}

        if not any(getattr(iface, "name", None) == name for iface in list(RNS.Transport.interfaces)):
            return {"ok": True, "reason": "not-found"}

        # Stub signal.signal: a detach can tear down a driver that had installed a
        # handler, and we're off the main thread. Safe under `_lock`.
        import signal as _signal
        orig_signal = _signal.signal
        _signal.signal = lambda *_a, **_kw: None
        try:
            detached = reticulum.detach_interface(name)
        except Exception as e:
            RNS.trace_exception(e)
            detached = False
        finally:
            _signal.signal = orig_signal

        if detached is None:
            return {"ok": False, "reason": "not-found"}
        still_present = any(getattr(iface, "name", None) == name for iface in list(RNS.Transport.interfaces))
        if detached is True or not still_present:
            RNS.log(f"Hot-detached interface {name}", RNS.LOG_NOTICE)
            return {"ok": True, "reason": "removed"}
        return {"ok": False, "reason": "detach-failed"}


def persist() -> dict[str, Any]:
    """Force RNS to flush its path table + known destinations to disk now.

    RNS only persists on a 12-hour timer (`Reticulum.PERSIST_INTERVAL`) or in
    `exit_handler` on a clean shutdown. iOS suspends/kills the app without a
    clean exit and long before 12h, so left to itself RNS almost never writes
    `<storage>/destination_table` or `known_destinations` — and a cold start
    then reloads nothing. Columba calls this when the app backgrounds so RNS's
    routing + recalled identities (and thus the ability to message previously
    heard peers) survive an app restart. Mirrors what RNS's own periodic
    `__persist_data` does, but unthrottled.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        try:
            RNS.Transport.persist_data()
        except Exception as e:
            RNS.log(f"persist: Transport.persist_data failed: {e}", RNS.LOG_ERROR)
        try:
            RNS.Identity.persist_data()
        except Exception as e:
            RNS.log(f"persist: Identity.persist_data failed: {e}", RNS.LOG_ERROR)
        return {"ok": True, "reason": "persisted"}


def remember_peer_identity(dest_hash_hex: str, public_key_hex: str) -> dict[str, Any]:
    """Retain a QR-provided LXMF delivery identity without requesting a path."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
    try:
        dest_hash = bytes.fromhex(dest_hash_hex)
        public_key = bytes.fromhex(public_key_hex)
    except ValueError:
        return {"ok": False, "reason": "bad-identity"}
    if len(dest_hash) != 16 or len(public_key) != 64:
        return {"ok": False, "reason": "bad-identity"}
    try:
        candidate = RNS.Identity(create_keys=False)
        candidate.load_public_key(public_key)
        candidate_dest = RNS.Destination(
            candidate, RNS.Destination.OUT, RNS.Destination.SINGLE,
            "lxmf", "delivery",
        )
        if candidate_dest.hash != dest_hash:
            return {"ok": False, "reason": "identity-mismatch"}
        RNS.Identity.remember(None, dest_hash, public_key, None)
        persistence_result = RNS.Identity.persist_data()
        # Current RNS returns None on success. An explicit False from this
        # boundary means the identity was not durably retained.
        if persistence_result is False:
            return {"ok": False, "reason": "persist-failed"}
        return {"ok": True, "reason": "remembered"}
    except Exception as e:
        return {"ok": False, "reason": f"remember-failed: {e}"}


def resolve_path(dest_hash_hex: str, timeout_seconds: float = 10.0) -> dict[str, Any]:
    """Request a missing path once and wait boundedly for route + identity."""
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
    try:
        dest_hash = bytes.fromhex(dest_hash_hex)
    except ValueError:
        return {"ok": False, "reason": "bad-hash"}

    def resolved() -> bool:
        try:
            return bool(RNS.Transport.has_path(dest_hash)) and RNS.Identity.recall(dest_hash) is not None
        except Exception:
            return False

    if resolved():
        return {"ok": True, "reason": "known"}
    try:
        RNS.Transport.request_path(dest_hash)
    except Exception as e:
        return {"ok": False, "reason": f"request-failed: {e}"}

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while time.monotonic() < deadline:
        if resolved():
            return {"ok": True, "reason": "resolved"}
        time.sleep(0.1)
    return {"ok": False, "reason": "timeout"}


def next_hop_interface(dest_hash_hex: str) -> dict[str, Any]:
    """Best-effort snapshot of the interface RNS would use to reach a destination.

    Mirrors Android Columba's ``PythonRnsCore.getNextHopInterfaceName``: the
    path-table next hop (the interface the destination's last announce
    arrived on — the same interface RNS routes outbound packets over,
    Transport.py:1389), with the configured propagation node's live
    ``outbound_propagation_link.attached_interface`` as fallback (propagated
    packets physically travel over that interface even when the node's
    path-table entry is empty).

    GIL SAFETY — every lock here MUST be taken non-blocking. Bridge calls
    run with the GIL held (``PythonNodeRuntime.callBridge``); the holders of
    ``_lock`` and ``Transport.path_table_lock`` are Python threads that need
    the GIL to release those locks. Blocking on either from this thread is a
    guaranteed deadlock that freezes the entire embedded runtime (observed
    on-device: the send's snapshot call wedged the bridge and delivery proof
    events stopped reaching the app). A busy lock therefore means
    "unknown", exactly like a missing path — the caller hides the card and
    never guesses.

    Display-name resolution matches Android's ``pyInterfaceName``:
    ``iface.name`` (the config section name) → ``str(iface)`` → class name,
    because spawned peers like ``AutoInterfacePeer`` carry ``name=None`` and
    only ``__str__`` identifies them.

    Returns ``{ok, interface}``; ``interface`` is None when no path is known
    — the caller must treat that as "unknown", never guess an interface.
    """
    if not _lock.acquire(blocking=False):
        return {"ok": False, "interface": None, "reason": "busy"}
    try:
        started = _state["started"]
        router = _state["router"]
    finally:
        _lock.release()
    if not started:
        return {"ok": False, "interface": None, "reason": "not-started"}
    try:
        dest_hash = bytes.fromhex(dest_hash_hex)
    except (TypeError, ValueError):
        return {"ok": False, "interface": None, "reason": "bad-hash"}

    iface = None
    try:
        transport = RNS.Transport
        # Read the path table directly under a non-blocking grab of
        # path_table_lock. Transport.next_hop_interface() takes the same
        # lock blocking, and threading.Lock is not reentrant — acquiring it
        # here and delegating would self-deadlock.
        if transport.path_table_lock.acquire(blocking=False):
            try:
                entry = transport.path_table.get(dest_hash)
                if entry is not None:
                    # IDX_PT_RVCD_IF is a module-level constant in
                    # RNS/Transport.py; RNS.Transport is the class, which
                    # does NOT re-export it — resolve it from the defining
                    # module (attribute access on the class raises
                    # AttributeError, which once silently hid the card).
                    idx_rvcd_if = sys.modules[transport.__module__].IDX_PT_RVCD_IF
                    iface = entry[idx_rvcd_if]
            finally:
                transport.path_table_lock.release()
    except Exception:
        iface = None
    if iface is None and router is not None:
        try:
            if getattr(router, "outbound_propagation_node", None) == dest_hash:
                link = getattr(router, "outbound_propagation_link", None)
                if link is not None:
                    iface = getattr(link, "attached_interface", None)
        except Exception:
            iface = None

    name: str | None = None
    if iface is not None:
        try:
            name = getattr(iface, "name", None) or str(iface) or type(iface).__name__
        except Exception:
            name = None
    return {"ok": True, "interface": name}


def outbox_header(fd: int, offset: int, length: int) -> dict:
    """Swift borrows the open snapshot descriptor synchronously to check dedup."""
    from outbox_wire import read_frame
    try:
        header = read_frame(fd, offset, length)
        result = {"send_id": header.get("sendId")}
        if header.get("stagedFile") is not None:
            result["staged_file"] = header["stagedFile"]
        if header.get("sourceIdentityHashHex") is not None:
            result["source_identity_hash_hex"] = header["sourceIdentityHashHex"]
        return result
    except (ValueError, TypeError, RecursionError):
        return {"unreadable": True}


def _current_identity_hash_hex() -> str | None:
    """Identity hash of the currently running node, or None when unknown.

    Callers must hold `_lock`: `start()` and `stop()` swap `_state` under
    that lock, so reading the identity here is atomic with the send-lock
    validation in `send_opportunistic`.
    """
    identity = _state.get("identity")
    if identity is not None:
        try:
            return identity.hash.hex()
        except Exception:
            pass
    destination = _state.get("destination")
    identity = getattr(destination, "identity", None)
    if identity is not None:
        try:
            return identity.hash.hex()
        except Exception:
            pass
    return None


def send_outbox_frame(fd: int, offset: int, length: int, staging_dir: str = "",
                      expected_source_identity_hash_hex: str = "") -> dict:
    """Replay inline legacy frames or borrow a staged canonical field map.

    Fields are validated with the same bounded MessagePack validator as live
    sends. Small field maps (<= LIVE_INLINE_FIELDS_MAX_BYTES) with content
    <= 1 MiB go through the ordinary LXMessage path preserving the live
    delivery method; larger maps or content use the file-backed
    Body/FileMessage path. Transient filesystem errors are
    retryable (no ``unreadable`` flag); only corrupt JSON/MessagePack is
    ``unreadable``. The caller removes the staged file only after durable
    send-id confirmation.
    """
    from outbox_wire import Body, LIVE_INLINE_FIELDS_MAX_BYTES, read_frame, validate_msgpack_file

    def _read_temp_file(file):
        """Read a bounded temporary file back into memory (small-message path)."""
        size = os.fstat(file.fileno()).st_size
        data = bytearray()
        while len(data) < size:
            chunk = os.pread(file.fileno(), min(64 * 1024, size - len(data)), len(data))
            if not chunk:
                raise ValueError("truncated temporary file")
            data.extend(chunk)
        return bytes(data)

    try:
        header = read_frame(fd, offset, length)
        bytes.fromhex(header["destHashHex"])
    except (ValueError, TypeError, RecursionError):
        return {"unreadable": True}
    except OSError:
        return {"ok": False, "reason": "outbox-unreadable"}

    staged = header.get("stagedFile")
    if staged is None:
        body = Body()
        try:
            read_frame(fd, offset, length, body=body)
            fields_size = os.fstat(body.fields.fileno()).st_size
            if fields_size:
                validate_msgpack_file(body.fields.fileno(), 0, fields_size)
            content_size = os.fstat(body.content.fileno()).st_size
            if fields_size <= LIVE_INLINE_FIELDS_MAX_BYTES and content_size <= 1024 * 1024:
                fields_data = _read_temp_file(body.fields) if fields_size else None
                content = _read_temp_file(body.content).decode("utf-8")
                body.content.close()
                body.fields.close()
                return send_opportunistic(
                    header["destHashHex"], content, method=header["method"],
                    failure_fallback_method=header.get("failureFallbackMethod") or "",
                    replay=True, fields_data=fields_data,
                    expected_source_identity_hash_hex=expected_source_identity_hash_hex,
                    send_id=header.get("sendId") or "",
                )
            return send_opportunistic(
                header["destHashHex"], "", method=header["method"],
                failure_fallback_method=header.get("failureFallbackMethod") or "",
                replay=True, body=body,
                expected_source_identity_hash_hex=expected_source_identity_hash_hex,
                send_id=header.get("sendId") or "",
            )
        except (ValueError, TypeError, OverflowError, RecursionError):
            body.content.close()
            body.fields.close()
            return {"unreadable": True}
        except OSError:
            body.content.close()
            body.fields.close()
            return {"ok": False, "reason": "outbox-unreadable"}

    try:
        if not isinstance(staged, dict) or not isinstance(staging_dir, str) or not staging_dir:
            raise ValueError("invalid staged outbox reference")
        file_name = staged.get("fileName")
        staged_offset = staged.get("offset")
        staged_length = staged.get("length")
        if (not isinstance(file_name, str) or not file_name
                or file_name in ("", ".", "..") or "/" in file_name
                or "\\" in file_name or "\0" in file_name
                or not isinstance(staged_offset, int) or isinstance(staged_offset, bool)
                or not isinstance(staged_length, int) or isinstance(staged_length, bool)
                or staged_offset < 0 or staged_length < 0):
            raise ValueError("invalid staged outbox range")
        root = os.path.realpath(staging_dir)
        path = os.path.realpath(os.path.join(root, file_name))
        if os.path.dirname(path) != root:
            raise ValueError("staged outbox path escaped App Group")
        staged_fd = os.open(path, os.O_RDONLY)
        try:
            validate_msgpack_file(staged_fd, staged_offset, staged_length)
            body = Body()
            try:
                read_frame(fd, offset, length, body=body)
                content_size = os.fstat(body.content.fileno()).st_size
                if staged_length <= LIVE_INLINE_FIELDS_MAX_BYTES and content_size <= 1024 * 1024:
                    fields_data = bytearray()
                    while len(fields_data) < staged_length:
                        chunk = os.pread(staged_fd, min(64 * 1024, staged_length - len(fields_data)),
                                         staged_offset + len(fields_data))
                        if not chunk:
                            raise ValueError("truncated staged fields file")
                        fields_data.extend(chunk)
                    content = _read_temp_file(body.content).decode("utf-8")
                    body.content.close()
                    body.fields.close()
                    result = send_opportunistic(
                        header["destHashHex"], content, method=header["method"],
                        failure_fallback_method=header.get("failureFallbackMethod") or "",
                        replay=True, fields_data=bytes(fields_data),
                        expected_source_identity_hash_hex=expected_source_identity_hash_hex,
                        send_id=header.get("sendId") or "",
                    )
                else:
                    body.copy_fields(staged_fd, staged_offset, staged_length)
                    result = send_opportunistic(
                        header["destHashHex"], "", method=header["method"],
                        failure_fallback_method=header.get("failureFallbackMethod") or "",
                        replay=True, body=body,
                        expected_source_identity_hash_hex=expected_source_identity_hash_hex,
                        send_id=header.get("sendId") or "",
                    )
                    if not result.get("ok"):
                        body.content.close()
                        body.fields.close()
            except BaseException:
                body.content.close()
                body.fields.close()
                raise
        finally:
            os.close(staged_fd)
    except OSError:
        return {"ok": False, "reason": "staged-unreadable"}
    except (ValueError, TypeError, OverflowError, RecursionError):
        return {"unreadable": True}
    if result.get("ok"):
        result["staged_file"] = staged
    return result


def send_fields_file(fd: int, offset: int, length: int,
                     dest_hash_hex: str, content: str,
                     method: str = "opportunistic",
                     failure_fallback_method: str = "", replay: bool = False,
                     expected_source_identity_hash_hex: str = "",
                     send_id: str = "") -> dict[str, Any]:
    """Send live fields borrowed from Swift without hex or base64 expansion.

    Small field maps use the ordinary LXMF packet path. Large maps are copied
    into a `Body`, whose temporary files FileMessage retains for packing and
    propagation fallback. The descriptor is borrowed only for this synchronous
    call; staging failures never fall back to an empty field map.
    """
    from outbox_wire import Body, LIVE_INLINE_FIELDS_MAX_BYTES, validate_msgpack_file
    if (not isinstance(fd, int) or not isinstance(offset, int)
            or not isinstance(length, int) or isinstance(length, bool)
            or offset < 0 or length < 0 or not isinstance(content, str)):
        return {"ok": False, "reason": "fields-unreadable"}
    body = None
    fields_data = None
    try:
        if os.fstat(fd).st_size < offset + length:
            raise ValueError("truncated fields file")
        try:
            validate_msgpack_file(fd, offset, length)
        except ValueError:
            return {"ok": False, "reason": "invalid-fields"}
        if length <= LIVE_INLINE_FIELDS_MAX_BYTES:
            # This bounded read preserves the ordinary small-message wire and
            # representation without creating a hexadecimal string.
            data = bytearray()
            while len(data) < length:
                chunk = os.pread(fd, min(64 * 1024, length - len(data)), offset + len(data))
                if not chunk:
                    raise ValueError("truncated fields file")
                data.extend(chunk)
            fields_data = bytes(data)
        else:
            try:
                validate_msgpack_file(fd, offset, length)
            except ValueError:
                return {"ok": False, "reason": "invalid-fields"}
            body = Body()
            body.copy_fields(fd, offset, length)
            body.write_content(content)
    except (OSError, ValueError, TypeError, OverflowError):
        if body is not None:
            body.content.close()
            body.fields.close()
        return {"ok": False, "reason": "fields-unreadable"}

    result = send_opportunistic(
        dest_hash_hex, content, method=method,
        failure_fallback_method=failure_fallback_method,
        replay=replay, fields_data=fields_data, body=body,
        expected_source_identity_hash_hex=expected_source_identity_hash_hex,
        send_id=send_id,
    )
    if not result.get("ok") and body is not None:
        body.content.close()
        body.fields.close()
    return result


def send_opportunistic(dest_hash_hex: str, content: str, fields_hex: str = "",
                       method: str = "opportunistic",
                       failure_fallback_method: str = "", replay: bool = False,
                       frame: tuple | None = None, body: Any | None = None,
                       fields_data: bytes | None = None,
                       expected_source_identity_hash_hex: str = "",
                       send_id: str = "") -> dict[str, Any]:
    """Send an LXMF message and optionally retry an async failure once.

    `method` selects the initial LXMF desired method. When
    `failure_fallback_method` is ``"propagated"``, a later asynchronous failure
    of the accepted opportunistic submission requeues the exact same LXMessage
    once through the configured propagation node. Reusing the object preserves
    its hash, timestamp and complete field map for Swift persistence.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "reason": "not-started"}
        router = _state["router"]
        pending = getattr(router, "pending_outbound", ())
        deferred = getattr(router, "pending_deferred_stamps", {})
        if replay and len(pending) + len(deferred) >= 8:
            # Bound retained router work too. Leave excess records in the
            # durable queue until the router has drained its pending sends.
            return {"ok": False, "reason": "router-busy"}
        if (frame is not None or body is not None) and (
                any(hasattr(m, "body") for m in pending)
                or any(hasattr(m, "body") for m in deferred.values())):
            # File-backed sends share one admission bound on live and replay
            # paths: a pending file-backed message means the next one must
            # stay durable until the router drains, not retain unbounded
            # file-backed work.
            return {"ok": False, "reason": "resource-busy"}
        # Validate the expected source identity inside the send lock,
        # immediately before selecting the local destination. `start()` and
        # `stop()` swap the running identity under this same lock, so a
        # stop/restart between admission and dispatch cannot transmit an
        # entry admitted for identity A through identity B. An empty
        # expectation (legacy/unowned callers) skips the check.
        if expected_source_identity_hash_hex:
            current = _current_identity_hash_hex()
            if current is None or current != expected_source_identity_hash_hex:
                return {"ok": False, "reason": "identity-mismatch"}
        local_dest = _state["destination"]
        try:
            dest_hash = bytes.fromhex(dest_hash_hex)
        except ValueError:
            return {"ok": False, "reason": "bad-hash"}

        fields = None
        if fields_data is not None:
            try:
                from RNS.vendor import umsgpack
                fields = umsgpack.unpackb(fields_data)
            except Exception:
                return {"ok": False, "reason": "invalid-fields"}

        peer_identity = RNS.Identity.recall(dest_hash)
        if peer_identity is None:
            try:
                RNS.Transport.request_path(dest_hash)
            except Exception:
                pass
            return {"ok": False, "reason": "requesting-path"}

        peer_dest = RNS.Destination(
            peer_identity,
            RNS.Destination.OUT,
            RNS.Destination.SINGLE,
            "lxmf",
            "delivery",
        )
        if fields_hex:
            try:
                from RNS.vendor import umsgpack
                fields = umsgpack.unpackb(bytes.fromhex(fields_hex))
            except Exception:
                fields = None

        methods = {
            "opportunistic": LXMF.LXMessage.OPPORTUNISTIC,
            "direct": LXMF.LXMessage.DIRECT,
            "propagated": LXMF.LXMessage.PROPAGATED,
        }
        desired_method = methods.get(method, LXMF.LXMessage.OPPORTUNISTIC)
        fallback_method = methods.get(failure_fallback_method)

        # PROPAGATED requires an explicit relay. LXMRouter versions have varied
        # in whether they reject this synchronously, so enforce the public
        # bridge contract here instead of treating local queue admission as
        # evidence that a relay exists.
        if (
            desired_method == LXMF.LXMessage.PROPAGATED
            and getattr(router, "outbound_propagation_node", None) is None
        ):
            return {"ok": False, "reason": "no-propagation-node"}

        if body is not None:
            from outbox_wire import FileMessage
            msg = FileMessage(peer_dest, local_dest, body, desired_method)
        elif frame:
            from outbox_wire import Body, FileMessage, read_frame
            frame_body = Body()
            try:
                read_frame(*frame, body=frame_body)
            except (ValueError, TypeError, RecursionError):
                return {"unreadable": True}
            msg = FileMessage(peer_dest, local_dest, frame_body, desired_method)
        else:
            msg = LXMF.LXMessage(
                peer_dest, local_dest, content, title="", fields=fields,
                desired_method=desired_method,
            )

        callback_lock = threading.RLock()
        callback_state = {
            "outcome": None,
            "fallback_started": False,
            "retrying_emitted": False,
        }

        def _effective_method_name(m: "LXMF.LXMessage") -> str:
            method_value = getattr(m, "method", None)
            if method_value == LXMF.LXMessage.OPPORTUNISTIC:
                return "opportunistic"
            if method_value == LXMF.LXMessage.DIRECT:
                return "direct"
            if method_value == LXMF.LXMessage.PROPAGATED:
                return "propagated"
            return ""

        def _emit_lifecycle(m: "LXMF.LXMessage", state: str, reason: str) -> None:
            # DIAG(router-health): every lifecycle callback firing, BEFORE the
            # dedup below, so a swallowed event is still visible in the OS log
            # (stdout is routed to NSLog by the bridge's _SysLogStream).
            # No message identifiers: state + reason only.
            print(f"[LIFECYCLE] state={state} reason={reason}", flush=True)
            with callback_lock:
                current = callback_state["outcome"]
                if state == "retrying_propagated":
                    if current is not None or callback_state["retrying_emitted"]:
                        return
                    callback_state["retrying_emitted"] = True
                elif state == "sent":
                    if current is not None:
                        return
                elif state == "delivered":
                    if current == "delivered":
                        return
                elif state == "failed":
                    if current in ("delivered", "failed"):
                        return
                else:
                    return
                if state != "retrying_propagated":
                    callback_state["outcome"] = state
                try:
                    _put(
                        "delivery",
                        message_hash=m.hash.hex(),
                        state=state,
                        reason=reason,
                        method=_effective_method_name(m),
                        send_id=send_id,
                    )
                except Exception:
                    pass

        def _on_delivered(m: "LXMF.LXMessage") -> None:
            # LXMF invokes the same callback for recipient proof (DELIVERED) and
            # propagation-node acceptance (SENT). Keep those semantics distinct.
            if m.state == LXMF.LXMessage.SENT:
                _emit_lifecycle(m, "sent", "propagation-accepted")
            elif m.state == LXMF.LXMessage.DELIVERED:
                _emit_lifecycle(m, "delivered", "recipient-proof")

        def _on_propagated_failed(m: "LXMF.LXMessage") -> None:
            _emit_lifecycle(m, "failed", "propagated-failed")

        def _enqueue_propagated(m: "LXMF.LXMessage") -> None:
            # LXMRouter.fail_message invokes callbacks while process_outbound
            # holds outbound_processing_lock in the embedded LXMF runtime. Run
            # requeue work after leaving that callback stack so handle_outbound
            # cannot wait on the lock owned by its own caller. Re-enter through
            # the bridge lock as an ordinary send would, and fail closed if a
            # stop/reset replaced this worker's captured router.
            original_hash = m.hash
            try:
                # Build and validate propagated transport representation on a
                # shallow copy. Recipient proof can still win while this work is
                # in flight, and the authoritative primary message stays wholly
                # opportunistic until final enqueue admission.
                prepared = copy.copy(m)
                prepared.desired_method = LXMF.LXMessage.PROPAGATED
                prepared.packed = None
                prepared.pack()
                if (
                    original_hash is None
                    or prepared.hash != original_hash
                    or prepared.propagation_packed is None
                ):
                    raise ValueError("propagation repack changed canonical message")

                with _lock:
                    if (
                        _runtime_teardown_requested.is_set()
                        or not _state["started"]
                        or _state["router"] is not router
                    ):
                        raise RuntimeError("LXMF runtime changed before fallback enqueue")

                    # This RLock is the enqueue linearization boundary. Competing
                    # recipient proof either wins before this point and cancels,
                    # or waits until handle_outbound has accepted ownership. The
                    # lock is reentrant because the embedded LXMF runtime can synchronously
                    # invoke our callbacks from handle_outbound.
                    with callback_lock:
                        if callback_state["outcome"] is not None:
                            return
                        m.desired_method = LXMF.LXMessage.PROPAGATED
                        m.packed = None
                        m.pack()
                        if m.hash != original_hash or m.propagation_packed is None:
                            raise ValueError("propagation repack changed canonical message")
                        m.state = LXMF.LXMessage.OUTBOUND
                        m.delivery_attempts = 0
                        m.progress = 0.0
                        m.register_failed_callback(_on_propagated_failed)
                        # This state means fallback submission has begun. It is
                        # deliberately emitted before handle_outbound so a
                        # synchronous relay acceptance/failure callback cannot
                        # overtake the Cloud Upload state.
                        _emit_lifecycle(
                            m,
                            "retrying_propagated",
                            "propagation-fallback-admitted",
                        )
                        router.handle_outbound(m)
            except Exception:
                _emit_lifecycle(m, "failed", "propagated-enqueue-failed")

        def _on_primary_failed(m: "LXMF.LXMessage") -> None:
            if fallback_method != LXMF.LXMessage.PROPAGATED:
                _emit_lifecycle(m, "failed", "primary-failed")
                return

            with callback_lock:
                if callback_state["outcome"] is not None or callback_state["fallback_started"]:
                    return
                if getattr(router, "outbound_propagation_node", None) is None:
                    missing_node = True
                else:
                    callback_state["fallback_started"] = True
                    missing_node = False

            if missing_node:
                _emit_lifecycle(m, "failed", "no-propagation-node")
                return

            try:
                threading.Thread(
                    target=_enqueue_propagated,
                    args=(m,),
                    name="ColumbaPropagationFallback",
                    daemon=True,
                ).start()
            except Exception:
                _emit_lifecycle(m, "failed", "propagated-enqueue-failed")

        msg.register_delivery_callback(_on_delivered)
        if desired_method == LXMF.LXMessage.PROPAGATED:
            msg.register_failed_callback(_on_propagated_failed)
        else:
            msg.register_failed_callback(_on_primary_failed)

        router.handle_outbound(msg)

        message_hash = msg.hash.hex() if msg.hash is not None else ""
        return {"ok": True, "reason": "queued", "message_hash": message_hash}


def fetch_nomadnet_page(
    dest_hash_hex: str,
    path: str,
    timeout: float = 30.0,
    form_fields: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch a NomadNet page, retrying once if our own stamp missed the deadline.

    A link stamp that overruns RNS's 15s deadline tears the link down before it
    reaches ACTIVE, which the caller can only see as `link-failed`. Because that
    outcome is a coin flip at the current key-stamp rate (~56-64k rounds/s on
    the phone), a second attempt with a fresh target turns a multi-percent
    failure rate into a rare one. Retries are allowed only when the key-stamp
    search actually failed: an unreachable node still fails once, not twice.
    """
    with _lock:
        if not _state["started"]:
            return {"ok": False, "status": "not-started", "data": b"", "content_type": ""}
    with _stamp_failure_lock:
        stamp_failures = _state.get("key_stamp_failures", 0)
    result = _fetch_nomadnet_page_once(dest_hash_hex, path, timeout, form_fields)
    if result["status"] != "link-failed":
        return result
    with _stamp_failure_lock:
        if _state.get("key_stamp_failures", 0) <= stamp_failures:
            return result
    _diag_append(
        f"[NOMAD-FETCH] key stamp missed the deadline on {path}; retrying with a fresh stamp"
    )
    return _fetch_nomadnet_page_once(dest_hash_hex, path, timeout, form_fields)


def _fetch_nomadnet_page_once(
    dest_hash_hex: str,
    path: str,
    timeout: float = 30.0,
    form_fields: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One attempt at a NomadNet page fetch over an RNS Link.

    Walks the full RNS request cycle synchronously so the Swift caller
    doesn't have to manage Link / RequestReceipt lifecycles. Returns
    `{ok, status, data, content_type}` where:

      - ok: True on success
      - status: short string ('ok' | 'no-identity' | 'no-path' |
        'link-failed' | 'request-failed' | 'timeout')
      - data: bytes (Micron markup or arbitrary file payload), or
        empty bytes on failure
      - content_type: optional mime hint when the server provides one

    `form_fields` is a `dict[str, str]` (exact `field_*` / `var_*` keys)
    for POST-style submissions; pass `None` for a plain GET-equivalent
    fetch. The mapping is passed directly to `RNS.Link.request`, which owns
    request framing. Pre-packing it turns the server-side request data into
    bytes instead of a dict, so node apps such as rngit reject the request."""
    try:
        dest_hash = bytes.fromhex(dest_hash_hex)
    except ValueError:
        return {"ok": False, "status": "bad-hash", "data": b"", "content_type": ""}

    # Resolve both the route and announced node identity before opening the
    # link. A cold first request must wait for the path response instead of
    # merely triggering discovery and requiring the user to retry manually.
    path_result = resolve_path(
        dest_hash_hex,
        timeout_seconds=min(15.0, max(0.0, float(timeout))),
    )
    if not path_result["ok"]:
        return {"ok": False, "status": "no-path", "data": b"", "content_type": ""}

    peer_identity = RNS.Identity.recall(dest_hash)
    if peer_identity is None:
        return {"ok": False, "status": "no-path", "data": b"", "content_type": ""}

    peer_dest = RNS.Destination(
        peer_identity,
        RNS.Destination.OUT,
        RNS.Destination.SINGLE,
        "nomadnetwork",
        "node",
    )

    # Use threading.Event for synchronous waits on the async RNS callbacks.
    link_ready = threading.Event()
    link_closed = threading.Event()
    response_ready = threading.Event()
    state = {
        "response_data": None,
        "response_error": None,
        "link_close_reason": None,
    }

    def _on_link_established(_link: Any) -> None:
        link_ready.set()

    def _on_link_closed(link: Any) -> None:
        try:
            state["link_close_reason"] = getattr(link, "teardown_reason", None)
        except Exception:
            pass
        link_closed.set()
        # If we were waiting for a response when the link died, unblock.
        response_ready.set()

    def _on_response(request_receipt: Any) -> None:
        try:
            state["response_data"] = request_receipt.response
        except Exception as e:
            state["response_error"] = f"response-extract-failed: {e}"
        response_ready.set()

    def _on_failed(_request_receipt: Any) -> None:
        state["response_error"] = "request-failed"
        response_ready.set()

    link = RNS.Link(peer_dest, established_callback=_on_link_established, closed_callback=_on_link_closed)

    if not link_ready.wait(timeout=min(20.0, timeout)):
        try:
            link.teardown()
        except Exception:
            pass
        return {"ok": False, "status": "link-failed", "data": b"", "content_type": ""}

    # Identify on the link AFTER it reaches ACTIVE (link_ready) — link.identify
    # sends an encrypted identity-proof packet that a PENDING link cannot send,
    # so identifying before the wait silently no-ops. The remote needs this;
    # nomadnet's node app expects it for stateful pages.
    # Snapshot the identity under _lock: a concurrent reset_identity()/stop()
    # can null _state["identity"] between the None-check and link.identify(),
    # making identify() silently no-op on None (mirrors link_identify()).
    with _lock:
        active_identity = _state["identity"]
    try:
        if active_identity is not None:
            link.identify(active_identity)
    except Exception:
        pass

    # RNS.Link.request owns request-data framing. Pass the mapping directly so
    # the remote path handler receives a dict rather than pre-packed bytes.
    request_data: Any = dict(form_fields) if form_fields else None

    try:
        link.request(
            path,
            data=request_data,
            response_callback=_on_response,
            failed_callback=_on_failed,
            timeout=timeout,
        )
    except Exception as e:
        try:
            link.teardown()
        except Exception:
            pass
        return {"ok": False, "status": "request-failed", "data": b"", "content_type": str(e)}

    if not response_ready.wait(timeout=timeout):
        try:
            link.teardown()
        except Exception:
            pass
        return {"ok": False, "status": "timeout", "data": b"", "content_type": ""}

    try:
        link.teardown()
    except Exception:
        pass

    if state["response_error"]:
        return {"ok": False, "status": "request-failed", "data": b"", "content_type": state["response_error"]}

    response = state["response_data"]
    if response is None:
        return {"ok": False, "status": "request-failed", "data": b"", "content_type": "empty-response"}

    # NomadNet wraps payloads in msgpack as [page_data, [files]] for resource
    # responses, or just raw bytes for short responses. Unwrap if it looks
    # msgpack-packed; otherwise return as-is.
    payload = response
    if isinstance(response, (bytes, bytearray)):
        payload = bytes(response)
    elif isinstance(response, str):
        payload = response.encode("utf-8", errors="replace")
    elif isinstance(response, (list, tuple)) and len(response) >= 1:
        first = response[0]
        if isinstance(first, (bytes, bytearray)):
            payload = bytes(first)
        elif isinstance(first, str):
            payload = first.encode("utf-8", errors="replace")
        else:
            payload = b""
    else:
        payload = b""

    return {"ok": True, "status": "ok", "data": payload, "content_type": ""}


def nomadnet_fetch_op(dest_hash_hex: str, path: str,
                      timeout: float = 30.0,
                      form_fields: dict[str, str] | None = None) -> dict[str, Any]:
    """IPC wrapper around :func:`fetch_nomadnet_page`.

    `PythonNodeRuntime.callBridge` serializes a Python op's return with
    ``json.dumps``, which cannot carry a raw ``bytes`` value (it falls back to a
    ``__repr__`` string and loses the page). So this wrapper runs the fetch and
    base64-encodes the ``data`` bytes before returning, keeping the result
    JSON-serializable. The Swift command dispatcher decodes the base64 back to
    ``Data``. The foreground path uses ``NodeCommandDispatcher`` with the same
    wrapper, so it never loses the page bytes either.
    """
    import base64

    result = fetch_nomadnet_page(
        dest_hash_hex, path, timeout=timeout, form_fields=form_fields
    )
    data_b64 = base64.b64encode(result.get("data") or b"").decode("ascii")
    return {
        "ok": bool(result.get("ok")),
        "status": result.get("status") or "",
        "data_b64": data_b64,
        "content_type": result.get("content_type") or "",
    }


@_balanced_runtime_teardown
def reset_identity(identity_path: str) -> None:
    """Delete identity bytes on disk and tear down state. Caller must call
    start() again after this. Safe to call when not started."""
    # Cancel native work before acquiring the bridge lock.
    _uninstall_native_stamp_search()
    global _telephony_destination
    with _lock:
        # Tear down the router first (stops its LXMRouter background threads),
        # then Reticulum — same order as stop(). Without the router teardown a
        # follow-on start() spins up a second LXMRouter pointing at the same
        # lxmf-storage SQLite, and the two threads race over the database.
        try:
            if _state["router"] is not None:
                _state["router"].exit_handler()
        except Exception:
            pass
        try:
            if _state["reticulum"] is not None:
                _state["reticulum"].exit_handler()
        except Exception:
            pass
        # Clear the RNS.Reticulum singleton + exit-handler flags so the start()
        # this function's docstring requires can actually re-init. exit_handler()
        # leaves _Reticulum__instance set, so a follow-on __init__ would raise
        # "Attempt to reinitialise Reticulum, when it was already running" and the
        # app could only recover via a process restart. Mirrors stop().
        try:
            RNS.Reticulum._Reticulum__instance = None
            RNS.Reticulum._Reticulum__exit_handler_ran = False
            RNS.Reticulum._Reticulum__interface_detach_ran = False
        except Exception:
            pass
        # Drain RNS.Transport's process-global class state too — exit_handler()
        # leaves destinations/interfaces/path tables populated, so the start()
        # this function's docstring requires would otherwise raise "Attempt to
        # register an already registered destination" and only a process restart
        # could recover. Same teardown stop() does.
        _clear_transport_class_state()
        # Snapshot the links + clear inside the lock; tear them down OUTSIDE it
        # (below) so a synchronous _on_closed — which re-acquires the
        # non-reentrant _lock — can't deadlock the bridge (mirrors stop()).
        links_to_teardown = list(_links.values())
        _links.clear()
        _telephony_destination = None
        # Drop registered BLE callbacks + the BLE bridge handle so the
        # start() this function's docstring requires doesn't invoke closures
        # bound to the torn-down driver / Swift bridge (mirrors stop()).
        clear_ble_callbacks()
        global _ble_bridge_handle, _announce_generation
        _ble_bridge_handle = None
        # Supersede any in-flight delayed re-announce thread (see start()).
        _announce_generation += 1
        # P1 #9: also bail the periodic ingress-retry loop (start() arms it in NE
        # mode) so it stops re-projecting for a torn-down node.
        global _ingress_retry_generation
        _ingress_retry_generation += 1
        _state.update({
            "started": False,
            "reticulum": None,
            "router": None,
            "identity": None,
            "destination": None,
            "handler": None,
            "telephony_destination": None,
        })
    # Outside the lock: tear down the snapshotted links.
    for _link in links_to_teardown:
        try:
            _link.teardown()
        except Exception:
            pass
    try:
        if os.path.isfile(identity_path):
            os.remove(identity_path)
    except OSError:
        pass


def _local_info() -> dict[str, str]:
    identity = _state["identity"]
    destination = _state["destination"]
    return {
        "identity_hash": identity.hash.hex() if identity is not None else "",
        "destination_hash": destination.hash.hex() if destination is not None else "",
    }


def local_info() -> dict[str, str]:
    with _lock:
        return _local_info()


def status() -> dict[str, Any]:
    """Introspect RNS Transport state. Returns interface list w/ online status,
    path-table size, announce-queue size."""
    with _lock:
        out: dict[str, Any] = {"started": _state["started"]}
        try:
            interfaces = RNS.Transport.interfaces
            iface_info = []
            for iface in interfaces:
                # `iface.name` is the config section name (e.g.
                # "Smoke_Test_Hub-smoke-"); str(iface) is the friendly
                # "TCPInterface[name/host:port]" form. Swift matches by
                # section name to update the TCPInterface stub's state.
                # AutoInterfacePeer (spawned dynamically) sets `name=None`,
                # so coerce to empty string — JSON null breaks Swift's
                # String decoder and silently drops the whole snapshot.
                section_name = getattr(iface, "name", None) or ""
                # `is_autoconnect` marks interfaces RNS spawned from an
                # interface-discovery announce (Discovery.autoconnect sets
                # `autoconnect_hash` on them). The Swift status poll turns
                # these into Network Status rows badged "via discovery" —
                # previously they were silently dropped because their
                # section name didn't match any user-configured entity and
                # their friendly name didn't start with AutoInterfacePeer /
                # BLEPeer, so the user couldn't tell which interfaces were
                # auto-connected from discovery (issue #193 follow-up).
                # AutoInterface: `online` is True even when ZERO system
                # interfaces were adopted at construction (a cold start before
                # link-local IPv6 is ready) and it stays that way forever -
                # RNS never re-scans. `adopted_count` is the real liveness
                # signal: 0 means the interface has no sockets and cannot
                # discover peers until it is re-created. Non-Auto interfaces
                # report None (Swift treats that as "no re-adopt signal").
                adopted = getattr(iface, "adopted_interfaces", None)
                iface_info.append({
                    "section_name": section_name,
                    "name": str(iface),
                    "online": bool(getattr(iface, "online", False)),
                    "ifac_size": getattr(iface, "ifac_size", None),
                    "rx_bytes": getattr(iface, "rxb", 0),
                    "tx_bytes": getattr(iface, "txb", 0),
                    "is_autoconnect": bool(getattr(iface, "autoconnect_hash", None)),
                    "adopted_count": (len(adopted) if isinstance(adopted, dict) else None),
                    # Per-interface announce-rate metrics (RNS Interface.py).
                    # Both frequencies stay 0 until RNS accumulates enough
                    # samples (IC_DEQUE_MIN_SAMPLE), so a quiet node renders
                    # "<0.01 Hz" rather than a fabricated number.
                    # `announce_rate_target` is int-or-None; `held_announces`
                    # is a dict on the base Interface (len() = held count).
                    "incoming_announce_frequency": float(
                        getattr(iface, "incoming_announce_frequency", lambda: 0.0)()
                    ),
                    "outgoing_announce_frequency": float(
                        getattr(iface, "outgoing_announce_frequency", lambda: 0.0)()
                    ),
                    "announce_rate_target": getattr(iface, "announce_rate_target", None),
                    "held_announces": len(getattr(iface, "held_announces", []) or []),
                    # Machine-readable RNode failure reason ("pairing_required" or
                    # None). Lets the interface card offer a Repair action for a
                    # stale Bluetooth bond instead of sitting on "Unreachable".
                    "status_reason": getattr(iface, "status_reason", None),
                })
            out["interfaces"] = iface_info
        except Exception as e:
            out["interfaces_error"] = str(e)
        try:
            out["destination_table_size"] = len(RNS.Transport.destination_table)
        except Exception:
            out["destination_table_size"] = -1
        try:
            out["path_table_size"] = len(RNS.Transport.path_table)
        except Exception:
            out["path_table_size"] = -1
        return out


def status_json() -> str:
    """JSON-serialized form of `status()` for the Swift bridge to parse.
    Avoids round-tripping a Python dict through the C API one PyObject at
    a time — Swift just calls `json.JSONDecoder.decode(...)`."""
    import json as _json
    return _json.dumps(status())


def discovery_json() -> str:
    """JSON-serialized interface-discovery state for the Swift bridge.

    Mirrors `status_json()` contract: always returns a JSON object string,
    never raises, so PythonBridge.discovery() can decode unconditionally.
    Read path uses the on-disk announce store (RNS.Reticulum.discovered_interfaces())
    so it lists previously-heard announces even before discovery is enabled.
    """
    import json as _json
    out: dict[str, Any] = {"discovered": [], "enabled": False, "autoconnected": []}
    if not _state.get("started"):
        return _json.dumps(out)
    try:
        infos = RNS.Reticulum.discovered_interfaces() or []
        for info in infos:
            d: dict[str, Any] = {}
            for k, v in dict(info).items():
                if isinstance(v, (bytes, bytearray)):
                    # transport_id / network_id arrive as msgpack bytes —
                    # the Swift model wants hex strings (matches RNS.hexrep).
                    v = bytes(v).hex()
                d[k] = v
            out["discovered"].append(d)
    except Exception as e:
        RNS.log(f"discovery_json: list_discovered_interfaces failed: {e}", RNS.LOG_DEBUG)
    try:
        # `enabled` = "is the running backend RECORDING announced interfaces"
        # = the [reticulum] `discover_interfaces` flag. This is DISTINCT from
        # the autoconnect limit: discovery stays on when
        # autoconnect_discovered_interfaces is 0 (observe-only mode — the user
        # can still see heard announces), so we must NOT use
        # should_autoconnect_discovered_interfaces() here: it is
        # `__autoconnect_discovered_interfaces > 0`, which goes false at 0 and
        # wrongly flipped the whole feature to "Disabled" the moment the
        # auto-connect slider hit 0 (issue #193). The flag is a Reticulum
        # class attribute re-read from config on every Reticulum.__init__
        # (so it is live-correct across in-process restarts); the pinned RNS
        # exposes no public getter for it, hence the mangled class-attr name.
        out["enabled"] = bool(
            getattr(RNS.Reticulum, "_Reticulum__discover_interfaces", False)
        )
    except Exception:
        pass
    try:
        # The Swift discovery card compares these against each discovered
        # interface's "reachable_on:port" (e.g. "127.0.0.1:43221") to badge
        # the auto-connected ones "Connected". `str(iface)` is the *friendly*
        # form ("BackboneInterface[Synth Hub/127.0.0.1:43221]") which does NOT
        # match that comparison, so emit the canonical endpoint instead: the
        # BackboneClientInterface that autoconnect() creates carries
        # `target_ip`/`target_port` set from the announce's `reachable_on`/
        # `port`. Render IPv6 with brackets, exactly as `BackboneInterface
        # .__str__` does, so the string is host:port-parseable either way.
        endpoints = set()
        for iface in list(RNS.Transport.interfaces):
            if hasattr(iface, "autoconnect_hash"):
                ip = getattr(iface, "target_ip", None)
                port = getattr(iface, "target_port", None)
                if ip is not None and port is not None:
                    canonical_ip = f"[{ip}]" if ":" in str(ip) else str(ip)
                    endpoints.add(f"{canonical_ip}:{port}")
        out["autoconnected"] = sorted(endpoints)
    except Exception:
        pass
    return _json.dumps(out)


def drain_events() -> list[dict[str, Any]]:
    """Return the pending events (oldest-first) and clear the store. In durable
    mode (background hosting) it reads the shared inbox (set by `_set_inbox_path` in
    `start()`), so events survive an NE jetsam/restart and are caught up on the
    app's next drain (triggered by the Darwin ping or on foreground). Otherwise
    (in-process Python backend) it drains the in-memory queue as before."""
    # DIAG(router-health): piggyback the liveness probe on the app's regular
    # drain cadence (no extra IPC op). Throttled; never raises.
    try:
        now = time.time()
        if now - _last_health_emit[0] >= _HEALTH_EVERY_SECONDS:
            _last_health_emit[0] = now
            health = _router_health()
            if health is not None:
                print(f"[ROUTER-HEALTH] pending={health['pending']} hb_age={health['hb_age']}", flush=True)
                _put("health", **health)
    except Exception:
        pass
    if _durable_mode:
        return drain_inbox()
    out: list[dict[str, Any]] = []
    while True:
        try:
            out.append(_events.get_nowait())
        except queue.Empty:
            break
    return out
# DIAG(router-health): periodic router liveness probe, emitted as a `health`
# event on the same bus as delivery events. The app logs it to diag.log, so
# the bus itself is the transport: health flowing but no delivery event =>
# router/callback problem; health stopping too => the event bus died.
# PII-free: counts + ages + stack frames only (faulthandler prints file:line
# and function names, never locals).
_HEALTH_EVERY_SECONDS = 30.0
_HEALTH_STALL_DUMP_SECONDS = 90.0
_last_health_emit = [0.0]


def _router_health() -> dict[str, Any] | None:
    router = _state.get("router")
    if router is None:
        return None
    hb = _state.get("job_hb") or {}
    age = time.time() - float(hb.get("t", 0.0))
    payload: dict[str, Any] = {
        "pending": len(router.pending_outbound),
        "hb_age": round(age, 1),
    }
    if age > _HEALTH_STALL_DUMP_SECONDS:
        # Jobloop stalled: capture every thread's stack once per probe so the
        # stall site (e.g. process_outbound blocked in a propagation socket)
        # is visible without a rebuild.
        try:
            import faulthandler
            import os
            import tempfile
            # faulthandler writes through a REAL file descriptor; an
            # io.StringIO has no fileno() and raises UnsupportedOperation
            # (greptile P2 #238), so dump to a temp file and read it back.
            fd, path = tempfile.mkstemp(prefix="rns-stall-", suffix=".txt")
            try:
                with os.fdopen(fd, "w") as f:
                    faulthandler.dump_traceback(file=f, all_threads=True)
                with open(path, "r", errors="replace") as f:
                    payload["threads"] = f.read()[:6000]
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        except Exception:
            pass
    return payload


# ────────────────────────────────────────────────────────────────────
# BLE bridge: registry for Swift→Python callbacks + handle to the
# Swift `SwiftBLEBridge` instance that the Python driver
# (`ios_ble_driver.IOSBLEDriver`) calls into.
#
# Direction matrix:
#   Swift → Python (sync):     `PythonNodeBLEBridge` (the host callback
#                              invoker) calls `invoke_ble_callback`, or
#                              looks up sync callables via `_ble_get_callback`,
#                              under the embedded interpreter / GIL.
#   Python → Swift (sync):     Driver calls C-ABI exports from SwiftBLEBridge
#                              via ctypes (`BleNativeBindings.swift`).
# ────────────────────────────────────────────────────────────────────

_ble_callbacks: dict[str, Any] = {}
_ble_bridge_handle: Any = None


def set_ble_bridge(handle: Any) -> None:
    """Hand the SwiftBLEBridge instance handle to Python. Called from Swift's
    `AppServices.startBLEInterface()` after the Swift bridge is constructed.
    The IOSBLEDriver reads this on its first `start()` call so it knows where
    to route outbound commands.

    `handle` is opaque to Python (currently a PyCapsule wrapping a Swift
    object pointer); the ctypes shims in `ios_ble_driver.py` don't need it
    because `ctypes.CDLL(None)` resolves through the process's symbol table.
    Stashed here so future driver code that does need a per-bridge handle
    can find it without a re-init."""
    global _ble_bridge_handle
    _ble_bridge_handle = handle


def get_ble_bridge() -> Any:
    """Driver-side accessor for the SwiftBLEBridge handle."""
    return _ble_bridge_handle


def set_ble_callback(slot: str, callable_: Any) -> None:
    """Register a Python callable as the handler for a BLE event slot. Used
    by IOSBLEDriver during `_setup_callbacks` after BLEInterface assigns its
    own callbacks to the driver. Pass `None` to clear."""
    if callable_ is None:
        _ble_callbacks.pop(slot, None)
    else:
        _ble_callbacks[slot] = callable_


def _ble_get_callback(slot: str) -> Any:
    """Swift-called lookup for synchronous BLE callbacks. Returns the stored
    callable for `slot`, or None; the host callback invoker resolves it under
    the embedded interpreter."""
    return _ble_callbacks.get(slot)


def invoke_ble_callback(slot: str, address: str, extra: Any = None, **_kw: Any) -> None:
    """Deliver a BLE event into the driver's registered callback slot.

    The host callback invoker (`PythonNodeBLEBridge` in the NE, or the
    foreground in-process invoker) calls this named function through the
    embedded interpreter. We expand `address` + `extra` into the positional
    args each driver raw-handler expects (see `IOSBLEDriver._raw_on_*`), so
    the driver fires exactly as it does in the foreground in-process Python
    path.

    `extra` is a JSON dict; byte fields ride as base64 strings (`identity_b64`,
    `data_b64`) so they survive the JSON serialization.
    """
    cb = _ble_callbacks.get(slot)
    if cb is None:
        return
    extra = extra or {}
    try:
        import base64 as _b64
        if slot == "on_device_discovered":
            cb(address, str(extra.get("name") or ""), int(extra.get("rssi") or 0), list(extra.get("service_uuids") or []))
        elif slot == "on_device_connected":
            ident = extra.get("identity_b64")
            cb(address, _b64.b64decode(ident) if ident else None)
        elif slot == "on_device_disconnected":
            cb(address)
        elif slot == "on_data_received":
            cb(address, _b64.b64decode(extra.get("data_b64") or ""))
        elif slot == "on_mtu_negotiated":
            cb(address, int(extra.get("mtu") or 0))
        elif slot == "on_identity_received":
            cb(address, str(extra.get("identity_hex") or ""))
        elif slot == "on_address_changed":
            cb(str(extra.get("old_address") or ""), str(extra.get("new_address") or ""), str(extra.get("identity_hash") or ""))
        elif slot == "on_error":
            cb(str(extra.get("severity") or "info"), str(extra.get("message") or ""))
        # on_duplicate_identity_detected: the synchronous bool check is not
        # round-tripped across the process boundary (it would require blocking
        # the app's BLE serial queue on a cross-process hop). The driver
        # resolves identity/rotation via the async on_address_changed path, so
        # the duplicate slot simply isn't invoked here.
    except Exception as e:  # noqa: BLE001 — a bad event must not tear down the bridge
        RNS.log(f"invoke_ble_callback({slot}) raised: {e}", RNS.LOG_ERROR)


def clear_ble_callbacks() -> None:
    """Drop every registered BLE callback. Called from `stop()` / restart so
    we don't keep references to closures bound to a torn-down driver."""
    _ble_callbacks.clear()


# [BLE-DIAG] File-backed BLE diagnostic channel. RNS.log goes to the unified
# log (hard to capture on-device), so during diagnosis the driver appends
# key data-path events to <config_dir>/ble-diag.log, which is pullable via
# devicectl. No-ops before config_dir is known. Remove after diagnosis.
def ble_diag(msg: str) -> None:
    cfg = _state.get("config_dir")
    if not cfg:
        return
    try:
        import time as _t
        line = f"[{_t.strftime('%H:%M:%S', _t.localtime())}] {msg}\n"
        with open(os.path.join(cfg, "ble-diag.log"), "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


# Smoke-test entry point: register a callable that doubles its arg. The
# Swift side calls `invokeBLECallbackBoolSync(slot="_test_roundtrip", args=[5])`
# and asserts the bool return is True. Used by `lxma-test://test-ble-callback-roundtrip`
# to validate the Phase 2 wiring without needing a real BLE peer.
def _install_test_roundtrip_callback() -> None:
    """Register a `_test_roundtrip` slot that returns True iff the int arg is even."""
    def _cb(value: int) -> bool:
        return int(value) % 2 == 0
    set_ble_callback("_test_roundtrip", _cb)


def diagnose_path_table() -> str:
    """Dump the first N entries of `RNS.Transport.path_table` with the
    receiving-interface attribution we'd plumb up to a Node Details view.
    Mirrors what `[Interface Heard]` should render — useful when we can't
    screenshot the actual UI."""
    lines: list[str] = []
    try:
        pt = RNS.Transport.path_table
    except Exception as e:
        return f"path_table unavailable: {e}"
    if not pt:
        return "path_table is empty (no announces received yet)"
    lines.append(f"path_table count={len(pt)}")
    for i, (dh, entry) in enumerate(list(pt.items())[:10]):
        try:
            dest_hex = dh.hex() if isinstance(dh, (bytes, bytearray)) else str(dh)
            iface = entry[5] if entry and len(entry) > 5 else None
            iface_name = getattr(iface, "name", None) or (str(iface) if iface else "<none>")
            timestamp = entry[0] if entry else "?"
            hops = entry[2] if entry and len(entry) > 2 else "?"
            lines.append(f"  [{i}] dest={dest_hex[:16]} hops={hops} ts={timestamp} iface={iface_name}")
        except Exception as e:
            lines.append(f"  [{i}] dump err: {e}")
    return "\n".join(lines)


def diagnose_auto_interface() -> str:
    """Introspect the running AutoInterface instance(s) and report the state
    of peer discovery so we can tell whether multicast join / socket bind
    is working at all."""
    import socket as _socket
    lines: list[str] = []
    try:
        ifs = RNS.Transport.interfaces
    except Exception as e:
        return f"Transport.interfaces unavailable: {e}"
    all_types = [(type(i).__name__, getattr(i, "name", "?")) for i in ifs]
    lines.append(f"all_interfaces ({len(ifs)}): {all_types}")
    autos = [i for i in ifs if type(i).__name__ == "AutoInterface"]
    if not autos:
        return "\n".join(lines + ["no AutoInterface instance in Transport.interfaces"])
    for ai in autos:
        lines.append(f"name={getattr(ai, 'name', '?')} online={getattr(ai, 'online', '?')}")
        lines.append(f"  group_id={getattr(ai, 'group_id', '?')}")
        lines.append(f"  discovery_scope={getattr(ai, 'discovery_scope', '?')}")
        lines.append(f"  discovery_port={getattr(ai, 'discovery_port', '?')}")
        lines.append(f"  data_port={getattr(ai, 'data_port', '?')}")
        try:
            lines.append(f"  ifnames={list(getattr(ai, 'ifnames', []) or [])}")
        except Exception:
            pass
        try:
            ifs_addrs = getattr(ai, "interface_servers", None) or getattr(ai, "ifaddrs", None)
            lines.append(f"  ifaddrs/servers={ifs_addrs!r}")
        except Exception:
            pass
        try:
            peers = getattr(ai, "peers", {}) or {}
            lines.append(f"  peers={len(peers)} {list(peers.keys())[:5]}")
        except Exception:
            pass
        try:
            # AutoInterface has a per-ifname socket dict; introspect bindings.
            sockets = []
            for attr in ("multicast_sockets", "sockets", "interface_servers"):
                val = getattr(ai, attr, None)
                if val:
                    sockets.append(f"{attr}={val!r}")
            if sockets:
                lines.append("  " + "; ".join(sockets))
        except Exception:
            pass
    # Also list the local IP interfaces visible to Python — confirms what
    # iOS is exposing. If en0 isn't here, AutoInterface has nothing to bind.
    import platform as _platform
    # platform.platform() routes through platform.uname() -> ios_ver() ->
    # _ios_support.get_platform_ios(), which raises on real devices (see the
    # module-top platform.system patch) - keep the diag line best-effort.
    try:
        lines.append(f"  platform.system()={_platform.system()!r} platform.platform()={_platform.platform()!r}")
    except Exception as e:
        lines.append(f"  platform.system()={_platform.system()!r} platform.platform() failed: {e!r}")
    lines.append(f"  AF_INET={_socket.AF_INET} AF_INET6={_socket.AF_INET6}")
    # Try RNS' own netinfo first (uses libc getifaddrs via ctypes).
    try:
        from RNS.Interfaces.util import netinfo as _netinfo
        ifs_seen = _netinfo.interfaces()
        lines.append(f"  netinfo.interfaces() (n={len(ifs_seen)}): {ifs_seen}")
        # Specifically probe en0 — that's the WiFi interface on iOS.
        for ifname in ("en0", "en1", "awdl0"):
            if ifname in ifs_seen:
                try:
                    addrs = _netinfo.ifaddresses(ifname)
                    lines.append(f"    {ifname}: {addrs}")
                except Exception as e:
                    lines.append(f"    {ifname}: ifaddresses err={e}")
        # Also poke directly at the libc layer to surface raw sa_familiy
        # values for en0 — distinguishes "struct layout wrong" from
        # "iOS sandbox returns nothing".
        try:
            import ctypes as _ct
            libc = _ct.CDLL(_ct.util.find_library("c"), use_errno=True)
            class ifaddrs(_ct.Structure): pass
            ifaddrs._fields_ = [
                ("ifa_next", _ct.POINTER(ifaddrs)),
                ("ifa_name", _ct.c_char_p),
                ("ifa_flags", _ct.c_uint),
                ("ifa_addr", _ct.POINTER(_ct.c_uint8 * 16)),
            ]
            ptr = _ct.POINTER(ifaddrs)()
            if libc.getifaddrs(_ct.byref(ptr)) == 0:
                en0_seen = []
                walker = ptr
                while walker:
                    name = walker[0].ifa_name.decode("utf-8", errors="replace") if walker[0].ifa_name else "<null>"
                    if name in ("en0", "en1"):
                        raw = walker[0].ifa_addr
                        if raw:
                            buf = list(bytes(raw[0]))
                            en0_seen.append(f"{name} sa_len={buf[0]} sa_family={buf[1]} bytes={buf[:8]}")
                        else:
                            en0_seen.append(f"{name} addr=NULL")
                    walker = walker[0].ifa_next
                libc.freeifaddrs(ptr)
                lines.append(f"  raw getifaddrs en0/en1: {en0_seen}")
        except Exception as e:
            lines.append(f"  raw getifaddrs probe failed: {e}")
    except Exception as e:
        lines.append(f"  netinfo unavailable: {e}")
    try:
        host_info = _socket.gethostbyname_ex(_socket.gethostname())
        lines.append(f"  hostname={host_info[0]} addrs={host_info[2]}")
    except Exception as e:
        lines.append(f"  host lookup failed: {e}")
    return "\n".join(lines)


def diagnose_ios_ble_interface() -> str:
    """Smoke-test the same exec() path RNS uses for external interfaces.
    Reads `<configDir>/interfaces/IOSBLEInterface.py`, exec()s it in a
    fresh namespace mirroring RNS.Reticulum:1011-1017, returns the
    formatted exception (or "ok") so Swift can write it to DiagLog.

    Used to surface IOSBLEInterface import errors that RNS swallows
    when `panic_on_interface_error = no` is set."""
    import os
    import traceback as _tb
    with _lock:
        config_dir = _state.get("config_dir") or ""
    if not config_dir:
        return "no config_dir set"
    path = os.path.join(config_dir, "interfaces", "IOSBLEInterface.py")
    if not os.path.isfile(path):
        return f"file missing: {path}"
    interface_globals = {}
    try:
        import RNS as _RNS
        interface_globals["Interface"] = _RNS.Interfaces.Interface.Interface
        interface_globals["RNS"] = _RNS
        # Important: set __file__ so the file's `_this_file` discovery works.
        interface_globals["__file__"] = path
        with open(path) as f:
            code = f.read()
        exec(code, interface_globals)
        cls = interface_globals.get("interface_class")
        if cls is None:
            return "exec ok but interface_class is None"
    except BaseException as e:
        return "EXC at exec: " + _tb.format_exc()
    # Try to instantiate exactly as RNS does: pass Transport + a minimal
    # interface_config dict mirroring what Reticulum would build from
    # the [[ble0]] section.
    try:
        config_section = {
            "name": "ble-diagnose",
            "type": "IOSBLEInterface",
            "interface_enabled": True,
            "enabled": True,
            "mode": "full",
            "ble_power_preset": "balanced",
        }
        instance = cls(_RNS.Transport, config_section)
        return f"instantiate ok class={cls.__name__} repr={instance!r}"
    except BaseException as e:
        return "EXC at instantiate: " + _tb.format_exc()
