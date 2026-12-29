#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Skin library sync from LeagueSkins' manifest.

LeagueSkins publishes manifest.json on its "manifest" branch (a workflow
rebuilds it on every push): the git blob SHA and size of every file under
skins/, classic/ and resources/. The sync reads it from
raw.githubusercontent.com, compares it with the files on disk, and downloads
only the ones that differ, each checked against its blob SHA. None of this is
a GitHub API call, so the 60 calls an hour GitHub allows without a login are
not spent, and it does not use the repository ZIP, which GitHub refuses (429)
for a library this size.

A new game version changes nearly every file: one request per file is 11000
requests, which GitHub refuses (429) after about a thousand. The files are
asked for together instead, as `git clone` does (utils.download.git_fetch): a
few requests for the whole library. What those did not give is then downloaded
file by file, pinned to the manifest's commit, a thousand per start at most.

Each file that lands is recorded right away (.skin_sync_state.json), so an
interrupted sync resumes where it stopped instead of starting over. A file
already on disk is trusted when it matches what was recorded for it (size and
modification time); otherwise its blob SHA is computed once.
Only a complete sync can retire files from the last completed library.

When GitHub refuses either kind of download for its limit, the wait it asks
for (Retry-After) is saved (github_rate_limit) and no sync asks for anything
before then, Rose restarted or not: the other way of downloading is not used
to get around the refusal.

Without a manifest, the repository tree is listed with one API call instead
(files then come from main), unless GitHub's rate limit refuses it.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests

from config import APP_USER_AGENT, SKIN_DOWNLOAD_STREAM_TIMEOUT_S
from utils.core.atomic_file import atomic_write, write_text_atomic
from utils.core.junction import is_junction
from utils.core.logging import get_logger

from . import git_fetch, github_rate_limit

log = get_logger()

REPO = "Alban1911/LeagueSkins"
MANIFEST_URL = f"https://raw.githubusercontent.com/{REPO}/manifest/manifest.json"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}"
REPOSITORY_URL = f"https://github.com/{REPO}"
TREE_API_URL = f"https://api.github.com/repos/{REPO}/git/trees/main?recursive=1"
SYNCED_FOLDERS = ("skins", "classic", "resources")
MANIFEST_VERSION = 1

STATE_FILE = ".skin_sync_state.json"
MANIFEST_COPY = ".skin_manifest.json"

DOWNLOAD_WORKERS = 4
DOWNLOAD_PROBE_WORKERS = 6
DOWNLOAD_SAMPLE_S = 5.0
DOWNLOAD_SAMPLE_FILES = 32
DOWNLOAD_PROBE_MIN_FILES = 128
DOWNLOAD_PROBE_GAIN = 1.15
# Checking files on disk is bound by opening them, not by hashing: more threads
VERIFY_WORKERS = 8
DOWNLOAD_ATTEMPTS = 3
# What one request asks for at most. The library has been from 0.2 to 4.7 GB
BATCH_FILES = 12000
BATCH_BYTES = 512 * 1024 * 1024
# Requests for one batch, on a connection that keeps dropping
BATCH_REQUESTS = 12
# Files downloaded one by one per start: GitHub refused after about 1200
SINGLE_FILES = 1000
# Files in a row the host did not answer for before the sync gives up
UNREACHABLE_FILES = 12
STATE_FLUSH_S = 2.0
PROGRESS_INTERVAL_S = 0.25
CHUNK = 1024 * 1024

ProgressCallback = Callable[[float, Optional[str]], None]


Entry = Tuple[str, Path, str, int]  # repo path, local path, blob SHA, size


class _ContentMismatch(Exception):
    """A download whose blob SHA is not the manifest's."""


def _disk_full(error: OSError) -> bool:
    return error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112)


def blob_sha(path: Path) -> str:
    """The git blob SHA-1 of a file: what the manifest lists for it."""
    digest = hashlib.sha1(b"blob %d\0" % path.stat().st_size)
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _format_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} GB"


