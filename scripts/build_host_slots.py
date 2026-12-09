#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Write injection/wadalign/host_slots.json: the Global.wad.client slots a
custom mod's files may borrow.

A file of a mod that is bigger than its own slot is written into a borrowed
slot instead, and the files that name it are pointed there
(injection/wadalign/build.py). A borrowed slot must belong to a WAD every game
loads (Global.wad.client) and hold a file no Summoner's Rift, ARAM or Arena
game loads: Teamfight Tactics' and Little Legends' assets. Only their paths are
kept: Rose checks each against the game's own table before using it, so the
list stays usable across League patches (a slot that changed is skipped).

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
from injection.wadalign.wad import wad_toc_file  # noqa: E402

OUTPUT = ROOT / "injection" / "wadalign" / "host_slots.json"

# Teamfight Tactics' and Little Legends' files: never loaded outside TFT
TFT_ONLY = re.compile(
    r"^assets/(?:ux/tft/|maps/particles/tft/|loot/companions/|loot/tftmapskins/|loadouts/tft(?:damage|map|zoom)skins/)"
)
# Smaller slots are not worth listing: a borrowed slot hosts a whole file
MIN_CSZ = 4096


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
    paths.sort()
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
