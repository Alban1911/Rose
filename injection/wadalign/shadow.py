#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the game against shadow copies of the WADs a patch changes.

Riot Vanguard's in-match check hashes the game's WAD files at their usual
paths.  The game keeps the WADs it loaded open (read-only, without delete
sharing), so once the game has started the patched bytes cannot be written
back into the files it has open.  The game's original files are therefore
never modified:

- the WADs a patch changes are copied under ``<League>/.rose_shadow/copies``
  (kept between games, so applying a patch only writes its changed slots into
  the copies);
- when the injection applies a patch, the game's ``DATA/FINAL`` folder is
  renamed aside and a directory junction to a hard-linked shadow tree is put
  in its place: unmodified WADs in the tree are hard links to the game's own
  files, the changed ones are hard links to their copies;
- after the game has loaded its assets (InProgress + the loaded delay), the
  junction is removed and the game's own ``DATA/FINAL`` folder is put back at
  its path.  The game's already-open handles still read the shadow files;
  Riot Vanguard looking at the files on disk sees the game's own WADs;
- the patch is taken back out of the shadow copies after the game exits, so
  they are clean for the next game.

The marker in the Rose state directory is written before ``DATA/FINAL`` is
touched and is used by recover() after a crash: the game's own folder is put
back at its path before anything else looks at the game's files.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from utils.core.logging import get_logger

from .build import Patch, WadPatch
from .patch import _toc_id, _write_durably
from .wad import content_digest

log = get_logger()

MARKER_NAME = "shadow.json"
SHADOW_DIR_NAME = ".rose_shadow"
# How much of the copied WADs is kept between games (oldest copies are
# removed first when it is exceeded).  Between games the working copies are
# the game's own WADs byte for byte, so they only cost disk space.
CACHE_LIMIT_BYTES = 6 * 1024 * 1024 * 1024
# A copy that fails to be removed because the game still has it open is
# left for the next cleanup attempt.
TREE_RETRY_S = 0.05
_COPY_CHUNK = 8 * 1024 * 1024


class ShadowError(Exception):
    """The shadow overlay could not be prepared, activated or put back."""


