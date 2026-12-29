import errno
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

import requests

from utils.download import github_rate_limit, skin_sync
from utils.download.repo_downloader import RepoDownloader
from utils.download.skin_sync import MANIFEST_URL, RAW_BASE, TREE_API_URL, SkinSync, blob_sha
from utils.tests.test_git_fetch import blobs_answer, pkt

COMMIT = "c0ffee" * 6 + "abcd"


def git_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}

    @property
    def text(self):
        return self.content.decode("utf-8")

    def json(self):
        return json.loads(self.content)

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class CutResponse(FakeResponse):
    """An answer whose connection drops after its content"""

    def iter_content(self, chunk_size=1):
        yield from super().iter_content(chunk_size)
        raise requests.exceptions.ChunkedEncodingError("Connection broken")


class FakeGitHub:
    """raw.githubusercontent.com for LeagueSkins: the manifest branch and the files by commit or main"""

    def __init__(self, files):
        self.files = dict(files)  # repo path -> content
        self.etag = '"manifest-1"'
        self.calls = []
        self.manifest_status = 200
        self.refusal_headers = {}  # sent with a refused manifest or download
        self.throttle_after = None  # answer 429 after this many file downloads
        self.served = 0
        self.wrong_content = set()
        self.commit_gone = False
        self.lock = threading.Lock()
        self.git_status = 404  # the files cannot be asked for together
        self.fetches = []  # the blob SHAs of each request for many files
        self.cut_after = []  # for each of the next ones: the part of the answer that arrives
        self.git_missing = set()  # blob SHAs the git server does not have

    def post(self, url, data=None, headers=None, stream=False, allow_redirects=True, timeout=None):
        assert url == "https://github.com/Alban1911/LeagueSkins.git/git-upload-pack" and not allow_redirects
        wants = [sha.decode() for sha in re.findall(rb"want ([0-9a-f]{40})\n", data)]
        self.fetches.append(wants)
        if isinstance(self.git_status, Exception):
            raise self.git_status
        if self.git_status != 200:
            return FakeResponse(self.git_status, headers=self.refusal_headers)
        for sha in wants:
            if sha in self.git_missing:
                return FakeResponse(200, pkt(f"ERR upload-pack: not our ref {sha}".encode()))
        blobs = {git_sha(data): b"tampered " + data if path in self.wrong_content else data
                 for path, data in self.files.items()}
        answer = blobs_answer([blobs[sha] for sha in wants])
        if self.cut_after:
            return CutResponse(200, answer[:int(len(answer) * self.cut_after.pop(0))])
        return FakeResponse(200, answer)

    def manifest(self):
        files = [[path, git_sha(data), len(data)] for path, data in sorted(self.files.items())]
        return json.dumps({"version": 1, "commit": COMMIT, "files": files}).encode()

    def get(self, url, headers=None, stream=False, timeout=None):
        self.calls.append(url)
        headers = headers or {}
        if url == MANIFEST_URL:
            if self.manifest_status != 200:
                return FakeResponse(self.manifest_status, headers=self.refusal_headers)
            if headers.get("If-None-Match") == self.etag:
                return FakeResponse(304)
            return FakeResponse(200, self.manifest(), {"ETag": self.etag})
        prefix_commit, prefix_main = f"{RAW_BASE}/{COMMIT}/", f"{RAW_BASE}/main/"
        if url.startswith(prefix_commit) and self.commit_gone:
            return FakeResponse(404)
        for prefix in (prefix_commit, prefix_main):
            if url.startswith(prefix):
                from urllib.parse import unquote
                path = unquote(url[len(prefix):])
                with self.lock:  # the sync downloads from several threads
                    if self.throttle_after is not None and self.served >= self.throttle_after:
                        return FakeResponse(429, headers=self.refusal_headers)
                    if path not in self.files:
                        return FakeResponse(404)
                    self.served += 1
                data = self.files[path]
                if path in self.wrong_content:
                    data = b"tampered " + data
                return FakeResponse(200, data)
        return FakeResponse(404)

    def downloads(self):
        return [url for url in self.calls if url != MANIFEST_URL]