@dataclass
class Manifest:
    """The library as LeagueSkins lists it: repo path -> (blob SHA, size).

    *commit* pins the downloads; None when the listing came from main (the
    tree API fallback), whose files are then fetched from main.
    """
    commit: Optional[str]
    files: Dict[str, Tuple[str, int]]
    etag: Optional[str] = None
    source: str = "manifest"


@dataclass
class SyncResult:
    complete: bool
    commit: Optional[str] = None
    downloaded: int = 0
    failed: int = 0
    removed: int = 0
    throttled: bool = False
    batched: int = 0  # of downloaded, those that came many per request
    batches: int = 0  # the requests they took
    pending: List[str] = field(default_factory=list)


class _DownloadConcurrency:
    """One bounded probe per large transfer; compare only committed bytes."""

    def __init__(self, workers: int, count: int, now: float):
        self.base = self.limit = workers
        self.maximum = (
            DOWNLOAD_PROBE_WORKERS
            if workers == DOWNLOAD_WORKERS and count >= DOWNLOAD_PROBE_MIN_FILES
            else workers
        )
        self.enabled = self.maximum != workers
        self.baseline = None
        self.start = now
        self.bytes = self.files = 0

    def observe(self, now: float, size: int, files: int, had_error: bool, remaining: int) -> None:
        if not self.enabled:
            return
        if had_error:
            self.limit = self.base
            self.enabled = False
            return
        self.bytes += size
        self.files += files
        elapsed = now - self.start
        if elapsed < DOWNLOAD_SAMPLE_S or self.files < DOWNLOAD_SAMPLE_FILES:
            return
        rate = self.bytes / elapsed
        if self.baseline is None:
            if remaining < DOWNLOAD_SAMPLE_FILES or not rate:
                self.enabled = False
                return
            self.baseline = rate
            self.limit = self.maximum
        elif rate < self.baseline * DOWNLOAD_PROBE_GAIN:
            self.limit = self.base
            self.enabled = False
        self.start = now
        self.bytes = self.files = 0


