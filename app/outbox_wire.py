"""File-backed LXMF resource messages for the shared node's durable outbox.

The queue contains Swift JSONEncoder records. Keep the original queue file
immutable until Swift commits the replay. Temporary files are anonymous and
owned by the message, including while LXMF waits for a path or deferred stamp.
"""
import base64
import codecs
import hashlib
import hmac
import json
import mmap
import os
import re
import tempfile
import time

import LXMF
import RNS
from RNS.vendor import umsgpack as mp

_CHUNK = 64 * 1024
# Small live messages retain LXMF's ordinary packet representation. Larger
# field maps use FileMessage and its disk-backed resource representation.
LIVE_INLINE_FIELDS_MAX_BYTES = 64 * 1024
_BODY = re.compile(rb'[,{]\s*"(content|fieldsData)"\s*:\s*"')


def _string_chunks(read, start):
    """Yield whole JSON string fragments, leaving escapes and UTF-8 intact."""
    while True:
        buf = read(start)
        if not buf:
            raise ValueError("truncated outbox string")
        # Skip escaped quotes, including Swift's escaped base64 slashes.
        end = 0
        while True:
            quote = buf.find(b'"', end)
            if quote < 0:
                break
            pos = quote
            while pos and buf[pos-1] == 92:
                pos -= 1
            if (quote - pos) % 2 == 0:
                yield buf[:quote], start + quote
                return
            end = quote + 1

        # Do not split a code point, escape, or surrogate pair. An escaped
        # backslash immediately before a cut must stay with its partner.
        cut = len(buf)
        if buf[-1] >= 128:
            cut -= 1
            while cut and buf[cut] & 0xc0 == 0x80:
                cut -= 1
        p = cut
        while p and buf[p-1] == 92:
            p -= 1
        if (cut - p) % 2:
            cut -= 1
        # JSONEncoder emits UTF-8, plus \uXXXX for control characters.
        for _ in range(2):
            p = buf.rfind(b'\\u', max(0, cut - 6), cut)
            if p < 0:
                break
            q = p
            while q and buf[q-1] == 92:
                q -= 1
            if (p - q) % 2:
                break
            if cut - p == 6 and not 0xd800 <= int(buf[p+2:cut], 16) <= 0xdbff:
                break
            cut = p
        if not cut:
            raise ValueError("invalid outbox string")
        yield buf[:cut], None
        start += cut


def read_frame(fd, offset, length, body=None):
    """Parse the two unbounded values separately from the small routing header."""
    def read(start):
        return os.pread(fd, min(_CHUNK, length - start), offset + start)

    metadata = bytearray()
    cursor = 0
    seen = set()
    while cursor < length:
        buf = read(cursor)
        match = _BODY.search(buf)
        if not match:
            if cursor + len(buf) != length:
                raise ValueError("invalid outbox metadata")
            metadata.extend(buf)
            break
        key = match[1].decode()
        if key in seen:
            raise ValueError("duplicate outbox key")
        seen.add(key)
        metadata.extend(buf[:match.end()])
        cursor += match.end()
        remainder = b""
        for fragment, close in _string_chunks(read, cursor):
            if body is not None:
                text = json.loads(b'"' + fragment + b'"')
                if key == "content":
                    body.content.write(text.encode())
                else:
                    data = remainder + text.encode("ascii")
                    n = len(data) // 4 * 4
                    # The closing quote can be in the next buffer. Keep
                    # the final quartet until we know whether padding is legal.
                    if close is None and n:
                        n -= 4
                    if close is None and b"=" in data[:n]:
                        raise ValueError("early base64 padding")
                    body.fields.write(base64.b64decode(data[:n], validate=True))
                    remainder = data[n:]
            if close is not None:
                if remainder:
                    raise ValueError("incomplete base64")
                cursor = close + 1
                metadata.extend(b'"')
    header = json.loads(metadata)
    if not isinstance(header, dict) or "content" not in seen:
        raise ValueError("invalid outbox record")
    for key in ("destHashHex", "method"):
        if not isinstance(header.get(key), str):
            raise ValueError("missing routing metadata")
    for key in ("sendId", "failureFallbackMethod", "sourceIdentityHashHex"):
        if header.get(key) is not None and not isinstance(header[key], str):
            raise ValueError("invalid routing metadata")
    if body:
        body.content.flush()
        body.fields.flush()
    return header


def _chunks(file, start=0):
    while chunk := os.pread(file.fileno(), _CHUNK, start):
        yield chunk
        start += len(chunk)


def _size(file):
    return os.fstat(file.fileno()).st_size


def _binary(length):
    if length <= 255:
        return b"\xc4" + bytes([length])
    if length <= 65535:
        return b"\xc5" + length.to_bytes(2, "big")
    return b"\xc6" + length.to_bytes(4, "big")