class DownloadConcurrencyTests(unittest.TestCase):
    def test_only_large_default_downloads_probe(self):
        for workers, count in [(4, 127), (2, 200), (8, 200)]:
            with self.subTest(workers=workers, count=count):
                pacing = skin_sync._DownloadConcurrency(workers, count, 0)
                pacing.observe(8, 1000, 40, False, 120)
                self.assertEqual(pacing.maximum, workers)
                self.assertEqual(pacing.limit, workers)

    def test_probes_once_and_falls_back_when_six_is_not_faster(self):
        pacing = skin_sync._DownloadConcurrency(4, 200, 0)
        pacing.observe(2, 200, 8, False, 192)
        self.assertEqual(pacing.limit, 4)
        pacing.observe(5, 800, 24, False, 168)
        self.assertEqual(pacing.limit, 6)
        pacing.observe(10, 1100, 40, False, 128)
        self.assertEqual(pacing.limit, 4)
        pacing.observe(15, 2000, 40, False, 88)
        self.assertEqual(pacing.limit, 4)

    def test_keeps_six_on_a_faster_connection_until_an_error_or_retry(self):
        pacing = skin_sync._DownloadConcurrency(4, 200, 0)
        pacing.observe(5, 1000, 32, False, 168)
        pacing.observe(10, 1400, 32, False, 136)
        self.assertEqual(pacing.limit, 6)
        pacing.observe(10.1, 100, 1, True, 135)
        self.assertEqual(pacing.limit, 4)

    def test_slow_or_flaky_start_does_not_increase_concurrency(self):
        pacing = skin_sync._DownloadConcurrency(4, 200, 0)
        pacing.observe(8, 500, 4, False, 196)
        self.assertEqual(pacing.limit, 4)
        pacing.observe(9, 500, 32, True, 164)
        pacing.observe(16, 2000, 32, False, 132)
        self.assertEqual(pacing.limit, 4)

    def test_scheduler_starts_four_probes_six_and_drains_before_refill(self):
        clock = 0.0
        widths = []
        calls = 0

        class Executor:
            def __init__(self, *, max_workers, thread_name_prefix):
                self.max_workers = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def submit(self, fn, *args):
                future = Future()
                future.set_result(fn(*args))
                return future

        def take_one(futures, *, return_when):
            nonlocal clock
            widths.append(len(futures))
            clock += 0.2
            first = next(iter(futures))
            return {first}, set(futures) - {first}

        def mock_download(*args):
            nonlocal calls
            calls += 1
            if calls == 40:
                sync._local.download_retried = True
            return "ok", None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync = SkinSync(lambda _: None, [], root)
            local = root / "cached"
            local.touch()
            todo = [(str(i), local, "test-sha", 100) for i in range(160)]
            with patch.object(skin_sync, "ThreadPoolExecutor", Executor), \
                    patch.object(skin_sync, "wait", take_one), \
                    patch.object(skin_sync.time, "monotonic", lambda: clock), \
                    patch.object(sync, "_download", side_effect=mock_download):
                result = sync.download(skin_sync.Manifest(None, {}), {"files": {}}, todo)

        first_six = widths.index(6)
        self.assertEqual(widths[0], 4)
        self.assertTrue(all(n == 4 for n in widths[:first_six]))
        self.assertEqual(max(widths), 6)
        drop = widths.index(5, first_six)
        self.assertTrue(all(n <= 4 for n in widths[drop + 1:]))
        self.assertTrue(result.complete)
        self.assertEqual(result.downloaded, 160)


class SkinSyncTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.skins = self.root / "skins"
        self.skins.mkdir()
        self.github = FakeGitHub({
            "skins/1/1001/1001.fantome": b"skin 1001",
            "skins/1/1001/1001.png": b"preview",
            "skins/1/1001/1002/1002.fantome": b"chroma 1002",
            "classic/1/1001/1001.fantome": b"classic 1001",
            "resources/en/skin_ids.json": b"{}",
        })
        self.downloader = RepoDownloader(target_dir=self.skins)
        patcher = patch.object(SkinSync, "_session", lambda sync: self.github)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.limit_file = self.root / "github_api_limit.json"
        limit = patch.object(github_rate_limit, "_state_file", return_value=self.limit_file)
        limit.start()
        self.addCleanup(limit.stop)
        no_wait = patch.object(skin_sync.time, "sleep")
        no_wait.start()
        self.addCleanup(no_wait.stop)

    def synchronizer(self):
        return SkinSync(
            self.downloader._resolve_local_path,
            [self.skins, self.downloader.classic_dir, self.downloader.resources_dir],
            self.skins,
            workers=2,
        )

    def sync(self):
        return self.synchronizer().run()

    def local(self, path):
        return self.downloader._resolve_local_path(path)

    def test_a_missing_library_is_downloaded_and_checked(self):
        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(result.downloaded, 5)
        for path, data in self.github.files.items():
            self.assertEqual(self.local(path).read_bytes(), data, path)
        self.assertTrue(all(f"/{COMMIT}/" in url for url in self.github.downloads()))  # pinned to the commit
        self.assertEqual(self.local("classic/1/1001/1001.fantome").parent.parent.parent, self.root / "classic")

    def test_an_unchanged_library_downloads_nothing(self):
        self.sync()
        self.github.calls.clear()

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(self.github.downloads(), [])
        self.assertEqual(self.github.calls, [MANIFEST_URL])  # one request, answered 304

    def test_only_the_files_that_changed_are_downloaded(self):
        self.sync()
        self.github.files["skins/1/1001/1001.fantome"] = b"skin 1001, 16.22"
        self.github.files["skins/2/2001/2001.fantome"] = b"new skin"
        self.github.etag = '"manifest-2"'
        self.github.calls.clear()

        result = self.sync()

        self.assertEqual(result.downloaded, 2)
        self.assertEqual(len(self.github.downloads()), 2)
        self.assertEqual(self.local("skins/1/1001/1001.fantome").read_bytes(), b"skin 1001, 16.22")

    def test_a_library_from_an_older_rose_is_checked_once_not_downloaded(self):
        for path, data in self.github.files.items():
            self.local(path).parent.mkdir(parents=True, exist_ok=True)
            self.local(path).write_bytes(data)

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(self.github.downloads(), [])

    def test_a_file_whose_content_does_not_match_is_not_kept(self):
        self.github.wrong_content.add("skins/1/1001/1001.fantome")
        target = self.local("skins/1/1001/1001.fantome")
        target.parent.mkdir(parents=True)
        target.write_bytes(b"what was there")

        result = self.sync()

        self.assertFalse(result.complete)
        self.assertEqual(result.failed, 1)
        self.assertEqual(target.read_bytes(), b"what was there")

    def later(self, seconds):
        """A start of Rose that many seconds from now."""
        return patch.object(skin_sync.time, "time", return_value=time.time() + seconds)

    def test_a_throttled_sync_keeps_what_landed_and_resumes(self):
        self.github.throttle_after = 2
        self.github.refusal_headers = {"Retry-After": "120"}
        first = self.sync()
        self.assertFalse(first.complete)
        self.assertTrue(first.throttled)
        self.assertEqual(first.downloaded, 2)

        self.github.throttle_after = None
        self.github.calls.clear()
        state = (self.skins / skin_sync.STATE_FILE).read_bytes()
        with self.later(110), patch.object(github_rate_limit, "api_get") as api:
            self.assertIsNone(self.sync())  # restarted within the wait: nothing is asked
        api.assert_not_called()
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.skins / skin_sync.STATE_FILE).read_bytes(), state)

        with self.later(130):
            second = self.sync()

        self.assertTrue(second.complete)
        self.assertEqual(second.downloaded, 3)  # the two that landed are not fetched again
        self.assertEqual(len(self.github.downloads()), 3)
        for path, data in self.github.files.items():
            self.assertEqual(self.local(path).read_bytes(), data, path)

    def test_a_throttled_update_leaves_the_library_as_it_was(self):
        self.sync()
        changed, retired = "skins/1/1001/1001.fantome", "skins/1/1001/1002/1002.fantome"
        self.github.files[changed] = b"skin 1001, 16.22"
        del self.github.files[retired]
        self.github.etag = '"manifest-2"'
        self.github.throttle_after = 0

        result = self.sync()

        self.assertTrue(result.throttled)
        self.assertEqual(result.removed, 0)
        self.assertEqual(self.local(changed).read_bytes(), b"skin 1001")
        self.assertTrue(self.local(retired).exists())
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_a_refused_manifest_is_waited_for_without_an_api_call(self):
        self.github.manifest_status = 429
        self.github.refusal_headers = {"Retry-After": "60"}
        with patch.object(github_rate_limit, "api_get") as api:
            self.assertIsNone(self.sync())
            self.github.manifest_status = 200
            self.assertIsNone(self.sync())

        api.assert_not_called()  # its listing would send the downloads to the same host
        self.assertEqual(self.github.calls, [MANIFEST_URL])
        self.assertTrue(github_rate_limit.api_allowed())  # the API has its own limit
        with self.later(61):
            self.assertTrue(self.sync().complete)

    def test_the_api_limit_does_not_stop_the_downloads(self):
        github_rate_limit.note_response(FakeResponse(429))

        self.assertFalse(github_rate_limit.api_allowed())
        self.assertTrue(self.sync().complete)

    def test_a_forbidden_download_that_is_no_limit_is_not_waited_for(self):
        self.github.manifest_status = 403
        with patch.object(github_rate_limit, "api_get", return_value=None) as api:
            self.assertIsNone(self.sync())
        api.assert_called_once()
        self.assertFalse(self.limit_file.exists())

    def test_only_unmodified_files_owned_by_the_library_are_removed(self):
        self.sync()
        untracked = self.local("skins/9/9001/9001.fantome")
        untracked.parent.mkdir(parents=True)
        untracked.write_bytes(b"local only")
        modified = "skins/1/1001/1001.png"
        self.local(modified).write_bytes(b"local preview")
        retired = "skins/1/1001/1002/1002.fantome"
        del self.github.files[modified]
        del self.github.files[retired]
        self.github.etag = '"manifest-2"'

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(result.removed, 1)
        self.assertEqual(untracked.read_bytes(), b"local only")
        self.assertEqual(self.local(modified).read_bytes(), b"local preview")
        self.assertFalse(self.local(retired).exists())
        self.assertFalse(self.local(retired).parent.exists())
        self.assertTrue((self.skins / skin_sync.STATE_FILE).exists())  # Rose's own files stay

    def test_an_incomplete_sync_preserves_files_until_a_complete_retry(self):
        self.sync()
        retired = "skins/1/1001/1002/1002.fantome"
        new = "skins/2/2001/2001.fantome"
        del self.github.files[retired]
        self.github.files[new] = b"new skin"
        self.github.wrong_content.add(new)
        self.github.etag = '"manifest-2"'

        failed = self.sync()

        self.assertFalse(failed.complete)
        self.assertEqual(failed.removed, 0)
        self.assertEqual(self.local(retired).read_bytes(), b"chroma 1002")
        self.github.wrong_content.clear()

        retried = self.sync()

        self.assertTrue(retried.complete)
        self.assertEqual(retried.removed, 1)
        self.assertFalse(self.local(retired).exists())
        self.assertEqual(self.local(new).read_bytes(), b"new skin")

    def test_a_file_an_incomplete_sync_downloaded_is_retired_once_dropped(self):
        self.sync()
        brief = "skins/2/2001/2001.fantome"
        blocked = "skins/3/3001/3001.fantome"
        self.github.files[brief] = b"briefly listed"
        self.github.files[blocked] = b"blocked"
        self.github.wrong_content.add(blocked)
        self.github.etag = '"manifest-2"'
        self.assertFalse(self.sync().complete)
        self.assertTrue(self.local(brief).is_file())

        del self.github.files[brief]
        self.github.wrong_content.clear()
        self.github.etag = '"manifest-3"'
        result = self.sync()

        self.assertTrue(result.complete)
        self.assertFalse(self.local(brief).exists())
        self.assertEqual(self.local(blocked).read_bytes(), b"blocked")

    def test_a_listed_folder_rose_does_not_sync_is_skipped(self):
        self.github.files["tools/readme.txt"] = b"not Rose's"

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(self.local("skins/1/1001/1001.fantome").read_bytes(), b"skin 1001")
        self.assertNotIn(f"{RAW_BASE}/{COMMIT}/tools/readme.txt", self.github.calls)

    def test_an_interrupted_manifest_fetch_cannot_reuse_the_wrong_listing(self):
        self.sync()
        synchronizer = self.synchronizer()
        original = self.github.files.copy()
        retired = "skins/1/1001/1002/1002.fantome"
        del self.github.files[retired]
        self.github.etag = '"manifest-2"'
        # The process can exit after writing the manifest but before saving state.
        synchronizer.fetch_manifest(synchronizer._load_state())
        self.github.files = original
        self.github.etag = '"manifest-1"'
        self.github.calls.clear()

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(result.removed, 0)
        self.assertTrue(self.local(retired).exists())
        self.assertEqual(self.github.calls, [MANIFEST_URL, MANIFEST_URL])

    def test_an_unresolvable_destination_prevents_cleanup(self):
        self.sync()
        retired = "skins/1/1001/1002/1002.fantome"
        new = "skins/2/2001/2001.fantome"
        del self.github.files[retired]
        self.github.files[new] = b"new skin"
        self.github.etag = '"manifest-2"'
        synchronizer = self.synchronizer()
        synchronizer.resolve = lambda path: None if path == new else self.local(path)

        result = synchronizer.run()

        self.assertFalse(result.complete)
        self.assertEqual(result.pending, [new])
        self.assertTrue(self.local(retired).is_file())

    def test_folders_a_killed_sync_left_empty_are_removed_up_to_the_library(self):
        self.sync()
        left_empty = self.skins / "8" / "8001" / "8002"
        left_empty.mkdir(parents=True)
        del self.github.files["classic/1/1001/1001.fantome"]
        self.github.etag = '"manifest-2"'

        self.sync()

        self.assertFalse((self.skins / "8").exists())
        self.assertEqual(list(self.downloader.classic_dir.iterdir()), [])  # the library's own folder stays
        self.assertTrue(self.local("skins/1/1001/1002/1002.fantome").exists())

    def test_a_path_leaving_the_library_is_not_placed(self):
        self.assertIsNone(self.local("skins/../../outside.fantome"))
        self.assertIsNone(self.local("classic/../../outside.fantome"))
        self.assertEqual(self.local("skins/1/1001/1001.fantome"), self.skins / "1" / "1001" / "1001.fantome")

    def test_temp_files_left_by_a_killed_sync_are_swept(self):
        self.sync()
        partial = self.local("skins/1/1001/.1001.fantome.abc123.tmp")
        state_temp = self.skins / ".skin_sync_state.json.x1y2z3.tmp"
        partial.write_bytes(b"half a skin")
        state_temp.write_bytes(b"{")
        self.github.etag = '"manifest-2"'

        self.sync()

        self.assertFalse(partial.exists())
        self.assertFalse(state_temp.exists())
        self.assertTrue((self.skins / skin_sync.STATE_FILE).exists())
        self.assertTrue((self.skins / skin_sync.MANIFEST_COPY).exists())
        self.assertEqual(self.local("skins/1/1001/1001.fantome").read_bytes(), b"skin 1001")

    def test_a_rewritten_commit_falls_back_to_main(self):
        self.github.commit_gone = True

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertTrue(any(f"{RAW_BASE}/main/" in url for url in self.github.downloads()))

    def test_without_a_manifest_the_tree_api_lists_the_library(self):
        self.github.manifest_status = 404
        tree = {"truncated": False, "tree": [
            {"type": "blob", "path": path, "sha": git_sha(data), "size": len(data)}
            for path, data in self.github.files.items()
        ] + [{"type": "blob", "path": "README.md", "sha": "x", "size": 1}]}
        with patch.object(skin_sync.github_rate_limit, "api_get", return_value=FakeResponse(200, json.dumps(tree).encode())) as api:
            result = self.sync()

        api.assert_called_once()
        self.assertEqual(api.call_args.args[0], TREE_API_URL)
        self.assertTrue(result.complete)
        self.assertTrue(all(f"{RAW_BASE}/main/" in url for url in self.github.downloads()))

    def test_no_listing_leaves_the_library_as_it_is(self):
        self.github.manifest_status = 503
        kept = self.local("skins/1/1001/1001.fantome")
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"skin")
        with patch.object(skin_sync.github_rate_limit, "api_get", return_value=None):
            self.assertIsNone(self.sync())
            self.assertFalse(self.downloader.download_incremental_updates())

        self.assertTrue(kept.exists())

    def test_a_listing_without_skins_never_empties_the_library(self):
        self.github.files = {"resources/en/skin_ids.json": b"{}"}
        kept = self.local("skins/1/1001/1001.fantome")
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"skin")
        with patch.object(skin_sync.github_rate_limit, "api_get", return_value=None):
            self.assertIsNone(self.sync())

        self.assertTrue(kept.exists())

    def test_blob_sha_is_gits(self):
        path = self.root / "file"
        path.write_bytes(b"hello\n")
        self.assertEqual(blob_sha(path), "ce013625030ba8dba906f756967f9e9ca394464a")  # git hash-object