def _is_junction(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


def _norm(path: os.PathLike | str) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _create_junction(target: Path, link: Path) -> None:
    """Make *link* a directory junction to *target* (no admin required)."""
    try:
        import _winapi  # type: ignore[import-not-found]
        _winapi.CreateJunction(str(target), str(link))
    except Exception as e:
        raise ShadowError(f"cannot create the shadow junction at {link}: {e}") from e


class ShadowOverlay:
    """The shadow copies of patched WADs and the DATA/FINAL junction."""

    def __init__(self, state_dir: Path, final_dir: Optional[Path]):
        self.state_dir = Path(state_dir)
        self.final_dir = Path(final_dir) if final_dir is not None else None
        self.marker = self.state_dir / MARKER_NAME
        if self.final_dir is not None:
            # Beside the game folder (the League root), not inside Game: the
            # anti-cheat looks at the installed game's files, and hard links
            # need the same volume as the game's WADs.
            game_dir = self.final_dir.parent.parent
            self.shadow_root = game_dir.parent / SHADOW_DIR_NAME
            self.copies_dir = self.shadow_root / "copies"
            self.tree_dir = self.shadow_root / "tree"
            self.clean_dir = self.shadow_root / "clean"
        else:
            self.shadow_root = None
            self.copies_dir = None
            self.tree_dir = None
            self.clean_dir = None
        self._lock = threading.RLock()
        self._copy_lock = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}
        # Background prefetch state: key -> (thread, done event)
        self._prefetch: Dict[str, Tuple[threading.Thread, threading.Event]] = {}

    # -- marker ---------------------------------------------------------

    def _read_marker(self) -> Optional[dict]:
        try:
            data = json.loads(self.marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log.warning(f"[SHADOW] The shadow marker cannot be read: {e}")
            return None
        if not isinstance(data, dict) or not data.get("final_dir"):
            log.warning("[SHADOW] The shadow marker is not one this Rose knows")
            return None
        return data

    def _write_marker(self, data: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _write_durably(self.marker, json.dumps(data, indent=2).encode("utf-8"))

    def has_marker(self) -> bool:
        """Whether a shadow overlay is active or still waits for its tree to go."""
        try:
            return self.marker.exists()
        except OSError:
            return False

    def active(self) -> bool:
        """Whether DATA/FINAL currently points at the shadow tree."""
        marker = self._read_marker()
        return bool(marker and not marker.get("detached"))

    # -- working copies -------------------------------------------------

    def _relative(self, canonical: str) -> str:
        if self.final_dir is None:
            raise ShadowError("the game folder is not known")
        rel = os.path.relpath(os.path.abspath(canonical), os.path.abspath(self.final_dir))
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
            raise ShadowError(f"{canonical} is not inside the game's DATA/FINAL folder")
        return rel

    def copy_path(self, canonical: str) -> Path:
        if self.copies_dir is None:
            raise ShadowError("the game folder is not known")
        return self.copies_dir / self._relative(canonical)

    def _key(self, canonical: str) -> str:
        return _norm(canonical)

    def _key_lock(self, canonical: str) -> threading.Lock:
        key = self._key(canonical)
        with self._copy_lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = threading.Lock()
            return lock

    @staticmethod
    def _slots_clean(path: Path, wad: WadPatch) -> bool:
        try:
            with open(path, "rb") as f:
                for s in wad.slots:
                    f.seek(s.off)
                    data = f.read(s.csz)
                    if len(data) != s.csz or content_digest(data) != s.orig_digest:
                        return False
            return True
        except OSError:
            return False

    def _valid_copy(self, wad: WadPatch, check_slots: bool = True) -> bool:
        path = self.copy_path(wad.game)
        try:
            if not path.is_file():
                return False
            if path.stat().st_size != wad.size:
                log.debug(f"[SHADOW] The cached copy of {Path(wad.game).name} has another size")
                return False
            if _toc_id(str(path)) != wad.toc_sha256:
                log.debug(f"[SHADOW] The cached copy of {Path(wad.game).name} is another version")
                return False
        except (OSError, ValueError):
            return False
        if check_slots and not self._slots_clean(path, wad):
            log.debug(f"[SHADOW] The cached copy of {Path(wad.game).name} does not hold the game's bytes")
            return False
        return True

    def _copy_now(self, wad: WadPatch, cancelled=None) -> Path:
        canonical = Path(wad.game)
        if self.final_dir is None or self.copies_dir is None:
            raise ShadowError("the game folder is not known")
        if _is_junction(self.final_dir) or not self.final_dir.is_dir():
            raise ShadowError("DATA/FINAL is not the game's own folder")
        if cancelled is not None and cancelled():
            raise ShadowError("cancelled")
        try:
            st = canonical.stat()
        except OSError as e:
            raise ShadowError(f"cannot read {canonical.name}: {e}") from e
        if st.st_size != wad.size:
            raise ShadowError(f"{canonical.name} changed since the patch was built")
        try:
            if _toc_id(str(canonical)) != wad.toc_sha256:
                raise ShadowError(f"{canonical.name} changed since the patch was built")
        except (OSError, ValueError) as e:
            raise ShadowError(f"cannot check {canonical.name}: {e}") from e
        target = self.copy_path(wad.game)
        tmp = target.with_name(f"{target.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(canonical, "rb") as src, open(tmp, "wb") as dst:
                while True:
                    if cancelled is not None and cancelled():
                        raise ShadowError("cancelled")
                    chunk = src.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)
            try:
                shutil.copystat(canonical, tmp)
            except OSError:
                pass
            if cancelled is not None and cancelled():
                raise ShadowError("cancelled")
            os.replace(tmp, target)
        except ShadowError:
            raise
        except OSError as e:
            raise ShadowError(f"cannot copy {canonical.name}: {e}") from e
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        try:
            ok_size = target.stat().st_size == wad.size
            ok_toc = ok_size and _toc_id(str(target)) == wad.toc_sha256
        except (OSError, ValueError):
            ok_size = ok_toc = False
        if not ok_toc:
            raise ShadowError(f"the copy of {canonical.name} is not the game's own file")
        self._touch(target)
        log.debug(f"[SHADOW] Copied {canonical.name} for the shadow overlay")
        return target

    @staticmethod
    def _touch(path: Path) -> None:
        try:
            os.utime(path, None)
        except OSError:
            pass

    def _start_prefetch(self, wad: WadPatch) -> None:
        if self.final_dir is None or self.copies_dir is None:
            return
        if _is_junction(self.final_dir) or not self.final_dir.is_dir():
            return
        key = self._key(wad.game)
        with self._copy_lock:
            existing = self._prefetch.get(key)
            if existing is not None and existing[0].is_alive():
                return
            done = threading.Event()

            def run() -> None:
                try:
                    with self._key_lock(wad.game):
                        if not self._valid_copy(wad, check_slots=True):
                            self._copy_now(wad)
                except BaseException as e:  # noqa: BLE001 - prepared again at the threshold
                    log.debug(f"[SHADOW] Could not copy {Path(wad.game).name} ahead: {e}")
                finally:
                    done.set()

            thread = threading.Thread(target=run, daemon=True, name="ShadowPrefetch")
            self._prefetch[key] = (thread, done)
        thread.start()

    def prefetch(self, wads: Iterable[WadPatch]) -> None:
        """Start copying game WADs in the background (the game is not running)."""
        if self.final_dir is None:
            return
        for wad in wads:
            self._start_prefetch(wad)

    def prefetch_paths(self, paths: Iterable[os.PathLike | str]) -> None:
        """Start copying game WADs in the background when no patch is known
        yet (the hosts: Global and the map).  The copy is validated by its
        size and table of contents here; the patch checks its slots before it
        writes them."""
        if self.final_dir is None:
            return
        for path in paths:
            wad_path = Path(path)
            try:
                if not wad_path.is_file():
                    continue
                wad = WadPatch(str(wad_path), wad_path.stat().st_size, _toc_id(str(wad_path)))
            except (OSError, ValueError) as e:
                log.debug(f"[SHADOW] Cannot prepare {wad_path.name} ahead: {e}")
                continue
            self._start_prefetch(wad)

    def _ensure_copy(self, wad: WadPatch, cancelled=None) -> Path:
        key = self._key(wad.game)
        with self._copy_lock:
            entry = self._prefetch.get(key)
        if entry is not None:
            thread, _done = entry
            if thread.is_alive():
                # Wait for the background copy, still honouring cancellation
                # (the game starting, Rose closing).
                while thread.is_alive():
                    if cancelled is not None and cancelled():
                        raise ShadowError("cancelled")
                    time.sleep(TREE_RETRY_S)
            if not thread.is_alive():
                thread.join(0)
                with self._copy_lock:
                    if self._prefetch.get(key) is entry:
                        self._prefetch.pop(key, None)
        lock = self._key_lock(wad.game)
        with lock:
            if self._valid_copy(wad, check_slots=True):
                self._touch(self.copy_path(wad.game))
                return self.copy_path(wad.game)
            log.info(f"[SHADOW] Copying {Path(wad.game).name} for the shadow overlay")
            return self._copy_now(wad, cancelled)

    def prepare(self, patch: Patch, cancelled=None) -> Dict[str, str]:
        """Make sure every WAD of *patch* has a clean copy to write the patch into.

        Returns the mapping {game WAD path: copy path}; the game's own files
        are never written.
        """
        targets: Dict[str, str] = {}
        for wad in patch.wads:
            copy = self._ensure_copy(wad, cancelled)
            targets[wad.game] = str(copy)
        self._prune(set(map(_norm, targets.values())))
        return targets

    # -- cache pruning --------------------------------------------------

    def _prune(self, keep: set, limit: int = CACHE_LIMIT_BYTES) -> None:
        if self.copies_dir is None or not self.copies_dir.is_dir():
            return
        files: List[Tuple[float, int, Path]] = []
        total = 0
        for root, _dirs, names in os.walk(self.copies_dir):
            for name in names:
                if ".tmp-" in name:
                    # A copy interrupted by a crash or a killed Rose (another
                    # process) is discarded; one of this process is still being
                    # written by its thread.
                    pid = name.rsplit(".tmp-", 1)[-1].split("-", 1)[0]
                    if pid.isdigit() and int(pid) != os.getpid():
                        try:
                            (Path(root) / name).unlink()
                        except OSError:
                            pass
                    continue
                p = Path(root) / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, p))
                total += st.st_size
        if total <= limit:
            return
        files.sort()
        for _mtime, size, p in files:
            if total <= limit:
                break
            if _norm(p) in keep:
                continue
            try:
                p.unlink()
                total -= size
            except OSError:
                pass  # open in a game or another process: kept for later

    # -- overlay tree / swap -------------------------------------------

    def _remove_tree(self) -> bool:
        if self.tree_dir is None or not self.tree_dir.exists():
            return True
        try:
            shutil.rmtree(self.tree_dir)
            return True
        except OSError as e:
            log.debug(f"[SHADOW] The shadow tree cannot be removed yet: {e}")
            return False

    def _build_tree(self, targets: Dict[str, str], cancelled=None) -> None:
        if self.final_dir is None or self.tree_dir is None:
            raise ShadowError("the game folder is not known")
        if _is_junction(self.final_dir) or not self.final_dir.is_dir():
            raise ShadowError("DATA/FINAL is not the game's own folder")
        if not self._remove_tree():
            raise ShadowError("a previous shadow overlay is still in use by the game")
        by_norm = {_norm(src): Path(dst) for src, dst in targets.items()}
        try:
            self.tree_dir.mkdir(parents=True, exist_ok=False)
            for root, _dirs, names in os.walk(self.final_dir):
                if cancelled is not None and cancelled():
                    raise ShadowError("cancelled")
                rel_dir = os.path.relpath(root, self.final_dir)
                dst_dir = self.tree_dir if rel_dir == os.curdir else self.tree_dir / rel_dir
                dst_dir.mkdir(parents=True, exist_ok=True)
                for name in names:
                    if cancelled is not None and cancelled():
                        raise ShadowError("cancelled")
                    src = Path(root) / name
                    dst = dst_dir / name
                    link_src = by_norm.get(_norm(src), src)
                    try:
                        os.link(link_src, dst)
                    except OSError as e:
                        raise ShadowError(f"cannot link {src.name} into the shadow tree: {e}") from e
        except Exception:
            shutil.rmtree(self.tree_dir, ignore_errors=True)
            raise

    def activate(self, patch: Patch, targets: Dict[str, str], cancelled=None) -> None:
        """Point DATA/FINAL at the shadow tree for the game to load from."""
        with self._lock:
            marker = self._read_marker()
            if marker is not None:
                if not marker.get("detached"):
                    raise ShadowError("a shadow overlay is already active")
                # A detached marker is only waiting for the tree's leftovers
                if not self._remove_tree():
                    raise ShadowError("a previous shadow overlay is still in use by the game")
                try:
                    self.marker.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    raise ShadowError(f"cannot clear the previous shadow marker: {e}") from e
            if self.final_dir is None or self.tree_dir is None or self.clean_dir is None:
                raise ShadowError("the game folder is not known")
            if _is_junction(self.final_dir):
                raise ShadowError("DATA/FINAL is not the game's own folder")
            # The game's own folder moves under the shadow root, outside the
            # game's DATA folder, until DATA/FINAL is put back
            clean_dir = self.clean_dir
            if clean_dir.exists() or _is_junction(clean_dir):
                raise ShadowError("a previous DATA/FINAL backup is still there")
            self._build_tree(targets, cancelled)
            marker_data = {
                "version": 1,
                "final_dir": str(self.final_dir),
                "clean_dir": str(clean_dir),
                "tree_dir": str(self.tree_dir),
                "wads": list(targets.keys()),
                "detached": False,
            }
            try:
                self._write_marker(marker_data)
                # Renaming the real folder itself works while no game runs;
                # the path is then a junction whose target may be swapped later
                os.rename(self.final_dir, clean_dir)
                try:
                    _create_junction(self.tree_dir, self.final_dir)
                except Exception:
                    os.rename(clean_dir, self.final_dir)
                    raise
            except Exception:
                try:
                    self.marker.unlink()
                except OSError:
                    pass
                self._remove_tree()
                if not self.final_dir.exists() and clean_dir.exists():
                    try:
                        os.rename(clean_dir, self.final_dir)
                    except OSError:
                        pass
                raise
            log.info("[SHADOW] DATA/FINAL now shows the patched shadow WADs")

    def detach(self) -> bool:
        """Put the game's own DATA/FINAL folder back at its path.

        The game's open handles keep reading the shadow tree; files opened by
        path afterwards are the game's own.  True when DATA/FINAL is the real
        folder again (or no overlay was active).
        """
        with self._lock:
            marker = self._read_marker()
            if marker is None:
                return True
            final = Path(marker.get("final_dir", ""))
            clean = Path(marker.get("clean_dir", ""))
            tree = Path(marker.get("tree_dir", ""))
            if not marker.get("final_dir") or not marker.get("clean_dir"):
                log.warning("[SHADOW] The shadow marker has no folder paths")
                return False
            if marker.get("detached"):
                self._finish_cleanup(marker)
                return True
            if _is_junction(final):
                try:
                    os.rmdir(final)
                except OSError as e:
                    log.warning(f"[SHADOW] Cannot remove the shadow junction yet: {e}")
                    return False
            if clean.exists():
                if final.exists():
                    # Both are real directories: do not guess which one the
                    # game's files are in
                    log.warning("[SHADOW] Both DATA/FINAL and its backup exist: leaving them")
                    return False
                renamed = False
                last: Optional[OSError] = None
                for _ in range(5):
                    try:
                        os.rename(clean, final)
                        renamed = True
                        break
                    except OSError as e:
                        last = e
                        time.sleep(TREE_RETRY_S)
                if not renamed:
                    # Put the junction back so the running game (if any) keeps
                    # finding its files, and retry later.
                    try:
                        _create_junction(tree, final)
                    except Exception:
                        pass
                    log.warning(f"[SHADOW] Cannot put the game's DATA/FINAL back yet: {last}")
                    return False
            elif not final.exists():
                log.warning("[SHADOW] The game's DATA/FINAL folder is missing")
                return False
            marker["detached"] = True
            try:
                self._write_marker(marker)
            except OSError as e:
                log.debug(f"[SHADOW] Could not update the shadow marker: {e}")
            log.info("[SHADOW] DATA/FINAL is the game's own folder again")
            self._finish_cleanup(marker)
            return True

    def _finish_cleanup(self, marker: dict) -> bool:
        """Once detached, remove the tree (and marker) if the game let go of it."""
        tree = Path(marker.get("tree_dir") or (self.tree_dir or ""))
        if str(tree) and str(tree) != "." and tree.exists():
            if not self._remove_tree_path(tree):
                return False
        try:
            self.marker.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.debug(f"[SHADOW] Could not clear the shadow marker yet: {e}")
            return False
        return True

    @staticmethod
    def _remove_tree_path(tree: Path) -> bool:
        try:
            shutil.rmtree(tree)
            return True
        except OSError as e:
            log.debug(f"[SHADOW] The shadow tree cannot be removed yet: {e}")
            return False

    def cleanup(self) -> None:
        """Detach if needed and prune the working copies."""
        with self._lock:
            self.detach()
            self._prune(set())

    # -- recovery -------------------------------------------------------

    @staticmethod
    def recover(state_dir: Path) -> Optional["ShadowOverlay"]:
        """Put DATA/FINAL back after a Rose crash.  Never raises.

        Returns the overlay object (so the restored patch can later clean up
        its tree and copies) or None when there was no marker.
        """
        marker_path = Path(state_dir) / MARKER_NAME
        try:
            if not marker_path.exists():
                return None
            try:
                data = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                log.warning(f"[SHADOW] Could not read the shadow marker at startup: {e}")
                return None
            if not isinstance(data, dict) or not data.get("final_dir"):
                log.warning("[SHADOW] The shadow marker at startup is not one this Rose knows")
                return None
            overlay = ShadowOverlay(state_dir, Path(data["final_dir"]))
            if not overlay.detach():
                log.warning("[SHADOW] Could not put the game's DATA/FINAL back at startup; retried later")
            else:
                log.info("[SHADOW] Recovered the game's DATA/FINAL folder from the last session")
            return overlay
        except Exception as e:  # noqa: BLE001 - never blocks Rose from starting
            log.warning(f"[SHADOW] Shadow recovery failed: {e}")
            return None


__all__ = ["ShadowError", "ShadowOverlay", "MARKER_NAME", "SHADOW_DIR_NAME"]
