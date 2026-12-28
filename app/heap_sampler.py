"""Bounded sampling of reachable built-in objects without invoking user code."""

from array import array
from collections import deque
import sys
import time


_DEFAULT_MAX_NODES = 2048
_DEFAULT_MAX_REFS = 16384
_DEFAULT_MAX_DEPTH = 16
_DEFAULT_SECONDS = 0.010


def _memory_children(obj):
    """Only exact built-ins: never dispatch user iteration or inspect __dict__."""
    kind = type(obj)
    if kind is dict:
        for key, value in obj.items():
            yield key
            yield value
    elif kind in (list, tuple, set, frozenset, deque):
        yield from obj
    elif kind is memoryview:
        # Count the backing object once, not nbytes again for each sliced view.
        yield obj.obj


def sample(root, *, max_nodes=_DEFAULT_MAX_NODES,
           max_refs=_DEFAULT_MAX_REFS, max_depth=_DEFAULT_MAX_DEPTH,
           seconds=_DEFAULT_SECONDS, deadline=None) -> dict:
    """Sample reachable built-in bytes, not ownership or a process footprint.

    Per-root dedup means categories overlap. Mutable roots are not snapshots.
    The seen set is node-capped; DFS keeps only depth-capped iterators, never a
    list of the contents. Unknown objects (including subclasses) stay opaque.
    """
    end = time.monotonic() + max(0.0, seconds)
    if deadline is not None:
        end = min(end, deadline)
    result = dict(root_bytes=-1, root_len=-1, reachable_bytes=0, visited=0,
                  examined=0, duplicates=0, opaque=0, capped_nodes=0,
                  capped_refs=0, capped_depth=0, deadline=0, mutated=0)
    containers = (dict, list, tuple, set, frozenset, deque, memoryview)
    sized = containers + (bytes, str, bytearray, array, int, bool, float, complex, type(None))
    root_kind = type(root)
    if root_kind in sized:
        result["root_bytes"] = sys.getsizeof(root)
        if root_kind in containers + (bytes, str, bytearray, array):
            try:
                result["root_len"] = len(root)
            except ValueError:  # Released memoryview.
                result["mutated"] = 1
    seen = set()
    stack = [(iter((root,)), 0)]
    while stack:
        if time.monotonic() >= end:
            result["deadline"] = 1
            break
        if result["examined"] >= max_refs:
            result["capped_refs"] = 1
            break
        children, depth = stack[-1]
        try:
            obj = next(children)
        except StopIteration:
            stack.pop()
            continue
        except (RuntimeError, ValueError):
            result["mutated"] = 1
            stack.pop()
            continue
        result["examined"] += 1
        identity = id(obj)
        if identity in seen:
            result["duplicates"] += 1
            continue
        if result["visited"] >= max_nodes:
            result["capped_nodes"] = 1
            break
        seen.add(identity)
        result["visited"] += 1
        kind = type(obj)
        if kind not in sized:
            result["opaque"] += 1
            continue
        result["reachable_bytes"] += sys.getsizeof(obj)
        if kind in containers:
            try:
                nonempty = kind is memoryview or len(obj) > 0
            except ValueError:
                result["mutated"] = 1
                continue
            if nonempty:
                if depth >= max_depth:
                    result["capped_depth"] = 1
                else:
                    stack.append((iter(_memory_children(obj)), depth + 1))
    partial = any(result[key] for key in (
        "capped_nodes", "capped_refs", "capped_depth", "deadline", "mutated"))
    result["status"] = ("partial_opaque" if partial else "opaque") if result["opaque"] else (
        "partial" if partial else "complete")
    return result
