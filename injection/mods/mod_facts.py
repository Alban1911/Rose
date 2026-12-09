#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Hashes of a mod's content: the index of a stored archive (what a renamed
custom skin is found by), and the content hashes party mode shares and older
manifests kept (folderHash, wadHashes).

Manifests written by Rose 1.5.10 and older also hold a category mod's
"shipsLanguageTable" fact, which only the loading screen name read: it is
left in the entry, unread.
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from utils.core.modpkg import MODPKG_SUFFIX, ModPackage, extract_modpkg
from utils.core.paths import get_injection_dir

from .mod_files import ModFiles, is_mod_archive

PARTY_HASH_LENGTH = 32
_FACTS_SCRATCH = "mod_facts"
_UNPACKED_PREFIX = "facts-"



def _full_content_digest(entries) -> str:
    """Hash (relative path, file digest) pairs the same way for folders and
    archives: the whole hex digest is the manifest's folderHash."""
    digest = hashlib.sha256()
    for relative_path, file_digest in sorted(entries, key=lambda e: e[0].casefold()):
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_digest)
        digest.update(b"\0")
    return digest.hexdigest()


def _content_digest(entries) -> str:
    """Hash (relative path, file digest) pairs the same way for folders and archives."""
    return _full_content_digest(entries)[:PARTY_HASH_LENGTH]


def _hash_stream(stream) -> bytes:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.digest()


def _is_preview_image(relative_path: str) -> bool:
    return relative_path.replace("\\", "/").casefold() == "meta/image.png"


def _folder_content_hash(folder: Path) -> Optional[str]:
    entries = []
    for file_path in folder.rglob("*"):
        if not file_path.is_file():
            continue
        relative_path = file_path.relative_to(folder).as_posix()
        if _is_preview_image(relative_path):
            continue
        with file_path.open("rb") as stream:
            entries.append((relative_path, _hash_stream(stream)))
    return _content_digest(entries) if entries else None


def _modpkg_unpacked_entries(package_path: Path) -> list:
    """(relative path, file digest) of the files a .modpkg unpacks to, as the
    folder it is imported as holds them."""
    entries = []
    with ModPackage.open(package_path) as package:
        for relative_path, content in package.iter_files():
            if _is_preview_image(relative_path):
                continue
            entries.append((relative_path, hashlib.sha256(content).digest()))
    return entries


def _archive_content_hash(archive_path: Path) -> Optional[str]:
    if archive_path.suffix.lower() == MODPKG_SUFFIX:
        entries = _modpkg_unpacked_entries(archive_path)
        return _content_digest(entries) if entries else None
    entries = []
    with zipfile.ZipFile(archive_path, "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            relative_path = info.filename.replace("\\", "/").lstrip("/")
            if _is_preview_image(relative_path):
                continue
            with archive.open(info) as stream:
                entries.append((relative_path, _hash_stream(stream)))
    return _content_digest(entries) if entries else None



def archive_index_hash(mod: Path) -> Optional[str]:
    """A digest of a mod archive's index: each file's name, size and CRC32
    as the ZIP's central directory lists them, read in a moment where
    hashing the content reads every byte. The same whatever the archive is
    named, and however its files are compressed: a renamed custom skin is
    found by it (manifest._content_match). The preview image is left out, as
    the content hash leaves it out. None for a folder or a .modpkg, which
    have no such index. Raises OSError, zipfile.BadZipFile."""
    mod = Path(mod)
    if not mod.is_file() or not is_mod_archive(mod):
        return None
    with zipfile.ZipFile(mod) as archive:
        rows = sorted(
            (info.filename.replace("\\", "/").lstrip("/").casefold(), info.file_size, info.CRC)
            for info in archive.infolist()
            if not info.is_dir() and not _is_preview_image(info.filename)
        )
    digest = hashlib.sha256()
    for name, size, crc in rows:
        digest.update(f"{name}\0{size}\0{crc:08x}\n".encode("utf-8"))
    return digest.hexdigest()


def compute_mod_hashes(mod: Path) -> tuple[str, dict[str, str]]:
    """The full content hash of the mod at *mod* (a folder, a ZIP archive
    whatever its name, or a .modpkg; the manifest's folderHash) and its WADs'
    hashes, in one pass over its files: a voiceover pack is gigabytes.

    Raises OSError, zipfile.BadZipFile or ValueError (a .modpkg it cannot
    unpack).
    """
    mod = Path(mod)
    if not mod.exists():
        raise FileNotFoundError(f"Mod not found: {mod}")
    with _readable(mod) as readable:
        return _hashes_of(readable)


@contextmanager
def _readable(mod: Path) -> Iterator[Path]:
    """*mod* as ModFiles reads it, a folder or a ZIP archive: a .modpkg unpacked."""
    if mod.is_file() and mod.suffix.lower() == MODPKG_SUFFIX:
        with _unpacked_modpkg(mod) as folder:
            yield folder
    else:
        yield mod


def _facts_scratch_dir() -> Path:
    """Where a .modpkg is unpacked to be read, one folder per read: in Rose's
    injection folder (the desktop user's, on the drive of Rose's data)."""
    return get_injection_dir() / _FACTS_SCRATCH


@contextmanager
def _unpacked_modpkg(package: Path) -> Iterator[Path]:
    scratch = _facts_scratch_dir() / f"{_UNPACKED_PREFIX}{uuid.uuid4().hex}"
    scratch.mkdir(parents=True)
    try:
        extract_modpkg(package, scratch)
        yield scratch
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def remove_unpacked_leftovers() -> None:
    """Remove the .modpkg copies reads left unpacked: Rose closed while it
    read one leaves the whole mod there, gigabytes for a voiceover pack. Only
    for Rose's start, before anything reads a mod: no other Rose runs then."""
    try:
        leftovers = [entry for entry in _facts_scratch_dir().iterdir()
                     if entry.name.startswith(_UNPACKED_PREFIX)]
    except OSError:
        return
    for entry in leftovers:
        shutil.rmtree(entry, ignore_errors=True)


def _hashes_of(mod: Path) -> tuple[str, dict[str, str]]:
    entries = []
    wad_hashes: dict[str, str] = {}
    with ModFiles(mod) as files:
        for relative_path in files.files_under():
            if _is_preview_image(relative_path):
                continue
            with files.open(relative_path) as stream:
                file_digest = _hash_stream(stream)
            entries.append((relative_path, file_digest))
            if relative_path.casefold().endswith((".wad", ".wad.client")):
                wad_hashes[relative_path] = file_digest.hex()
    return _full_content_digest(entries), wad_hashes
