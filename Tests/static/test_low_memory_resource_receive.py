"""Pinned wheel regression: low-memory incoming resource receive must not
stage ciphertext in a companion `.ct` file, and completed segments must release
their streaming state immediately.

The previous implementation wrote every part to a random-access ciphertext
file and then re-read contiguous parts for streaming decryption. That second
payload-sized file-backed surface, combined with the ordered plaintext file,
pushed the iOS Network Extension receive peak to ~47 MB (near its 50 MB jetsam
ceiling) and killed background 10 MB attachment transfers. The fix buffers
out-of-order parts in a bounded in-memory reorder map (at most one receive
window) and feeds contiguous parts directly to TokenStreamDecryptor.

Completed segment Resources remain in LXMRouter tracking until periodic
cleanup. Retaining their BZ2 decompressor state accumulated multi-megabyte
native block buffers per compressed segment, again hitting the jetsam limit
mid-transfer, so assembly and cleanup must drop decryptor/decompressor,
hashmap, hash/proof and received-bitmap state.
"""

import hashlib
import os
import tempfile
import tracemalloc
import unittest
from types import SimpleNamespace
from unittest.mock import patch


class FakePacket:
    PROOF = 0x03
    RESOURCE = 0x01
    RESOURCE_REQ = 0x03
    RESOURCE_PRF = 0x05
    RESOURCE_ICL = 0x06
    RESOURCE_RCL = 0x07
    RESOURCE_ADV = 0x02
    sent = []

    def __init__(self, link, data, packet_type=None, context=None):
        self.link = link
        self.data = data
        self.packet_type = packet_type
        self.context = context
        self.raw = data

    def pack(self):
        pass

    def send(self):
        FakePacket.sent.append(self)


class StubLink:
    def __init__(self, token, Resource, Link):
        self.status = Link.ACTIVE
        self.token = token
        self.incoming_resources = []
        self.outgoing_resources = []
        self.rtt = 1.0
        self.mdu = Resource.SDU
        self.mtu = None
        self.traffic_timeout_factor = 1.0
        self.establishment_cost = 1.0
        self.expected_rate = 0
        self.last_resource_window = Resource.WINDOW
        self.last_resource_eifr = None
        self.callbacks = SimpleNamespace(resource_started=None)

    def get_token(self):
        return self.token

    def encrypt(self, plaintext):
        return self.token.encrypt(plaintext)

    def decrypt(self, ciphertext):
        return self.token.decrypt(ciphertext)

    def get_last_resource_window(self):
        return self.last_resource_window

    def get_last_resource_eifr(self):
        return self.last_resource_eifr

    def has_incoming_resource(self, resource):
        return resource in self.incoming_resources

    def register_incoming_resource(self, resource):
        self.incoming_resources.append(resource)

    def cancel_incoming_resource(self, resource):
        if resource in self.incoming_resources:
            self.incoming_resources.remove(resource)

    def cancel_outgoing_resource(self, resource):
        if resource in self.outgoing_resources:
            self.outgoing_resources.remove(resource)

    def resource_concluded(self, resource):
        pass

    def teardown(self):
        pass


