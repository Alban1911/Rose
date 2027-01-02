#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Injection backend: applies the prepared skins by patching the game's WADs.

The skins the injection prepared (archives linked into the mods folder) are
aligned into the game's WAD archives on disk (injection.wadalign): each changed
slot keeps its exact size and checksum, so every archive's header and table of
contents stay the game's.  The patch is written into shadow copies of the WADs
(root: injection.wadalign.shadow), never into the game's own files:

- apply_mods, at the injection threshold: restores anything left from an
  earlier game, builds the patch from the game's own files, writes it into the
  shadow copies and points DATA/FINAL at the shadow tree through a junction,
  unless the game already runs (or starts meanwhile: the patch is then taken
  back out);
- restore_loaded_game, once the game has loaded its assets (InProgress, after
  the loading screen): puts the game's own DATA/FINAL folder back at its path,
  so Riot Vanguard's in-match file check sees the game's own WADs.  The game's
  open handles keep reading the shadow copies; a path that cannot be put back
  yet is retried while the game runs;
- restore (champion select left, a new queue, back to the lobby, the game over,
  Rose closing): takes the patch back out of the shadow copies.  While the game
  still runs, the restore waits for the game process to exit, an OS wait, as a
  last fallback;
- recover_at_startup: what a Rose that was killed or crashed left applied goes
  back, and DATA/FINAL is put back first if it was left pointing at the shadow
  tree, before anything else touches the game (after the game, if one runs).

One lock (_FILES_LOCK) serializes everything that writes the game's files.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sys
import threading
import time
import zipfile
from ctypes import wintypes
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from config import GAME_EXECUTABLE_NAMES
from utils.core.issue_reporter import report_issue
from utils.core.logging import get_logger
from utils.core.paths import get_user_data_dir

from ..wadalign.build import BuildCancelled, GameFilesPatched, Patch, PatchBuilder, shared_game_index
from ..wadalign.patch import PatchError, PatchRecordLost, PatchStore, WadLocked
from ..wadalign.shadow import ShadowOverlay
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


def plan_dir() -> Path:
    """Where each mod's placement is kept for the game version (plans.py)."""
    return state_dir() / "plans"


def stored_mods() -> List[Path]:
    """The custom mods Rose stores (maps, fonts, announcers, custom skins...)."""
    root = get_user_data_dir() / "mods"
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.suffix.lower() in (".fantome", ".zip", ".modpkg") and p.is_file())


@dataclass
class KeptPlacement:
    """What placing one mod alone gave: whether it placed, what it left out."""
    placed: bool
    kept: bool  # its placement is kept for this game version
    left_out: List[str]  # what the build said it left out, as logged
    seconds: float


