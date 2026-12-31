"""Exercise the real file-backed send path with the pinned transport packages."""
import ast
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from Tests.static.bridge_test_support import load_bridge

APP = Path(__file__).resolve().parents[2] / "app"


class OutboxWireTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(APP), *sys.path]):
            import outbox_wire
        self.w = outbox_wire
        rns = self.w.RNS
        self.source = rns.Destination(rns.Identity(), rns.Destination.OUT, rns.Destination.SINGLE,
                                      "lxmf", "delivery")
        self.target = rns.Destination(rns.Identity(), rns.Destination.OUT, rns.Destination.SINGLE,
                                      "lxmf", "delivery")
        self.queue = tempfile.TemporaryFile()
        self.addCleanup(self.queue.close)
        ratchet = patch.object(rns.Identity, "get_ratchet", return_value=None)
        ratchet.start()
        self.addCleanup(ratchet.stop)

    def frame(self, size, content, method="direct", ascii_only=True):
        self.fields = {5: [["file.bin", bytes(range(256)) * (size // 256)]]}
        data = base64.b64encode(self.w.mp.packb(self.fields)).decode()
        record = dict(fieldsData=data, destHashHex=self.target.hash.hex(), content=content,
                      sendId="abc", method=method, createdAt=1.0)
        wire = json.dumps(record, ensure_ascii=ascii_only).replace("/", "\\/").encode()
        self.queue.seek(0)
        self.queue.write(b"prefix!" + wire + b"next")
        self.queue.flush()
        return self.queue.fileno(), 7, len(wire)

    def live_send_namespace(self, router):
        w = self.w
        ns = dict(_state=dict(started=True, router=router, destination=self.source,
                             identity=self.source.identity),
                  _lock=threading.RLock(), RNS=w.RNS, LXMF=w.LXMF,
                  threading=threading, Any=object, copy=copy, os=os,
                  _runtime_teardown_requested=threading.Event(),
                  _put=lambda kind, **payload: None)
        tree = ast.parse((APP / "rns_bridge.py").read_text())
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name in ("send_fields_file", "send_opportunistic",
                                "send_outbox_frame", "outbox_header",
                                "_current_identity_hash_hex")]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "rns_bridge.py", "exec"), ns)
        return ns

    def test_large_replay_matches_stock_direct_and_propagated(self):
        content = 'multibyte 你好 😀 \\"/\n' * 5000
        args = self.frame(8 * 1024 * 1024, content)
        w = self.w
        lx = w.LXMF.LXMessage
        body = w.Body()
        tracemalloc.start()
        try:
            self.assertEqual(w.read_frame(*args)["sendId"], "abc")
            w.read_frame(*args, body=body)
            msg = w.FileMessage(self.target, self.source, body, lx.OPPORTUNISTIC)
            msg.pack()
            self.assertEqual(msg.method, lx.DIRECT)
            self.assertEqual(msg.representation, lx.RESOURCE)
            msg.packed = None
            msg.desired_method = lx.PROPAGATED
            msg.pack()
            transient = msg.transient_id
            msg.packed = None
            msg.propagation_stamp = bytes(32)
            msg.pack()
            self.assertEqual(msg.transient_id, transient)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 2 * 1024 * 1024)
        ordinary = lx(self.target, self.source, content, fields=self.fields, desired_method=lx.DIRECT)
        ordinary.timestamp = msg.timestamp
        ordinary.pack()
        self.assertEqual(msg.hash, ordinary.hash)
        self.assertEqual(b"".join(w._chunks(msg.packed)), ordinary.packed)
        envelope = w.mp.unpackb(b"".join(w._chunks(msg.propagation_packed)))[1][0]
        self.assertEqual(envelope[-32:], msg.propagation_stamp)
        self.assertEqual(hashlib.sha256(envelope[:-32]).digest(), transient)
        self.assertEqual(envelope[:16], self.target.hash)
        self.assertEqual(self.target.identity.decrypt(envelope[16:-32]), ordinary.packed[16:])

    def test_live_fields_file_streams_large_attachment(self):
        w = self.w
        fields = {5: [["file.bin", bytes(range(256)) * (8 * 1024 * 1024 // 256)]]}
        packed = w.mp.packb(fields)
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        source.write(packed)
        source.flush()
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        tracemalloc.start()
        try:
            with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
                result = ns["send_fields_file"](
                    source.fileno(), 0, len(packed), self.target.hash.hex(),
                    "live", method="direct")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertTrue(result["ok"], result)
        self.assertLess(peak, 2 * 1024 * 1024)
        msg = router.pending_outbound[0]
        self.assertIsInstance(msg, w.FileMessage)
        ordinary = w.LXMF.LXMessage(self.target, self.source, "live", fields=fields,
                                    desired_method=w.LXMF.LXMessage.DIRECT)
        ordinary.timestamp = msg.timestamp
        ordinary.pack()
        self.assertEqual(msg.hash, ordinary.hash)
        self.assertEqual(msg.packed_size, len(ordinary.packed))
        for offset in range(0, len(ordinary.packed), w._CHUNK):
            end = min(offset + w._CHUNK, len(ordinary.packed))
            self.assertEqual(os.pread(msg.packed.fileno(), end - offset, offset),
                             ordinary.packed[offset:end])

    def test_live_fields_file_small_attachment_uses_stock_message(self):
        w = self.w
        fields = {5: [["file.bin", b"small attachment"]]}
        packed = w.mp.packb(fields)
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        source.write(packed)
        source.flush()
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            result = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(),
                "live", method="direct")
        self.assertTrue(result["ok"], result)
        msg = router.pending_outbound[0]
        self.assertNotIsInstance(msg, w.FileMessage)
        ordinary = w.LXMF.LXMessage(self.target, self.source, "live", fields=fields,
                                    desired_method=w.LXMF.LXMessage.DIRECT)
        ordinary.timestamp = msg.timestamp
        ordinary.pack()
        self.assertEqual(msg.hash, ordinary.hash)
        self.assertEqual(msg.packed, ordinary.packed)

    def test_live_fields_file_streams_beyond_legacy_data_cap(self):
        w = self.w
        size = 16 * 1024 * 1024 + 1
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        # A valid MessagePack bin value: header + zero payload.
        source.write(b"\xc6" + (size - 5).to_bytes(4, "big"))
        source.truncate(size)
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})
        ns = self.live_send_namespace(router)
        copied = []

        def send_fields(_dest, _content, **kwargs):
            body = kwargs["body"]
            self.addCleanup(body.content.close)
            self.addCleanup(body.fields.close)
            remaining = size
            offset = 0
            while remaining:
                chunk = os.pread(body.fields.fileno(), min(w._CHUNK, remaining), offset)
                self.assertTrue(chunk)
                if offset == 0:
                    self.assertEqual(chunk[:5], b"\xc6" + (size - 5).to_bytes(4, "big"))
                    self.assertEqual(chunk[5:], bytes(len(chunk) - 5))
                else:
                    self.assertEqual(chunk, bytes(len(chunk)))
                copied.append(len(chunk))
                remaining -= len(chunk)
                offset += len(chunk)
            return {"ok": True}

        ns["send_opportunistic"] = send_fields
        result = ns["send_fields_file"](
            source.fileno(), 0, size, self.target.hash.hex(), "live")
        self.assertTrue(result["ok"], result)
        self.assertEqual(sum(copied), size)
        self.assertTrue(all(0 < count <= w._CHUNK for count in copied))

    def test_live_fields_file_rejects_truncated_and_invalid_input(self):
        w = self.w
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})
        router.handle_outbound = lambda msg: router.pending_outbound.append(msg)
        ns = self.live_send_namespace(router)
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        truncated = ns["send_fields_file"](
            source.fileno(), 0, 1, self.target.hash.hex(), "live")
        self.assertFalse(truncated["ok"])
        self.assertEqual(truncated["reason"], "fields-unreadable")
        invalid_source = tempfile.TemporaryFile()
        self.addCleanup(invalid_source.close)
        invalid_source.write(b"\xc1")
        invalid_source.flush()
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            invalid = ns["send_fields_file"](
                invalid_source.fileno(), 0, 1, self.target.hash.hex(), "live")
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["reason"], "invalid-fields")
        large_invalid_source = tempfile.TemporaryFile()
        self.addCleanup(large_invalid_source.close)
        large_invalid_source.write(b"\xc1" + b"\0" * w.LIVE_INLINE_FIELDS_MAX_BYTES)
        large_invalid_source.flush()
        large_invalid = ns["send_fields_file"](
            large_invalid_source.fileno(), 0, w.LIVE_INLINE_FIELDS_MAX_BYTES + 1,
            self.target.hash.hex(), "live")
        self.assertFalse(large_invalid["ok"])
        self.assertEqual(large_invalid["reason"], "invalid-fields")
        self.assertEqual([], router.pending_outbound)

    def test_send_opportunistic_rejects_identity_switch(self):
        w = self.w
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        other = w.RNS.Identity()
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            matched = ns["send_opportunistic"](
                self.target.hash.hex(), "live", method="direct",
                expected_source_identity_hash_hex=self.source.identity.hash.hex())
            self.assertTrue(matched["ok"], matched)
            self.assertEqual(len(router.pending_outbound), 1)
            switched = ns["send_opportunistic"](
                self.target.hash.hex(), "live", method="direct",
                expected_source_identity_hash_hex=other.hash.hex())
            self.assertEqual(switched, {"ok": False, "reason": "identity-mismatch"})
            self.assertEqual(len(router.pending_outbound), 1,
                             "identity switch must not dispatch through the new identity")

    def test_send_opportunistic_holds_after_identity_switch_between_admission_and_dispatch(self):
        w = self.w
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        expected = self.source.identity.hash.hex()
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            admitted = ns["send_opportunistic"](
                self.target.hash.hex(), "live", method="direct",
                expected_source_identity_hash_hex=expected)
            self.assertTrue(admitted["ok"], admitted)
            # Stop/restart as a different identity before the next dispatch.
            ns["_state"]["identity"] = w.RNS.Identity()
            held = ns["send_opportunistic"](
                self.target.hash.hex(), "live", method="direct",
                expected_source_identity_hash_hex=expected)
            self.assertEqual(held, {"ok": False, "reason": "identity-mismatch"})
            self.assertEqual(len(router.pending_outbound), 1,
                             "entry admitted for A must not be transmitted as B")
            # Restoring A lets the held entry dispatch exactly once more.
            ns["_state"]["identity"] = self.source.identity
            restored = ns["send_opportunistic"](
                self.target.hash.hex(), "live", method="direct",
                expected_source_identity_hash_hex=expected)
            self.assertTrue(restored["ok"], restored)
            self.assertEqual(len(router.pending_outbound), 2)

    def test_send_fields_file_rejects_identity_switch(self):
        w = self.w
        fields = {5: [["file.bin", b"small attachment"]]}
        packed = w.mp.packb(fields)
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        source.write(packed)
        source.flush()
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        other = w.RNS.Identity()
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            switched = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(),
                "live", method="direct",
                expected_source_identity_hash_hex=other.hash.hex())
            self.assertEqual(switched, {"ok": False, "reason": "identity-mismatch"})
            self.assertEqual([], router.pending_outbound)
            matched = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(),
                "live", method="direct",
                expected_source_identity_hash_hex=self.source.identity.hash.hex())
            self.assertTrue(matched["ok"], matched)
            self.assertEqual(len(router.pending_outbound), 1)

    def test_send_outbox_frame_rejects_identity_switch(self):
        w = self.w
        packed = w.mp.packb({5: [["file.bin", b"small attachment"]]})
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").write_bytes(packed)
            wire = self._staged_record(packed)
            router, ns = self._router_namespace()
            other = w.RNS.Identity()
            with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
                switched = ns["send_outbox_frame"](
                    self.queue.fileno(), 0, len(wire), staging_dir=staging,
                    expected_source_identity_hash_hex=other.hash.hex())
                self.assertEqual(switched, {"ok": False, "reason": "identity-mismatch"})
                self.assertEqual([], router.pending_outbound)
                matched = ns["send_outbox_frame"](
                    self.queue.fileno(), 0, len(wire), staging_dir=staging,
                    expected_source_identity_hash_hex=self.source.identity.hash.hex())
                self.assertTrue(matched["ok"], matched)
                self.assertEqual(len(router.pending_outbound), 1)
    def test_staged_outbox_replay_streams_fields_without_base64(self):
        w = self.w
        size = 2 * 1024 * 1024 + 31
        fields = {5: [["large.bin", bytes(range(256)) * (size // 256)]]}
        packed = w.mp.packb(fields)
        with tempfile.TemporaryDirectory() as staging:
            path = Path(staging) / "canonical.fields"
            path.write_bytes(packed)
            record = dict(
                destHashHex=self.target.hash.hex(), content="durable 你好",
                method="direct", sendId="staged-send", createdAt=1.0,
                stagedFile=dict(fileName=path.name, offset=0, length=len(packed)),
            )
            wire = json.dumps(record, ensure_ascii=False).encode()
            self.queue.seek(0)
            self.queue.write(wire)
            self.queue.flush()
            router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

            def enqueue(msg):
                msg.pack()
                router.pending_outbound.append(msg)

            router.handle_outbound = enqueue
            ns = self.live_send_namespace(router)
            tracemalloc.start()
            try:
                with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
                    result = ns["send_outbox_frame"](
                        self.queue.fileno(), 0, len(wire), staging_dir=staging)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["staged_file"]["fileName"], path.name)
            self.assertLess(peak, 2 * 1024 * 1024)
            self.assertEqual(len(router.pending_outbound), 1)
            with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
                busy = ns["send_outbox_frame"](
                    self.queue.fileno(), 0, len(wire), staging_dir=staging)
            self.assertEqual(busy, {"ok": False, "reason": "resource-busy"})
            self.assertEqual(len(router.pending_outbound), 1)
            msg = router.pending_outbound[0]
            self.assertIsInstance(msg, w.FileMessage)
            self.assertEqual(b"".join(w._chunks(msg.body.fields)), packed)
            self.assertEqual(b"".join(w._chunks(msg.body.content)), "durable 你好".encode())
            msg.body.content.close()
            msg.body.fields.close()
            if msg.packed is not None:
                msg.packed.close()

    def _staged_record(self, packed, content="staged", method="opportunistic", send_id="staged-1"):
        record = dict(
            destHashHex=self.target.hash.hex(), content=content,
            method=method, sendId=send_id, createdAt=1.0,
            stagedFile=dict(fileName="canonical.fields", offset=0, length=len(packed)),
        )
        wire = json.dumps(record, ensure_ascii=False).encode()
        self.queue.seek(0)
        self.queue.write(wire)
        self.queue.flush()
        return wire

    def _router_namespace(self):
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        return router, self.live_send_namespace(router)

    def test_staged_replay_rejects_invalid_small_fields(self):
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").write_bytes(b"\xc1")
            wire = self._staged_record(b"\xc1")
            _, ns = self._router_namespace()
            result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire), staging_dir=staging)
            self.assertTrue(result.get("unreadable"), result)

    def test_staged_replay_rejects_invalid_large_fields(self):
        packed = b"\xc1" + b"\0" * (65537 - 1)
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").write_bytes(packed)
            wire = self._staged_record(packed)
            _, ns = self._router_namespace()
            result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire), staging_dir=staging)
            self.assertTrue(result.get("unreadable"), result)

    def test_staged_replay_small_fields_uses_stock_message(self):
        fields = {5: [["file.bin", b"small attachment"]]}
        packed = self.w.mp.packb(fields)
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").write_bytes(packed)
            wire = self._staged_record(packed, method="opportunistic")
            router, ns = self._router_namespace()
            with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
                result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire), staging_dir=staging)
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(router.pending_outbound), 1)
            msg = router.pending_outbound[0]
            self.assertNotIsInstance(msg, self.w.FileMessage)
            self.assertEqual(msg.method, self.w.LXMF.LXMessage.OPPORTUNISTIC)

    def test_staged_replay_small_fields_large_content_uses_file_message(self):
        fields = {5: [["file.bin", b"small attachment"]]}
        packed = self.w.mp.packb(fields)
        content = "x" * (2 * 1024 * 1024 + 31)
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").write_bytes(packed)
            wire = self._staged_record(packed, content=content, method="direct")
            router, ns = self._router_namespace()
            tracemalloc.start()
            try:
                with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
                    result = ns["send_outbox_frame"](
                        self.queue.fileno(), 0, len(wire), staging_dir=staging)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertTrue(result["ok"], result)
            self.assertLess(peak, 2 * 1024 * 1024)
            self.assertEqual(len(router.pending_outbound), 1)
            msg = router.pending_outbound[0]
            self.assertIsInstance(msg, self.w.FileMessage)
            self.assertEqual(b"".join(self.w._chunks(msg.body.fields)), packed)
            self.assertEqual(b"".join(self.w._chunks(msg.body.content)), content.encode())
            msg.body.content.close()
            msg.body.fields.close()
            if msg.packed is not None:
                msg.packed.close()

    def test_staged_replay_transient_open_error_is_retryable(self):
        # A directory at the staged path makes pread fail with OSError: the
        # entry must be retryable, not unreadable (which would drop it).
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, "canonical.fields").mkdir()
            wire = self._staged_record(b"\xc1")
            _, ns = self._router_namespace()
            result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire), staging_dir=staging)
            self.assertFalse(result.get("ok"), result)
            self.assertNotIn("unreadable", result)

    def test_legacy_replay_rejects_invalid_fields(self):
        record = dict(fieldsData=base64.b64encode(b"\xc1").decode(),
                      destHashHex=self.target.hash.hex(), content="legacy",
                      sendId="legacy-1", method="opportunistic", createdAt=1.0)
        wire = json.dumps(record).encode()
        self.queue.seek(0)
        self.queue.write(wire)
        self.queue.flush()
        _, ns = self._router_namespace()
        result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire))
        self.assertTrue(result.get("unreadable"), result)

    def test_legacy_replay_small_fields_uses_stock_message(self):
        fields = {5: [["file.bin", b"small attachment"]]}
        record = dict(fieldsData=base64.b64encode(self.w.mp.packb(fields)).decode(),
                      destHashHex=self.target.hash.hex(), content="legacy",
                      sendId="legacy-2", method="opportunistic", createdAt=1.0)
        wire = json.dumps(record).encode()
        self.queue.seek(0)
        self.queue.write(wire)
        self.queue.flush()
        router, ns = self._router_namespace()
        with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
            result = ns["send_outbox_frame"](self.queue.fileno(), 0, len(wire))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(router.pending_outbound), 1)
        self.assertNotIsInstance(router.pending_outbound[0], self.w.FileMessage)

    def test_validate_msgpack_file_rejects_trailing_bytes(self):
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        source.write(self.w.mp.packb({}) + b"\x00")
        source.flush()
        with self.assertRaises(ValueError):
            self.w.validate_msgpack_file(source.fileno(), 0, 2)

    def test_padded_base64_ends_exactly_at_chunk_boundary(self):
        for padding in (1, 2):
            fields = bytes(49152 - padding)
            wire = json.dumps(dict(fieldsData=base64.b64encode(fields).decode(),
                                   destHashHex="00", method="direct", content="")).encode()
            self.queue.seek(0)
            self.queue.write(wire)
            self.queue.flush()
            body = self.w.Body()
            self.addCleanup(body.content.close)
            self.addCleanup(body.fields.close)
            self.w.read_frame(self.queue.fileno(), 0, len(wire), body)
            self.assertEqual(b"".join(self.w._chunks(body.fields)), fields)

    def test_unescaped_unicode_and_body_boundaries(self):
        for text in ["😀", "中", "\\", '"', "\n", "\0", "𐐷"]:
            for pad in range(12):
                content = "a" * (65530 + pad) + text * 20
                args = self.frame(256, content, ascii_only=False)
                body = self.w.Body()
                self.w.read_frame(*args, body=body)
                self.assertEqual(b"".join(self.w._chunks(body.content)), content.encode())
                self.assertEqual(b"".join(self.w._chunks(body.fields)), self.w.mp.packb(self.fields))
                body.content.close()
                body.fields.close()

    def test_bridge_replays_after_compaction_and_applies_backpressure(self):
        w = self.w
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = dict(_state=dict(started=True, router=router, destination=self.source),
                  _lock=threading.RLock(), RNS=w.RNS, LXMF=w.LXMF, threading=threading, Any=object)
        ns = load_bridge(ns)
        args = self.frame(2 * 1024 * 1024, "text")
        self.assertEqual(ns["outbox_header"](*args), {"send_id": "abc"})
        with patch.object(w.RNS.Identity, "recall", return_value=self.target.identity):
            self.assertTrue(ns["send_outbox_frame"](*args)["ok"])
            self.assertFalse(ns["send_outbox_frame"](*args)["ok"])
        self.queue.close()
        msg = router.pending_outbound[0]
        msg.stamp = b"t" * 32
        msg.defer_stamp = False
        msg.stamp_cost = 1
        msg.packed = None
        msg.pack(payload_updated=True)
        link = SimpleNamespace(type=w.RNS.Destination.LINK, status=w.RNS.Link.ACTIVE,
                               mtu=500, traffic_timeout_factor=4, rtt=0.1, hash=bytes(16),
                               encrypt=self.target.identity.encrypt)
        msg._LXMessage__delivery_destination = link
        segment = w.RNS.Resource.MAX_EFFICIENT_SIZE
        with patch.object(w.RNS.Resource, "advertise"):
            first = msg._LXMessage__as_resource()
            reader = first.input_file
            self.addCleanup(reader.close)
            self.assertEqual(first.total_size, msg.packed_size)
            self.assertEqual(first.total_segments, 3)
            second = w.RNS.Resource(reader, link, segment_index=2, auto_compress=False)
            for i, resource in enumerate((first, second)):
                expected = os.pread(msg.packed.fileno(), segment, i * segment)
                self.assertEqual(resource.hash, hashlib.sha256(expected + resource.random_hash).digest())
        self.assertEqual(w.mp.unpackb(b"".join(w._chunks(msg.packed, 96)))[-1], msg.stamp)

    def _stress_router(self, pending):
        router = SimpleNamespace(pending_outbound=list(pending),
                                 pending_deferred_stamps={})
        router.handle_outbound = lambda msg: router.pending_outbound.append(msg)
        return router

    def _large_fields_source(self):
        fields = {5: [["file.bin", bytes(range(256)) * 512]]}
        packed = self.w.mp.packb(fields)
        source = tempfile.TemporaryFile()
        self.addCleanup(source.close)
        source.write(packed)
        source.flush()
        return source, packed

    def test_live_file_backed_send_respects_resource_backpressure(self):
        # Live sends share the replay file-backed bound: the first
        # file-backed pending message is admitted, the next live
        # attachment returns resource-busy instead of retaining
        # unbounded file-backed router work.
        source, packed = self._large_fields_source()
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
            first = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(), "live-1")
            self.assertTrue(first["ok"], first)
            self.assertEqual(len(router.pending_outbound), 1)
            busy = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(), "live-2")
            self.assertEqual(busy, {"ok": False, "reason": "resource-busy"})
            self.assertEqual(len(router.pending_outbound), 1)
            # A small (non-file-backed) live send is not blocked by the
            # file-backed bound.
            small_fields = {5: [["file.bin", b"small attachment"]]}
            small_packed = self.w.mp.packb(small_fields)
            small_source = tempfile.TemporaryFile()
            self.addCleanup(small_source.close)
            small_source.write(small_packed)
            small_source.flush()
            small = ns["send_fields_file"](
                small_source.fileno(), 0, len(small_packed),
                self.target.hash.hex(), "live-small")
            self.assertTrue(small["ok"], small)
            self.assertEqual(len(router.pending_outbound), 2)
        msg = router.pending_outbound[0]
        if isinstance(msg, self.w.FileMessage):
            msg.body.content.close()
            msg.body.fields.close()
            if msg.packed is not None:
                msg.packed.close()

    def test_busy_live_send_replays_exactly_once_after_drain(self):
        # A live attachment rejected as resource-busy stays durable:
        # once the pending file-backed message drains, replaying the
        # staged record admits it exactly once.
        source, packed = self._large_fields_source()
        router = SimpleNamespace(pending_outbound=[], pending_deferred_stamps={})

        def enqueue(msg):
            msg.pack()
            router.pending_outbound.append(msg)

        router.handle_outbound = enqueue
        ns = self.live_send_namespace(router)
        with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
            self.assertTrue(ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(), "live-1")["ok"])
            busy = ns["send_fields_file"](
                source.fileno(), 0, len(packed), self.target.hash.hex(), "live-2")
            self.assertEqual(busy, {"ok": False, "reason": "resource-busy"})
            router.pending_outbound.pop(0)
            with tempfile.TemporaryDirectory() as staging:
                Path(staging, "canonical.fields").write_bytes(packed)
                wire = self._staged_record(packed, content="live-2", send_id="live-2")
                replayed = ns["send_outbox_frame"](
                    self.queue.fileno(), 0, len(wire), staging_dir=staging)
                self.assertTrue(replayed["ok"], replayed)
                self.assertEqual(len(router.pending_outbound), 1)
                duplicate = ns["send_outbox_frame"](
                    self.queue.fileno(), 0, len(wire), staging_dir=staging)
                self.assertEqual(duplicate, {"ok": False, "reason": "resource-busy"})
                self.assertEqual(len(router.pending_outbound), 1)
        msg = router.pending_outbound[0]
        if isinstance(msg, self.w.FileMessage):
            msg.body.content.close()
            msg.body.fields.close()
            if msg.packed is not None:
                msg.packed.close()

    def test_concurrent_file_backed_replay_respects_resource_backpressure(self):
        # A body-bearing pending message makes every concurrent file-backed
        # replay return resource-busy instead of enqueueing unbounded work.
        router = self._stress_router([SimpleNamespace(body=object())])
        ns = self.live_send_namespace(router)
        results = []
        lock = threading.Lock()

        def attempt():
            result = ns["send_opportunistic"](
                self.target.hash.hex(), "burst", replay=True, body=SimpleNamespace())
            with lock:
                results.append(result)

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 8)
        self.assertTrue(all(r.get("reason") == "resource-busy" for r in results), results)
        self.assertEqual(len(router.pending_outbound), 1)

    def test_burst_replay_bounded_by_router_pending_and_drains_exactly_once(self):
        # Seven pending: one replay is admitted (the 8th), the next is
        # router-busy; draining one admits exactly one more, no duplicates.
        router = self._stress_router([SimpleNamespace() for _ in range(7)])
        ns = self.live_send_namespace(router)
        with patch.object(self.w.RNS.Identity, "recall", return_value=self.target.identity):
            first = ns["send_opportunistic"](self.target.hash.hex(), "burst-1", replay=True)
            self.assertTrue(first["ok"], first)
            self.assertEqual(len(router.pending_outbound), 8)
            busy = ns["send_opportunistic"](self.target.hash.hex(), "burst-2", replay=True)
            self.assertEqual(busy.get("reason"), "router-busy")
            self.assertEqual(len(router.pending_outbound), 8)
            router.pending_outbound.pop(0)
            admitted = ns["send_opportunistic"](self.target.hash.hex(), "burst-2", replay=True)
            self.assertTrue(admitted["ok"], admitted)
            self.assertEqual(len(router.pending_outbound), 8)
