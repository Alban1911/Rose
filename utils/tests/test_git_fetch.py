import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from utils.download import git_fetch
from utils.download.git_fetch import BlobUnavailable, GitFetchError, blob_name, read_blobs


def pkt(data: bytes) -> bytes:
    return b"%04x%s" % (len(data) + 4, data)


def entry(kind: int, data: bytes, base: str = "", announced=None) -> bytes:
    size = len(data) if announced is None else announced
    head, size = [(kind << 4) | (size & 15)], size >> 4
    while size:
        head[-1] |= 0x80
        head.append(size & 0x7F)
        size >>= 7
    return bytes(head) + bytes.fromhex(base) + zlib.compress(data)


def varint(number: int) -> bytes:
    out = bytearray()
    while True:
        out.append(number & 0x7F | (0x80 if number > 0x7F else 0))
        number >>= 7
        if not number:
            return bytes(out)


def append_delta(base: bytes, tail: bytes) -> bytes:
    """The delta making base + tail (tail under 128 bytes, base under 64 KB)."""
    return (varint(len(base)) + varint(len(base) + len(tail))
            + bytes([0x80 | 0x10 | 0x20, len(base) & 255, len(base) >> 8])
            + bytes([len(tail)]) + tail)


def answer(entries, count=None, band=900) -> bytes:
    """A fetch's answer holding a packfile of *entries*, in small packets with
    the progress messages a server sends between them."""
    pack = b"PACK" + (2).to_bytes(4, "big") + (len(entries) if count is None else count).to_bytes(4, "big")
    pack += b"".join(entries)
    pack += hashlib.sha1(pack).digest()
    packets = [pkt(b"packfile\n")]
    for at in range(0, len(pack), band):
        packets.append(pkt(b"\1" + pack[at:at + band]))
        packets.append(pkt(b"\2still going\n"))
    return b"".join(packets) + b"0000"


def blobs_answer(blobs) -> bytes:
    return answer([entry(3, data) for data in blobs])


def pieces(data: bytes, size: int):
    return [data[at:at + size] for at in range(0, len(data), size)]


