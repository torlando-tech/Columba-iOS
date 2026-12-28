"""Deterministic memory scaling workloads for the Python bridge persistence paths.

Each case runs in a fresh interpreter.  That is intentional: tracemalloc and
``ru_maxrss`` are high-water marks, and sharing a process would make a later
large case inherit an earlier case's peak.  The JSON report keeps the metrics
separate; in particular, tracemalloc is not presented as total process memory
and a host has no iOS ``phys_footprint`` measurement.

Run one case with::

    python3 -m Tests.static.memory_scaling --workload attachments --size 33554432

The unittest module uses :func:`run_isolated` for all small/medium/large cases.
When pinned RNS/LXMF are importable, pending-router and known-destination
workloads use the actual RNS/LXMF admission and storage implementations.  The
host-only lane can instead run explicitly labeled calibration fixtures when
those packages are unavailable.  Inbox, GRDB, attachment, and retry operations
execute the real bridge functions extracted by the synthetic fixture library;
attachment and retry projection remain calibration-only workloads.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
from pathlib import Path
import resource
import sqlite3
import subprocess
import sys
import tempfile
import tracemalloc
from types import SimpleNamespace
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Tests.static.synthetic_user_state import (  # noqa: E402
    FIXED_EPOCH,
    build_user_state,
    load_bridge_namespace,
    make_inbox_store,
    synthetic_message,
    write_patterned_file,
)


MB = 1024 * 1024
WORKLOAD_SIZES = {
    "pending_messages": (10, 1_000, 10_000),
    "attachments": (64 * 1024, 2 * 1024 * 1024, 32 * 1024 * 1024),
    "known_destinations": (100, 10_000, 100_000),
    "pending_retries": (10, 250, 5_000),
}

# These are host-safety bounds, not assertions that a host process fits in the
# iOS NE's approximately 50 MB footprint budget.  Device validation uses the
# footprint ring and the device's reported ceiling instead.
ABSOLUTE_PEAK_BUDGETS = {
    "python": 256 * MB,
    "sqlite": 256 * MB,
    "process": 1024 * MB,
}
GROWTH_BUDGETS = {
    "pending_messages": {"python": 48 * MB, "sqlite": 64 * MB, "process": 128 * MB},
    "attachments": {"python": 8 * MB, "sqlite": 16 * MB, "process": 96 * MB},
    "known_destinations": {"python": 192 * MB, "sqlite": 192 * MB, "process": 384 * MB},
    "pending_retries": {"python": 48 * MB, "sqlite": 64 * MB, "process": 128 * MB},
}
# Separate interpreters still have small allocator and RSS high-water variations.
# Growth assertions allow this noise in either direction, but not a large spike.
GROWTH_NOISE_BYTES = 8 * MB


def _unavailable(scope: str, reason: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "scope": scope,
        "unit": "bytes",
        "reason": reason,
        "current": None,
        "peak": None,
        "baseline_current": None,
        "baseline_peak": None,
        "current_growth": None,
        "peak_growth": None,
    }


class SQLiteMemoryMeter:
    """Read SQLite's process-wide native allocator counters when available.

    Python's sqlite3 module does not expose these counters.  We resolve the C
    API and require its library version to match the module's SQLite version so
    a differently linked library is not silently reported as this connection's
    allocator.  The counters are process-wide, not a per-connection accounting
    claim, and are never added to Python or RSS numbers.
    """

    def __init__(self) -> None:
        self._libraries: list[ctypes.CDLL] = []
        self._used: Callable[[], int] | None = None
        self._highwater: Callable[[int], int] | None = None
        self.scope = "process_sqlite_allocator"
        self._load()

    def _load(self) -> None:
        candidates: list[ctypes.CDLL] = []
        try:
            candidates.append(ctypes.CDLL(None))
        except OSError:
            pass
        names = [ctypes.util.find_library("sqlite3"), "libsqlite3.so.0", "libsqlite3.dylib"]
        for name in names:
            if not name:
                continue
            try:
                candidates.append(ctypes.CDLL(name))
            except OSError:
                continue
        for library in candidates:
            try:
                version = library.sqlite3_libversion
                version.restype = ctypes.c_char_p
                if version().decode("ascii") != sqlite3.sqlite_version:
                    continue
                used = library.sqlite3_memory_used
                highwater = library.sqlite3_memory_highwater
                used.restype = ctypes.c_int
                highwater.argtypes = [ctypes.c_int]
                highwater.restype = ctypes.c_int
                self._libraries.append(library)
                self._used = used
                self._highwater = highwater
                return
            except (AttributeError, OSError, TypeError, ValueError):
                continue

    @property
    def available(self) -> bool:
        return self._used is not None and self._highwater is not None

    def sample(self) -> dict[str, Any]:
        if not self.available:
            return {"status": "unavailable", "reason": "SQLite C allocator counters unavailable"}
        try:
            used = self._used
            highwater = self._highwater
            if used is None or highwater is None:
                return {"status": "unavailable", "reason": "SQLite C allocator counters unavailable"}
            current = int(used())
            peak = int(highwater(0))
            if current < 0 or peak < 0:
                raise ValueError("negative SQLite allocator counter")
            return {"status": "reported", "current": current, "peak": peak}
        except (OSError, TypeError, ValueError) as error:
            return {"status": "unavailable", "reason": type(error).__name__}


def _process_sample() -> dict[str, Any]:
    current: int | None = None
    if sys.platform.startswith("linux"):
        # Some container runners inherit a large rusage high-water mark across
        # fork/exec.  /proc/self/status is process-local and avoids reporting
        # the runner's peak as this workload's peak.
        peak: int | None = None
        try:
            with open("/proc/self/status", encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        current = int(line.split()[1]) * 1024
                    elif line.startswith("VmHWM:"):
                        peak = int(line.split()[1]) * 1024
            if current is not None and peak is not None:
                return {"status": "reported", "current": current, "peak": peak,
                        "source": "proc_self_status"}
        except (OSError, ValueError, IndexError):
            pass
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Darwin reports bytes; Linux reports KiB.  Do not guess on another OS.
        if sys.platform == "darwin":
            peak = int(usage)
        elif sys.platform.startswith("linux"):
            peak = int(usage) * 1024
        else:
            return {"status": "unavailable", "reason": "unknown ru_maxrss units"}
    except (AttributeError, OSError, TypeError, ValueError) as error:
        return {"status": "unavailable", "reason": type(error).__name__}
    # On Darwin ru_maxrss is a lifetime peak, not a current RSS reading.
    return {"status": "reported", "current": current if sys.platform.startswith("linux") else None,
            "peak": peak, "source": "getrusage"}


def _python_sample() -> dict[str, Any]:
    try:
        current, peak = tracemalloc.get_traced_memory()
        return {"status": "reported", "current": int(current), "peak": int(peak)}
    except (RuntimeError, TypeError, ValueError) as error:
        return {"status": "unavailable", "reason": type(error).__name__}


def _physical_sample() -> dict[str, Any]:
    # The app cannot read the NE's task_info from the host process.  The device
    # entry point reads NEMemoryTrace's phys_footprint/lifetime-peak records;
    # returning zero here would falsely look like a measurement.
    return {
        "status": "unavailable",
        "reason": "host Python cannot read NE task_info phys_footprint; use the physical-device entry point",
    }


def _metric(scope: str, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    if before.get("status") != "reported" or after.get("status") != "reported":
        reason = after.get("reason") or before.get("reason") or "measurement unavailable"
        return _unavailable(scope, reason)
    result = {
        "status": "reported",
        "scope": scope,
        "unit": "bytes",
        "current": after.get("current"),
        "peak": after.get("peak"),
        "baseline_current": before.get("current"),
        "baseline_peak": before.get("peak"),
        "current_growth": (
            after["current"] - before["current"]
            if after.get("current") is not None and before.get("current") is not None
            else None
        ),
        "peak_growth": max(0, after["peak"] - before["peak"]),
    }
    if "limit_remaining" in after:
        result["limit_remaining"] = after["limit_remaining"]
    if "source" in after:
        result["source"] = after["source"]
    return result


def _snapshot(meter: SQLiteMemoryMeter) -> dict[str, dict[str, Any]]:
    return {
        "python": _python_sample(),
        "sqlite": meter.sample(),
        "process": _process_sample(),
        "physical_footprint": _physical_sample(),
    }


def _load_pinned_rns():
    """Return pinned RNS/LXMF modules, or None for a calibration-only run."""
    required = os.environ.get("COLUMBA_MEMORY_SCALING_REQUIRE_RNS") == "1"
    try:
        import RNS
        import LXMF
    except ImportError as error:
        if required:
            raise RuntimeError(
                "production memory scaling requires the repository-pinned RNS/LXMF packages"
            ) from error
        return None
    return RNS, LXMF


class _PinnedRNSRuntime:
    """Own an isolated, no-interface runtime for production-path workloads."""

    def __init__(self, root: Path, rns, lxmf, *, router: bool = False):
        self.RNS = rns
        self.output_streams = (sys.stdout, sys.stderr)
        self.reticulum = None
        self.router = None
        self.closed = False
        config = root / "rns"
        config.mkdir(parents=True, exist_ok=True)
        (config / "config").write_text(
            "[reticulum]\nshare_instance = no\n[logging]\nloglevel = 0\n[interfaces]\n",
            encoding="utf-8",
        )
        try:
            self.reticulum = rns.Reticulum(str(config), loglevel=rns.LOG_NONE)
            if router:
                self.router = lxmf.LXMRouter(storagepath=str(root / "lxmf"))
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.router is not None:
                # Do not send or flush the retained workload during cleanup.
                self.router.pending_inbound.clear()
                self.router.pending_outbound.clear()
                self.router.pending_deferred_stamps.clear()
                self.router.exit_handler()
        finally:
            try:
                self.RNS.Identity.known_destinations = {}
                if self.reticulum is not None:
                    self.RNS.Reticulum.exit_handler()
            finally:
                try:
                    store = getattr(self.RNS.Identity, "known_destinations_store", None)
                    if store is not None:
                        store.close()
                finally:
                    self.RNS.Identity.known_destinations_store = None
                    sys.stdout, sys.stderr = self.output_streams


def _prepare_pending_messages_calibration(root: Path, size: int):
    state = build_user_state("fresh_installation", root)
    identity = state.identity
    make_inbox_store(identity.inbox_database)
    namespace = load_bridge_namespace(inbox=True)
    namespace["_set_inbox_path"](str(identity.inbox_database))
    connection = namespace["_inbox_conn"]
    if connection is None:
        raise RuntimeError("could not open the durable inbox")
    # Keep CI bounded and deterministic.  This changes only the synthetic
    # database's durability settings, not the bridge's insertion path.
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute("PRAGMA synchronous=OFF")
    router = SimpleNamespace(
        pending_inbound=[], pending_outbound=[], pending_deferred_stamps={},
    )
    holder = {"router": router}

    def invoke() -> dict[str, Any]:
        for index in range(size):
            message = synthetic_message(identity, index=index)
            queue = router.pending_inbound if index % 2 else router.pending_outbound
            queue.append(message)
            namespace["_publish_durable"]("delivery", {
                "message_id": f"{index:064x}",
                "destination_hash": f"{index:032x}",
                "t": FIXED_EPOCH + index,
            })
        count = connection.execute("SELECT count(*) FROM ne_inbox").fetchone()[0]
        queued = len(router.pending_inbound) + len(router.pending_outbound)
        if count != size or queued != size:
            raise RuntimeError(f"pending counts inbox={count} router={queued} != {size}")
        return {
            "pending": count, "pending_router": queued,
            "backend": "calibration-synthetic-pending-router+ne_inbox",
            "router_shape": "calibration-synthetic",
        }

    def cleanup() -> None:
        holder.clear()
        connection.close()
        namespace["_inbox_conn"] = None

    return invoke, cleanup, {
        "backend": "calibration-synthetic-pending-router+ne_inbox", "workload_size": size,
        "router_shape": "calibration-synthetic",
        "fixture_mode": "calibration-only", "calibration_only": True,
    }


def _prepare_pending_messages_rns(root: Path, size: int, rns, lxmf):
    state = build_user_state("fresh_installation", root)
    identity = state.identity
    make_inbox_store(identity.inbox_database)
    namespace = load_bridge_namespace(inbox=True)
    namespace["_set_inbox_path"](str(identity.inbox_database))
    connection = namespace["_inbox_conn"]
    if connection is None:
        raise RuntimeError("could not open the durable inbox")
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute("PRAGMA synchronous=OFF")
    try:
        runtime = _PinnedRNSRuntime(root, rns, lxmf, router=True)
    except Exception:
        connection.close()
        namespace["_inbox_conn"] = None
        raise
    router = runtime.router
    try:
        local_identity = rns.Identity.from_bytes(bytes([1]) * 64)
        source_identity = rns.Identity.from_bytes(bytes([2]) * 64)
        destination = router.register_delivery_identity(local_identity)
        source = rns.Destination(
            source_identity, rns.Destination.OUT, rns.Destination.SINGLE,
            "lxmf", "delivery",
        )
    except Exception:
        runtime.close()
        connection.close()
        namespace["_inbox_conn"] = None
        raise

    holder = {"router_calls": 0}
    original_handle_outbound = router.handle_outbound
    original_lxmf_delivery = router.lxmf_delivery

    def counted_handle_outbound(message):
        holder["router_calls"] += 1
        return original_handle_outbound(message)

    def counted_lxmf_delivery(*args, **kwargs):
        holder["router_calls"] += 1
        return original_lxmf_delivery(*args, **kwargs)

    # Count calls while delegating to the pinned methods; only thread/network
    # processing is avoided by the deferred-stamp admission branch below.
    router.handle_outbound = counted_handle_outbound
    router.lxmf_delivery = counted_lxmf_delivery

    def publish(message) -> None:
        namespace["_publish_durable"]("delivery", {
            "message_id": message.hash.hex(),
            "destination_hash": message.destination_hash.hex(),
            "t": message.timestamp,
        })

    def deliver(message) -> None:
        router.pending_inbound.append(message)
        publish(message)

    router.register_delivery_callback(deliver)

    def invoke() -> dict[str, Any]:
        for index in range(size):
            message = lxmf.LXMessage(
                destination, source, f"synthetic message {index}", "synthetic title",
                desired_method=lxmf.LXMessage.DIRECT, stamp_cost=1,
            )
            message.timestamp = FIXED_EPOCH + index
            message.defer_stamp = True
            if index % 2:
                # A stamp cost keeps this on the real deferred outbound queue,
                # so no network sender thread is needed for the calibration.
                router.handle_outbound(message)
                publish(message)
            else:
                message.pack()
                accepted = router.lxmf_delivery(
                    message.packed, method=lxmf.LXMessage.DIRECT, allow_duplicate=True,
                )
                if not accepted:
                    raise RuntimeError(f"pinned router rejected inbound message {index}")
        count = connection.execute("SELECT count(*) FROM ne_inbox").fetchone()[0]
        queued = (
            len(router.pending_inbound) + len(router.pending_outbound)
            + len(router.pending_deferred_stamps)
        )
        real_messages = sum(
            isinstance(message, lxmf.LXMessage) for message in router.pending_inbound
        )
        real_messages += sum(
            isinstance(message, lxmf.LXMessage) for message in router.pending_outbound
        )
        real_messages += sum(
            isinstance(message, lxmf.LXMessage)
            for message in router.pending_deferred_stamps.values()
        )
        if count != size or queued != size or real_messages != size:
            raise RuntimeError(
                f"pending counts inbox={count} router={queued} real={real_messages} != {size}"
            )
        if holder["router_calls"] != size:
            raise RuntimeError(f"pinned router admission calls {holder['router_calls']} != {size}")
        return {
            "pending": count, "pending_router": queued,
            "inbound": len(router.pending_inbound),
            "outbound_deferred": len(router.pending_deferred_stamps),
            "router_calls": holder["router_calls"], "real_messages": real_messages,
            "backend": "pinned-lxmf-router+ne_inbox",
            "router_shape": "production-LXMRouter",
            "admission": "lxmf_delivery+handle_outbound",
            "fixture_mode": "production", "calibration_only": False,
        }

    def cleanup() -> None:
        holder.clear()
        connection.close()
        namespace["_inbox_conn"] = None
        runtime.close()

    return invoke, cleanup, {
        "backend": "pinned-lxmf-router+ne_inbox", "workload_size": size,
        "router_shape": "production-LXMRouter",
        "admission": "lxmf_delivery+handle_outbound",
        "fixture_mode": "production", "calibration_only": False,
    }


def _prepare_pending_messages(root: Path, size: int):
    pinned = _load_pinned_rns()
    if pinned is None:
        return _prepare_pending_messages_calibration(root, size)
    return _prepare_pending_messages_rns(root, size, *pinned)


def _destination_row(index: int) -> tuple[Any, ...]:
    destination = index.to_bytes(16, "big")
    public_key = index.to_bytes(32, "big") * 2
    app_data = index.to_bytes(32, "big") * 2
    return destination, FIXED_EPOCH + index, public_key, app_data, destination


def _prepare_known_destinations_calibration(root: Path, size: int):
    state = build_user_state("fresh_installation", root)
    identity = state.identity
    path = identity.directory / "known-destinations.db"
    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute(
        "CREATE TABLE known_destinations ("
        " destination_hash BLOB PRIMARY KEY, last_heard REAL, public_key BLOB,"
        " app_data BLOB, identity_hash BLOB)"
    )
    connection.commit()
    # Keep the RNS-shaped dictionary alive until after the final sample.  The
    # rows are inserted and read in bounded batches; no all-rows list is made.
    holder: dict[str, Any] = {}

    def invoke() -> dict[str, Any]:
        connection.executemany(
            "INSERT INTO known_destinations "
            "(destination_hash,last_heard,public_key,app_data,identity_hash) VALUES (?,?,?,?,?)",
            (_destination_row(index) for index in range(size)),
        )
        connection.commit()
        known: dict[bytes, list[Any]] = {}
        cursor = connection.execute(
            "SELECT destination_hash,last_heard,public_key,app_data,identity_hash "
            "FROM known_destinations ORDER BY destination_hash"
        )
        try:
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                for destination, last_heard, public_key, app_data, _identity in rows:
                    known[destination] = [
                        last_heard, None, public_key, app_data, 0, None, None, None,
                    ]
        finally:
            cursor.close()
        if len(known) != size:
            raise RuntimeError(f"known destination count {len(known)} != {size}")
        holder["known_destinations"] = known
        return {"known": len(known), "backend": "calibration-sqlite-known-destinations"}

    def cleanup() -> None:
        holder.clear()
        connection.close()

    return invoke, cleanup, {
        "backend": "calibration-sqlite-known-destinations-rns-shape", "workload_size": size,
        "rns_loader": "calibration-only", "fixture_mode": "calibration-only",
        "calibration_only": True,
    }


def _prepare_known_destinations_rns(root: Path, size: int, rns, lxmf):
    runtime = _PinnedRNSRuntime(root, rns, lxmf)
    store = rns.Identity.known_destinations_store
    if store is None:
        runtime.close()
        raise RuntimeError("pinned RNS did not initialize its known-destination store")
    holder = {"reader_calls": 0}
    reader_class = store.__class__
    original_load_all = reader_class.load_all

    def counted_load_all(self):
        holder["reader_calls"] += 1
        return original_load_all(self)

    # Identity.load_known_destinations opens a fresh store, so instrument the
    # class method while delegating to the real row decoding and I/O.
    reader_class.load_all = counted_load_all

    def invoke() -> dict[str, Any]:
        rns.Identity.known_destinations = {}
        for index in range(size):
            destination, last_heard, public_key, app_data, _identity = _destination_row(index)
            packet_hash = index.to_bytes(32, "big")
            rns.Identity.remember(packet_hash, destination, public_key, app_data)
            # Identity.remember supplies the admission semantics; pin the
            # fixture timestamp after it has created the production entry.
            rns.Identity.known_destinations[destination][0] = last_heard
        flushed = rns.Identity.flush_known_destinations()
        if flushed != size:
            raise RuntimeError(f"pinned destination flush persisted {flushed} != {size}")
        store.close()
        rns.Identity.known_destinations = {}
        rns.Identity.load_known_destinations()
        known = rns.Identity.known_destinations
        if len(known) != size:
            raise RuntimeError(f"pinned destination count {len(known)} != {size}")
        holder["known"] = known
        return {
            "known": len(known), "persisted": flushed,
            "reader_calls": holder["reader_calls"],
            "backend": "pinned-rns-known-destinations",
            "storage_reader": "RNS.Storage.KnownDestinationsStore.load_all",
            "admission": "RNS.Identity.remember",
            "fixture_mode": "production", "calibration_only": False,
        }

    def cleanup() -> None:
        holder.clear()
        reader_class.load_all = original_load_all
        runtime.close()

    return invoke, cleanup, {
        "backend": "pinned-rns-known-destinations", "workload_size": size,
        "storage_reader": "RNS.Storage.KnownDestinationsStore.load_all",
        "admission": "RNS.Identity.remember",
        "fixture_mode": "production", "calibration_only": False,
    }


def _prepare_known_destinations(root: Path, size: int):
    pinned = _load_pinned_rns()
    if pinned is None:
        return _prepare_known_destinations_calibration(root, size)
    return _prepare_known_destinations_rns(root, size, *pinned)


def _prepare_attachments(root: Path, size: int):
    state = build_user_state(
        "attachment_heavy", root, destinations=0, messages_per_destination=0,
        inline_attachments=0, file_attachments=0,
    )
    identity = state.identity
    namespace = load_bridge_namespace()
    namespace["_set_grdb_store"](str(identity.database))
    connection = namespace["_grdb_conn"]
    if connection is None:
        raise RuntimeError("could not open the synthetic GRDB store")
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute("PRAGMA synchronous=OFF")
    source = identity.directory / "attachment-source.lxmf"
    write_patterned_file(source, size, 120)
    message = synthetic_message(identity, index=size)
    message.packed = None
    message.packed_file_path = str(source)
    message.wire_file = None
    message.packed_size = size
    holder = {"message": message}

    def invoke() -> dict[str, Any]:
        if not namespace["_write_inbound_to_grdb"](message):
            raise RuntimeError("real inbound attachment persistence failed")
        stored = connection.execute(
            "SELECT length(packed_lxmf) FROM messages WHERE message_id = ?",
            (message.hash,),
        ).fetchone()[0]
        sidecar_size = None
        if size > 65_536:
            sidecar = Path(message.packed_file_path)
            sidecar_size = sidecar.stat().st_size
            if sidecar_size != size:
                raise RuntimeError("attachment sidecar size mismatch")
        elif stored != size:
            raise RuntimeError("inline attachment size mismatch")
        return {
            "attachment_size": size,
            "stored_bytes": stored,
            "sidecar_size": sidecar_size,
            "backend": "grdb+wire-sidecar",
        }

    def cleanup() -> None:
        holder.clear()
        connection.close()
        namespace["_grdb_conn"] = None

    return invoke, cleanup, {
        "backend": "grdb+wire-sidecar", "workload_size": size,
        "fixture_mode": "calibration-only", "calibration_only": True,
    }


def _prepare_pending_retries(root: Path, size: int):
    state = build_user_state(
        "attachment_heavy", root, destinations=0, messages_per_destination=0,
        inline_attachments=size, inline_wire_size=128, file_attachments=0,
    )
    identity = state.identity
    namespace = load_bridge_namespace()
    namespace["_set_grdb_store"](str(identity.database))
    connection = namespace["_grdb_conn"]
    if connection is None:
        raise RuntimeError("could not open the synthetic GRDB store")
    connection.execute("PRAGMA journal_mode=MEMORY")
    connection.execute("PRAGMA synchronous=OFF")

    def invoke() -> dict[str, Any]:
        projected = namespace["_retry_pending_ingress"]()
        if projected != size:
            raise RuntimeError(f"retry projected {projected} != {size}")
        remaining = identity.retry_queue.stat().st_size if identity.retry_queue.exists() else 0
        if remaining:
            raise RuntimeError("successfully projected retry records remain queued")
        messages = connection.execute("SELECT count(*) FROM messages").fetchone()[0]
        if messages != size:
            raise RuntimeError(f"retry message count {messages} != {size}")
        return {"projected": projected, "remaining_bytes": remaining, "messages": messages}

    def cleanup() -> None:
        connection.close()
        namespace["_grdb_conn"] = None

    return invoke, cleanup, {
        "backend": "ingress-retry-jsonl+grdb", "workload_size": size,
        "fixture_mode": "calibration-only", "calibration_only": True,
    }


_PREPARE = {
    "pending_messages": _prepare_pending_messages,
    "attachments": _prepare_attachments,
    "known_destinations": _prepare_known_destinations,
    "pending_retries": _prepare_pending_retries,
}


def run_case(workload: str, size: int) -> dict[str, Any]:
    """Run one workload in this interpreter and return its separated metrics."""
    if workload not in _PREPARE:
        raise ValueError(f"unknown workload: {workload}")
    if size not in WORKLOAD_SIZES[workload]:
        raise ValueError(f"unsupported {workload} size: {size}")
    with tempfile.TemporaryDirectory(prefix="columba-memory-scaling-") as directory:
        invoke, cleanup, details = _PREPARE[workload](Path(directory), size)
        meter = SQLiteMemoryMeter()
        started_here = not tracemalloc.is_tracing()
        if started_here:
            tracemalloc.start()
        before = _snapshot(meter)
        try:
            result = invoke()
        finally:
            after = _snapshot(meter)
            cleanup()
            if started_here:
                tracemalloc.stop()
        details.update(result)
        return {
            "workload": workload,
            "size": size,
            "platform": sys.platform,
            "details": details,
            "python": _metric("python_tracemalloc", before["python"], after["python"]),
            "sqlite": _metric(meter.scope, before["sqlite"], after["sqlite"]),
            "process": _metric("process_rss_highwater", before["process"], after["process"]),
            "physical_footprint": _metric(
                "ios_task_vm_phys_footprint", before["physical_footprint"],
                after["physical_footprint"],
            ),
        }


def run_isolated(
    workload: str, size: int, *, timeout: int = 120, require_rns: bool = False,
) -> dict[str, Any]:
    """Run a case in a fresh interpreter and decode its JSON report."""
    env = os.environ.copy()
    if require_rns:
        env["COLUMBA_MEMORY_SCALING_REQUIRE_RNS"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "Tests.static.memory_scaling",
         "--workload", workload, "--size", str(size)],
        cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=False, env=env,
    )
    if result.returncode:
        raise RuntimeError(
            f"{workload}/{size} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"invalid memory report for {workload}/{size}: {result.stdout!r}") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=sorted(WORKLOAD_SIZES))
    parser.add_argument("--size", type=int)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)
    if args.list:
        print(json.dumps(WORKLOAD_SIZES, sort_keys=True))
        return 0
    if args.workload is None or args.size is None:
        parser.error("--workload and --size are required unless --list is used")
    print(json.dumps(run_case(args.workload, args.size), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
