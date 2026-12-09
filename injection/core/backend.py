#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Injection backend: applies the prepared skins by patching the game's WADs.

The skins the injection prepared (archives linked into the mods folder) are
aligned into the game's WAD archives on disk (injection.wadalign): each changed
slot keeps its exact size and checksum, so every archive's header and table of
contents stay the game's. The patch is written just before the game starts and
taken back out after it:

- apply_mods, at the injection threshold: restores anything left from an
  earlier game, builds the patch from the game's own files, writes it, unless
  the game already runs (or starts meanwhile: the patch is then taken back out);
- restore (champion select left, a new queue, back to the lobby, the game over,
  Rose closing): writes the original bytes back. While the game still runs (it
  holds the files), the restore waits for the game process to exit, an OS wait;
- recover_at_startup: what a Rose that was killed or crashed left applied goes
  back before anything else touches the game (after the game, if one runs).

One lock (_FILES_LOCK) serializes everything that writes the game's files.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import threading
import time
import zipfile
from ctypes import wintypes
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from config import GAME_EXECUTABLE_NAMES
from utils.core.issue_reporter import report_issue
from utils.core.logging import get_logger
from utils.core.paths import get_user_data_dir

from ..wadalign.build import GameFilesPatched, Patch, PatchBuilder
from ..wadalign.patch import PatchError, PatchRecordLost, PatchStore, WadLocked
from ..wadalign.wad import cached_toc

log = get_logger()

SYNCHRONIZE = 0x00100000
INFINITE = 0xFFFFFFFF
WAIT_FAILED = 0xFFFFFFFF
ERROR_INVALID_PARAMETER = 87  # OpenProcess: no process has this PID (it exited)

# Everything that writes the game's files (apply, restore, the restores after
# a game) holds this lock
_FILES_LOCK = threading.RLock()


def state_dir() -> Path:
    return get_user_data_dir() / "wadalign"


def _game_pids() -> Optional[List[int]]:
    """The PIDs of running game processes (League of Legends.exe), or None
    when Windows gives no process list."""
    from utils.system.process_list import running_processes

    names = {n.lower() for n in GAME_EXECUTABLE_NAMES}
    try:
        return [pid for pid, exe in running_processes() if exe.lower() in names]
    except OSError as e:
        log.warning(f"[BACKEND] Cannot list the running processes: {e}")
        return None


@dataclass
class _Prepared:
    """A patch built ahead, before the threshold, for these packages."""
    key: Tuple
    patch: Patch
    placed: List[int]  # the indexes of the packages it holds


def _packages_key(packages: List[Path], map_id: Optional[int]) -> Optional[Tuple]:
    """What tells the same packages apart from others: each file's size, time
    and file ID (the injection's links to a stored file share all three)."""
    ids = []
    for package in packages:
        try:
            st = os.stat(package)
        except OSError:
            return None
        ids.append((st.st_size, st.st_mtime_ns, st.st_ino))
    return map_id, tuple(ids)


def _game_may_run() -> bool:
    """Whether the game runs, or might (no process list): no time to write its files."""
    pids = _game_pids()
    return pids is None or bool(pids)