class _MsgpackFileReader:
    """Validate one MessagePack value without materializing its payloads."""

    def __init__(self, fd: int, offset: int, length: int):
        self.fd = fd
        self.offset = offset
        self.remaining = length

    def chunk(self, size: int) -> bytes:
        if size > self.remaining:
            raise ValueError("truncated MessagePack value")
        data = os.pread(self.fd, size, self.offset)
        if not data:
            raise ValueError("truncated MessagePack value")
        self.offset += len(data)
        self.remaining -= len(data)
        return data

    def read(self, size: int) -> bytes:
        parts = []
        remaining = size
        while remaining:
            part = self.chunk(remaining)
            parts.append(part)
            remaining -= len(part)
        return b"".join(parts)

    def uint(self, size: int) -> int:
        return int.from_bytes(self.read(size), "big")

    def skip(self, size: int) -> None:
        while size:
            part = self.chunk(min(_CHUNK, size))
            size -= len(part)

    def string(self, size: int) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")()
        while size:
            part = self.chunk(min(_CHUNK, size))
            decoder.decode(part)
            size -= len(part)
        decoder.decode(b"", final=True)

    def parse(self, depth: int = 0) -> None:
        if depth > 128:
            raise ValueError("MessagePack nesting too deep")
        code = self.read(1)[0]
        if code <= 0x7f or code >= 0xe0 or code in (0xc0, 0xc2, 0xc3):
            return
        if code == 0xc1:
            raise ValueError("reserved MessagePack code")
        if 0x80 <= code <= 0x8f or code in (0xde, 0xdf):
            count = code & 0x0f if code <= 0x8f else self.uint(2 if code == 0xde else 4)
            if count > self.remaining // 2:
                raise ValueError("truncated MessagePack map")
            for _ in range(count * 2):
                self.parse(depth + 1)
            return
        if 0x90 <= code <= 0x9f or code in (0xdc, 0xdd):
            count = code & 0x0f if code <= 0x9f else self.uint(2 if code == 0xdc else 4)
            if count > self.remaining:
                raise ValueError("truncated MessagePack array")
            for _ in range(count):
                self.parse(depth + 1)
            return
        if 0xa0 <= code <= 0xbf:
            self.string(code & 0x1f)
            return
        if code in (0xd9, 0xda, 0xdb):
            self.string(self.uint({0xd9: 1, 0xda: 2, 0xdb: 4}[code]))
            return
        if code in (0xc4, 0xc5, 0xc6):
            self.skip(self.uint({0xc4: 1, 0xc5: 2, 0xc6: 4}[code]))
            return
        if code in (0xc7, 0xc8, 0xc9):
            size = self.uint({0xc7: 1, 0xc8: 2, 0xc9: 4}[code])
            ext_type = self.read(1)[0]
            if ext_type == 0xff and size not in (4, 8, 12):
                raise ValueError("invalid MessagePack timestamp")
            self.skip(size)
            return
        if 0xd4 <= code <= 0xd8:
            self.read(1)
            self.skip({0xd4: 1, 0xd5: 2, 0xd6: 4, 0xd7: 8, 0xd8: 16}[code])
            return
        if code in (0xca, 0xcb):
            self.skip(4 if code == 0xca else 8)
            return
        sizes = {
            0xcc: 1, 0xcd: 2, 0xce: 4, 0xcf: 8,
            0xd0: 1, 0xd1: 2, 0xd2: 4, 0xd3: 8,
        }
        if code in sizes:
            self.skip(sizes[code])
            return
        raise ValueError("unsupported MessagePack code")


def validate_msgpack_file(fd: int, offset: int, length: int) -> None:
    """Check the first MessagePack value using only bounded reads."""
    if offset < 0 or length < 0 or os.fstat(fd).st_size < offset + length:
        raise ValueError("invalid MessagePack file range")
    reader = _MsgpackFileReader(fd, offset, length)
    reader.parse()
    if reader.remaining != 0:
        raise ValueError("trailing bytes after MessagePack value")