class _LeftOutNotes(logging.Handler):
    """The 'left out' lines this thread logs while a mod is placed."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.thread = threading.get_ident()
        self.lines: List[str] = []

    def emit(self, record):
        if record.thread == self.thread:
            text = record.getMessage()
            if "left out" in text.lower() or "not supported yet" in text:
                self.lines.append(text.split("] ", 1)[-1])


def place_and_keep(final_dir: Path, package: Path, map_id: Optional[int] = None,
                   cancelled: Optional[Callable[[], bool]] = None) -> KeptPlacement:
    """Places *package* alone and keeps its placement (plans.py) for the next
    builds: for *map_id*, and when the map played a part in it (a file of its
    WADs, a slot it lends), for every other map too, so no game is the first
    to place it. What it reports is *map_id*'s. Raises BuildCancelled when
    *cancelled* says so."""
    from ..wadalign.plans import package_keys, shared_plans

    t0 = time.perf_counter()
    map_id = map_id or 11
    plans = shared_plans(plan_dir(), final_dir)
    index = shared_game_index(final_dir, index_dir())
    global_wad = str(final_dir / "Global.wad.client")

    def place(on_map: int) -> Tuple[bool, bool, bool]:
        builder = PatchBuilder(final_dir, on_map, cache_dir=None, index_dir=index_dir(),
                               cancelled=cancelled, plan_dir=plan_dir())
        placed = builder.add(package)
        keys = package_keys(package, on_map)
        kept = any(plans.is_current(key, index.toc_id) for key in keys)
        if keys and not kept:
            # Nothing to keep (it edits the map's BIN, or none of it places): not
            # tried again on this map before the game updates the WADs it is for
            # (Global when it is for none the game has)
            from ..wadalign.mods import package_wads

            own = {wad for wad in map(builder.game_wad, package_wads(package)) if wad} or {global_wad}
            plans.mark_done(keys[0], {wad: index.toc_id(wad) for wad in own})
        return placed, kept, builder.map_dependent

    notes = _LeftOutNotes()
    log.addHandler(notes)
    try:
        placed, kept, per_map = place(map_id)
    finally:
        log.removeHandler(notes)
    if per_map:
        for other in game_maps(final_dir):
            if other != map_id and not planned_for(plans, index, package, other):
                place(other)
    return KeptPlacement(placed, kept, notes.lines, time.perf_counter() - t0)


def place_around_selected(final_dir: Path, package: Path, selected_for: Callable[[int], List[Path]],
                          cancelled: Optional[Callable[[], bool]] = None,
                          maps: Optional[List[int]] = None) -> None:
    """A champion's mod was just added: on each of *maps* (every map of the
    game by default) where its own placement takes a slot of the mods selected
    for every game (a font, an announcer, a map...), place it around them now
    and keep that, so its first game only reads it back. Raises BuildCancelled
    when *cancelled* says so."""
    package = Path(package)
    for map_id in (maps if maps is not None else game_maps(final_dir)):
        def builder() -> PatchBuilder:
            return PatchBuilder(final_dir, map_id, cache_dir=None, index_dir=index_dir(),
                                cancelled=cancelled, plan_dir=plan_dir())
        first = builder()
        if not first.is_champion_package(package):
            return  # one of the group itself: the group is built when it is selected
        try:
            wanted = [Path(p) for p in selected_for(map_id)]
        except Exception as e:  # noqa: BLE001 - its first game places it then
            log.debug(f"[BACKEND] Could not read the mods selected for map {map_id}: {e}")
            continue
        base = [p for p in wanted if p != package and is_package(p) and not first.is_champion_package(p)]
        if not base or not any(first.add_base(base)):
            continue
        first.patch()  # the map's BIN as the group leaves it, kept by its bytes
        around = builder()
        around.add_base(base)  # read back
        around.reserve_map_bin()
        if around.add(package):  # its kept placement, or a new one around the group, kept
            around.patch()  # the map's BIN as they all leave it, kept too


def planned_for(plans, index, package: Path, map_id: int) -> bool:
    """Whether *package* has a placement kept (or nothing to keep) for this map."""
    from ..wadalign.plans import package_keys

    return any(plans.is_current(key, index.toc_id) for key in package_keys(package, map_id))


def planned_everywhere(plans, index, package: Path, final_dir: Path) -> bool:
    """Whether no map's first game has *package* left to place: it has one
    placement for every map, or one per map."""
    from ..wadalign.plans import package_key

    any_map = package_key(package, None)
    if any_map and plans.is_current(any_map, index.toc_id):
        return True
    return all(planned_for(plans, index, package, map_id) for map_id in game_maps(final_dir) or [11])


def prepare_game(game_dir: Optional[Path], status: Callable[[str, Optional[int]], None]) -> None:
    """At startup: index the game's objects for this game version. *status* is
    told (text, percent or None) as it goes. Does nothing while a patch is
    applied or the game runs (the files are not the game's own then).

    No stored mod is placed here: one whose kept placement is not for this
    game version needs a refresh (WadAlignBackend.needs_refresh), which the
    user asks for; a library of hundreds would take minutes at every patch."""
    final = Path(game_dir) / "DATA" / "FINAL" if game_dir else None
    if final is None or not (final / "Global.wad.client").is_file():
        return
    if PatchStore(state_dir()).applied() or _game_may_run():
        return
    index = shared_game_index(final, index_dir())
    index.warm(progress=lambda done, total: status(
        f"Indexing the game's files ({done}/{total})…", 100 * done // max(total, 1)))


def game_maps(final_dir: Path) -> List[int]:
    """The maps the game has WADs for (Maps/Shipping/Map11.wad.client...),
    without Teamfight Tactics' (22)."""
    maps = set()
    try:
        for wad in (Path(final_dir) / "Maps" / "Shipping").glob("*.wad.client"):
            name = wad.name.lower()
            number = name[3:].split(".", 1)[0] if name.startswith("map") else ""
            if number.isdigit() and int(number) != 22:
                maps.add(int(number))
    except OSError:
        pass
    return sorted(maps)


def add_all(builder: PatchBuilder, packages: List[Path]) -> List[int]:
    """Adds *packages* to a new builder: first, as one kept group, those every
    game of a selection shares (the map, font, announcer, interface mods:
    PatchBuilder.add_base), then the champion's (its skin, each with its own
    kept placement). The indexes of the packages placed."""
    base = [i for i, package in enumerate(packages) if not builder.is_champion_package(package)]
    shared = set(base)
    placed = [i for i, ok in zip(base, builder.add_base([packages[i] for i in base])) if ok]
    # The map's BIN as the group leaves it keeps its slots: the skin placed
    # next would take every slot big enough for it
    builder.reserve_map_bin()
    placed += [i for i in range(len(packages)) if i not in shared and builder.add(packages[i])]
    return sorted(placed)


def add_kept(builder: PatchBuilder, packages: List[Path], only_champions: bool = False) -> Tuple[List[int], int]:
    """Adds to a new builder what the placements kept give without placing
    anything (PatchBuilder.add_kept: milliseconds): the champion's packages
    first (the skin), then each other package whose own kept placement fits
    beside them. The indexes of the packages placed, and how many of them are
    the champion's. Nothing when the champion has packages and none is kept."""
    from ..wadalign.plans import package_key

    champions = [i for i, package in enumerate(packages) if builder.is_champion_package(package)]
    placed = [i for i in champions if builder.add_kept(packages[i])]
    if (champions and not placed) or only_champions:
        return placed, len(placed)
    held = len(placed)
    others = sorted((i for i in range(len(packages)) if i not in champions),
                    key=lambda i: (package_key(packages[i], None) or "", i))
    placed += [i for i in others if builder.add_kept(packages[i])]
    return sorted(placed), held


def index_dir() -> Path:
    """Where the game's object index is kept (rebuilt once per game patch)."""
    return state_dir() / "index"


def _files_busy() -> bool:
    """Whether a build, a write or a restore holds the game's files now."""
    if not _FILES_LOCK.acquire(blocking=False):
        return True
    _FILES_LOCK.release()
    return False


# A process: its PID and when it started (a PID alone is reused by Windows)
ProcessId = Tuple[int, float]


def _process_id(pid: int) -> Optional[ProcessId]:
    """The process *pid* is now, or None when Windows does not tell when it started."""
    import psutil

    try:
        return pid, psutil.Process(pid).create_time()
    except Exception:  # noqa: BLE001 - gone, or not told: never taken for a known one
        return None


def _game_pids(leftovers: FrozenSet[ProcessId] = frozenset()) -> Optional[List[int]]:
    """The PIDs of running game processes (League of Legends.exe), or None
    when Windows gives no process list. Those in *leftovers* (games of
    earlier champion selects still running: WadAlignBackend.leftover_games)
    are not listed."""
    from utils.system.process_list import running_processes

    names = {n.lower() for n in GAME_EXECUTABLE_NAMES}
    try:
        pids = [pid for pid, exe in running_processes() if exe.lower() in names]
    except OSError as e:
        log.warning(f"[BACKEND] Cannot list the running processes: {e}")
        return None
    if leftovers:
        pids = [pid for pid in pids if _process_id(pid) not in leftovers]
    return pids


# Python's thread switch interval while an injection runs (apply_mods)
THRESHOLD_SWITCH_INTERVAL_S = 0.0005

# How old an answer of the process list can be during one injection: asked
# before each WAD is written, it takes about as long as writing one
GAME_CHECK_EVERY_S = 0.05


class _GameCheck:
    """Whether the game runs, for one injection: the process list is read
    again once its last answer is older than GAME_CHECK_EVERY_S, and a game
    that was seen stays seen. A game of an earlier champion select still
    running (*leftovers*) is not this one."""

    def __init__(self, leftovers: FrozenSet[ProcessId] = frozenset()):
        self._at = 0.0
        self._runs: Optional[bool] = None
        self._leftovers = leftovers

    def may_run(self) -> bool:
        if self._runs is not True and (self._runs is None or time.monotonic() - self._at >= GAME_CHECK_EVERY_S):
            self._runs = _game_may_run(self._leftovers)
            self._at = time.monotonic()
        return bool(self._runs)


@dataclass
class _Prepared:
    """A patch built ahead, before the threshold, for these packages."""
    key: Tuple
    patch: Patch
    placed: List[int]  # the indexes of the packages it holds
    champions: int = 0  # how many of them are a champion's (the skin)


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


def _game_may_run(leftovers: FrozenSet[ProcessId] = frozenset()) -> bool:
    """Whether the game runs, or might (no process list): no time to write its files."""
    pids = _game_pids(leftovers)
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


def _report_leftover_game(error: Exception) -> None:
    report_issue(
        "INJECTION_OLD_GAME_RUNNING",
        "warning",
        "Injection failed: a game from earlier is still running in the background.",
        details={"error": str(error)},
        hint="Close League of Legends.exe in Task Manager (or restart the PC), then play again.",
    )


def _report_repair(error: Exception) -> None:
    report_issue(
        "GAME_FILES_NEED_REPAIR",
        "error",
        "League's files could not be restored: repair the game.",
        details={"error": str(error)},
        hint="Riot Client > League of Legends > settings > Repair.",
    )


def _restore(store: PatchStore, final_dir: Optional[Path] = None, lock_timeout: float = 10.0,
             quiet: bool = False) -> bool:
    """Restore under the files lock; never raises. True when nothing is left applied."""
    with _FILES_LOCK:
        try:
            if store.restore(lock_timeout=lock_timeout, final_dir=final_dir, quiet=quiet):
                return True
            if not quiet:
                log.warning("[BACKEND] Some game files could not be restored yet: retried at the next restore")
        except PatchRecordLost as e:
            log.error(f"[BACKEND] Could not restore the game's files: {e}")
            _report_repair(e)
            return True  # nothing left to restore from
        except WadLocked as e:
            if not quiet:
                log.warning(f"[BACKEND] Some game files could not be restored yet: {e}")
        except Exception as e:  # noqa: BLE001 - the record stays for the next restore
            log.error(f"[BACKEND] Restoring the game's files failed: {e}", exc_info=True)
        return False


# How long after entering InProgress the game has finished loading its assets
# (InProgress covers the loading screen too). Long enough for a slow load, and
# well before Riot Vanguard's file check a few minutes into the match
LOADED_RESTORE_DELAY_S = 60.0
# How often a restore is retried while the game runs and holds its files open
LOADED_RESTORE_RETRY_S = 2.0


def _restore_after_load(store: PatchStore, final_dir: Optional[Path], stop: threading.Event,
                        delay: float = 0.0) -> None:
    """Retry putting the game's own files back while the game runs (it may hold
    them open at first). The restore still waits for the game to exit if it
    never becomes possible meanwhile."""
    if delay > 0 and stop.wait(delay):
        return
    while not stop.is_set():
        if not store.applied():
            return
        running = _game_pids()
        if running is None:
            return  # no process list: never write the files while a game may run
        if running == []:
            if _restore(store, final_dir):
                log.info("[BACKEND] The game's files are back to their own")
            return
        if _restore(store, final_dir, lock_timeout=0.25, quiet=True):
            log.info("[BACKEND] The game's files are back to their own (while the game runs)")
            return
        if stop.wait(LOADED_RESTORE_RETRY_S):
            return


def _detach_after_load(shadow: ShadowOverlay, stop: threading.Event, delay: float = 0.0) -> None:
    """Put the game's own DATA/FINAL folder back after its loading screen.

    The game's already-open WAD handles keep reading the shadow copies; Riot
    Vanguard's in-match file check then sees the game's own files.  A folder
    that cannot be put back yet is retried while the game runs."""
    if delay > 0 and stop.wait(delay):
        return
    while not stop.is_set():
        if not shadow.has_marker():
            return
        was_active = shadow.active()
        if shadow.detach():
            if was_active:
                log.info("[BACKEND] DATA/FINAL is the game's own folder again (while the game runs)")
            return
        if stop.wait(LOADED_RESTORE_RETRY_S):
            return


def _restore_after_exit(store: PatchStore, pids: List[int], final_dir: Optional[Path] = None,
                        leftovers: FrozenSet[ProcessId] = frozenset()) -> None:
    """Wait for the game to exit, then restore. A game started again meanwhile
    (a reconnect) is waited for too; a game of an earlier champion select
    still running (*leftovers*) is not."""
    while pids:
        if not _wait_for_exit(pids):
            log.warning("[BACKEND] The skin is taken out at the next lobby, game or Rose start instead")
            return
        pids = _game_pids(leftovers) or []
    if _restore(store, final_dir):
        log.info("[BACKEND] The game's files are back to their own")


def is_package(path) -> bool:
    """Whether *path* is a mod package the build reads: a .fantome or .zip
    (a zip archive), or a .modpkg (by its first bytes: the injection's links
    to stored mods have no extension)."""
    from utils.core.modpkg import is_modpkg

    path = Path(path)
    return path.is_file() and (zipfile.is_zipfile(path) or is_modpkg(path))


def _packages(mods_dir: Path, mod_names: List[str]) -> List[Path]:
    """The prepared mods that are packages (.fantome, .zip, .modpkg): skins and custom mods.
    Folders are left out (not supported yet)."""
    packages = []
    for name in mod_names:
        path = Path(mods_dir) / name
        if is_package(path):
            packages.append(path)
        else:
            log.info(f"[BACKEND] {name} is not a .fantome, .zip or .modpkg package: not applied (not supported yet)")
    return packages


class WadAlignBackend:
    """Applies prepared skins through a shadow overlay of the game's WADs."""

    def __init__(self, game_dir: Optional[Path] = None,
                 map_id_source: Optional[Callable[[], Optional[int]]] = None):
        self.game_dir = Path(game_dir) if game_dir else None
        self.map_id_source = map_id_source or (lambda: None)
        self.shadow = ShadowOverlay(state_dir(), self.final_dir) if self.final_dir is not None else None
        self.store = PatchStore(state_dir(), shadow=self.shadow)
        self.last_injection_timing: Optional[dict] = None
        self._closing = False
        self._exit_watch: Optional[threading.Thread] = None
        self._exit_watch_pids: List[int] = []  # the game processes it waits for
        # The restore made once the game finished loading its assets, while it
        # still runs (the anti-cheat checks the files during the match)
        self._loaded_watch: Optional[threading.Thread] = None
        self._loaded_watch_stop = threading.Event()
        # The game processes of the games Rose applied a patch to: one still
        # running at a later champion select's threshold is a leftover (it
        # never exited), not that game
        self._games_seen: Set[ProcessId] = set()
        self._leftovers_told: FrozenSet[ProcessId] = frozenset()
        # Building ahead: one worker, woken for the latest selection only
        self._prepared: Optional[_Prepared] = None
        # Other patches built ahead in this champion select, newest last: an
        # earlier selection's, and the champion's mods alone. When the
        # selection changes too late for its own patch, the biggest of them
        # holding only mods still selected is written (_take_ready_part)
        self._ready_parts: List[_Prepared] = []
        self._prepare_wanted: Optional[Callable[[], List[Path]]] = None
        # A build ahead replaced by a smaller selection finishes the package it is placing (prepare)
        self._prepare_finishes = False
        self._prepare_wake = threading.Condition()
        self._prepare_worker: Optional[threading.Thread] = None
        # Set by the injection while it waits for the files: a build ahead stops then
        self._prepare_cancel = threading.Event()
        # A newer selection replaced the one being built ahead: that build stops
        self._prepare_superseded = threading.Event()
        # The threshold waits for the build under way only while it reads kept placements back
        self._prepare_hurry = threading.Event()
        self._preparing_key: Optional[Tuple] = None
        self._planning: Optional[threading.Thread] = None
        self._plan_queue: List[Path] = []
        self._plan_lock = threading.Lock()
        # The mods every game of the selection shares, to build as a group for
        # every map in the background (plan_base), and the (map, files) done
        self._base_wanted: Optional[Callable[[int], List[Path]]] = None
        self._base_done: set = set()
        # needs_refresh's answers, by (file, size, time)
        self._refresh_memo: Dict[Tuple, bool] = {}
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
        self.prefetch_hosts()
        self.warm_index()

    def prefetch_hosts(self, map_id: Optional[int] = None) -> None:
        """Start copying the host WADs (Global and this game's map) in the
        background, so they are ready before a skin is chosen.  They are the
        biggest WADs a patch changes (Map11 alone is ~2.5 GB) and copying them
        at the injection threshold takes longer than the game lets us; the
        copies are kept between games and only copied again after a game
        update (shadow.py)."""
        if self.final_dir is None or self.shadow is None or self._closing:
            return
        if self.store.applied() or _game_may_run():
            return

        def run() -> None:
            try:
                if self.final_dir is None or self.shadow is None or self._closing:
                    return
                if self.store.applied() or _game_may_run():
                    return
                wanted = map_id or self.map_id_source() or 11
                paths = [self.final_dir / "Global.wad.client",
                         self.final_dir / "Maps" / "Shipping" / f"Map{wanted}.wad.client"]
                self.shadow.prefetch_paths(paths)
            except Exception as e:  # noqa: BLE001 - the threshold copies what is missing
                log.debug(f"[BACKEND] Could not copy the host WADs ahead: {e}")

        threading.Thread(target=run, daemon=True, name="WadAlignPrefetchHosts").start()

    def warm_index(self) -> None:
        """Index, in the background, the objects of the game WADs not indexed for
        this game patch (GameData references read it). It stops while Rose
        builds, writes or restores, and while a patch is applied: the next
        startup or restore goes on."""
        if self.final_dir is None or self._closing:
            return

        def run() -> None:
            try:
                if self.store.applied() or _game_may_run():
                    return
                shared_game_index(self.final_dir, index_dir()).warm(
                    lambda: self._closing or _files_busy() or self.store.applied())
            except Exception as e:  # noqa: BLE001 - the builds index what they need themselves
                log.debug(f"[BACKEND] Indexing the game's objects stopped: {e}")

        threading.Thread(target=run, daemon=True, name="WadAlignIndex").start()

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
        # The injection's thread makes hundreds of short file calls; each one
        # hands Python's interpreter lock over, and a thread still computing (a
        # build told to stop, the background planning) keeps it 5 ms a time by
        # default. For the injection's time it is handed back ten times sooner
        interval = sys.getswitchinterval()
        sys.setswitchinterval(min(interval, THRESHOLD_SWITCH_INTERVAL_S))
        try:
            return self._apply_mods(mods_dir, mod_names, stop_callback)
        finally:
            sys.setswitchinterval(interval)

    def _apply_mods(self, mods_dir: Path, mod_names: List[str], stop_callback) -> bool:
        t0 = time.perf_counter()
        self.last_injection_timing = None
        if self.final_dir is None:
            log.error("[BACKEND] The game folder is not known: nothing applied")
            return False
        packages = _packages(mods_dir, mod_names)
        if not packages:
            return False

        leftovers = self.leftover_games()
        game = _GameCheck(leftovers)

        def cancelled() -> bool:
            """Whether to stop now: Rose closes, the injection was stopped, the game started."""
            try:
                if self._closing or (stop_callback is not None and stop_callback()):
                    return True
            except Exception:  # noqa: BLE001 - a broken callback does not stop the injection
                pass
            return game.may_run()

        # A build ahead of other packages stops now: the game starts soon. One of
        # these very packages goes on (it is further along than a new build).
        # When a part of the selection is ready to write, it goes on only
        # while it reads kept placements back (milliseconds, and the whole
        # selection): one that places a package anew would end after the game
        # has started
        wanted_key = _packages_key(packages, self.map_id_source())
        ready = self._prepared is not None and self._prepared.key == wanted_key
        if self._preparing_key is None or self._preparing_key != wanted_key:
            self._prepare_cancel.set()
        elif not ready and self._best_ready_part(packages)[0] is not None:
            self._prepare_hurry.set()
        with _FILES_LOCK:
            self._prepare_cancel.clear()
            self._prepare_hurry.clear()
            if self._closing:
                log.info("[BACKEND] Rose is closing: nothing applied")
                return False
            if game.may_run():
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
            except WadLocked as e:
                log.error(f"[BACKEND] Could not take an earlier patch out: {e}")
                if leftovers:
                    _report_leftover_game(e)
                return False
            except Exception as e:  # noqa: BLE001
                log.error(f"[BACKEND] Could not take an earlier patch out: {e}", exc_info=True)
                return False

            t_build = time.perf_counter()
            patch = self._take_prepared(packages)
            if patch is None:
                # Not built in time (the selection changed in the last seconds):
                # what is ready of it goes, where a build would end after the
                # game started and leave it with nothing
                patch, missing = self._take_ready_part(packages)
                if patch is not None:
                    log.warning(f"[BACKEND] The selection was not ready in time: applying {', '.join(patch.skins)}; "
                                f"not in this game: {', '.join(missing)}")
            self._ready_parts = []
            if patch is None:
                # Nothing ready: what the kept placements give in milliseconds,
                # before a build of seconds that the game would not wait for
                patch, missing = self._build_from_kept(packages)
                if patch is not None and missing:
                    log.warning(f"[BACKEND] The selection was not ready in time: applying {', '.join(patch.skins)}; "
                                f"not in this game: {', '.join(missing)}")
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
                if leftovers:
                    _report_leftover_game(e)
                    return False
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
                 f"({built}, write {(t_end - t_apply) * 1000:.0f} ms, {(t_end - t0) * 1000:.0f} ms in all)")
        return True

    def _build_from_kept(self, packages: List[Path]) -> Tuple[Optional[Patch], List[str]]:
        """The patch the kept placements give for *packages* without placing
        anything: all of them when they were placed together before, else the
        champion's (the skin) and each other that fits beside them; and the
        names of those it does not hold. (None, []) when they give nothing:
        the selection is then built, which takes seconds."""
        try:
            def builder() -> PatchBuilder:
                return PatchBuilder(self.final_dir, self.map_id_source(), cache_dir=None, index_dir=index_dir(),
                                    plan_dir=plan_dir())
            whole = builder()
            whole.kept_only = True
            placed = add_all(whole, packages)
            if len(placed) < len(packages):
                whole = builder()
                placed, _held = add_kept(whole, packages)
            if not placed or not whole.skins:
                return None, []
            patch = whole.patch()
            patch.skins = [packages[i].name for i in placed]
            return patch, [p.name for i, p in enumerate(packages) if i not in placed]
        except Exception as e:  # noqa: BLE001 - the build says what is wrong
            log.debug(f"[BACKEND] Could not build from the kept placements: {e}")
            return None, []

    def _build(self, packages: List[Path]) -> Optional[Patch]:
        """The patch for *packages*, or None (logged) when none can be applied."""
        try:
            builder = PatchBuilder(self.final_dir, self.map_id_source(), cache_dir=None, index_dir=index_dir(),
                                   plan_dir=plan_dir())
            add_all(builder, packages)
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
            # A build under way for another selection stops now: it would hold
            # the game's files for seconds, up to the threshold, for nothing
            preparing = self._preparing_key
            if preparing is not None:
                try:
                    wanted = [Path(p) for p in packages() if is_package(p)]
                    key = _packages_key(wanted, self.map_id_source())
                except Exception:  # noqa: BLE001 - the worker reads it again
                    key = None
                if key == preparing:
                    # Put back as it was (a mod deselected, then selected again):
                    # the build under way is the one wanted, it goes on
                    self._prepare_superseded.clear()
                else:
                    # A mod was deselected: the package being placed is finished
                    # and its placement kept (seconds of work, for a skin placed
                    # around the others), and the smaller selection reads it back
                    fewer = (key is not None and key[0] == preparing[0] and set(key[1]) <= set(preparing[1]))
                    self._prepare_finishes = fewer and (self._prepare_finishes or not self._prepare_superseded.is_set())
                    self._prepare_superseded.set()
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
        packages = [Path(p) for p in packages if is_package(p)]
        if self.final_dir is None or not packages:
            return
        key = _packages_key(packages, self.map_id_source())
        if key is None or (self._prepared is not None and self._prepared.key == key):
            return
        t0 = time.perf_counter()
        with _FILES_LOCK:
            # The build must read the game's own files. A patch an earlier
            # game kept because its process never exited is taken out now
            if self.store.applied() and not self._closing:
                self._restore_past_leftovers()
            if self._closing or self.store.applied():
                return
            # What was asked for since the worker took this selection is newer
            # still: it waits its turn (prepare sets this under _prepare_wake)
            with self._prepare_wake:
                if self._prepare_wanted is None:
                    self._prepare_superseded.clear()
                    self._prepare_finishes = False

            def builder_now() -> PatchBuilder:
                return PatchBuilder(
                    self.final_dir, key[0], cache_dir=None, index_dir=index_dir(), plan_dir=plan_dir(),
                    cancelled=lambda: self._prepare_cancel.is_set() or (
                        self._prepare_hurry.is_set() and not reading_back) or (
                        self._prepare_superseded.is_set() and not (placing_anew and self._prepare_finishes)))

            def superseded() -> None:
                if self._prepare_superseded.is_set():
                    raise BuildCancelled()
            placing_anew = False
            reading_back = True  # nothing placed anew so far: done in milliseconds
            builder = builder_now()
            self._preparing_key = key
            try:
                # Read back from the placements kept, when these packages were
                # placed together before: a build of milliseconds
                builder.kept_only = True
                placed = add_all(builder, packages)
                builder.kept_only = False
                if len(placed) < len(packages):
                    # One of them is placed anew, which takes seconds: first
                    # what is ready to write whatever happens meanwhile
                    reading_back = False
                    builder.check()  # the threshold does not wait for that
                    self._prepare_floor(packages, key, builder)
                    superseded()
                    builder = builder_now()
                    placing_anew = True
                    placed = add_all(builder, packages)
                    placing_anew = False
                    superseded()  # what was placed is kept: the selection asked for since reads it back
                if not placed:
                    return
                patch = builder.patch()
                # The game's own bytes of its slots are kept now: the threshold
                # then only writes the game's files (unless the injection waits)
                if not self._prepare_cancel.is_set():
                    self.store.keep_originals(patch)
                if self._prepared is not None:
                    self._keep_ready_part(self._prepared)  # the selection before this one
                self._prepared = _Prepared(key, patch, placed, sum(
                    1 for i in placed if builder.is_champion_package(packages[i])))
            except BuildCancelled:
                why = "the selection changed" if self._prepare_superseded.is_set() else "the injection goes now"
                log.info(f"[BACKEND] Building ahead stopped after {time.perf_counter() - t0:.2f}s: {why}")
                return
            finally:
                self._preparing_key = None
        self._prefetch_shadow(patch)
        log.info(f"[BACKEND] Built ahead: {', '.join(packages[i].name for i in placed)} "
                 f"in {time.perf_counter() - t0:.2f}s")

    def _prefetch_shadow(self, patch: Patch) -> None:
        """Copy the WADs a patch changes while the champion select goes on, so
        the threshold only writes into the copies."""
        if self.shadow is None or self._closing or self._prepare_cancel.is_set():
            return
        try:
            self.shadow.prefetch(patch.wads)
        except Exception as e:  # noqa: BLE001 - the threshold copies them if needed
            log.debug(f"[BACKEND] Could not copy the shadow WADs ahead: {e}")

    def plan(self, packages: List[Path]) -> None:
        """Place each package alone in the background and keep the placement
        (plans.py), so a game's build reuses it: a mod just added, or the stored
        mods at startup. Stops while Rose builds, writes or restores, and while
        a patch is applied; the next call goes on."""
        if self.final_dir is None or self._closing:
            return
        with self._plan_lock:
            self._plan_queue += [Path(p) for p in packages if Path(p) not in self._plan_queue]
            self._start_planning()

    def plan_base(self, packages: Callable[[int], List[Path]], start: bool = True) -> None:
        """The mods selected for every game changed (the font, announcer and
        interface mods, and each map's own map mod): *packages*(map id) gives
        those of a game on that map. Build them as one group for every map in
        the background and keep it (PatchBuilder.add_base), with the map's BIN
        as they leave it. A game's build then only reads the group back,
        whatever the map, where it placed anew each mod that edits the map's
        BIN. Called when the selection changes; stops like plan, and goes on at
        the next call. Without *start* (when Rose starts) the selection is only
        noted: nothing is built at startup."""
        if self.final_dir is None or self._closing:
            return
        with self._plan_lock:
            self._base_wanted = packages
            if start:
                self._start_planning()

    def _start_planning(self) -> None:
        """Under _plan_lock: the planning thread runs."""
        if self._planning is not None and self._planning.is_alive():
            return
        self._planning = threading.Thread(target=self._plan_loop, daemon=True, name="WadAlignPlan")
        self._planning.start()

    def _plan_bases(self, busy: Callable[[], bool]) -> None:
        """Builds the selected mods' group for each map it is not built for yet
        (this game's first): one build per map, checked like a game's."""
        with self._plan_lock:
            wanted_for = self._base_wanted
        if wanted_for is None:
            return
        current = self.map_id_source() or 11
        for map_id in sorted(game_maps(self.final_dir), key=lambda m: (m != current, m)):
            if busy():
                return
            try:
                wanted = [Path(p) for p in wanted_for(map_id)]
            except Exception as e:  # noqa: BLE001 - a game's build does it then
                log.debug(f"[BACKEND] Could not read the mods selected for map {map_id}: {e}")
                continue
            if not wanted:
                continue
            # (A champion's mod whose own placement takes a slot of the group's
            # is placed around it when it is added or refreshed, or in its
            # first champion select: not every stored one here)
            done_key = _packages_key(wanted, map_id)
            if done_key is None or done_key in self._base_done:
                continue
            t0 = time.perf_counter()
            try:
                def builder() -> PatchBuilder:
                    return PatchBuilder(self.final_dir, map_id, cache_dir=None, index_dir=index_dir(),
                                        cancelled=busy, plan_dir=plan_dir())
                first = builder()
                base = [p for p in wanted if is_package(p) and not first.is_champion_package(p)]
                if base and any(first.add_base(base)):
                    first.patch()  # places the map's BIN as they leave it, kept by its bytes
                    # And the selection without each of them: the one that is
                    # deselected next. Read back, but for a mod that edits the
                    # map's BIN after the one left out, and the BIN itself
                    for left_out in base if len(base) > 1 else []:
                        if busy():
                            return
                        without = builder()
                        if any(without.add_base([p for p in base if p != left_out])):
                            without.patch()
                self._base_done.add(done_key)
            except (BuildCancelled, GameFilesPatched):
                return
            except Exception as e:  # noqa: BLE001 - a game's build does it then
                log.debug(f"[BACKEND] Could not prepare the selected mods for map {map_id}: {e}")
                continue
            if time.perf_counter() - t0 > 0.5:
                log.info(f"[BACKEND] Prepared the selected mods for map {map_id} in {time.perf_counter() - t0:.1f}s")

    def _plan_loop(self) -> None:
        from ..wadalign.plans import shared_plans

        plans = shared_plans(plan_dir(), self.final_dir)
        done, t0 = 0, time.perf_counter()

        def busy() -> bool:
            return self._closing or _files_busy() or self.store.applied() or self._prepare_wanted is not None
        while True:
            with self._plan_lock:
                if not self._plan_queue:
                    break
                package = self._plan_queue.pop(0)
            if busy():
                with self._plan_lock:
                    self._plan_queue.insert(0, package)
                break
            map_id = self.map_id_source() or 11
            index = shared_game_index(self.final_dir, index_dir())
            if not is_package(package) or planned_everywhere(plans, index, package, self.final_dir):
                continue
            try:
                place_and_keep(self.final_dir, package, map_id, busy)
                self._refresh_memo.clear()
                done += 1
            except BuildCancelled:
                with self._plan_lock:
                    self._plan_queue.insert(0, package)
                break
            except Exception as e:  # noqa: BLE001 - the game's build places it then
                log.debug(f"[BACKEND] Could not plan {package.name}: {e}")
        if done:
            log.info(f"[BACKEND] Kept the placement of {done} mod(s) in {time.perf_counter() - t0:.1f}s")
        with self._plan_lock:
            pending = bool(self._plan_queue)
        if not pending:
            self._plan_bases(busy)

    def needs_refresh(self, package: Path) -> bool:
        """Whether a stored mod has no placement kept for this game version
        and these placement rules (a game update, a Rose update, an import cut
        short): it is refreshed (place_now) before it can be selected. A cheap
        check (the kept placements' headers), remembered until the mod is
        placed."""
        package = Path(package)
        if self.final_dir is None:
            return False
        try:
            st = package.stat()
        except OSError:
            return False
        memo = (str(package), st.st_size, st.st_mtime_ns)
        if memo not in self._refresh_memo:
            from ..wadalign.plans import shared_plans

            try:
                self._refresh_memo[memo] = is_package(package) and not planned_everywhere(
                    shared_plans(plan_dir(), self.final_dir), shared_game_index(self.final_dir, index_dir()),
                    package, self.final_dir)
            except Exception as e:  # noqa: BLE001 - not told as outdated on a doubt
                log.debug(f"[BACKEND] Could not check {package.name}'s placement: {e}")
                return False
        return self._refresh_memo[memo]

    def place_now(self, package: Path, progress: Optional[Callable[[str], None]] = None) -> Optional[KeptPlacement]:
        """A mod was just added: place it now and keep the placement, so a
        game's build only reuses it. None when it cannot be done now (a patch is
        applied, the game runs, Rose builds): the background does it later."""
        if self.final_dir is None or not is_package(package):
            return None
        self._refresh_memo.clear()  # what is placed now needs no refresh after
        if self.store.applied() or _game_may_run() or _files_busy():
            self.plan([Path(package)])
            return None
        if progress is not None:
            progress(f"Preparing {Path(package).stem}…")
        def busy() -> bool:
            return self._closing or _files_busy() or self.store.applied()

        try:
            result = place_and_keep(self.final_dir, Path(package), self.map_id_source(), busy)
        except BuildCancelled:
            self.plan([Path(package)])
            return None
        # With the mods selected for every game too, so its first game places
        # nothing: now on the map being played (the Rift by default), and on
        # the other maps in the background, starting now
        with self._plan_lock:
            selected_for = self._base_wanted
        if selected_for is not None and result.placed:
            current = self.map_id_source() or 11
            try:
                t0 = time.perf_counter()
                place_around_selected(self.final_dir, Path(package), selected_for, busy, [current])
                result.seconds += time.perf_counter() - t0
            except (BuildCancelled, GameFilesPatched):
                pass
            except Exception as e:  # noqa: BLE001 - its first game places it then
                log.debug(f"[BACKEND] Could not place {Path(package).name} around the selected mods: {e}")

            def other_maps() -> None:
                try:
                    place_around_selected(
                        self.final_dir, Path(package), selected_for,
                        lambda: busy() or self._prepare_wanted is not None,
                        [m for m in game_maps(self.final_dir) if m != current])
                except (BuildCancelled, GameFilesPatched):
                    pass  # a champion select began: that map's first game places it
                except Exception as e:  # noqa: BLE001
                    log.debug(f"[BACKEND] Could not place {Path(package).name} for the other maps: {e}")

            threading.Thread(target=other_maps, daemon=True, name="WadAlignOtherMaps").start()
        log.info(f"[BACKEND] Prepared {Path(package).name} in {result.seconds:.1f}s"
                 + (f", {len(result.left_out)} note(s)" if result.left_out else ""))
        return result

    def _keep_ready_part(self, prepared: _Prepared) -> None:
        """Keep a patch built ahead as a part of a later selection (five at most)."""
        self._ready_parts = [p for p in self._ready_parts if p.key != prepared.key][-4:] + [prepared]

    def _prepare_floor(self, packages: List[Path], key: Tuple, selection: PatchBuilder) -> None:
        """Under the files lock, before a selection that takes seconds is
        built: the patches ready to write whatever is selected or deselected
        meanwhile, read back from the placements kept. One of the champion's
        mods alone (the skin), one of them with each other selected mod whose
        own kept placement fits beside them. Nothing when the skin's placement
        is not kept (a build of seconds), or for a patch that is ready already."""
        champions = [p for p in packages if selection.is_champion_package(p)]
        if not champions or len(champions) == len(packages):
            return

        def ready(part_key: Tuple) -> bool:
            return any(p.key == part_key for p in self._ready_parts)

        def builder() -> PatchBuilder:
            return PatchBuilder(self.final_dir, key[0], cache_dir=None, index_dir=index_dir(),
                                cancelled=selection.cancelled, plan_dir=plan_dir())
        skin_key, floor_key = (key[0], key[1], "skin"), (key[0], key[1], "floor")
        if not ready(skin_key):
            alone = builder()
            placed, held = add_kept(alone, packages, only_champions=True)
            if not placed:
                return
            patch = alone.patch()
            self.store.keep_originals(patch)
            self._keep_ready_part(_Prepared(skin_key, patch, placed, held))
            self._prefetch_shadow(patch)
        if not ready(floor_key):
            beside = builder()
            placed, held = add_kept(beside, packages)
            if len(placed) > held:
                patch = beside.patch()
                self.store.keep_originals(patch)
                self._keep_ready_part(_Prepared(floor_key, patch, placed, held))
                self._prefetch_shadow(patch)

    def _best_ready_part(self, packages: List[Path]) -> Tuple[Optional[_Prepared], List[Tuple], Dict]:
        """The best patch built ahead that holds only packages of *packages*
        (the selection at the threshold), the files it holds and the
        selection's names by file; (None, [], {}) when there is none. One with
        the champion's mods (the skin) before one without, then the one that
        holds the most. Never one holding a package that is not selected any
        more."""
        key = _packages_key(packages, self.map_id_source())
        if key is None:
            return None, [], {}
        names = {pid: packages[i].name for i, pid in enumerate(key[1])}
        best, best_ids, best_rank = None, [], (False, 0)
        for candidate in list(self._ready_parts) + ([self._prepared] if self._prepared is not None else []):
            ids = [candidate.key[1][i] for i in candidate.placed]
            rank = (candidate.champions > 0, len(ids))
            if candidate.key[0] == key[0] and ids and all(pid in names for pid in ids) and rank > best_rank:
                best, best_ids, best_rank = candidate, ids, rank
        return best, best_ids, names

    def _take_ready_part(self, packages: List[Path]) -> Tuple[Optional[Patch], List[str]]:
        """The patch of _best_ready_part, taken (a patch is written once),
        and the names of the selection's packages it does not hold."""
        best, best_ids, names = self._best_ready_part(packages)
        if best is None:
            return None, []
        self._ready_parts = [p for p in self._ready_parts if p is not best]
        if self._prepared is best:
            self._prepared = None
        patch = best.patch
        patch.skins = [names[pid] for pid in best_ids]
        patch.prepared = True
        return patch, [name for pid, name in names.items() if pid not in best_ids]

    def _take_prepared(self, packages: List[Path]) -> Optional[Patch]:
        """The patch built ahead for exactly *packages*, or None. Taken either way:
        a patch is written once."""
        prepared, self._prepared = self._prepared, None
        if prepared is None:
            return None
        if prepared.key != _packages_key(packages, self.map_id_source()):
            self._keep_ready_part(prepared)  # another selection's: a part of this one, maybe
            return None
        patch = prepared.patch
        patch.skins = [packages[i].name for i in prepared.placed]  # the injection's names
        patch.prepared = True
        return patch

    # -- restore

    def _stop_loaded_watch(self) -> None:
        """Stop retrying a loaded game's restore (it is being restored another way)."""
        self._loaded_watch_stop.set()

    def restore_loaded_game(self, delay: float = 0.0) -> bool:
        """The game finished loading its assets: put the game's own DATA/FINAL
        folder back at its path while it still runs.

        Riot Vanguard checks the game's files during a match and flags any WAD
        modified on disk; the skin has already been loaded by then.  The game's
        open handles keep reading the shadow copies, while Vanguard looking
        at the game's paths sees the game's own WADs.  *delay* seconds are
        waited first (the loading screen, for a call on InProgress).  True when
        DATA/FINAL is the game's own folder again.  When it cannot be put back
        yet it is retried while the game runs, and still left for later.
        """
        with _FILES_LOCK:
            if self._closing:
                return True
            managed = self.shadow is not None and self.shadow.has_marker()
            if not self.store.applied() and not managed:
                return True
            if self._loaded_watch is not None and self._loaded_watch.is_alive():
                return False
            if managed:
                if delay <= 0:
                    was_active = self.shadow.active()
                    if self.shadow.detach():
                        if was_active:
                            log.info("[BACKEND] DATA/FINAL is the game's own folder again")
                        return True
                self._loaded_watch_stop = threading.Event()
                self._loaded_watch = threading.Thread(
                    target=_detach_after_load,
                    args=(self.shadow, self._loaded_watch_stop, delay),
                    daemon=True, name="WadAlignDetachLoadedGame")
                self._loaded_watch.start()
                return False
            # A patch from before the shadow overlay (or no shadow configured):
            # put the original bytes back while the game runs, if it lets go
            if delay <= 0:
                pids = _game_pids()
                if pids is None:
                    return False  # no process list: never write the files while a game may run
                if pids == []:
                    if _restore(self.store, self.final_dir):
                        log.info("[BACKEND] The game's files are back to their own")
                        self.warm_index()
                        return True
                    return False
                log.info("[BACKEND] The game has loaded: putting the game's own files back while it runs")
                if _restore(self.store, self.final_dir, lock_timeout=0.0, quiet=True):
                    log.info("[BACKEND] The game's files are back to their own")
                    self.warm_index()
                    return True
            self._loaded_watch_stop = threading.Event()
            self._loaded_watch = threading.Thread(
                target=_restore_after_load,
                args=(self.store, self.final_dir, self._loaded_watch_stop, delay),
                daemon=True, name="WadAlignRestoreLoadedGame")
            self._loaded_watch.start()
            return False

    def restore(self) -> None:
        """Take the applied patch back out, now or once the game process exits."""
        with _FILES_LOCK:
            self._stop_loaded_watch()
            if not self.store.applied():
                if self.shadow is not None and self.shadow.has_marker():
                    self.shadow.detach()  # put DATA/FINAL back if a marker was left
                return
            pids = _game_pids()
            if not pids:  # none, or no process list: a held file is kept for later
                if _restore(self.store, self.final_dir):
                    log.info("[BACKEND] The game's files are back to their own")
                    self.warm_index()
                return
            if self._exit_watch is not None and self._exit_watch.is_alive():
                return
            log.info("[BACKEND] The game still runs: the skin is taken out when it exits")
            self._exit_watch = threading.Thread(target=_restore_after_exit,
                                                args=(self.store, pids, self.final_dir),
                                                daemon=True, name="WadAlignRestoreAfterGame")
            self._exit_watch.start()

    def watch_game(self) -> None:
        """The game has started: take the applied patch out the moment its
        process exits, whatever ends it (the game's end, a crash, Alt+F4).
        Nothing when no game process is found yet: a patch is never taken out
        before a game that is still to load it (the next event asks again).
        A game of an earlier champion select still running is not this one:
        the watch is this game's."""
        with _FILES_LOCK:
            if not self.store.applied():
                return
            running = _game_pids()
            if running is None:
                return
            if (running and self._exit_watch is not None and self._exit_watch.is_alive()
                    and set(running) <= set(self._exit_watch_pids)):
                return  # this game is watched already
            leftovers = self.leftover_games()
            pids = _game_pids(leftovers)
            if not pids:
                return
            if (self._exit_watch is not None and self._exit_watch.is_alive()
                    and set(self._exit_watch_pids) & set(pids)):
                return  # this game is watched already
            self._stop_loaded_watch()
            ids = [i for i in map(_process_id, pids) if i is not None]
            self._games_seen.update(ids)
            log.info("[BACKEND] The game runs: its files are restored when it exits")
            self._exit_watch_pids = list(pids)
            self._exit_watch = threading.Thread(target=_restore_after_exit,
                                                args=(self.store, pids, self.final_dir, leftovers),
                                                daemon=True, name="WadAlignRestoreAfterGame")
            self._exit_watch.start()

    def leftover_games(self) -> FrozenSet[ProcessId]:
        """The game processes of earlier games (those Rose applied a patch to)
        that still run. Called at a champion select, when this game has not
        started: one still running never exited (stuck in the background)."""
        if not self._games_seen:
            return frozenset()
        running = _game_pids()
        if running is None:
            return frozenset()  # no process list: nothing is known to be a leftover
        now = {i for i in map(_process_id, running) if i is not None}
        leftovers = frozenset(self._games_seen & now)
        self._games_seen &= now  # the ones that exited are forgotten
        if leftovers and leftovers != self._leftovers_told:
            log.warning("[BACKEND] A game from earlier still runs in the background (PID "
                        f"{', '.join(str(pid) for pid, _t in sorted(leftovers))}): it is not this game")
        self._leftovers_told = leftovers
        return leftovers

    def _restore_past_leftovers(self) -> None:
        """Under the files lock, in a champion select: the patch of an earlier
        game whose process never exited (only leftovers run) goes back now, so
        this game's selection is built ahead from the game's own files."""
        leftovers = self.leftover_games()
        if not leftovers or _game_pids(leftovers) != []:
            return
        try:
            if self.store.restore(lock_timeout=5.0, final_dir=self.final_dir):
                log.info("[BACKEND] The earlier game's patch is taken out (its process still runs in the background)")
        except WadLocked as e:
            log.warning(f"[BACKEND] The earlier game's patch cannot be taken out yet: {e}")
            _report_leftover_game(e)
        except Exception as e:  # noqa: BLE001 - the threshold tries again
            log.warning(f"[BACKEND] The earlier game's patch cannot be taken out yet: {e}")

    def stop(self) -> None:
        """The injection is over (the user stopped it, the game ended): take the skin out."""
        self.restore()

    def shutdown(self) -> None:
        """Rose is closing: nothing more is applied, and what is applied goes back
        now unless the game holds the files (the next start does it then)."""
        self._closing = True
        self._stop_loaded_watch()
        with self._prepare_wake:
            self._prepare_wake.notify_all()
        with _FILES_LOCK:
            if self.store.applied() and not _game_may_run():
                if _restore(self.store, self.final_dir):
                    log.info("[BACKEND] The game's files are back to their own")
            # Even with the game still running: DATA/FINAL must show the game's
            # own WADs for Vanguard. The open handles keep the shadow copies.
            if self.shadow is not None and self.shadow.has_marker():
                try:
                    if self.shadow.detach():
                        log.info("[BACKEND] DATA/FINAL is the game's own folder again")
                except Exception as e:  # noqa: BLE001 - the next start recovers it
                    log.debug(f"[BACKEND] Could not put DATA/FINAL back at shutdown: {e}")

    @staticmethod
    def recover_at_startup() -> None:
        """Restore what a Rose that was killed or crashed left in the game's files
        (after the game, if one runs). Never raises."""
        try:
            # Builds kept a cache of aligned chunks here before: it is not used anymore
            shutil.rmtree(state_dir() / "cache", ignore_errors=True)
            # Put the game's own DATA/FINAL back first: a crash may have left
            # the junction to the shadow tree in place
            overlay = ShadowOverlay.recover(state_dir())
            store = PatchStore(state_dir(), shadow=overlay)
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
