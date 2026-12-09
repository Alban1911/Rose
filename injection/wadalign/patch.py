#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Write a patch into the game's WADs in place, and take it back out
(WadAlign's tools/swap_wad.py --applied, made safe to run inside Rose).

While a patch is applied, the original bytes of its slots are in
<state dir>/applied.bin and applied.json says where they go back: the json's
presence marks a patch as applied (the record). Both are written, flushed and
renamed into place before the first byte of a game file changes, so a Rose that
is killed or crashes leaves what the next restore needs (Rose restores at its
next start). The record is only dropped once nothing of the patch is left in
the game's files, or when it cannot be read at all (the build then refuses a
game file that still holds a patch: see build.GameFilesPatched).

Nothing is written unless every WAD is the version the patch was built for
(same size, same header and table of contents) and every slot still holds the
game's bytes. The patch's hosts (Global, the maps) are written first and the
champions' WADs last, and taken back out in the reverse order, stopping at the
first WAD that cannot be restored: the game never finds a champion's skin0.bin
linking to files that are not there.

A slot's bytes always keep the slot's XXH3_64, so a table of contents that did
not change means the slot's original bytes are still the right ones: restore
writes them back whatever the slot holds now (the patch's bytes, or a slot left
half-written by a crash). A WAD whose table changed, or that is gone from a
game folder that is still there, was replaced by a game update or a repair:
there is nothing of ours left in it. A WAD whose whole folder is gone (a drive
not mounted, the game moved) is kept for later, and looked for in the game's
current folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from pathlib import Path
from typing import Callable, List, Optional

from utils.core.logging import get_logger

from .build import Patch
from .wad import read_head_and_toc

log = get_logger()

STATE_VERSION = 1
STATE_JSON = "applied.json"
STATE_BIN = "applied.bin"

# A WAD another program holds (an antivirus scan, the game) is retried this
# long before giving up
LOCK_RETRY_S = 0.25


class PatchError(Exception):
    """The patch cannot be written, or taken back out."""


class WadLocked(PatchError):
    """A game WAD is held by another program (League, an antivirus)."""


class PatchRecordLost(PatchError):
    """The record of an applied patch cannot be used: what it changed in the
    game's files cannot be put back (a repair of the game does)."""


def _sha256(data: bytes) -> str:
    # Not XXH3: a slot's original and patched bytes have the same XXH3_64 by design.
    return hashlib.sha256(data).hexdigest()


def _toc_id(path: str) -> str:
    """Hash of a WAD's header and table of contents: which version of it the game has."""
    head, toc = read_head_and_toc(path)
    return _sha256(head + toc)


def _write_durably(path: Path, data: bytes) -> None:
    """Write *path* whole or not at all: a temporary file, flushed, renamed over it."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _open_rw(path: str, timeout: float, cancelled: Optional[Callable[[], bool]]):
    """*path* opened for writing, retried while another program holds it."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return open(path, "r+b")
        except PermissionError as e:
            if time.monotonic() >= deadline or (cancelled and cancelled()):
                raise WadLocked(f"{os.path.basename(path)} is in use by another program") from e
            time.sleep(LOCK_RETRY_S)


def _keep_times(path: str, times_ns) -> None:
    """Give *path* back its access and modification times (best effort)."""
    if not times_ns:
        return
    try:
        os.utime(path, ns=tuple(times_ns))
    except OSError as e:
        log.debug(f"[WADALIGN] Could not keep {os.path.basename(path)}'s times: {e}")


