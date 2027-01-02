#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Write a patch into the game's WADs (or their shadow copies, see shadow.py)
and take it back out (WadAlign's tools/swap_wad.py --applied, made safe to run
inside Rose).

While a patch is applied, the original bytes of its slots are kept and
applied.json says where they go back: the json's presence marks a patch as
applied (the record). The originals are in <state dir>/originals.pack, where a
patch built ahead puts them before the threshold (keep_originals: a store of
slots' bytes by their digest, so the threshold copies nothing), else in
<state dir>/applied.bin, written with the record. All of it is written and
flushed to disk before the first byte of a game file (or shadow copy) changes,
so a Rose that is killed or crashes leaves what the next restore needs (Rose
restores at its next start). The record is only dropped once nothing of the
patch is left in the WADs it was written to, or when it cannot be read at all
(the build then refuses a game file that still holds a patch: see
build.GameFilesPatched). A record whose WAD rows name a shadow copy restores
that copy; the game's own WAD was never modified.

The WAD files themselves are not flushed to disk when a patch is written
(they are when it is taken out): the game reads what was written either way,
and after a power cut the record and the originals, which are on disk, put
back whatever the slots then hold.

Nothing is written, nor recorded, unless every WAD can be opened for writing,
is the version the patch was built for (same size, same header and table of
contents) and every slot still holds the game's bytes. The patch's hosts (Global, the maps) are written first and the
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

import contextlib
import hashlib
import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from utils.core.logging import get_logger

from .build import Patch
from .wad import content_digest, head_and_toc_of, read_head_and_toc

log = get_logger()

# 2: slots are told by wad.content_digest (orig_digest, new_digest), where 1
# kept a SHA-256 (orig_sha256, new_sha256), and an original can be in the pack
STATE_VERSION = 2
STATE_JSON = "applied.json"
STATE_BIN = "applied.bin"
STATE_PACK = "originals.pack"
# The pack is started over above this size, when no patch is applied
PACK_LIMIT = 512 * 1024 * 1024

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


def _same(row: dict, which: str, data: bytes) -> bool:
    """Whether *data* is the bytes a record row names (*which*: "orig" or
    "new"), by the digest the record was written with."""
    if f"{which}_digest" in row:
        return content_digest(data) == row[f"{which}_digest"]
    return _sha256(data) == row.get(f"{which}_sha256")  # a record of version 1


class OriginalsPack:
    """Slots' original bytes, kept by their digest: one file, appended to.

    A patch built ahead adds the bytes of its slots here before the threshold,
    so applying it copies nothing. The same slot is kept once however many
    patches use it. Each entry is [magic][digest: 16 bytes][size: u64][bytes]:
    the file reads back alone, and what a crash left half-written at its end
    is not an entry (the next entry is written over it).

    An entry only counts (has) once this object has seen its bytes on disk:
    it wrote and flushed them, or read them back and they match their digest.
    One an earlier Rose left is read back by add, ahead of the threshold, so a
    file damaged since (a power cut, a disk fault) is found before anything
    relies on it, and written again. The file is what is true: when it is not
    the size this object left it at, it is read again and nothing it holds
    counts until seen again.
    """

    _MAGIC = b"RWO1"
    _HEAD = 4 + 16 + 8

    def __init__(self, path: Path):
        self.path = Path(path)
        self._index: Optional[dict] = None  # digest -> (offset of the bytes, size)
        self._end = 0  # where the last whole entry ends
        self._size = 0  # the file's size when it was last read or written here
        self._checked: set = set()  # the digests whose bytes this object saw on disk
        # A build ahead adds to it while the injection may ask what it holds
        self._lock = threading.RLock()

    def size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def _scan(self) -> None:
        """Read the entries the file holds (its headers); changes nothing in it."""
        index: dict = {}
        end = 0
        size = self.size()
        try:
            with open(self.path, "rb") as f:
                while end + self._HEAD <= size:
                    f.seek(end)
                    head = f.read(self._HEAD)
                    n = struct.unpack_from("<Q", head, 20)[0] if len(head) == self._HEAD else 0
                    if len(head) != self._HEAD or head[:4] != self._MAGIC or end + self._HEAD + n > size:
                        break
                    index[head[4:20].hex()] = (end + self._HEAD, n)
                    end += self._HEAD + n
        except FileNotFoundError:
            size = 0
        except OSError as e:
            log.debug(f"[WADALIGN] The kept originals cannot be read: {e}")
            index, end = {}, 0
        self._index, self._end, self._size = index, end, size
        self._checked = set()

    def refresh(self) -> None:
        """Read the file again if it is not as this object left it."""
        with self._lock:
            if self._index is None or self.size() != self._size:
                self._scan()

    def has(self, digest: str) -> bool:
        """Whether the bytes under *digest* are kept, and were seen on disk
        (as of the last refresh, add or read)."""
        with self._lock:
            return digest in self._checked

    def _read(self, digest: str) -> Optional[bytes]:
        where = (self._index or {}).get(digest)
        if where is None:
            return None
        try:
            with open(self.path, "rb") as f:
                f.seek(where[0])
                data = f.read(where[1])
        except OSError:
            return None
        return data if len(data) == where[1] and content_digest(data) == digest else None

    def add(self, items: List[tuple]) -> None:
        """Keep each (digest, bytes): on disk, and counted, before it returns."""
        with self._lock:
            self.refresh()
            new = {}
            for digest, data in items:
                if digest in self._checked or digest in new:
                    continue
                if content_digest(data) != digest:
                    continue  # never under a name that is not its own
                if digest in self._index and self._read(digest) is not None:
                    self._checked.add(digest)  # an earlier Rose kept it, and it reads back
                    continue
                new[digest] = data
            if not new:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            added = {}
            at = self._end
            with open(self.path, "r+b" if self.path.exists() else "w+b") as f:
                f.truncate(at)  # what a crash left half-written goes
                f.seek(at)
                for digest, data in new.items():
                    f.write(self._MAGIC + bytes.fromhex(digest) + struct.pack("<Q", len(data)))
                    f.write(data)
                    added[digest] = (at + self._HEAD, len(data))
                    at += self._HEAD + len(data)
                f.flush()
                os.fsync(f.fileno())
            # An entry counts once it is on disk
            self._index.update(added)
            self._checked.update(added)
            self._end = self._size = at

    def read(self, digest: str) -> Optional[bytes]:
        """The bytes kept under *digest*, checked; None when they are not there."""
        with self._lock:
            self.refresh()
            data = self._read(digest)
            if data is None:
                self._scan()  # the file is what is true, not what this object remembers of it
                data = self._read(digest)
            if data is not None:
                self._checked.add(digest)
            return data

    def start_over(self) -> None:
        with self._lock:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                log.debug(f"[WADALIGN] The kept originals could not be cleared: {e}")
                return
            self._index, self._end, self._size, self._checked = {}, 0, 0, set()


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

    def __init__(self, state_dir: Path, shadow=None):
        self.state_dir = Path(state_dir)
        self._json = self.state_dir / STATE_JSON
        self._bin = self.state_dir / STATE_BIN
        self.pack = OriginalsPack(self.state_dir / STATE_PACK)
        # When given, the patch is written into shadow copies of the game's
        # WADs and DATA/FINAL is pointed at them while the game loads, so the
        # game's own files are never modified (see shadow.py).
        self.shadow = shadow
        # A patch is applied, taken out, or has its originals kept, one at a
        # time: the pack is never started over under a patch that relies on it
        self._lock = threading.RLock()

    def applied(self) -> bool:
        return self._json.exists()

    def applied_skins(self) -> List[str]:
        try:
            return list(json.loads(self._json.read_text(encoding="utf-8")).get("skins", []))
        except (OSError, ValueError):
            return []

    # -- ahead of the threshold

    def keep_originals(self, patch: Patch) -> None:
        """Keep, ahead of the threshold, the game's own bytes of the slots a
        patch built ahead changes (those it still carries), on disk: applying
        it then has nothing to copy. The patch lets go of them."""
        items = [(s.orig_digest, s.orig) for w in patch.wads for s in w.slots if s.orig is not None]
        with self._lock:
            try:
                if not self.applied() and self.pack.size() > PACK_LIMIT:
                    self.pack.start_over()  # nothing applied needs what it holds
                self.pack.add(items)
            except OSError as e:
                log.debug(f"[WADALIGN] Could not keep the game's bytes ahead: {e} (the threshold saves them)")
        for w in patch.wads:
            for s in w.slots:
                s.orig = None

    # -- apply

    def apply(self, patch: Patch, *, lock_timeout: float = 5.0,
              cancelled: Optional[Callable[[], bool]] = None) -> None:
        """Write *patch* into the game's WADs, its slots' original bytes saved first.

        *cancelled* is asked before each WAD is written (and while one is held
        by another program): when it says so, the patch is taken back out.
        Raises PatchError (nothing written, or everything taken back out) when
        it cannot.
        """
        with self._lock:
            self._apply(patch, lock_timeout, cancelled)

    def _apply(self, patch: Patch, lock_timeout: float,
               cancelled: Optional[Callable[[], bool]]) -> None:
        if self.applied():
            raise PatchError("a patch is already applied: restore it first")

        shadow = self.shadow
        targets: Optional[dict] = None
        if shadow is not None:
            from .shadow import ShadowError

            try:
                targets = shadow.prepare(patch, cancelled)
            except ShadowError as e:
                if str(e) == "cancelled":
                    raise PatchError("cancelled: the game started, or the injection was stopped") from e
                raise PatchError(f"cannot prepare the shadow WADs: {e}") from e

        recorded = False
        try:
            # Each WAD is opened once, for the checks and for the write: a WAD
            # another program holds is found before anything is recorded
            with contextlib.ExitStack() as opened:
                files, state_wads, originals = self._checked(
                    patch, opened, lock_timeout, cancelled, targets)
                try:
                    self.state_dir.mkdir(parents=True, exist_ok=True)
                    _write_durably(self._bin, originals)
                    _write_durably(self._json, json.dumps({
                        "version": STATE_VERSION,
                        "bin_digest": content_digest(originals),
                        "skins": patch.skins,
                        "final_dir": patch.final_dir or "",
                        "applied_at": time.time(),
                        "wads": state_wads,
                    }, indent=2).encode("utf-8"))
                except OSError as e:
                    # Nothing of the game's changed yet
                    self.discard()
                    raise PatchError(f"cannot save the game's original bytes: {e}") from e
                recorded = True

                for w, sw, f in zip(patch.wads, state_wads, files):
                    if cancelled and cancelled():
                        raise PatchError("cancelled: the game started, or the injection was stopped")
                    for s in w.slots:
                        f.seek(s.off)
                        f.write(s.data)
                    # Handed to Windows, not flushed to disk: the game reads
                    # what was written, and the record and the originals, which
                    # are on disk, put back whatever the slots hold after a
                    # power cut (see restore)
                    f.close()
                    # The shadow copy keeps its times; the game's own WAD is
                    # never touched
                    _keep_times(sw.get("shadow") or w.game, sw["times_ns"])
                if shadow is not None:
                    if cancelled and cancelled():
                        raise PatchError("cancelled: the game started, or the injection was stopped")
                    from .shadow import ShadowError

                    try:
                        shadow.activate(patch, targets or {}, cancelled)
                    except ShadowError as e:
                        if str(e) == "cancelled":
                            raise PatchError("cancelled: the game started, or the injection was stopped") from e
                        raise PatchError(f"cannot show the shadow WADs: {e}") from e
            for w in patch.wads:
                for s in w.slots:
                    s.orig = None  # saved: nothing holds them in memory
        except BaseException as e:
            if not recorded:
                raise  # nothing of the game's changed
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

    def _checked(self, patch: Patch, opened: contextlib.ExitStack, lock_timeout: float,
                 cancelled: Optional[Callable[[], bool]], targets: Optional[dict] = None):
        """The patch's WADs, open for writing (closed by *opened*), once each
        is the version the patch was built for and each slot holds the game's
        own bytes; the record's rows, and the originals no build kept ahead.

        With *targets*, the WADs are the shadow copies the patch is written
        into, and each record row names its copy.  Raises PatchError: nothing
        was written."""
        files, state_wads, originals = [], [], bytearray()
        final_dir = Path(patch.final_dir) if patch.final_dir else None
        self.pack.refresh()  # what is kept ahead, as the file is now
        for w in patch.wads:
            name = os.path.basename(w.game)
            target = targets.get(w.game) if targets else None
            path = target or w.game
            try:
                if target is not None:
                    # The game's own file must still be the version the copy
                    # (and the patch) was made for: a game update or repair
                    # since the copy was prepared leaves the copy stale.
                    with open(w.game, "rb") as orig:
                        if (os.fstat(orig.fileno()).st_size != w.size
                                or _sha256(b"".join(head_and_toc_of(orig, name))) != w.toc_sha256):
                            raise PatchError(
                                f"{name} is not the version the patch was built for (did the game update?)")
                        for s in w.slots:
                            orig.seek(s.off)
                            if content_digest(orig.read(s.csz)) != s.orig_digest:
                                raise PatchError(
                                    f"{name}: the slot at {s.off} no longer holds the game's own bytes")
                f = _open_rw(path, lock_timeout, cancelled)
                opened.callback(f.close)
                st = os.fstat(f.fileno())
                if st.st_size != w.size or _sha256(b"".join(head_and_toc_of(f, name))) != w.toc_sha256:
                    raise PatchError(f"{name} is not the version the patch was built for (did the game update?)")
                rows = []
                for s in w.slots:
                    if len(s.data) != s.csz or content_digest(s.data) != s.new_digest:
                        raise PatchError(f"{name}: the patch's slot at {s.off} is damaged")
                    f.seek(s.off)
                    cur = f.read(s.csz)
                    if content_digest(cur) != s.orig_digest:
                        raise PatchError(f"{name}: the slot at {s.off} no longer holds the game's own bytes")
                    row = {"off": s.off, "csz": s.csz,
                           "orig_digest": s.orig_digest, "new_digest": s.new_digest}
                    if self.pack.has(s.orig_digest):
                        row["packed"] = True  # kept ahead (keep_originals): nothing to copy
                    else:
                        row["orig_at"] = len(originals)
                        originals += cur
                    rows.append(row)
            except PermissionError as e:
                raise WadLocked(f"{name} is in use by another program") from e
            except (OSError, ValueError, struct.error) as e:
                raise PatchError(f"cannot read {name}: {e}") from e
            row = {"game": w.game, "size": w.size, "toc_sha256": w.toc_sha256,
                   "times_ns": [st.st_atime_ns, st.st_mtime_ns], "slots": rows}
            if target is not None:
                row["shadow"] = str(target)
            if final_dir is not None:
                try:
                    row["rel"] = Path(w.game).relative_to(final_dir).as_posix()
                except ValueError:
                    pass
            files.append(f)
            state_wads.append(row)
        return files, state_wads, bytes(originals)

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
                final_dir: Optional[Path] = None, quiet: bool = False) -> bool:
        """Put back the original bytes of the applied patch's slots.

        True when nothing of the patch is left in the game's WADs. False when a
        WAD could not be restored yet (in use, its folder not there, the record
        not readable right now): it and the WADs written before it stay in the
        record for a later restore. *final_dir* is the game's current
        DATA/FINAL, where a WAD is looked for when its recorded folder is gone.
        *quiet* keeps the expected retries of a restore (a WAD the game holds)
        from filling the log; a lost record is still reported.

        Raises PatchRecordLost when the record cannot be used at all (it is
        dropped then: the game's files need a repair if it changed them).
        """
        with self._lock:
            try:
                result = self._restore(lock_timeout, cancelled, final_dir, quiet)
            finally:
                if self.shadow is not None:
                    try:
                        self.shadow.detach()
                    except Exception as e:  # noqa: BLE001 - the next start recovers it
                        log.debug(f"[WADALIGN] Could not put the game's DATA/FINAL back: {e}")
            return result

    def _restore(self, lock_timeout: float, cancelled: Optional[Callable[[], bool]],
                 final_dir: Optional[Path], quiet: bool = False) -> bool:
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
            (log.debug if quiet else log.warning)(
                f"[WADALIGN] The record of the applied patch cannot be read right now: {e}")
            return False
        if not isinstance(state, dict) or not isinstance(state.get("wads"), list):
            self.discard()
            raise PatchRecordLost("the record of the applied patch is not one this Rose knows")
        bin_ok = (state["bin_digest"] == content_digest(originals) if "bin_digest" in state
                  else state.get("bin_sha256") == _sha256(originals))
        if not bin_ok:
            self.discard()
            raise PatchRecordLost("the saved original bytes are damaged")
        # The originals kept ahead, read (and checked) before anything is put back
        packed: dict = {}
        for w in state["wads"]:
            for row in w.get("slots", []) if isinstance(w, dict) else []:
                if isinstance(row, dict) and row.get("packed") and row.get("orig_digest") not in packed:
                    kept = self.pack.read(row.get("orig_digest", ""))
                    if kept is None:
                        self.discard()
                        raise PatchRecordLost("the original bytes kept ahead are gone or damaged")
                    packed[row["orig_digest"]] = kept

        def original(row: dict) -> bytes:
            if row.get("packed"):
                return packed[row["orig_digest"]]
            return originals[row["orig_at"]:row["orig_at"] + row["csz"]]

        wads = list(state["wads"])
        # Champions first, hosts last: a WAD that cannot be restored stops the
        # restore, so no champion is left linking to hosts already restored
        for i in range(len(wads) - 1, -1, -1):
            w = wads[i]
            name = os.path.basename(w.get("game", "?"))
            try:
                shadow = w.get("shadow")
                if shadow:
                    # A shadow copy is restored in place; the game's own WAD
                    # was never modified
                    game = shadow
                    if not os.path.isfile(game):
                        log.info(f"[WADALIGN] {name}'s shadow copy is gone: nothing to restore")
                        continue
                else:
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
                        if not _same(s, "orig", f.read(s["csz"])):
                            changed = True
                            break
                if not changed:
                    log.debug(f"[WADALIGN] {name} already holds the game's own bytes")
                    _keep_times(game, w.get("times_ns"))
                    continue
                put_back = 0
                with _open_rw(game, lock_timeout, cancelled) as f:
                    for s in w["slots"]:
                        orig = original(s)
                        f.seek(s["off"])
                        if _same(s, "orig", f.read(s["csz"])):
                            continue
                        f.seek(s["off"])
                        f.write(orig)
                        put_back += 1
                    f.flush()
                    os.fsync(f.fileno())
                    for s in w["slots"]:
                        f.seek(s["off"])
                        if not _same(s, "orig", f.read(s["csz"])):
                            raise PatchError(f"{name}: the slot at {s['off']} did not take its original bytes")
                _keep_times(game, w.get("times_ns"))
                log.debug(f"[WADALIGN] Restored {name} ({put_back} slot(s))")
            except (PatchError, OSError, ValueError, KeyError, TypeError, struct.error) as e:
                (log.debug if quiet else log.warning)(f"[WADALIGN] Could not restore {name} yet: {e}")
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
        """Forget the applied patch (once nothing of it is left in the WADs it was written to).

        The json goes first: without it, nothing counts as applied."""
        for p in (self._json, self._bin):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
