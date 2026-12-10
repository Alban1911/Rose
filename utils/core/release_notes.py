"""The notes of a Rose release, as GitHub publishes them: the settings' Patch notes.

Read once a day at most for a version and kept in the user's data folder, so
opening the notes again (or offline) asks GitHub nothing.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from utils.core.logging import get_logger
from utils.core.paths import get_user_data_dir
from utils.download import github_rate_limit

log = get_logger()

RELEASE_OF_TAG_API = "https://api.github.com/repos/Alban1911/Rose/releases/tags/{tag}"
LATEST_RELEASE_API = "https://api.github.com/repos/Alban1911/Rose/releases/latest"
KEPT_FOR_S = 24 * 3600


def _cache_file() -> Path:
    return get_user_data_dir() / "release_notes.json"


def _read_cache() -> dict:
    try:
        data = json.loads(_cache_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(cache: dict) -> None:
    try:
        path = _cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        log.debug(f"[RELEASE] Could not keep the release notes: {e}")


def _fetch(url: str, timeout: float) -> Optional[dict]:
    """A release as GitHub lists it; None when there is none at *url*. Raises on any other failure."""
    response = github_rate_limit.api_get(url, timeout=timeout)
    if response is None:
        raise RuntimeError("GitHub's rate limit refuses calls for now")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    release = response.json()
    return release if isinstance(release, dict) else None


def _notes(release: dict, version: str, of_this_version: bool) -> dict:
    return {
        "version": str(release.get("tag_name") or release.get("name") or version),
        "name": str(release.get("name") or release.get("tag_name") or ""),
        "body": str(release.get("body") or ""),
        "url": str(release.get("html_url") or ""),
        "publishedAt": str(release.get("published_at") or ""),
        # False: this version has no release of its own (a build made ahead of
        # one): these are the latest release's notes
        "ofThisVersion": of_this_version,
    }


def release_notes(version: str, timeout: float = 10.0) -> dict:
    """The notes of the release *version* ({"version", "name", "body", "url",
    "publishedAt", "ofThisVersion"}), or of the latest release when this
    version has none. With "error" (and the notes kept earlier, if any) when
    GitHub cannot be read."""
    version = str(version or "").strip()
    cache = _read_cache()
    kept = cache.get(version) if isinstance(cache.get(version), dict) else None
    if kept and time.time() - float(kept.get("readAt") or 0) < KEPT_FOR_S:
        return kept
    try:
        release = _fetch(RELEASE_OF_TAG_API.format(tag=quote(version, safe="")), timeout) if version else None
        notes = _notes(release, version, True) if release else None
        if notes is None:
            latest = _fetch(LATEST_RELEASE_API, timeout)
            if latest is None:
                raise RuntimeError("no release found")
            notes = _notes(latest, version, False)
    except Exception as e:  # noqa: BLE001 - the notes kept earlier are shown, or the error
        log.info(f"[RELEASE] Could not read the release notes of {version or 'the latest release'}: {e}")
        return {**(kept or {"version": version, "body": ""}), "error": str(e)}
    notes["readAt"] = time.time()
    cache[version] = notes
    _write_cache(cache)
    return notes