class ReadBlobsTests(unittest.TestCase):
    def read(self, data, max_objects=10, max_size=100_000, chunk=1000):
        got = {}
        for name, blob in read_blobs(pieces(data, chunk), max_objects, max_size, got.get):
            got[name] = blob
        return got

    def test_blobs_are_named_by_their_own_bytes_however_the_answer_is_cut(self):
        blobs = [b"", b"x", os.urandom(5000), b"abc" * 9000]
        for chunk in (1, 7, 4096, 10 ** 6):
            with self.subTest(chunk=chunk):
                self.assertEqual(self.read(blobs_answer(blobs), chunk=chunk), {blob_name(b): b for b in blobs})

    def test_the_name_is_gits(self):
        self.assertEqual(blob_name(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")  # git hash-object

    def test_a_delta_is_applied_whether_its_base_comes_before_or_after(self):
        base = os.urandom(3000)
        middle, last = base + b"one", base + b"one" + b"two"
        first = entry(7, append_delta(base, b"one"), blob_name(base))
        second = entry(7, append_delta(middle, b"two"), blob_name(middle))
        expected = {blob_name(b): b for b in (base, middle, last)}
        self.assertEqual(self.read(answer([entry(3, base), first, second])), expected)
        self.assertEqual(self.read(answer([second, first, entry(3, base)])), expected)

    def test_a_delta_whose_base_never_comes_is_not_given(self):
        base = b"never sent"
        got = self.read(answer([entry(7, append_delta(base, b"!"), blob_name(base)), entry(3, b"kept")]))
        self.assertEqual(list(got.values()), [b"kept"])

    def test_what_came_before_a_cut_is_given(self):
        blobs = [os.urandom(4000) for _ in range(4)]
        data = blobs_answer(blobs)
        got = {}
        with self.assertRaises(GitFetchError):
            for name, blob in read_blobs([data[:len(data) * 6 // 10]], 10, 100_000, got.get):
                got[name] = blob
        self.assertEqual(list(got.values()), blobs[:2])

    def test_an_answer_that_is_not_what_was_asked_for_is_refused(self):
        random = os.urandom(200)
        damaged = bytearray(entry(3, random))
        damaged[20] ^= 0xFF
        bomb = entry(3, b"\0" * 5_000_000, announced=100)
        delta = entry(7, varint(4) + varint(50_000_000) + b"\x91\0\4", blob_name(b"base"))
        for label, data in {
            "not git": b"<!DOCTYPE html><html>",
            "empty": b"",
            "too many objects": answer([entry(3, b"a")], count=11),
            "an object too large": answer([entry(3, b"a" * 200_000)]),
            "larger than announced": answer([bomb]),
            "smaller than announced": answer([entry(3, b"short", announced=90)]),
            "a delta making too much": answer([entry(3, b"base"), delta]),
            "a commit": answer([entry(1, b"tree")]),
            "a delta by offset": answer([entry(6, b"x")]),
            "damaged": answer([bytes(damaged)]),
            "not a pack": pkt(b"packfile\n") + pkt(b"\1" + b"JUNK" * 10) + b"0000",
            "a bad packet": b"0003",
        }.items():
            with self.subTest(label), self.assertRaises(GitFetchError):
                self.read(data)

    def test_a_delta_cannot_read_outside_its_base(self):
        for delta in (varint(4) + varint(9) + b"\x91\2\7", varint(4) + varint(4) + b"\0", varint(4) + varint(9) + b"\x09ab",
                      varint(5) + varint(4) + b"\x90\4", b"\xff", varint(4) + varint(2) + b"\x90\4"):
            with self.subTest(delta=delta), self.assertRaises(GitFetchError):
                git_fetch.apply_delta(b"base", delta, 1000)

    def test_a_refusal_says_which_blob(self):
        sha = "ab" * 20
        with self.assertRaises(BlobUnavailable) as refused:
            self.read(pkt(b"ERR upload-pack: not our ref " + sha.encode() + b"\n"))
        self.assertEqual(refused.exception.sha, sha)
        with self.assertRaises(GitFetchError):
            self.read(pkt(b"packfile\n") + pkt(b"\3fatal: out of memory\n") + b"0000")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RealGitServerTests(unittest.TestCase):
    """Against git's own upload-pack: packfiles, and deltas, made by git."""

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(temporary.cleanup)
        cls.repo = Path(temporary.name) / "library.git"
        work = Path(temporary.name) / "work"
        work.mkdir()
        shared = os.urandom(20_000)
        cls.files = {f"skins/1/{i}.fantome": shared + b"chroma %d" % i for i in range(60)}
        cls.files["skins/1/big.fantome"] = os.urandom(3_000_000)
        cls.files["skins/1/empty.json"] = b""
        for name, data in cls.files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_bytes(data)
        environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

        def git(*arguments, cwd=work):
            subprocess.run(["git", "-c", "core.autocrlf=false", *arguments], cwd=cwd, env=environment,
                           check=True, capture_output=True)
        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "library")
        git("clone", "-q", "--bare", str(work), str(cls.repo), cwd=temporary.name)
        git("repack", "-adfq", cwd=cls.repo)

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                done = subprocess.run(["git", "upload-pack", "--stateless-rpc", str(cls.repo)], input=body,
                                      capture_output=True, env={**environment, "GIT_PROTOCOL": self.headers["Git-Protocol"]})
                self.send_response(200)
                self.send_header("Content-Length", str(len(done.stdout)))
                self.end_headers()
                self.wfile.write(done.stdout)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{server.server_port}/library"

    def fetch(self, shas):
        got = {}
        bases = []

        def read_base(name):
            bases.append(name)
            return got.get(name)
        with requests.Session() as session:
            session.trust_env = False  # no proxy for the loopback
            with git_fetch.post_fetch(session, self.url, shas, "Rose/test", 30) as response:
                for name, data in read_blobs(response.iter_content(git_fetch.CHUNK), len(shas), 4_000_000, read_base):
                    got[name] = data
        return got, bases

    def test_every_blob_comes_in_one_request(self):
        expected = {blob_name(data): data for data in self.files.values()}
        got, bases = self.fetch(list(expected))
        self.assertEqual(got, expected)
        self.assertGreater(len(bases), 40)  # git sent them as deltas of each other

    def test_only_the_blobs_asked_for_come(self):
        some = [blob_name(self.files[f"skins/1/{i}.fantome"]) for i in (3, 5, 8)]
        got, _ = self.fetch(some)
        self.assertEqual(sorted(got), sorted(some))

    def test_a_blob_the_server_does_not_have(self):
        missing = "12" * 20
        with self.assertRaises(BlobUnavailable) as refused:
            self.fetch([blob_name(b""), missing])
        self.assertEqual(refused.exception.sha, missing)


if __name__ == "__main__":
    unittest.main()