class SkinSync:
    """Brings the local library to the manifest's content."""

    def __init__(
        self,
        resolve: Callable[[str], Optional[Path]],
        roots: Iterable[Path],
        state_dir: Path,
        progress: Optional[ProgressCallback] = None,
        workers: int = DOWNLOAD_WORKERS,
    ):
        self.resolve = resolve
        self.roots = [Path(root) for root in roots]
        self.state_path = Path(state_dir) / STATE_FILE
        self.manifest_copy = Path(state_dir) / MANIFEST_COPY
        self.progress = progress
        self.workers = max(1, workers)
        self._local = threading.local()
        self._stop = threading.Event()
        self._last_progress = 0.0
        self._last_flush = 0.0

    # -- state ------------------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and isinstance(state.get("files"), dict):
                return state
        except (OSError, ValueError):
            pass
        return {"files": {}}

    def _save_state(self, state: dict) -> None:
        try:
            write_text_atomic(self.state_path, json.dumps(state, separators=(",", ":")))
        except OSError as e:
            log.warning(f"[SKINS] Could not save the sync state: {e}")

    # -- the manifest -----------------------------------------------------------
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": APP_USER_AGENT})
            self._local.session = session
        return session

    @staticmethod
    def _parse_manifest(data: dict, etag: Optional[str] = None) -> Optional[Manifest]:
        if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION:
            return None
        files: Dict[str, Tuple[str, int]] = {}
        entries = data.get("files")
        if not isinstance(entries, list):
            return None
        seen = set()
        for entry in entries:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                return None
            path, sha, size = entry
            if not isinstance(path, str) or "\\" in path or ":" in path:
                return None
            parts = path.split("/")
            if parts[0] not in SYNCED_FOLDERS:
                continue  # a folder Rose does not sync
            if len(parts) < 2 or any(not part or part.endswith((".", " ")) for part in parts):
                return None
            key = os.path.normcase(path)
            if (key in seen or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
                    or type(size) is not int or size < 0):
                return None
            seen.add(key)
            files[path] = (sha, size)
        if not any(path.startswith("skins/") for path in files):
            return None  # an empty or broken listing must never empty the library
        commit = data.get("commit")
        return Manifest(commit=str(commit) if commit else None, files=files, etag=etag)

    def _read_manifest_copy(self, etag: Optional[str]) -> Optional[Manifest]:
        try:
            cached = json.loads(self.manifest_copy.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and etag and cached.get("etag") == etag:
                return self._parse_manifest(cached.get("manifest"), etag)
        except (OSError, ValueError):
            pass
        return None

    def fetch_manifest(self, state: dict) -> Optional[Manifest]:
        """The manifest from raw.githubusercontent.com (an unchanged one is read
        from the local copy), else the tree API's listing, else None.

        None too while that host refuses downloads: the files of a tree listing
        would come from it as well."""
        if self._raw_blocked():
            return None
        headers = {}
        if state.get("manifest_etag") and self.manifest_copy.exists():
            headers["If-None-Match"] = state["manifest_etag"]
        try:
            response = self._session().get(MANIFEST_URL, headers=headers, timeout=30)
            if response.status_code == 304:
                manifest = self._read_manifest_copy(state.get("manifest_etag"))
                if manifest is not None:
                    log.info("[SKINS] The skin manifest is unchanged")
                    return manifest
                response = self._session().get(MANIFEST_URL, timeout=30)
            if response.status_code == 200:
                data = response.json()
                manifest = self._parse_manifest(data, response.headers.get("ETag"))
                if manifest is not None:
                    try:
                        cache = {"etag": manifest.etag, "manifest": data}
                        write_text_atomic(self.manifest_copy, json.dumps(cache, separators=(",", ":")))
                    except OSError as e:
                        log.debug(f"[SKINS] Could not keep a copy of the manifest: {e}")
                    log.info(
                        f"[SKINS] Skin manifest: {len(manifest.files)} files "
                        f"(commit {(manifest.commit or '?')[:8]})"
                    )
                    return manifest
                log.warning("[SKINS] The skin manifest could not be read")
            else:
                log.warning(f"[SKINS] Skin manifest unavailable (HTTP {response.status_code})")
                github_rate_limit.note_response(response, github_rate_limit.RAW)
                if self._raw_blocked():
                    return None
        except (requests.RequestException, ValueError) as e:
            log.warning(f"[SKINS] Skin manifest unavailable: {e}")
        return self._manifest_from_tree()

    @staticmethod
    def _raw_blocked() -> bool:
        until = github_rate_limit.blocked_until(github_rate_limit.RAW)
        if until <= time.time():
            return False
        log.info(f"[SKINS] No skin download before {time.strftime('%H:%M', time.localtime(until))} (GitHub's limit)")
        return True

    def _manifest_from_tree(self) -> Optional[Manifest]:
        """The repository listing from the tree API (one call), the manifest's fallback."""
        try:
            response = github_rate_limit.api_get(TREE_API_URL, self._session(), timeout=60)
        except requests.RequestException as e:
            log.warning(f"[SKINS] Repository listing unavailable: {e}")
            return None
        if response is None:
            return None
        if response.status_code != 200:
            log.warning(f"[SKINS] Repository listing unavailable (HTTP {response.status_code})")
            return None
        try:
            tree = response.json()
        except ValueError:
            return None
        if tree.get("truncated"):
            log.warning("[SKINS] The repository listing is truncated")
            return None
        files = [
            [entry["path"], entry["sha"], entry["size"]]
            for entry in tree.get("tree") or []
            if entry.get("type") == "blob" and entry.get("path", "").split("/", 1)[0] in SYNCED_FOLDERS
        ]
        manifest = self._parse_manifest({"version": MANIFEST_VERSION, "commit": None, "files": files})
        if manifest is not None:
            manifest.source = "tree"
            log.info(f"[SKINS] Repository listing (API): {len(manifest.files)} files")
        return manifest

    # -- progress ---------------------------------------------------------------
    def _emit(self, percent: float, message: Optional[str], force: bool = False) -> None:
        if not self.progress:
            return
        now = time.monotonic()
        if not force and now - self._last_progress < PROGRESS_INTERVAL_S:
            return
        self._last_progress = now
        self.progress(max(0.0, min(percent, 100.0)), message)

    # -- what is on disk --------------------------------------------------------
    def scan(self) -> Tuple[Dict[str, os.stat_result], List[str]]:
        """The files under the synced folders (case-normalized path -> size and
        times) and the folders that hold nothing.

        One walk: a folder's listing gives the size and times of its files, so
        no file is opened (looking each one up took 4s of every start, and
        walking the folders again for the files to remove 4s more)."""
        files: Dict[str, os.stat_result] = {}
        empty: List[str] = []
        folders = [str(root) for root in self.roots if root.is_dir()]
        while folders:
            folder = folders.pop()
            try:
                with os.scandir(folder) as entries:
                    listing = list(entries)
            except OSError:
                continue
            if not listing:
                empty.append(folder)
            for entry in listing:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    elif entry.is_file():
                        files[os.path.normcase(entry.path)] = entry.stat()
                except OSError:
                    continue
        return files, empty

    # -- what to download -------------------------------------------------------
    def plan(self, manifest: Manifest, state: dict,
             on_disk: Dict[str, os.stat_result]) -> Tuple[List[Tuple[str, Path, str, int]], List[str]]:
        """The files to download: missing from *on_disk* (scan), of another
        size, or whose content differs (hashed once when nothing was recorded
        for them), plus entries that cannot be placed in the library."""
        known: Dict[str, list] = state["files"]
        todo: List[Tuple[str, Path, str, int]] = []
        unresolved: List[str] = []
        to_hash: List[Tuple[str, Path, str, int, os.stat_result]] = []
        for path, (sha, size) in manifest.files.items():
            local = self.resolve(path)
            if local is None:
                unresolved.append(path)
                continue
            stat = on_disk.get(os.path.normcase(str(local)))
            if stat is None:
                todo.append((path, local, sha, size))
                continue
            record = known.get(path)
            if record and record[0] == sha and record[1] == stat.st_size and record[2] == stat.st_mtime_ns:
                continue
            if stat.st_size != size:
                todo.append((path, local, sha, size))
            else:
                to_hash.append((path, local, sha, size, stat))

        total = len(to_hash)
        if not total:
            return todo, unresolved

        def matches(local: Path, sha: str) -> bool:
            try:
                return blob_sha(local) == sha
            except OSError:
                return False

        # Hashed in parallel: reading many files is slowed per file (an
        # antivirus scans each one it opens), not by the hashing itself
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=max(self.workers, VERIFY_WORKERS), thread_name_prefix="SkinVerify") as pool:
            futures = {pool.submit(matches, entry[1], entry[2]): entry for entry in to_hash}
            for index, future in enumerate(as_completed(futures), 1):
                path, local, sha, size, stat = futures[future]
                if future.result():
                    known[path] = [sha, stat.st_size, stat.st_mtime_ns]
                else:
                    todo.append((path, local, sha, size))
                self._emit(5 + 10 * index / total, f"Verifying skin library... {index}/{total}")
        log.info(f"[SKINS] Verified {total} files already on disk in {time.monotonic() - started:.1f}s")
        return todo, unresolved

    # -- downloads --------------------------------------------------------------
    def _landed(self, state: dict, path: str, local: Path, sha: str) -> None:
        """Record a file that is in place, so an interrupted sync goes on from it."""
        try:
            stat = local.stat()
            state["files"][path] = [sha, stat.st_size, stat.st_mtime_ns]
        except OSError:
            pass
        if time.monotonic() - self._last_flush >= STATE_FLUSH_S:
            self._save_state(state)
            self._last_flush = time.monotonic()

    def _emit_transfer(self, done: int, total: int) -> None:
        self._emit(15 + 80 * done / total, f"Downloading skins... {_format_size(done)} / {_format_size(total)}")

    @staticmethod
    def _batches(todo: List[Entry]) -> Iterable[List[Entry]]:
        batch: List[Entry] = []
        size = 0
        for entry in todo:
            if batch and (len(batch) >= BATCH_FILES or size + entry[3] > BATCH_BYTES):
                yield batch
                batch, size = [], 0
            batch.append(entry)
            size += entry[3]
        if batch:
            yield batch

    def download_batched(self, state: dict, todo: List[Entry], result: SyncResult) -> List[Entry]:
        """Download *todo* many files per request (git_fetch), into *result*.

        Returns what is left for the file by file download: what the server
        did not give. result.pending is what no other request should be made for
        now (a refusal for GitHub's limit, a file that cannot be written)."""
        if not todo:
            return []
        total = sum(entry[3] for entry in todo) or 1
        log.info(f"[SKINS] Downloading {len(todo)} files ({_format_size(total)})")
        self._emit(15, f"Downloading {len(todo)} skin files...", force=True)
        self._last_flush = time.monotonic()
        started = time.monotonic()
        done = 0
        left: List[Entry] = []

        def landed(size: int) -> None:
            nonlocal done
            done += size
            self._emit_transfer(done, total)

        batches = list(self._batches(todo))
        for index, batch in enumerate(batches):
            missing, usable = self._download_batch(state, batch, result, landed)
            if self._stop.is_set() or not usable:
                missing = missing + [entry for later in batches[index + 1:] for entry in later]
            if self._stop.is_set():
                result.pending.extend(entry[0] for entry in missing)
                break
            left.extend(missing)
            if not usable:
                break
        if result.batched:
            seconds = time.monotonic() - started
            log.info(f"[SKINS] {result.batched} files ({_format_size(done)}) in {result.batches} request(s), {seconds:.1f}s")
        return left

    def _download_batch(self, state: dict, batch: List[Entry], result: SyncResult,
                        landed: Callable[[int], None]) -> Tuple[List[Entry], bool]:
        """One batch, asked for again from where it stopped when the connection
        drops. The entries it did not get, and whether to ask for more this way."""
        wanted: Dict[str, List[Entry]] = {}
        for entry in batch:
            wanted.setdefault(entry[2], []).append(entry)
        in_place: Dict[str, Path] = {}  # by SHA: the bases of the deltas
        refused: List[Entry] = []
        max_size = max(entry[3] for entry in batch)
        failures = 0
        usable = True
        for _ in range(BATCH_REQUESTS):
            if not wanted or failures >= DOWNLOAD_ATTEMPTS or self._stop.is_set():
                break
            before = len(wanted)
            detail = "the server sent only a part of them"
            try:
                with git_fetch.post_fetch(self._session(), REPOSITORY_URL, wanted, APP_USER_AGENT,
                                          SKIN_DOWNLOAD_STREAM_TIMEOUT_S) as response:
                    result.batches += 1
                    if github_rate_limit.is_limit(response):
                        self._throttled(response, result)
                        break
                    if response.status_code != 200:
                        detail = f"HTTP {response.status_code}"
                        if response.status_code < 500:
                            usable = False
                            log.warning(f"[SKINS] The files cannot be downloaded together ({detail})")
                            break
                        raise git_fetch.GitFetchError(detail)
                    for sha, data in git_fetch.read_blobs(
                            response.iter_content(git_fetch.CHUNK), len(wanted), max_size,
                            lambda name: self._read_landed(in_place.get(name))):
                        for entry in wanted.pop(sha, ()):
                            path, local, _, size = entry
                            if len(data) != size:
                                refused.append(entry)  # not the manifest's: never written
                            elif self._write(local, data, path, result):
                                in_place[sha] = local
                                result.downloaded += 1
                                result.batched += 1
                                self._landed(state, path, local, sha)
                                landed(size)
                        if self._stop.is_set():
                            break
            except git_fetch.BlobUnavailable as e:
                gone = wanted.pop(e.sha, None)
                log.info(f"[SKINS] {e}")
                if gone is not None:
                    refused.extend(gone)
                    failures += 1  # each costs a request: a few are asked around, not hundreds
                    continue
                detail = str(e)
            except (git_fetch.GitFetchError, requests.RequestException) as e:
                detail = str(e)
            if not wanted or self._stop.is_set():
                break
            # A connection that drops now and then still gets everything
            failures = 1 if len(wanted) < before else failures + 1
            log.info(f"[SKINS] A download of {before} files stopped with {len(wanted)} left: {detail}")
            if failures < DOWNLOAD_ATTEMPTS:
                time.sleep(min(2 ** (failures - 1), 4))
        if wanted and usable and not self._stop.is_set():
            usable = False
            log.warning(f"[SKINS] {len(wanted)} files could not be downloaded together")
        return refused + [entry for entries in wanted.values() for entry in entries], usable

    @staticmethod
    def _read_landed(local: Optional[Path]) -> Optional[bytes]:
        try:
            return None if local is None else local.read_bytes()
        except OSError:
            return None

    def _write(self, local: Path, data: bytes, path: str, result: SyncResult) -> bool:
        """Put a checked file in place. One that cannot be written is left as it
        is: downloading it another way would not help."""
        try:
            with atomic_write(local, "wb", durable=False) as handle:
                handle.write(data)
            return True
        except OSError as e:
            result.pending.append(path)
            result.failed += 1
            log.warning(f"[SKINS] Could not write {path}: {e}")
            if _disk_full(e):
                self._stop.set()
                log.error("[SKINS] The disk is full - the rest is downloaded at a later start")
            return False

    def _throttled(self, response: requests.Response, result: SyncResult) -> None:
        """GitHub refuses downloads: stop asking, this way or another."""
        self._stop.set()
        github_rate_limit.note_response(response, github_rate_limit.RAW)
        self._say_throttled(f"HTTP {response.status_code}", result)

    @staticmethod
    def _say_throttled(detail: Optional[str], result: SyncResult) -> None:
        if not result.throttled:
            result.throttled = True
            log.warning(f"[SKINS] GitHub is throttling the downloads ({detail}) - "
                        "the rest is downloaded at a later start")

    def _urls(self, manifest: Manifest, path: str) -> List[str]:
        quoted = quote(path)
        urls = [f"{RAW_BASE}/{manifest.commit}/{quoted}"] if manifest.commit else []
        # A commit rewritten away from the history is gone: main still has the file
        urls.append(f"{RAW_BASE}/main/{quoted}")
        return urls

    def _download(self, manifest: Manifest, path: str, local: Path, sha: str, size: int) -> Tuple[str, Optional[str]]:
        """("ok"|"failed"|"unreachable"|"throttled"|"skipped", detail) for one file.

        The file is hashed as it streams (the blob SHA covers a header with
        the size, which the manifest gives) and only replaces the one on disk
        when it matches.
        """
        detail = None
        outcome = "failed"
        for url in self._urls(manifest, path):
            for attempt in range(DOWNLOAD_ATTEMPTS):
                if self._stop.is_set():
                    return "skipped", None
                try:
                    with self._session().get(url, stream=True, timeout=SKIN_DOWNLOAD_STREAM_TIMEOUT_S) as response:
                        if response.status_code in (403, 429):
                            self._stop.set()
                            github_rate_limit.note_response(response, github_rate_limit.RAW)
                            return "throttled", f"HTTP {response.status_code}"
                        if response.status_code == 404:
                            detail = "HTTP 404"
                            break  # the next url
                        response.raise_for_status()
                        digest = hashlib.sha1(b"blob %d\0" % size)
                        with atomic_write(local, "wb", durable=False) as handle:
                            for chunk in response.iter_content(chunk_size=CHUNK):
                                if chunk:
                                    handle.write(chunk)
                                    digest.update(chunk)
                            if digest.hexdigest() != sha:
                                # raised inside the block: the file on disk is left as it was
                                raise _ContentMismatch()
                        return "ok", None
                except _ContentMismatch:
                    detail = "content differs from the manifest"
                    break  # the next url (main may hold it after a history rewrite)
                except (requests.RequestException, OSError) as e:
                    detail = str(e)
                    outcome = ("unreachable" if isinstance(e, (requests.ConnectionError, requests.Timeout))
                               else "failed")
                    if attempt + 1 < DOWNLOAD_ATTEMPTS:
                        self._local.download_retried = True
                        time.sleep(min(2 ** attempt, 4))
            if outcome == "unreachable":
                break  # the other url is on the same host
        return outcome, detail

    def _download_with_retry_status(
        self, manifest: Manifest, entry: Tuple[str, Path, str, int],
    ) -> Tuple[str, Optional[str], bool]:
        self._local.download_retried = False
        outcome, detail = self._download(manifest, *entry)
        return outcome, detail, self._local.download_retried

    def download(self, manifest: Manifest, state: dict, todo: List[Entry],
                 result: Optional[SyncResult] = None) -> SyncResult:
        """Download *todo* file by file, into *result*."""
        if result is None:
            result = SyncResult(complete=False, commit=manifest.commit)
        if not todo:
            result.complete = not result.pending
            return result
        total_bytes = sum(size for _, _, _, size in todo) or 1
        done_bytes = 0
        log.info(f"[SKINS] Downloading {len(todo)} files one by one ({_format_size(total_bytes)})")
        self._emit(15, f"Downloading {len(todo)} skin files...", force=True)
        settled = unreachable = 0
        self._last_flush = time.monotonic()
        concurrency = _DownloadConcurrency(self.workers, len(todo), self._last_flush)
        remaining = iter(todo)
        with ThreadPoolExecutor(max_workers=concurrency.maximum, thread_name_prefix="SkinSync") as pool:
            futures = {}
            while True:
                while len(futures) < concurrency.limit and not self._stop.is_set():
                    entry = next(remaining, None)
                    if entry is None:
                        break
                    futures[pool.submit(self._download_with_retry_status, manifest, entry)] = entry
                if not futures:
                    break
                completed, _ = wait(futures, return_when=FIRST_COMPLETED)
                verified_bytes = verified_files = 0
                had_error = False
                for future in completed:
                    path, local, sha, size = futures.pop(future)
                    try:
                        outcome, detail, retried = future.result()
                    except Exception as e:  # a worker must never take the sync down
                        outcome, detail, retried = "failed", str(e), False
                    had_error |= retried or outcome != "ok"
                    done_bytes += size
                    settled += 1
                    unreachable = unreachable + 1 if outcome == "unreachable" else 0
                    if outcome == "ok":
                        verified_bytes += size
                        verified_files += 1
                        result.downloaded += 1
                        self._landed(state, path, local, sha)
                    else:
                        result.pending.append(path)
                        if outcome in ("failed", "unreachable"):
                            result.failed += 1
                            log.warning(f"[SKINS] Could not download {path}: {detail}")
                            if unreachable == UNREACHABLE_FILES:
                                self._stop.set()
                                log.warning("[SKINS] GitHub cannot be reached - "
                                            "the rest is downloaded at a later start")
                        elif outcome == "throttled":
                            self._stop.set()
                            self._say_throttled(detail, result)
                    self._emit_transfer(done_bytes, total_bytes)
                previous_limit = concurrency.limit
                concurrency.observe(
                    time.monotonic(), verified_bytes, verified_files, had_error,
                    len(todo) - settled,
                )
                if concurrency.limit != previous_limit and not self._stop.is_set():
                    log.debug(f"[SKINS] Download concurrency: {previous_limit} → {concurrency.limit}")
        result.pending.extend(path for path, *_ in remaining)
        result.complete = not result.pending
        return result

    # -- files no longer in the library -----------------------------------------
    def _completed_files(self, state: dict) -> Dict[str, str]:
        completed = state.get("completed_files")
        if isinstance(completed, dict):
            return completed
        # Older releases only recorded whether the last sync was complete.
        # Their download cache is a usable baseline only in that case.
        if state.get("complete") is not True:
            return {}
        return {
            path: record[0] for path, record in state["files"].items()
            if isinstance(record, list) and record and isinstance(record[0], str)
        }

    def _finish_sync(self, manifest: Manifest, state: dict, empty: List[str]) -> int:
        """Retire previously synced, unmodified files after a complete sync,
        then the folders of *empty* (scan) a killed sync left with nothing in them."""
        expected = {os.path.normcase(path) for path in manifest.files}
        completed = {path: sha for path, (sha, _) in manifest.files.items()}
        removed = 0
        # Files an incomplete sync downloaded are not in completed_files yet.
        # Still only an unmodified file (same blob) is removed
        candidates = {
            path: record[0] for path, record in state["files"].items()
            if isinstance(record, list) and record and isinstance(record[0], str)
        }
        candidates.update(self._completed_files(state))
        for path, sha in candidates.items():
            if os.path.normcase(os.path.normpath(path)) in expected:
                continue
            local = self.resolve(path)
            if local is None or is_junction(local) or local.is_symlink():
                continue
            root = next((root for root in self.roots if root in local.parents), None)
            if root is None:
                continue
            if any(is_junction(folder) or folder.is_symlink() for folder in local.parents if root in folder.parents):
                continue
            try:
                if not local.is_file() or blob_sha(local) != sha:
                    continue
                local.unlink()
            except FileNotFoundError:
                continue
            except OSError as e:
                # A locked file can be retired on the next complete sync.
                completed[path] = sha
                log.debug(f"[SKINS] Could not remove {local}: {e}")
                continue
            removed += 1
            for folder in local.parents:
                if folder == root:
                    break
                try:
                    folder.rmdir()
                except OSError:
                    break
        roots = {os.path.normcase(str(root)) for root in self.roots}
        for folder in empty:
            # Up the tree while a folder goes: only an empty one does
            while os.path.normcase(folder) not in roots:
                try:
                    os.rmdir(folder)
                except OSError:
                    break
                folder = os.path.dirname(folder)
        known = state["files"]
        for path in [p for p in known if p not in manifest.files]:
            del known[path]
        state["completed_files"] = completed
        if removed:
            log.info(f"[SKINS] Removed {removed} files no longer in the library")
        return removed

    # -- temp files a killed sync left behind -----------------------------------
    def _remove_stale_temps(self, on_disk: Dict[str, os.stat_result]) -> None:
        """Delete atomic_write temp files (.<name>.<random>.tmp) from an interrupted sync.

        A hard kill skips atomic_write's cleanup, and _finish_sync only retires
        files a sync recorded, so a partial download would stay on disk forever.
        The scan lists them (before this sync has downloaded anything).
        """
        for local in [path for path in on_disk if os.path.basename(path).startswith(".") and path.endswith(".tmp")]:
            del on_disk[local]
            try:
                os.unlink(local)
            except OSError as e:
                log.debug(f"[SKINS] Could not remove stale temp file {local}: {e}")

    # -- all of it --------------------------------------------------------------
    def run(self) -> Optional[SyncResult]:
        """Sync the library; None when no listing could be read (nothing changed)."""
        self._emit(0, "Checking for skin updates...", force=True)
        state = self._load_state()
        manifest = self.fetch_manifest(state)
        if manifest is None:
            return None
        state["completed_files"] = self._completed_files(state)
        self._emit(5, "Checking skin library...", force=True)
        on_disk, empty = self.scan()
        self._remove_stale_temps(on_disk)
        todo, unresolved = self.plan(manifest, state, on_disk)
        result = SyncResult(complete=False, commit=manifest.commit)
        left = self.download_batched(state, todo, result)
        if len(left) > SINGLE_FILES:
            log.warning(f"[SKINS] {len(left) - SINGLE_FILES} files are left for a later start")
            result.pending.extend(entry[0] for entry in left[SINGLE_FILES:])
        self.download(manifest, state, left[:SINGLE_FILES], result)
        if unresolved:
            result.pending.extend(unresolved)
            result.failed += len(unresolved)
            result.complete = False
        if result.complete:
            self._emit(95, "Cleaning up removed skins...", force=True)
            result.removed = self._finish_sync(manifest, state, empty)
        state["manifest_etag"] = manifest.etag if manifest.source == "manifest" else None
        state["commit"] = manifest.commit
        state["complete"] = result.complete
        self._save_state(state)
        if result.complete:
            self._emit(100, "Skins ready" if result.downloaded else "Skins already up to date", force=True)
        elif result.throttled:
            self._emit(100, f"Skins partly updated ({len(result.pending)} left for a later start)", force=True)
        else:
            self._emit(100, f"{len(result.pending)} skin files could not be downloaded", force=True)
        log.info(
            f"[SKINS] Sync {'complete' if result.complete else 'incomplete'}: {result.downloaded} downloaded, "
            f"{len(result.pending)} pending, {result.removed} removed"
        )
        return result
