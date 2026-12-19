"""Pinned wheel regression: RNS streaming Ed25519 verification and LXMF
metadata-only unpack of a multi-megabyte attachment.

The pins must ship RNS.Identity.validate_streaming() and the packaged
RNS.Internals.ed25519_stream module, and LXMF's large light-path unpack must
verify the signature from chunks without materialising the packed wire.
"""

import mmap
import tempfile
import tracemalloc
import unittest
from pathlib import Path


class StreamingValidationPinTests(unittest.TestCase):
    def test_streaming_ed25519_accepts_valid_and_rejects_invalid_2mb_signature(self):
        import RNS
        from RNS.Internals.ed25519_stream import verify_streamed

        identity = RNS.Identity()
        payload = b"\x5a" * (2 * 1024 * 1024)
        signature = identity.sign(payload)
        chunks = [
            memoryview(payload)[offset:offset + 262_144]
            for offset in range(0, len(payload), 262_144)
        ]
        self.assertTrue(identity.validate_streaming(signature, chunks))
        self.assertTrue(verify_streamed(identity.sig_pub_bytes, signature, chunks))

        invalid = signature[:-1] + bytes([signature[-1] ^ 0x01])
        self.assertFalse(identity.validate_streaming(invalid, chunks))
        self.assertFalse(verify_streamed(identity.sig_pub_bytes, invalid, chunks))

    def test_large_metadata_only_unpack_streams_validation_below_memory_bound(self):
        import RNS
        import LXMF

        source_identity = RNS.Identity()
        source = RNS.Destination(
            source_identity, RNS.Destination.OUT, RNS.Destination.SINGLE,
            "lxmf", "delivery",
        )
        destination_identity = RNS.Identity()
        destination = RNS.Destination(
            destination_identity, RNS.Destination.OUT, RNS.Destination.SINGLE,
            "lxmf", "delivery",
        )
        RNS.Identity.remember(
            bytes(32), source.hash, source_identity.get_public_key(), None
        )
        RNS.Identity.remember(
            bytes(32), destination.hash, destination_identity.get_public_key(), None
        )

        attachment = b"\x00" * (2 * 1024 * 1024)
        message = LXMF.LXMessage(
            destination,
            source,
            "body text",
            "streaming pin",
            fields={LXMF.FIELD_FILE_ATTACHMENTS: [["attachment.bin", attachment]]},
        )
        message.pack()

        with tempfile.TemporaryDirectory(prefix="streaming-pin-") as directory:
            packed_path = Path(directory) / "message.packed"
            packed_path.write_bytes(message.packed)
            with open(packed_path, "rb") as fh:
                mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
                try:
                    tracemalloc.start()
                    baseline = tracemalloc.get_traced_memory()[0]
                    try:
                        unpacked = LXMF.LXMessage.unpack_from_bytes(
                            mapping,
                            metadata_only=True,
                            packed_file_path=str(packed_path),
                        )
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()

                    self.assertTrue(unpacked.signature_validated)
                    self.assertEqual(
                        b"",
                        unpacked.fields[LXMF.FIELD_FILE_ATTACHMENTS][0][1],
                        "the oversized attachment payload must be skipped by the light scan",
                    )
                    self.assertIs(mapping, unpacked.packed)
                    self.assertLess(
                        peak - baseline,
                        1_572_864,
                        "metadata-only unpack must not materialise the 2 MB payload",
                    )
                finally:
                    mapping.close()


if __name__ == "__main__":
    unittest.main()