class BatchedSyncTests(unittest.TestCase):
    """The files asked for together (git_fetch)"""
    COUNT = 40

    def setUp(self):
        SkinSyncTests.setUp(self)
        self.github.git_status = 200
        self.github.files = {f"skins/1/{i}/{i}.fantome": os.urandom(600 + i % 90) for i in range(1001, 1001 + self.COUNT)}

    synchronizer, sync, local, later = (
        SkinSyncTests.synchronizer, SkinSyncTests.sync, SkinSyncTests.local, SkinSyncTests.later)

    def assert_library_is_whole(self):
        for path, data in self.github.files.items():
            self.assertEqual(self.local(path).read_bytes(), data, path)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_a_whole_library_takes_two_requests(self):
        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual((result.downloaded, result.batched, result.batches), (self.COUNT, self.COUNT, 1))
        self.assertEqual(self.github.calls, [MANIFEST_URL])  # and no file by file download
        self.assertEqual(len(self.github.fetches), 1)
        self.assert_library_is_whole()

    def test_only_what_changed_is_asked_for(self):
        self.sync()
        changed = "skins/1/1003/1003.fantome"
        self.github.files[changed] = b"new version"
        self.github.etag = '"manifest-2"'
        self.github.fetches.clear()

        self.assertTrue(self.sync().complete)
        self.assertEqual(self.github.fetches, [[git_sha(b"new version")]])
        self.github.fetches.clear()
        self.sync()
        self.assertEqual(self.github.fetches, [])

    def test_the_same_content_at_two_paths_is_asked_for_once(self):
        self.github.files["classic/1/1001/1001.fantome"] = self.github.files["skins/1/1001/1001.fantome"]

        self.assertTrue(self.sync().complete)
        self.assertEqual(len(self.github.fetches[0]), self.COUNT)
        self.assert_library_is_whole()

    def test_a_dropped_connection_goes_on_from_where_it_stopped(self):
        self.github.cut_after = [0.4, 0.5]

        result = self.sync()

        self.assertTrue(result.complete)
        asked = [len(wants) for wants in self.github.fetches]
        self.assertEqual(asked[0], self.COUNT)
        self.assertTrue(asked[0] > asked[1] > asked[2], asked)
        self.assertEqual(result.downloaded, self.COUNT)  # none twice
        self.assertEqual(self.github.calls, [MANIFEST_URL])
        self.assert_library_is_whole()

    def test_a_connection_that_always_drops_does_not_ask_for_ever(self):
        self.github.cut_after = [0.03] * 100
        self.github.throttle_after = 0  # nor file by file

        self.sync()

        self.assertLessEqual(len(self.github.fetches), skin_sync.BATCH_REQUESTS)

    def test_a_killed_sync_keeps_what_landed(self):
        real = SkinSync._landed
        landed = []

        def killed(sync, state, path, local, sha):
            real(sync, state, path, local, sha)
            landed.append(path)
            if len(landed) == 15:
                raise KeyboardInterrupt
        with patch.object(SkinSync, "_landed", killed), self.assertRaises(KeyboardInterrupt):
            self.sync()
        self.github.fetches.clear()

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(result.downloaded, self.COUNT - 15)
        self.assertEqual(len(self.github.fetches[0]), self.COUNT - 15)
        self.assert_library_is_whole()

    def test_a_refusal_for_the_limit_stops_everything_and_is_waited_for(self):
        self.github.git_status = 429
        self.github.refusal_headers = {"Retry-After": "120"}

        first = self.sync()

        self.assertTrue(first.throttled)
        self.assertEqual(len(first.pending), self.COUNT)
        self.assertEqual(self.github.calls, [MANIFEST_URL])  # not got around file by file
        self.assertEqual(len(self.github.fetches), 1)
        self.github.git_status = 200
        with self.later(110):
            self.assertIsNone(self.sync())
        self.assertEqual(len(self.github.fetches), 1)
        with self.later(130):
            self.assertTrue(self.sync().complete)
        self.assert_library_is_whole()

    def test_a_refusal_after_a_part_keeps_the_part(self):
        self.github.cut_after = [0.5]
        real_post = self.github.post

        def post(*args, **kwargs):
            if self.github.fetches:
                self.github.git_status = 429
            return real_post(*args, **kwargs)
        self.github.post = post

        result = self.sync()

        self.assertTrue(result.throttled)
        self.assertGreater(result.downloaded, 0)
        self.assertEqual(result.downloaded + len(result.pending), self.COUNT)
        self.assertEqual(len(set(result.pending)), len(result.pending))

    def test_content_that_is_not_the_manifests_is_never_written(self):
        path = "skins/1/1005/1005.fantome"
        self.github.wrong_content.add(path)

        result = self.sync()

        self.assertFalse(result.complete)
        self.assertEqual(result.pending, [path])
        self.assertEqual(result.downloaded, self.COUNT - 1)
        self.assertFalse(self.local(path).exists())

    def test_without_the_git_service_the_files_come_one_by_one(self):
        for status in (403, 404, 503, requests.ConnectionError("blocked"), requests.Timeout("slow")):
            with self.subTest(status=status):
                self.github.git_status = status
                self.github.fetches.clear()
                self.github.files = {path: data + b"!" for path, data in self.github.files.items()}
                self.github.etag += "x"
                result = self.sync()
                self.assertTrue(result.complete)
                self.assertEqual(result.batched, 0)
                self.assertLessEqual(len(self.github.fetches), skin_sync.DOWNLOAD_ATTEMPTS)
                self.assert_library_is_whole()

    def test_one_by_one_stays_under_what_github_refuses(self):
        self.github.git_status = 404
        with patch.object(skin_sync, "SINGLE_FILES", 15):
            starts = [self.sync() for _ in range(3)]

        self.assertEqual([r.downloaded for r in starts], [15, 15, 10])
        self.assertEqual([r.complete for r in starts], [False, False, True])
        self.assertEqual([len(r.pending) for r in starts], [25, 10, 0])
        self.assert_library_is_whole()

    def test_a_blob_the_git_server_does_not_have_comes_by_itself(self):
        path = "skins/1/1007/1007.fantome"
        self.github.git_missing.add(git_sha(self.github.files[path]))

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(result.batched, self.COUNT - 1)
        self.assertEqual(self.github.downloads(), [f"{RAW_BASE}/{COMMIT}/{path}"])
        self.assert_library_is_whole()

    def test_a_large_library_is_asked_for_in_bounded_requests(self):
        with patch.object(skin_sync, "BATCH_BYTES", 5000), patch.object(skin_sync, "BATCH_FILES", 7):
            result = self.sync()

        self.assertTrue(result.complete)
        sizes = {git_sha(data): len(data) for data in self.github.files.values()}
        for wants in self.github.fetches:
            self.assertLessEqual(len(wants), 7)
            self.assertLessEqual(sum(sizes[sha] for sha in wants), 5000)
        self.assertEqual(sum(map(len, self.github.fetches)), self.COUNT)
        self.assert_library_is_whole()

    def test_a_locked_file_leaves_only_itself_out(self):
        locked = self.local("skins/1/1009/1009.fantome")
        real = skin_sync.atomic_write

        def write(path, *args, **kwargs):
            if path == locked:
                raise PermissionError(errno.EACCES, "in use")
            return real(path, *args, **kwargs)
        with patch.object(skin_sync, "atomic_write", write):
            result = self.sync()

        self.assertEqual(result.pending, ["skins/1/1009/1009.fantome"])
        self.assertEqual(self.github.downloads(), [])  # asking another way would not unlock it
        self.assertTrue(self.sync().complete)

    def test_a_full_disk_stops_the_sync_and_the_next_one_goes_on(self):
        real = skin_sync.atomic_write
        written = []

        def write(path, *args, **kwargs):
            if path.suffix == ".fantome":
                if len(written) >= 10:
                    raise OSError(errno.ENOSPC, "No space left on device")
                written.append(path)
            return real(path, *args, **kwargs)
        with patch.object(skin_sync, "atomic_write", write):
            result = self.sync()

        self.assertFalse(result.complete)
        self.assertFalse(result.throttled)
        self.assertEqual((result.downloaded, len(result.pending), result.failed), (10, self.COUNT - 10, 1))
        self.assertEqual(self.github.downloads(), [])
        self.assertTrue(self.sync().complete)
        self.assert_library_is_whole()

    def test_a_host_that_does_not_answer_is_not_asked_for_every_file(self):
        self.github.files = {f"skins/1/{i}/{i}.fantome": b"skin %d" % i for i in range(300)}
        self.github.git_status = requests.ConnectionError("offline")
        asked = []
        real_get = self.github.get

        def get(url, **kwargs):
            if url == MANIFEST_URL:
                return real_get(url, **kwargs)
            asked.append(url)
            raise requests.ConnectionError("offline")
        self.github.get = get

        result = self.sync()

        self.assertFalse(result.complete)
        self.assertEqual(len(result.pending), 300)
        self.assertLess(len(asked), 60)

    def test_an_installation_of_an_earlier_rose_goes_on_from_its_state(self):
        """The state and files 1.6.3 left (a sync GitHub throttled) are used as they are"""
        known = {}
        for path in sorted(self.github.files)[:12]:
            data = self.github.files[path]
            local = self.local(path)
            local.parent.mkdir(parents=True)
            local.write_bytes(data)
            known[path] = [git_sha(data), len(data), local.stat().st_mtime_ns]
        (self.skins / skin_sync.STATE_FILE).write_text(json.dumps({
            "files": known, "completed_files": {}, "manifest_etag": None, "commit": COMMIT, "complete": False,
        }), encoding="utf-8")

        result = self.sync()

        self.assertTrue(result.complete)
        self.assertEqual(len(self.github.fetches[0]), self.COUNT - 12)
        state = json.loads((self.skins / skin_sync.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(set(state), {"files", "completed_files", "manifest_etag", "commit", "complete"})
        self.assertEqual(len(state["files"]), self.COUNT)  # and an earlier Rose reads ours


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        state = Path(temp_dir.name) / "github_api_limit.json"
        patcher = patch.object(github_rate_limit, "_state_file", return_value=state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_rate_limit_refusal_blocks_calls_until_its_reset(self):
        reset = int(time.time()) + 600
        github_rate_limit.note_response(FakeResponse(403, headers={
            "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset),
        }))

        self.assertFalse(github_rate_limit.api_allowed())
        self.assertAlmostEqual(github_rate_limit.blocked_until(), reset, delta=1)
        with patch("requests.get") as get:
            self.assertIsNone(github_rate_limit.api_get("https://api.github.com/x"))
        get.assert_not_called()

    def test_other_refusals_block_nothing(self):
        github_rate_limit.note_response(FakeResponse(403, headers={"X-RateLimit-Remaining": "42"}))
        github_rate_limit.note_response(FakeResponse(404))

        self.assertTrue(github_rate_limit.api_allowed())

    def test_a_429_without_a_time_waits_the_default(self):
        github_rate_limit.note_response(FakeResponse(429))

        self.assertAlmostEqual(
            github_rate_limit.blocked_until() - time.time(), github_rate_limit.DEFAULT_BACKOFF_S, delta=5,
        )

    def test_retry_after_is_read_as_seconds_or_a_date(self):
        now = 1_800_000_000
        longest, default = github_rate_limit.MAX_BACKOFF_S, github_rate_limit.DEFAULT_BACKOFF_S
        for value, wait in [
            ("90", 90), (" 90 ", 90), ("0", 0), ("999999", longest),
            (formatdate(now + 90, usegmt=True), 90),
            (formatdate(now - 90, usegmt=True), 0),
            (formatdate(now + 999999, usegmt=True), longest),
            ("soon", default), ("-5", default), ("\u00b2", default), ("9" * 5000, default),
        ]:
            with self.subTest(value=value[:40]), patch.object(github_rate_limit.time, "time", return_value=now):
                response = FakeResponse(429, headers={"Retry-After": value})
                self.assertEqual(github_rate_limit._refusal_until(response), now + wait)

    def test_the_limits_are_saved_side_by_side_and_only_extended(self):
        now = time.time()
        for limit, wait in [("RAW", 600), ("API", 300), ("RAW", 60)]:
            github_rate_limit.note_response(
                FakeResponse(429, headers={"Retry-After": str(wait)}), getattr(github_rate_limit, limit))

        self.assertAlmostEqual(github_rate_limit.blocked_until(github_rate_limit.RAW), now + 600, delta=5)
        self.assertAlmostEqual(github_rate_limit.blocked_until(), now + 300, delta=5)

    def test_an_unreadable_record_blocks_nothing_and_is_replaced(self):
        for content in ("", "{", "[]", '{"raw_blocked_until": "x"}', '{"raw_blocked_until": 9e99}'):
            with self.subTest(content=content):
                github_rate_limit._state_file().write_text(content, encoding="utf-8")
                self.assertEqual(github_rate_limit.blocked_until(github_rate_limit.RAW), 0)
                github_rate_limit.note_response(FakeResponse(429), github_rate_limit.RAW)
                self.assertGreater(github_rate_limit.blocked_until(github_rate_limit.RAW), time.time())


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        from launcher.update import github_client
        self.github_client = github_client

    def test_the_latest_release_comes_from_the_redirect(self):
        def head(url, **kwargs):
            self.assertEqual(url, "https://github.com/Alban1911/Rose/releases/download/1.5.2/update_package_1.5.2.zip")
            return FakeResponse(200, headers={"Content-Length": "35066861"})

        redirect = FakeResponse(302, headers={"Location": "https://github.com/Alban1911/Rose/releases/tag/1.5.2"})
        with patch("requests.get", return_value=redirect), patch("requests.head", side_effect=head), \
                patch.object(self.github_client.github_rate_limit, "api_get") as api:
            release = self.github_client.GitHubClient().get_latest_release()

        api.assert_not_called()
        client = self.github_client.GitHubClient()
        self.assertEqual(client.get_release_version(release), "1.5.2")
        self.assertEqual(client.get_zip_asset(release)["size"], 35066861)

    def test_the_api_is_the_fallback(self):
        api_release = {"tag_name": "1.5.2", "assets": []}
        with patch("requests.get", return_value=FakeResponse(200)), \
                patch.object(self.github_client.github_rate_limit, "api_get",
                             return_value=FakeResponse(200, json.dumps(api_release).encode())):
            self.assertEqual(self.github_client.GitHubClient().get_latest_release(), api_release)


if __name__ == "__main__":
    unittest.main()