class LowMemoryResourceReceivePinTests(unittest.TestCase):
    def test_low_memory_receive_uses_bounded_reorder_and_no_ciphertext_staging_file(self):
        import RNS
        from RNS.Cryptography.Token import Token
        from RNS.Link import Link
        from RNS.Resource import Resource, ResourceAdvertisement

        # A one-segment transfer: the callback only fires on the final segment,
        # and 1 MiB exceeds several receive windows while exercising the old
        # payload-sized ciphertext staging file.
        payload_size = Resource.MAX_EFFICIENT_SIZE
        payload = os.urandom(payload_size)
        expected_digest = hashlib.sha256(payload).hexdigest()
        token = Token(os.urandom(32))
        link = StubLink(token, Resource, Link)

        with tempfile.TemporaryDirectory(prefix="low-memory-pin-") as directory:
            previous_mode = Resource.LOW_MEMORY_MODE
            previous_resourcepath = getattr(RNS.Reticulum, "resourcepath", None)
            Resource.LOW_MEMORY_MODE = True
            RNS.Reticulum.resourcepath = directory
            FakePacket.sent = []
            received = []

            def callback(resource):
                digest = hashlib.sha256()
                total = 0
                while True:
                    chunk = resource.data.read(4096)
                    if not chunk:
                        break
                    digest.update(chunk)
                    total += len(chunk)
                received.append((total, digest.hexdigest()))

            try:
                with patch.object(RNS, "Packet", FakePacket):
                    outgoing = Resource(payload, link, advertise=False, auto_compress=False)
                advertisement = ResourceAdvertisement(outgoing).pack()
                advertisement_packet = SimpleNamespace(plaintext=advertisement, link=link)
                with patch.object(RNS, "Packet", FakePacket), \
                     patch.object(RNS.Transport, "cache", lambda *args, **kwargs: None), \
                     patch.object(Resource, "watchdog_job", lambda self: None):
                    incoming = Resource.accept(advertisement_packet, callback=callback)

                self.assertIsNotNone(incoming)
                self.assertTrue(incoming.low_memory)
                self.assertIsNone(incoming.parts)
                self.assertFalse(
                    os.path.exists(incoming.storagepath + ".ct"),
                    "low-memory receive must not create a ciphertext staging file",
                )

                incoming.request_next = lambda: None
                # The advertisement only carries the initial hashmap segment;
                # later segments arrive by HMU in a live link. Feed the full
                # outgoing hashmap so every ciphertext part resolves in the test.
                incoming.hashmap_update(0, outgoing.hashmap)
                incoming.outstanding_parts = incoming.total_parts
                # The last received part would normally spawn an assemble
                # thread; keep assembly deterministic and call it directly
                # below inside the tracemalloc window.
                incoming.assembly_lock = True
                order = []
                for start in range(0, len(outgoing.parts), Resource.WINDOW):
                    end = min(start + Resource.WINDOW, len(outgoing.parts))
                    order.extend(reversed(range(start, end)))

                tracemalloc.start()
                baseline = tracemalloc.get_traced_memory()[0]
                try:
                    for idx in order:
                        part = outgoing.parts[idx]
                        incoming.receive_part(SimpleNamespace(data=part.data, raw=part.data))
                        self.assertLessEqual(len(incoming.low_memory_reorder), incoming.window)
                        self.assertFalse(os.path.exists(incoming.storagepath + ".ct"))
                    self.assertFalse(incoming.low_memory_reorder)
                    with patch.object(RNS, "Packet", FakePacket), \
                         patch.object(RNS.Transport, "cache", lambda *args, **kwargs: None):
                        incoming.assemble()
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()

                self.assertEqual(incoming.status, Resource.COMPLETE)
                self.assertEqual(received, [(payload_size, expected_digest)])
                self.assertFalse(os.path.exists(incoming.storagepath + ".ct"))
                self.assertFalse(os.path.exists(incoming.storagepath))
                self.assertIsNone(incoming.low_memory_decomp)
                self.assertIsNone(incoming.low_memory_decryptor)
                self.assertIsNone(incoming.low_memory_hashmap)
                self.assertIsNone(incoming.low_memory_received)
                self.assertIsNone(incoming.low_memory_hash)
                self.assertIsNone(incoming.low_memory_proof)
                self.assertLess(
                    peak - baseline,
                    1_048_576,
                    "low-memory receive must not materialize the packed payload",
                )
            finally:
                Resource.LOW_MEMORY_MODE = previous_mode
                if previous_resourcepath is None:
                    delattr(RNS.Reticulum, "resourcepath")
                else:
                    RNS.Reticulum.resourcepath = previous_resourcepath

    def test_low_memory_compressed_intermediate_segment_releases_streaming_state(self):
        import RNS
        from RNS.Cryptography.Token import Token
        from RNS.Link import Link
        from RNS.Resource import Resource, ResourceAdvertisement

        segment_payload = b"compressible segment payload " * 40000
        token = Token(os.urandom(32))
        link = StubLink(token, Resource, Link)

        with tempfile.TemporaryDirectory(prefix="low-memory-pin-") as directory:
            previous_mode = Resource.LOW_MEMORY_MODE
            previous_resourcepath = getattr(RNS.Reticulum, "resourcepath", None)
            Resource.LOW_MEMORY_MODE = True
            RNS.Reticulum.resourcepath = directory
            FakePacket.sent = []
            outgoing = None
            try:
                with patch.object(RNS, "Packet", FakePacket):
                    outgoing = Resource(segment_payload, link, advertise=False, auto_compress=True)
                self.assertTrue(outgoing.compressed)
                advertisement = ResourceAdvertisement(outgoing).pack()
                advertisement_packet = SimpleNamespace(plaintext=advertisement, link=link)
                with patch.object(RNS, "Packet", FakePacket), \
                     patch.object(RNS.Transport, "cache", lambda *args, **kwargs: None), \
                     patch.object(Resource, "watchdog_job", lambda self: None):
                    incoming = Resource.accept(advertisement_packet, callback=None)
                self.assertIsNotNone(incoming)
                self.assertTrue(incoming.low_memory)
                self.assertIsNotNone(incoming.low_memory_decomp)
                self.assertEqual(incoming.segment_index, 1)
                self.assertEqual(incoming.total_segments, 2)

                incoming.request_next = lambda: None
                incoming.hashmap_update(0, outgoing.hashmap)
                incoming.outstanding_parts = incoming.total_parts
                incoming.assembly_lock = True
                for idx in reversed(range(len(outgoing.parts))):
                    part = outgoing.parts[idx]
                    incoming.receive_part(SimpleNamespace(data=part.data, raw=part.data))
                with patch.object(RNS, "Packet", FakePacket), \
                     patch.object(RNS.Transport, "cache", lambda *args, **kwargs: None):
                    incoming.assemble()

                self.assertEqual(incoming.status, Resource.COMPLETE)
                self.assertTrue(os.path.isfile(incoming.storagepath))
                self.assertIsNone(incoming.low_memory_decomp)
                self.assertIsNone(incoming.low_memory_decryptor)
                self.assertIsNone(incoming.low_memory_hashmap)
                self.assertIsNone(incoming.low_memory_received)
                self.assertIsNone(incoming.low_memory_hash)
                self.assertIsNone(incoming.low_memory_proof)
            finally:
                input_file = getattr(outgoing, "input_file", None)
                if input_file is not None:
                    try: input_file.close()
                    except Exception: pass
                Resource.LOW_MEMORY_MODE = previous_mode
                if previous_resourcepath is None:
                    delattr(RNS.Reticulum, "resourcepath")
                else:
                    RNS.Reticulum.resourcepath = previous_resourcepath


if __name__ == "__main__":
    unittest.main()
