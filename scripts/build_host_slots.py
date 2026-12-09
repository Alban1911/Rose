#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Write injection/wadalign/host_slots.json: the Global.wad.client slots a
custom mod's files may borrow.

A file of a mod that is bigger than its own slot is written into a borrowed
slot instead, and the files that name it are pointed there
(injection/wadalign/build.py). A borrowed slot must belong to a WAD every game
loads (Global.wad.client) and hold a file no Summoner's Rift, ARAM or Arena
game loads: Teamfight Tactics' and Little Legends' assets. Two kinds of them
are left out, as the game does load them outside TFT: TFT's particle assets
(assets/maps/particles/tft/: borrowing them crashed the game while loading),
and any file a BIN of a non-TFT map's WADs or of UI.wad.client names. Only
their paths are kept: Rose checks each against the game's own table before
using it, so the list stays usable across League patches (a slot that changed
is skipped).

    python scripts/build_host_slots.py --hashes path/to/hashes.game.txt
        [--game "C:\\Riot Games\\League of Legends\\Game"]

Needs CommunityDragon's hashes.game.txt (the names of the game's files).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from injection.wadalign.build import GLOBAL_BORROW_SLOTS  # noqa: E402
from injection.wadalign.mods import _starts_with, hash_offsets, prop_strings  # noqa: E402
from injection.wadalign.wad import decompress, wad_toc_file  # noqa: E402

OUTPUT = ROOT / "injection" / "wadalign" / "host_slots.json"

# Teamfight Tactics' and Little Legends' files: never loaded outside TFT
TFT_ONLY = re.compile(
    r"^assets/(?:ux/tft/|loot/companions/|loot/tftmapskins/|loadouts/tft(?:damage|map|zoom)skins/)"
)
# Smaller slots are not worth listing: a borrowed slot hosts a whole file
MIN_CSZ = 4096


# Teamfight Tactics' map: its BINs naming TFT assets do not make them loaded elsewhere
TFT_MAP = re.compile(r"^map22[.]", re.I)


def named_outside_tft(final: Path, candidates: dict[int, str]) -> set[int]:
    """The candidates a BIN of a non-TFT map's WADs or of UI.wad.client names,
    by path or by file hash: those games load them."""
    wads = [w for w in (final / "Maps" / "Shipping").glob("*.wad.client") if not TFT_MAP.match(w.name)]
    wads.append(final / "UI.wad.client")
    wanted = set(candidates)
    named: set[int] = set()
    for wad in wads:
        _, toc = wad_toc_file(str(wad))
        with open(wad, "rb") as f:
            for e in toc.values():
                if e["type"] != 3:
                    continue
                f.seek(e["off"])
                chunk = f.read(e["csz"])
                if _starts_with(chunk) != b"PROP":
                    continue
                data = decompress(chunk)
                named |= wanted & set(prop_strings(data))
                named |= {h for _at, h in hash_offsets(data, wanted)}
    return named


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hashes", required=True, type=Path, help="CommunityDragon's hashes.game.txt")
    ap.add_argument("--game", type=Path, default=Path(r"C:\Riot Games\League of Legends\Game"),
                    help="League's Game folder")
    args = ap.parse_args()

    _, toc = wad_toc_file(str(args.game / "DATA" / "FINAL" / "Global.wad.client"))
    offsets: dict[int, int] = {}
    for e in toc.values():
        offsets[e["off"]] = offsets.get(e["off"], 0) + 1
    reserved = {p.lower() for p in GLOBAL_BORROW_SLOTS}  # the skins' own borrowed slots

    paths = []
    with open(args.hashes, encoding="utf-8", errors="replace") as f:
        for line in f:
            h, _, path = line.partition(" ")
            path = path.rstrip("\n")
            if not TFT_ONLY.match(path.lower()) or path.lower() in reserved:
                continue
            try:
                e = toc.get(int(h, 16))
            except ValueError:
                continue
            if e and e["type"] == 3 and not e["dup"] and offsets[e["off"]] == 1 and e["csz"] >= MIN_CSZ:
                paths.append((e["csz"], path))
    from injection.wadalign.wad import path_hash  # noqa: E402

    loaded = named_outside_tft(args.game / "DATA" / "FINAL", {path_hash(p): p for _, p in paths})
    paths = sorted((c, p) for c, p in paths if path_hash(p) not in loaded)
    print(f"{len(loaded)} TFT slots left out: a non-TFT map's or the UI's BINs name them")
    OUTPUT.write_text(json.dumps({
        "about": "Global.wad.client slots of Teamfight Tactics and Little Legends assets that custom mods may "
                 "borrow (scripts/build_host_slots.py). Each is checked against the game's table before use.",
        "generated": date.today().isoformat(),
        "slots": [p for _, p in paths],
    }, indent=0) + "\n", encoding="utf-8")
    total = sum(c for c, _ in paths)
    print(f"{len(paths)} slots ({total / 1e6:.0f} MB compressed, largest {paths[-1][0] / 1e6:.2f} MB) -> {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