class Body:
    def __init__(self):
        self.content = tempfile.TemporaryFile()
        self.fields = tempfile.TemporaryFile()

    def write_content(self, text):
        """Write a live message body without a payload-sized UTF-8 copy."""
        for start in range(0, len(text), _CHUNK):
            self.content.write(text[start:start + _CHUNK].encode("utf-8"))
        self.content.flush()

    def copy_fields(self, fd, offset, length):
        """Copy exactly `length` raw MessagePack bytes through bounded preads."""
        if offset < 0 or length < 0:
            raise ValueError("invalid fields file range")
        if os.fstat(fd).st_size < offset + length:
            raise ValueError("truncated fields file")
        remaining = length
        while remaining:
            chunk = os.pread(fd, min(_CHUNK, remaining), offset)
            if not chunk:
                raise ValueError("truncated fields file")
            self.fields.write(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
        self.fields.flush()

    def payload(self, timestamp, stamp=None):
        yield (b"\x94" if stamp is None else b"\x95") + mp.packb(timestamp) + mp.packb(b"")
        yield _binary(_size(self.content))
        yield from _chunks(self.content)
        # Swift already encoded the canonical MessagePack field map.
        if _size(self.fields):
            yield from _chunks(self.fields)
        else:
            yield mp.packb({})
        if stamp is not None:
            yield mp.packb(stamp)


class _Reader:
    """Independent cursor per transfer. RNS closes a segment reader on completion."""
    def __init__(self, file):
        self.file = file
        self.name = file.fileno()
        self.offset = 0

    def seek(self, offset):
        self.offset = offset

    def read(self, size=-1):
        if size < 0:
            size = _size(self.file) - self.offset
        if size > RNS.Resource.MAX_EFFICIENT_SIZE:
            raise ValueError("unbounded resource read")
        data = os.pread(self.file.fileno(), size, self.offset)
        self.offset += len(data)
        return data

    def close(self):
        self.file = None


class FileMessage(LXMF.LXMessage):
    """Use LXMF routing, tickets, stamps and callbacks with disk-backed wires."""
    def __init__(self, destination, source, body, desired_method):
        super().__init__(destination, source, desired_method=desired_method)
        self.body = body
        self.envelope = None

    def pack(self, payload_updated=False):
        if self.packed:
            raise ValueError("already packed")
        if self.timestamp is None:
            self.timestamp = time.time()
        prefix = self.destination.hash + self.source.hash
        # Sign the exact ordinary LXMF preimage with the pinned identity
        # provider. A read-only file mapping avoids a payload-sized bytes copy.
        with tempfile.TemporaryFile() as signed:
            signed.write(prefix)
            digest = hashlib.sha256(prefix)
            for chunk in self.body.payload(self.timestamp):
                signed.write(chunk)
                digest.update(chunk)
            self.hash = self.message_id = digest.digest()
            signed.write(self.hash)
            signed.flush()
            with mmap.mmap(signed.fileno(), 0, access=mmap.ACCESS_READ) as view:
                self.signature = self.source.sign(view)
        self.signature_validated = True
        if not self.defer_stamp:
            self.stamp = self.get_stamp()
        self.packed = tempfile.TemporaryFile()
        self.packed.write(prefix + self.signature)
        for chunk in self.body.payload(self.timestamp, self.stamp):
            self.packed.write(chunk)
        self.packed_size = self.packed.tell()
        self.packed.flush()
        if self.desired_method == self.OPPORTUNISTIC:
            self.desired_method = self.DIRECT
        self.method = self.desired_method
        self.representation = self.RESOURCE
        if self.method == self.PROPAGATED:
            if self.envelope is None or payload_updated:
                self.envelope, self.transient_id = _encrypt_envelope(self.destination, self.packed)
                self.ratchet_id = self.destination.latest_ratchet_id
            # Adding a propagation stamp must reuse the original ciphertext.
            stamp = self.propagation_stamp or b""
            self.propagation_packed = tempfile.TemporaryFile()
            self.propagation_packed.write(b"\x92" + mp.packb(time.time()) + b"\x91")
            self.propagation_packed.write(_binary(_size(self.envelope) + len(stamp)))
            for chunk in _chunks(self.envelope):
                self.propagation_packed.write(chunk)
            self.propagation_packed.write(stamp)
            self.propagation_packed.flush()

    def _LXMessage__as_resource(self):
        link = self._LXMessage__delivery_destination
        if not link or link.type != RNS.Destination.LINK or link.status != RNS.Link.ACTIVE:
            raise ConnectionError("no active delivery link")
        propagated = self.method == self.PROPAGATED
        wire = self.propagation_packed if propagated else self.packed
        callback = (self._LXMessage__propagation_resource_concluded if propagated
                    else self._LXMessage__resource_concluded)
        return RNS.Resource(_Reader(wire), link, app_flag=propagated,
                            callback=callback, progress_callback=self._LXMessage__update_transfer_progress,
                            auto_compress=False)


def _encrypt_envelope(destination, packed):
    """Stream the pinned Identity.encrypt / Token.encrypt envelope to disk."""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from RNS.Cryptography import X25519PrivateKey, X25519PublicKey, Token, hkdf

    identity = destination.identity
    ratchet = RNS.Identity.get_ratchet(destination.hash)
    if ratchet:
        destination.latest_ratchet_id = RNS.Identity._get_ratchet_id(ratchet)
    peer = X25519PublicKey.from_public_bytes(ratchet) if ratchet else identity.pub
    ephemeral = X25519PrivateKey.generate()
    token = Token(hkdf(length=RNS.Identity.DERIVED_KEY_LENGTH, derive_from=ephemeral.exchange(peer),
                       salt=identity.get_salt(), context=identity.get_context()))
    iv = os.urandom(16)
    encryptor = Cipher(algorithms.AES(token._encryption_key), modes.CBC(iv)).encryptor()
    padder = padding.PKCS7(128).padder()
    mac = hmac.new(token._signing_key, iv, hashlib.sha256)
    envelope = tempfile.TemporaryFile()
    envelope.write(destination.hash + ephemeral.public_key().public_bytes() + iv)
    for chunk in _chunks(packed, len(destination.hash)):
        ciphertext = encryptor.update(padder.update(chunk))
        mac.update(ciphertext)
        envelope.write(ciphertext)
    final = encryptor.update(padder.finalize()) + encryptor.finalize()
    mac.update(final)
    envelope.write(final + mac.digest())
    envelope.flush()
    digest = hashlib.sha256()
    for chunk in _chunks(envelope):
        digest.update(chunk)
    return envelope, digest.digest()