class PatchStore:
    """The patch applied to the game's WADs, if any, and its originals."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self._json = self.state_dir / STATE_JSON
        self._bin = self.state_dir / STATE_BIN

    def applied(self) -> bool:
        return self._json.exists()

    def applied_skins(self) -> List[str]:
        try:
            return list(json.loads(self._json.read_text(encoding="utf-8")).get("skins", []))
        except (OSError, ValueError):
            return []

    # -- apply

    def apply(self, patch: Patch, *, lock_timeout: float = 5.0,
              cancelled: Optional[Callable[[], bool]] = None) -> None:
        """Write *patch* into the game's WADs, its slots' original bytes saved first.

        *cancelled* is asked before each WAD is written (and while one is held
        by another program): when it says so, the patch is taken back out.
        Raises PatchError (nothing written, or everything taken back out) when
        it cannot.
        """
        if self.applied():
            raise PatchError("a patch is already applied: restore it first")

        originals = bytearray()
        state_wads = []
        final_dir = Path(patch.final_dir) if patch.final_dir else None
        for w in patch.wads:
            try:
                if os.path.getsize(w.game) != w.size or _toc_id(w.game) != w.toc_sha256:
                    raise PatchError(f"{os.path.basename(w.game)} is not the version the patch was built for "
                                     "(did the game update?)")
                rows = []
                with open(w.game, "rb") as f:
                    for s in w.slots:
                        if len(s.data) != s.csz or _sha256(s.data) != s.new_sha256:
                            raise PatchError(f"{os.path.basename(w.game)}: the patch's slot at {s.off} is damaged")
                        f.seek(s.off)
                        cur = f.read(s.csz)
                        if _sha256(cur) != s.orig_sha256:
                            raise PatchError(f"{os.path.basename(w.game)}: the slot at {s.off} no longer holds "
                                             "the game's own bytes")
                        rows.append({"off": s.off, "csz": s.csz, "orig_at": len(originals),
                                     "orig_sha256": s.orig_sha256, "new_sha256": s.new_sha256})
                        originals += cur
                st = os.stat(w.game)
            except PermissionError as e:
                raise WadLocked(f"{os.path.basename(w.game)} is in use by another program") from e
            except (OSError, ValueError, struct.error) as e:
                raise PatchError(f"cannot read {os.path.basename(w.game)}: {e}") from e
            row = {"game": w.game, "size": w.size, "toc_sha256": w.toc_sha256,
                   "times_ns": [st.st_atime_ns, st.st_mtime_ns], "slots": rows}
            if final_dir is not None:
                try:
                    row["rel"] = Path(w.game).relative_to(final_dir).as_posix()
                except ValueError:
                    pass
            state_wads.append(row)

        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            _write_durably(self._bin, bytes(originals))
            _write_durably(self._json, json.dumps({
                "version": STATE_VERSION,
                "bin_sha256": _sha256(bytes(originals)),
                "skins": patch.skins,
                "final_dir": str(final_dir) if final_dir else "",
                "applied_at": time.time(),
                "wads": state_wads,
            }, indent=2).encode("utf-8"))
        except OSError as e:
            # Nothing of the game's changed yet
            self.discard()
            raise PatchError(f"cannot save the game's original bytes: {e}") from e

        try:
            for w, sw in zip(patch.wads, state_wads):
                if cancelled and cancelled():
                    raise PatchError("cancelled: the game started, or the injection was stopped")
                with _open_rw(w.game, lock_timeout, cancelled) as f:
                    for s in w.slots:
                        f.seek(s.off)
                        f.write(s.data)
                    f.flush()
                    os.fsync(f.fileno())
                    for s in w.slots:
                        f.seek(s.off)
                        if _sha256(f.read(s.csz)) != s.new_sha256:
                            raise PatchError(f"{os.path.basename(w.game)}: the slot at {s.off} did not take the patch")
                _keep_times(w.game, sw["times_ns"])
        except BaseException as e:
            log.warning(f"[WADALIGN] Writing the patch failed ({e}): taking it back out")
            try:
                self.restore(lock_timeout=max(lock_timeout, 10.0))
            except Exception as re:  # noqa: BLE001 - the record stays for the next restore
                log.error(f"[WADALIGN] Could not take the patch back out yet: {re}")
            if isinstance(e, PatchError):
                raise
            if isinstance(e, PermissionError):
                raise WadLocked(str(e)) from e
            if isinstance(e, OSError):
                raise PatchError(f"writing the patch failed: {e}") from e
            raise

    # -- restore

    def _locate(self, w: dict, state: dict, final_dir: Optional[Path]) -> Optional[str]:
        """Where the WAD of record row *w* is now: its recorded path when the file
        is there, else the same file under the game's current DATA/FINAL (the
        game moved), else its recorded path while its folder is there (the file
        is gone: a game update); None when no folder of it is there."""
        game = w["game"]
        if os.path.isfile(game):
            return game
        if final_dir is not None and w.get("rel") and os.path.normcase(str(final_dir)) != \
                os.path.normcase(state.get("final_dir", "")):
            moved = os.path.join(str(final_dir), *w["rel"].split("/"))
            if os.path.isfile(moved):
                log.info(f"[WADALIGN] {os.path.basename(game)}: the game moved to {final_dir}")
                return moved
        if os.path.isdir(os.path.dirname(game)):
            return game
        return None

    def restore(self, *, lock_timeout: float = 10.0,
                cancelled: Optional[Callable[[], bool]] = None,
                final_dir: Optional[Path] = None) -> bool:
        """Put back the original bytes of the applied patch's slots.

        True when nothing of the patch is left in the game's WADs. False when a
        WAD could not be restored yet (in use, its folder not there, the record
        not readable right now): it and the WADs written before it stay in the
        record for a later restore. *final_dir* is the game's current
        DATA/FINAL, where a WAD is looked for when its recorded folder is gone.

        Raises PatchRecordLost when the record cannot be used at all (it is
        dropped then: the game's files need a repair if it changed them).
        """
        if not self.applied():
            return True
        try:
            state = json.loads(self._json.read_text(encoding="utf-8"))
            originals = self._bin.read_bytes()
        except FileNotFoundError as e:
            if not self.applied():
                return True  # restored meanwhile
            self.discard()
            raise PatchRecordLost(f"the saved original bytes are gone ({e})") from e
        except ValueError as e:
            self.discard()
            raise PatchRecordLost(f"the record of the applied patch cannot be read ({e})") from e
        except OSError as e:
            # Most often an antivirus scanning it: the record stays for later
            log.warning(f"[WADALIGN] The record of the applied patch cannot be read right now: {e}")
            return False
        if not isinstance(state, dict) or not isinstance(state.get("wads"), list):
            self.discard()
            raise PatchRecordLost("the record of the applied patch is not one this Rose knows")
        if state.get("bin_sha256") != _sha256(originals):
            self.discard()
            raise PatchRecordLost("the saved original bytes are damaged")

        wads = list(state["wads"])
        # Champions first, hosts last: a WAD that cannot be restored stops the
        # restore, so no champion is left linking to hosts already restored
        for i in range(len(wads) - 1, -1, -1):
            w = wads[i]
            name = os.path.basename(w.get("game", "?"))
            try:
                game = self._locate(w, state, final_dir)
                if game is None:
                    raise PatchError(f"its folder is not there ({os.path.dirname(w['game'])})")
                if not os.path.exists(game):
                    log.info(f"[WADALIGN] {name} is gone (game update or repair): nothing to restore")
                    continue
                if os.path.getsize(game) != w["size"] or _toc_id(game) != w["toc_sha256"]:
                    log.info(f"[WADALIGN] {name} is another version now (game update or repair): nothing to restore")
                    continue
                with open(game, "rb") as f:
                    changed = False
                    for s in w["slots"]:
                        f.seek(s["off"])
                        if _sha256(f.read(s["csz"])) != s["orig_sha256"]:
                            changed = True
                            break
                if not changed:
                    log.debug(f"[WADALIGN] {name} already holds the game's own bytes")
                    _keep_times(game, w.get("times_ns"))
                    continue
                put_back = 0
                with _open_rw(game, lock_timeout, cancelled) as f:
                    for s in w["slots"]:
                        orig = originals[s["orig_at"]:s["orig_at"] + s["csz"]]
                        f.seek(s["off"])
                        if _sha256(f.read(s["csz"])) == s["orig_sha256"]:
                            continue
                        f.seek(s["off"])
                        f.write(orig)
                        put_back += 1
                    f.flush()
                    os.fsync(f.fileno())
                    for s in w["slots"]:
                        f.seek(s["off"])
                        if _sha256(f.read(s["csz"])) != s["orig_sha256"]:
                            raise PatchError(f"{name}: the slot at {s['off']} did not take its original bytes")
                _keep_times(game, w.get("times_ns"))
                log.debug(f"[WADALIGN] Restored {name} ({put_back} slot(s))")
            except (PatchError, OSError, ValueError, KeyError, TypeError, struct.error) as e:
                log.warning(f"[WADALIGN] Could not restore {name} yet: {e}")
                state["wads"] = wads[:i + 1]
                try:
                    _write_durably(self._json, json.dumps(state, indent=2).encode("utf-8"))
                except OSError as we:
                    # The full record stays: restoring a WAD twice is harmless
                    log.warning(f"[WADALIGN] Could not update the record: {we}")
                return False
        self.discard()
        return True

    def discard(self) -> None:
        """Forget the applied patch (once nothing of it is left in the game's files).

        The json goes first: without it, nothing counts as applied."""
        for p in (self._json, self._bin):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
