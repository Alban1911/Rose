#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub requests that respect GitHub's rate limits.

Without a login, GitHub allows 60 API calls per hour per IP, and an answer that
nothing changed (304) still counts. Rose reads its updates, game hashes and
skin library from raw.githubusercontent.com and github.com instead, which do not
count; the API is only a fallback. When GitHub refuses a call for its limit,
the time it gives back is saved, and no API call is made again before it: the
launcher relaunched right away would otherwise spend its next call on the same
refusal.

raw.githubusercontent.com can refuse downloads too (429). Its wait is saved the
same way but apart from the API's: one being refused says nothing of the other.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import requests

from config import APP_USER_AGENT
from utils.core.atomic_file import write_text_atomic
from utils.core.logging import get_logger
from utils.core.paths import get_state_dir

log = get_logger()

# How long to wait when GitHub refuses without saying until when
DEFAULT_BACKOFF_S = 15 * 60
# The longest wait honored (a broken clock or header must not block for days)
MAX_BACKOFF_S = 2 * 60 * 60

# The limits, by the name their wait is saved under
API = "blocked_until"
RAW = "raw_blocked_until"

_lock = threading.Lock()


def _state_file() -> Path:
    return get_state_dir() / "github_api_limit.json"


def _load() -> dict:
    try:
        data = json.loads(_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def blocked_until(limit: str = API) -> float:
    """The time (epoch seconds) before which *limit* allows no request, 0 when none."""
    try:
        until = float(_load().get(limit, 0))
    except (ValueError, TypeError):
        return 0.0
    # A time far ahead comes from a broken clock: ignore it
    return until if until - time.time() <= MAX_BACKOFF_S else 0.0


def api_allowed() -> bool:
    return blocked_until() <= time.time()


def _retry_after_until(value: Optional[str], now: float) -> Optional[float]:
    """The time a Retry-After header gives (seconds or an HTTP date), None when unreadable."""
    value = (value or "").strip()
    try:
        if value.isdecimal():
            return now + min(int(value), MAX_BACKOFF_S)
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return min(max(date.timestamp(), now), now + MAX_BACKOFF_S)
    except (ValueError, TypeError, OverflowError):
        return None


def _refusal_until(response: requests.Response) -> Optional[float]:
    """Until when GitHub refuses requests, when this answer is a rate-limit refusal."""
    if response.status_code not in (403, 429):
        return None
    headers = response.headers
    remaining = headers.get("X-RateLimit-Remaining")
    retry_after = headers.get("Retry-After")
    if response.status_code == 403 and remaining != "0" and not retry_after:
        return None  # forbidden for another reason
    now = time.time()
    until = _retry_after_until(retry_after, now)
    if until is not None:
        return until
    reset = headers.get("X-RateLimit-Reset")
    if reset and reset.isdigit() and remaining == "0":
        return min(float(reset), now + MAX_BACKOFF_S)
    return now + DEFAULT_BACKOFF_S


def is_limit(response: requests.Response) -> bool:
    """Whether GitHub refuses this request for its limit, and not for another reason."""
    return _refusal_until(response) is not None


def note_response(response: requests.Response, limit: str = API) -> None:
    """Record a rate-limit refusal from GitHub (its API, or the host of *limit*)."""
    until = _refusal_until(response)
    if until is None:
        return
    with _lock:
        already = blocked_until(limit)
        if until <= already:
            return
        try:
            write_text_atomic(_state_file(), json.dumps({**_load(), limit: until}))
        except OSError as e:
            log.debug(f"[GitHub] Could not save the rate limit: {e}")
    if already > time.time():
        return  # said already: parallel downloads are refused together
    what = "API rate limit reached - no API call" if limit == API else "Download limit reached - no download"
    log.warning(f"[GitHub] {what} before {datetime.fromtimestamp(until).strftime('%H:%M')}")


def api_get(url: str, session: Optional[requests.Session] = None, **kwargs) -> Optional[requests.Response]:
    """GET a GitHub API url, or None while GitHub's rate limit refuses calls
    (the refusal is recorded; other errors raise as requests does)."""
    if not api_allowed():
        log.info(
            f"[GitHub] API call skipped until {datetime.fromtimestamp(blocked_until()).strftime('%H:%M')} "
            f"(rate limit): {url}"
        )
        return None
    headers = {"User-Agent": APP_USER_AGENT, "Accept": "application/vnd.github+json", **kwargs.pop("headers", {})}
    response = (session or requests).get(url, headers=headers, **kwargs)
    note_response(response)
    return response
