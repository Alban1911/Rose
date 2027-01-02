#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Apply a skin by aligning its package into the game's WAD archives.

A skin package (.fantome, already made the champion's skin 0) is turned into a
patch of the game's WADs (build.py): each changed slot gets new bytes with the
slot's exact compressed size, uncompressed size and XXH3_64 checksum, so every
archive's header and table of contents stay byte for byte the game's. The
patch is written into shadow copies of the affected WADs before a game and
taken back out after it (patch.py, shadow.py); the game's own WADs are never
modified.

xxh3_align.py and propbin.py are copied unchanged from WadAlign; wad.py holds
the archive helpers WadAlign keeps in tools/align_wad.py, and build.py is its
tools/apply_fantome.py as a library.
"""
