#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Many files of a GitHub repository in one request.

A git server answers a fetch with a packfile: every object asked for, in one
response. This is what `git clone` and a partial clone's checkout use, spoken
here over plain HTTPS (git protocol v2, gitprotocol-v2(5) and gitformat-pack(5))
so that Rose needs no git installed.

Only what the skin sync needs is supported: blobs, asked for by their SHA. The
response is read as it arrives and each blob is given to the caller as soon as
it is complete, so an interrupted response loses only the blob it was in.

A blob is named by the SHA-1 computed from its own bytes, never by what the
server says of it: the caller compares it with the manifest's.
"""

from __future__ import annotations

import hashlib
import zlib
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

import requests

CHUNK = 64 * 1024
PACK_SUFFIX = ".git/git-upload-pack"
# Deltas waiting for the blob they are made from: a server sends it first
MAX_WAITING_DELTAS = 64 * 1024 * 1024

_FLUSH, _DELIM, _RESPONSE_END = 0, 1, 2
_BLOB, _REF_DELTA = 3, 7
_NOT_OURS = "not our ref "


class GitFetchError(Exception):
    """The answer is not a usable packfile."""


class BlobUnavailable(GitFetchError):
    """The server does not have *sha*, and refused the whole request for it."""

    def __init__(self, sha: str):
        super().__init__(f"the server does not have {sha}")
        self.sha = sha


def _pkt(text: str) -> bytes:
    data = text.encode("ascii")
    return b"%04x%s" % (len(data) + 4, data)


def fetch_request(shas: Iterable[str], agent: str) -> bytes:
    """The body asking for the blobs *shas*, and for nothing else.

    No "thin-pack" (every delta's base is then in the answer) and no
    "ofs-delta" (a delta then names its base by SHA)."""
    return b"".join([
        _pkt("command=fetch"), _pkt(f"agent={agent}"), _pkt("object-format=sha1"),
        b"0001", _pkt("no-progress"), *(_pkt(f"want {sha}\n") for sha in shas), _pkt("done\n"), b"0000",
    ])


def post_fetch(session: requests.Session, repository_url: str, shas: Iterable[str], agent: str,
               timeout) -> requests.Response:
    """Ask *repository_url* for the blobs *shas*. The response is streamed: close it."""
    return session.post(
        repository_url + PACK_SUFFIX,
        data=fetch_request(shas, agent),
        headers={
            "Git-Protocol": "version=2",
            "Content-Type": "application/x-git-upload-pack-request",
            "Accept": "application/x-git-upload-pack-result",
        },
        stream=True,
        allow_redirects=False,  # requests would repeat a redirected POST as a GET
        timeout=timeout,
    )


class _Reader:
    """Exact reads from an iterable of chunks."""

    def __init__(self, chunks: Iterable[bytes]):
        self._chunks = iter(chunks)
        self._buffer = b""
        self._at = 0

    def _fill(self) -> bool:
        for chunk in self._chunks:
            if chunk:
                self._buffer, self._at = chunk, 0
                return True
        return False

    def some(self) -> bytes:
        """What is at hand, at least one byte."""
        if self._at >= len(self._buffer) and not self._fill():
            raise GitFetchError("the answer ends too early")
        data = self._buffer[self._at:] if self._at else self._buffer
        self._buffer, self._at = b"", 0
        return data

    def give_back(self, data: bytes) -> None:
        """Return the unread end of what some() gave."""
        self._buffer, self._at = data, 0

    def exact(self, count: int) -> bytes:
        end = self._at + count
        if end <= len(self._buffer):
            data = self._buffer[self._at:end]
            self._at = end
            return data
        parts, missing = [], count
        while missing:
            data = self.some()
            if len(data) > missing:
                self.give_back(data[missing:])
                data = data[:missing]
            parts.append(data)
            missing -= len(data)
        return b"".join(parts)


def _packets(reader: _Reader) -> Iterator[Optional[bytes]]:
    """The answer's pkt-lines; None for a delimiter. Ends at the flush."""
    while True:
        try:
            length = int(reader.exact(4), 16)
        except ValueError:
            raise GitFetchError("not a git answer") from None
        if length in (_FLUSH, _RESPONSE_END):
            return
        if length == _DELIM:
            yield None
        elif length < 4:
            raise GitFetchError(f"bad packet length {length}")
        else:
            yield reader.exact(length - 4)


def _refusal(message: bytes) -> GitFetchError:
    text = message.decode("utf-8", "replace").strip()
    if _NOT_OURS in text:
        sha = text.rsplit(_NOT_OURS, 1)[1].strip()
        if len(sha) == 40:
            return BlobUnavailable(sha)
    return GitFetchError(f"the server refused: {text[:200]}")


def _pack_bytes(reader: _Reader) -> Iterator[bytes]:
    """The packfile's bytes, out of the packets they are sent in."""
    in_pack = False
    for packet in _packets(reader):
        if packet is None:
            in_pack = False
        elif packet.startswith(b"ERR "):
            raise _refusal(packet[4:])
        elif not in_pack:
            # A section's first line is its name; only the packfile's matters
            in_pack = packet.rstrip(b"\n") == b"packfile"
        elif packet[:1] == b"\1":
            yield packet[1:]
        elif packet[:1] == b"\3":
            raise _refusal(packet[1:])
        # \2 is progress, also sent to keep the connection alive


def _entry_header(pack: _Reader) -> Tuple[int, int]:
    """An object's type and size once decompressed."""
    byte = pack.exact(1)[0]
    kind, size, shift = (byte >> 4) & 7, byte & 15, 4
    while byte & 0x80:
        if shift > 60:
            raise GitFetchError("bad object size")
        byte = pack.exact(1)[0]
        size |= (byte & 0x7F) << shift
        shift += 7
    return kind, size


def _inflate(pack: _Reader, size: int) -> bytes:
    """One object's data. Never holds more than the *size* it announced."""
    engine = zlib.decompressobj()
    parts: List[bytes] = []
    held = 0
    data = b""
    try:
        while not engine.eof:
            data = data or pack.some()
            out = engine.decompress(data, size - held + 1)
            held += len(out)
            if held > size:
                raise GitFetchError("an object is larger than announced")
            parts.append(out)
            data = engine.unconsumed_tail
    except zlib.error as e:
        raise GitFetchError(f"damaged object: {e}") from None
    if held != size:
        raise GitFetchError("an object is smaller than announced")
    pack.give_back(engine.unused_data)
    return parts[0] if len(parts) == 1 else b"".join(parts)


def _delta_size(delta: bytes, at: int) -> Tuple[int, int]:
    size = shift = 0
    while True:
        byte = delta[at]
        at += 1
        size |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return size, at


def apply_delta(base: bytes, delta: bytes, max_size: int) -> bytes:
    """The object *delta* makes from *base*."""
    try:
        base_size, at = _delta_size(delta, 0)
        size, at = _delta_size(delta, at)
        if base_size != len(base) or size > max_size:
            raise GitFetchError("a delta does not match its base")
        out = bytearray()
        while at < len(delta):
            op = delta[at]
            at += 1
            if op & 0x80:  # copy from the base
                offset = length = 0
                for bit in range(4):
                    if op & (1 << bit):
                        offset |= delta[at] << (8 * bit)
                        at += 1
                for bit in range(3):
                    if op & (0x10 << bit):
                        length |= delta[at] << (8 * bit)
                        at += 1
                length = length or 0x10000
                if offset + length > len(base):
                    raise GitFetchError("a delta reads past its base")
                out += base[offset:offset + length]
            elif op:  # bytes of its own
                if at + op > len(delta):
                    raise GitFetchError("a delta ends too early")
                out += delta[at:at + op]
                at += op
            else:
                raise GitFetchError("bad delta instruction")
            if len(out) > size:
                raise GitFetchError("a delta makes more than it announced")
    except IndexError:
        raise GitFetchError("a delta ends too early") from None
    if len(out) != size:
        raise GitFetchError("a delta makes less than it announced")
    return bytes(out)


def blob_name(data: bytes) -> str:
    """The git SHA-1 of a blob's bytes."""
    digest = hashlib.sha1(b"blob %d\0" % len(data))
    digest.update(data)
    return digest.hexdigest()


def read_blobs(chunks: Iterable[bytes], max_objects: int, max_size: int,
               read_base: Callable[[str], Optional[bytes]]) -> Iterator[Tuple[str, bytes]]:
    """The blobs of a fetch's answer, as (SHA-1 computed from the bytes, bytes).

    *read_base* gives back a blob already yielded (None when the caller did
    not keep it): a delta is made from it. The blobs of deltas whose base never
    comes are not given. More objects than *max_objects*, or one larger than
    *max_size*, is not what was asked for and ends the reading.
    """
    pack = _Reader(_pack_bytes(_Reader(chunks)))
    header = pack.exact(12)
    count = int.from_bytes(header[8:], "big")
    if header[:4] != b"PACK" or int.from_bytes(header[4:8], "big") not in (2, 3):
        raise GitFetchError("not a packfile")
    if count > max_objects:
        raise GitFetchError(f"{count} objects for {max_objects} asked")

    waiting: Dict[str, List[bytes]] = {}
    held = 0
    for _ in range(count):
        kind, size = _entry_header(pack)
        if kind == _BLOB:
            if size > max_size:
                raise GitFetchError(f"an object of {size} bytes was not asked for")
            made = [_inflate(pack, size)]
        elif kind == _REF_DELTA:
            base_name = pack.exact(20).hex()
            if size > 2 * max_size + 1024:
                raise GitFetchError(f"a delta of {size} bytes was not asked for")
            delta = _inflate(pack, size)
            base = read_base(base_name)
            if base is None:
                held += len(delta)
                if held > MAX_WAITING_DELTAS:
                    raise GitFetchError("too many deltas before their base")
                waiting.setdefault(base_name, []).append(delta)
                continue
            made = [apply_delta(base, delta, max_size)]
        else:
            raise GitFetchError(f"an object of type {kind} was not asked for")
        # Each blob can be the base of deltas that came before it, and so on
        while made:
            data = made.pop()
            name = blob_name(data)
            yield name, data
            for delta in waiting.pop(name, ()):
                held -= len(delta)
                made.append(apply_delta(data, delta, max_size))