def _wait_for_exit(pids: List[int]) -> bool:
    """Block until every process in *pids* has exited (an OS wait, no polling).

    False when one of them cannot be waited for (Windows refuses the handle):
    the caller must not wait in a loop then.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    for pid in pids:
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == ERROR_INVALID_PARAMETER:
                continue  # already gone
            log.warning(f"[BACKEND] Cannot wait for the game (PID {pid}) to exit: Windows error {error}")
            return False
        try:
            if kernel32.WaitForSingleObject(handle, INFINITE) == WAIT_FAILED:
                log.warning(f"[BACKEND] Waiting for the game (PID {pid}) failed: Windows error {ctypes.get_last_error()}")
                return False
        finally:
            kernel32.CloseHandle(handle)
    return True


def _report_repair(error: Exception) -> None:
    report_issue(
        "GAME_FILES_NEED_REPAIR",
        "error",
        "League's files could not be restored: repair the game.",
        details={"error": str(error)},
        hint="Riot Client > League of Legends > settings > Repair.",
    )


def _restore(store: PatchStore, final_dir: Optional[Path] = None) -> bool:
    """Restore under the files lock; never raises. True when nothing is left applied."""
    with _FILES_LOCK:
        try:
            if store.restore(final_dir=final_dir):
                return True
            log.warning("[BACKEND] Some game files could not be restored yet: retried at the next restore")
        except PatchRecordLost as e:
            log.error(f"[BACKEND] Could not restore the game's files: {e}")
            _report_repair(e)
            return True  # nothing left to restore from
        except Exception as e:  # noqa: BLE001 - the record stays for the next restore
            log.error(f"[BACKEND] Restoring the game's files failed: {e}", exc_info=True)
        return False


def _restore_after_exit(store: PatchStore, pids: List[int], final_dir: Optional[Path] = None) -> None:
    """Wait for the game to exit, then restore. A game started again meanwhile
    (a reconnect) is waited for too."""
    while pids:
        if not _wait_for_exit(pids):
            log.warning("[BACKEND] The skin is taken out at the next lobby, game or Rose start instead")
            return
        pids = _game_pids() or []
    if _restore(store, final_dir):
        log.info("[BACKEND] The game's files are back to their own")


def _packages(mods_dir: Path, mod_names: List[str]) -> List[Path]:
    """The prepared mods that are archives (.fantome, .zip): skins and custom mods.
    Folders and .modpkg archives are left out (not supported yet)."""
    packages = []
    for name in mod_names:
        path = Path(mods_dir) / name
        if path.is_file() and zipfile.is_zipfile(path):
            packages.append(path)
        else:
            log.info(f"[BACKEND] {name} is not a .fantome or .zip archive: not applied (not supported yet)")
    return packages


class WadAlignBackend:
    """Applies prepared skins by patching the game's WADs in place."""

    def __init__(self, game_dir: Optional[Path] = None,
                 map_id_source: Optional[Callable[[], Optional[int]]] = None):
        self.game_dir = Path(game_dir) if game_dir else None
        self.map_id_source = map_id_source or (lambda: None)
        self.store = PatchStore(state_dir())
        self.last_injection_timing: Optional[dict] = None
        self._closing = False
        self._exit_watch: Optional[threading.Thread] = None
        # Building ahead: one worker, woken for the latest selection only
        self._prepared: Optional[_Prepared] = None
        self._prepare_wanted: Optional[Callable[[], List[Path]]] = None
        self._prepare_wake = threading.Condition()
        self._prepare_worker: Optional[threading.Thread] = None
        if self.final_dir is not None:
            # Parsing Global.wad.client's table is most of a first build: do it now
            threading.Thread(target=self._warm_up, daemon=True, name="WadAlignWarmUp").start()

    @property
    def final_dir(self) -> Optional[Path]:
        return self.game_dir / "DATA" / "FINAL" if self.game_dir else None

    def _warm_up(self) -> None:
        try:
            cached_toc(str(self.final_dir / "Global.wad.client"))
        except (OSError, ValueError) as e:
            log.debug(f"[BACKEND] Could not read Global.wad.client's table yet: {e}")

    # -- apply

    def apply_mods(
        self,
        mods_dir: Path,
        mod_names: List[str],
        *,
        stop_callback=None,
        timeout: int = 120,
    ) -> bool:
        """Apply the prepared skin packages to the game. True when the patch is written."""
        t0 = time.perf_counter()
        self.last_injection_timing = None
        if self.final_dir is None:
            log.error("[BACKEND] The game folder is not known: nothing applied")
            return False
        packages = _packages(mods_dir, mod_names)
        if not packages:
            return False

        def cancelled() -> bool:
            """Whether to stop now: Rose closes, the injection was stopped, the game started."""
            try:
                if self._closing or (stop_callback is not None and stop_callback()):
                    return True
            except Exception:  # noqa: BLE001 - a broken callback does not stop the injection
                pass
            return _game_may_run()

        with _FILES_LOCK:
            if self._closing:
                log.info("[BACKEND] Rose is closing: nothing applied")
                return False
            pids = _game_pids()
            if pids is None or pids:
                log.warning("[BACKEND] The game is already running (or may be): its files cannot be changed now")
                report_issue(
                    "INJECTION_GAME_RUNNING",
                    "warning",
                    "Injection failed: the game had already started.",
                    hint="Retry next game. If it keeps happening, raise the Injection Threshold in Settings.",
                )
                return False
            # The build reads the game's files: they must be the game's own
            try:
                if not self.store.restore(lock_timeout=5.0, cancelled=stop_callback, final_dir=self.final_dir):
                    log.error("[BACKEND] A patch from an earlier game could not be taken out: nothing applied")
                    return False
            except PatchRecordLost as e:
                # The build below refuses any game file that still holds a patch
                log.error(f"[BACKEND] The earlier patch's record was lost: {e}")
            except Exception as e:  # noqa: BLE001
                log.error(f"[BACKEND] Could not take an earlier patch out: {e}", exc_info=True)
                return False

            t_build = time.perf_counter()
            patch = self._take_prepared(packages)
            if patch is None:
                patch = self._build(packages)
                if patch is None:
                    return False
            t_apply = time.perf_counter()
            if cancelled():
                log.warning("[BACKEND] The game started (or the injection was stopped) during the build: "
                            "nothing applied")
                return False
            try:
                try:
                    self.store.apply(patch, lock_timeout=5.0, cancelled=cancelled)
                except PatchError as e:
                    if not patch.prepared or cancelled():
                        raise
                    # Built before something changed the game's files: nothing was written
                    log.info(f"[BACKEND] The patch built ahead no longer fits ({e}): building it again")
                    patch = self._build(packages)
                    if patch is None:
                        return False
                    self.store.apply(patch, lock_timeout=5.0, cancelled=cancelled)
            except WadLocked as e:
                log.error(f"[BACKEND] {e}: nothing applied")
                report_issue(
                    "INJECTION_FILES_LOCKED",
                    "warning",
                    "Injection failed: a game file was in use by another program.",
                    details={"error": str(e)},
                    hint="An antivirus scanning League's files can cause this: add League's folder to its exclusions.",
                )
                return False
            except PatchError as e:
                log.error(f"[BACKEND] Could not apply the patch: {e}")
                return False
            except Exception as e:  # noqa: BLE001
                log.error(f"[BACKEND] Applying the patch failed: {e}", exc_info=True)
                return False
            t_end = time.perf_counter()
        self.last_injection_timing = {
            "build_duration": t_apply - t_build,
            "apply_duration": t_end - t_apply,
            "total_duration": t_end - t0,
        }
        built = "built ahead" if patch.prepared else f"build {t_apply - t_build:.2f}s"
        log.info(f"[BACKEND] Applied {', '.join(patch.skins)}: {patch.size:,} B in {len(patch.wads)} WAD(s) "
                 f"({built}, write {t_end - t_apply:.2f}s)")
        return True

    def _build(self, packages: List[Path]) -> Optional[Patch]:
        """The patch for *packages*, or None (logged) when none can be applied."""
        try:
            builder = PatchBuilder(self.final_dir, self.map_id_source(), cache_dir=None)
            for package in packages:
                builder.add(package)
            if not builder.skins:
                log.error("[BACKEND] None of the skins can be applied to this game")
                return None
            return builder.patch()
        except GameFilesPatched as e:
            log.error(f"[BACKEND] {e}: nothing applied, the game's files need a repair")
            _report_repair(e)
        except Exception as e:  # noqa: BLE001 - the injection fails, Rose does not
            log.error(f"[BACKEND] Could not build the patch: {e}", exc_info=True)
        return None

    # -- prepare

    def prepare(self, packages: Callable[[], List[Path]]) -> None:
        """Build ahead, in the background, the patch for the packages the
        callable gives (the current selection), writing nothing: when the
        injection at the threshold gets the same packages, it only writes it.

        Only the latest call is built: a newer selection replaces one that waits.
        """
        with self._prepare_wake:
            self._prepare_wanted = packages
            self._prepare_wake.notify()
            if self._prepare_worker is None:
                self._prepare_worker = threading.Thread(target=self._prepare_loop, daemon=True,
                                                        name="WadAlignPrepare")
                self._prepare_worker.start()

    def _prepare_loop(self) -> None:
        while True:
            with self._prepare_wake:
                while self._prepare_wanted is None and not self._closing:
                    self._prepare_wake.wait()
                if self._closing:
                    return
                wanted, self._prepare_wanted = self._prepare_wanted, None
            try:
                self._prepare_now(list(wanted()))
            except Exception as e:  # noqa: BLE001 - only saves time later
                log.debug(f"[BACKEND] Building ahead failed: {e}")

    def _prepare_now(self, packages: List[Path]) -> None:
        packages = [Path(p) for p in packages if Path(p).is_file() and zipfile.is_zipfile(p)]
        if self.final_dir is None or not packages:
            return
        key = _packages_key(packages, self.map_id_source())
        if key is None or (self._prepared is not None and self._prepared.key == key):
            return
        t0 = time.perf_counter()
        with _FILES_LOCK:
            # The build must read the game's own files
            if self._closing or self.store.applied():
                return
            builder = PatchBuilder(self.final_dir, key[0], cache_dir=None)
            placed = [i for i, package in enumerate(packages) if builder.add(package)]
            if not placed:
                return
            self._prepared = _Prepared(key, builder.patch(), placed)
        log.info(f"[BACKEND] Built ahead: {', '.join(packages[i].name for i in placed)} "
                 f"in {time.perf_counter() - t0:.2f}s")

    def _take_prepared(self, packages: List[Path]) -> Optional[Patch]:
        """The patch built ahead for exactly *packages*, or None. Taken either way:
        a patch is written once."""
        prepared, self._prepared = self._prepared, None
        if prepared is None or prepared.key != _packages_key(packages, self.map_id_source()):
            return None
        patch = prepared.patch
        patch.skins = [packages[i].name for i in prepared.placed]  # the injection's names
        patch.prepared = True
        return patch

    # -- restore

    def restore(self) -> None:
        """Take the applied patch back out, now or once the game process exits."""
        with _FILES_LOCK:
            if not self.store.applied():
                return
            pids = _game_pids()
            if not pids:  # none, or no process list: a held file is kept for later
                if _restore(self.store, self.final_dir):
                    log.info("[BACKEND] The game's files are back to their own")
                return
            if self._exit_watch is not None and self._exit_watch.is_alive():
                return
            log.info("[BACKEND] The game still runs: the skin is taken out when it exits")
            self._exit_watch = threading.Thread(target=_restore_after_exit,
                                                args=(self.store, pids, self.final_dir),
                                                daemon=True, name="WadAlignRestoreAfterGame")
            self._exit_watch.start()

    def stop(self) -> None:
        """The injection is over (the user stopped it, the game ended): take the skin out."""
        self.restore()

    def shutdown(self) -> None:
        """Rose is closing: nothing more is applied, and what is applied goes back
        now unless the game holds the files (the next start does it then)."""
        self._closing = True
        with self._prepare_wake:
            self._prepare_wake.notify_all()
        with _FILES_LOCK:
            if self.store.applied() and not _game_may_run():
                if _restore(self.store, self.final_dir):
                    log.info("[BACKEND] The game's files are back to their own")

    @staticmethod
    def recover_at_startup() -> None:
        """Restore what a Rose that was killed or crashed left in the game's files
        (after the game, if one runs). Never raises."""
        try:
            # Builds kept a cache of aligned chunks here before: it is not used anymore
            shutil.rmtree(state_dir() / "cache", ignore_errors=True)
            store = PatchStore(state_dir())
            if not store.applied():
                return
            skins = ", ".join(store.applied_skins()) or "skins"
            pids = _game_pids()
            if pids:
                log.info(f"[BACKEND] {skins} from the last session is still applied and the game runs: "
                         "it is taken out when the game exits")
                threading.Thread(target=_restore_after_exit, args=(store, pids), daemon=True,
                                 name="WadAlignRestoreAfterGame").start()
                return
            log.info(f"[BACKEND] Restoring the game's files left patched by the last session ({skins})")
            if _restore(store):
                log.info("[BACKEND] The game's files are back to their own")
        except Exception as e:  # noqa: BLE001 - never stops Rose from starting
            log.error(f"[BACKEND] Could not restore the game's files at startup: {e}", exc_info=True)
