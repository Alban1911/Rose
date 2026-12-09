"""Minimal reader/writer for League of Legends PROP (property bin) v3 files.

The real-skin path needs more than raw trailing bytes: the decompressed size in
the WAD table of contents must be exact, and the .bin must stay parseable.  This
module keeps the object blobs byte-for-byte, except for the edits that matter:

* dependency list (append the source skin bin path),
* root object path hashes (remap ``SkinN`` to the target slot),
* two top-level root strings (entry name and description),
* synthetic pad objects, each holding one long ASCII string.

The synthetic objects and their constants match the reference layout
(``data/chunks/1112190965948679243.sample.zst``): class hash
``0x45cd899f``, one string property ``0xecf1c6bc``, path hashes
``0x7f9a0001..`` and 65,500-byte strings of ``0x61`` (under the u16 limit of
65,535).  Rebuilding from the installed ``skin1.bin`` and ``skin0.bin`` with
these rules reproduces the reference payload byte-for-byte.

Only PROP version 3 is supported.  Version 1/2 differ in the header and are not
needed by any current League asset used here.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

PROP_MAGIC = b"PROP"
VERSION = 3

STRING_TYPE = 16
NAME_HASH = 0x2D78C328
DESCRIPTION_HASH = 0x939E7B29

DUMMY_CLASS_HASH = 0x45CD899F
DUMMY_FIELD_HASH = 0xECF1C6BC
DUMMY_PATH_BASE = 0x7F9A0001
DUMMY_BYTE = b"a"
DUMMY_STRING_MAX = 65_500
STRING_MAX = 65_535

# Fixed-size scalar/vector property values.  Strings (16) and containers are
# handled separately.  Types 12..15 are vectors/matrices in the format.
SIMPLE_SIZES = {
    0: 0,
    1: 1,
    2: 1,
    3: 1,
    4: 2,
    5: 2,
    6: 4,
    7: 4,
    8: 8,
    9: 8,
    10: 4,
    11: 8,
    12: 12,
    13: 16,
    14: 64,
    15: 4,
    17: 4,
    18: 8,
}


class PropError(ValueError):
    """Raised when a property bin cannot be parsed or rebuilt safely."""


@dataclass
class PropHeader:
    name_hash: int
    type: int
    value_off: int
    end: int


@dataclass
class PropBin:
    version: int
    dependencies: list[bytes]
    classes: list[int]
    objects: list[bytes]  # path hash + u16 prop count + raw property bytes
    meta: dict = field(default_factory=dict)

    # ---------------------------------------------------------------- parsing

    @classmethod
    def parse(cls, data: bytes) -> "PropBin":
        if len(data) < 12 or data[:4] != PROP_MAGIC:
            raise PropError("not a PROP file")
        version, dep_count = struct.unpack_from("<II", data, 4)
        if version != VERSION:
            raise PropError(f"unsupported PROP version {version}")
        pos = 12
        dependencies: list[bytes] = []
        for _ in range(dep_count):
            if pos + 2 > len(data):
                raise PropError("truncated dependency length")
            n = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            if pos + n > len(data):
                raise PropError("truncated dependency string")
            dependencies.append(data[pos:pos + n])
            pos += n
        if pos + 4 > len(data):
            raise PropError("truncated object count")
        object_count = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if object_count > 100_000:
            raise PropError(f"implausible object count {object_count:,}")
        if pos + 4 * object_count > len(data):
            raise PropError("truncated class hash table")
        classes = list(struct.unpack_from(f"<{object_count}I", data, pos))
        pos += 4 * object_count
        objects: list[bytes] = []
        for index in range(object_count):
            if pos + 4 > len(data):
                raise PropError(f"truncated object {index} size")
            size = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            if size < 6 or pos + size > len(data):
                raise PropError(f"object {index} size {size:,} does not fit")
            blob = data[pos:pos + size]
            path_hash, prop_count = struct.unpack_from("<IH", blob, 0)
            if prop_count > 10_000:
                raise PropError(f"object {index} has implausible prop count")
            objects.append(blob)
            pos += size
        if pos != len(data):
            raise PropError(f"{len(data) - pos:,} trailing bytes after last object")
        return cls(version, dependencies, classes, objects)

    # --------------------------------------------------------------- writing

    def to_bytes(self) -> bytes:
        if len(self.classes) != len(self.objects):
            raise PropError("class/object count mismatch")
        out = bytearray(PROP_MAGIC)
        out += struct.pack("<II", self.version, len(self.dependencies))
        for dep in self.dependencies:
            out += struct.pack("<H", len(dep)) + dep
        out += struct.pack("<I", len(self.classes))
        for class_hash in self.classes:
            out += struct.pack("<I", class_hash)
        for blob in self.objects:
            out += struct.pack("<I", len(blob)) + blob
        return bytes(out)

    def object_path(self, index: int) -> int:
        return struct.unpack_from("<I", self.objects[index], 0)[0]

    def find_object(self, path_hash: int) -> int:
        for index in range(len(self.objects)):
            if self.object_path(index) == path_hash:
                return index
        raise PropError(f"no object with path hash {path_hash:#010x}")

    def root_index(self, preferred: int | None = None) -> int:
        if preferred is not None:
            if not 0 <= preferred < len(self.objects):
                raise PropError(f"object index {preferred} out of range")
            return preferred
        return 0

    # ------------------------------------------------------------- properties

    @staticmethod
    def _value_end(blob: bytes, off: int, type_id: int) -> int:
        if type_id in SIMPLE_SIZES:
            return off + SIMPLE_SIZES[type_id]
        if type_id == 16:
            if off + 2 > len(blob):
                raise PropError("truncated string length")
            return off + 2 + struct.unpack_from("<H", blob, off)[0]
        if type_id in (128, 129):
            if off + 9 > len(blob):
                raise PropError("truncated list header")
            size = struct.unpack_from("<I", blob, off + 1)[0]
            return off + 9 + size
        if type_id in (130, 131):
            if off + 8 > len(blob):
                raise PropError("truncated embedded header")
            size = struct.unpack_from("<I", blob, off + 4)[0]
            return off + 8 + size
        if type_id == 132:
            return off + 4
        if type_id == 133:
            if off + 2 > len(blob):
                raise PropError("truncated option header")
            elem_type, present = blob[off], blob[off + 1]
            return PropBin._value_end(blob, off + 2, elem_type) if present else off + 2
        if type_id == 134:
            if off + 10 > len(blob):
                raise PropError("truncated map header")
            size = struct.unpack_from("<I", blob, off + 2)[0]
            return off + 10 + size
        if type_id == 135:
            return off + 1
        raise PropError(f"unsupported property type {type_id} at offset {off:,}")

    def properties(self, obj_index: int) -> list[PropHeader]:
        blob = self.objects[obj_index]
        prop_count = struct.unpack_from("<H", blob, 4)[0]
        out: list[PropHeader] = []
        pos = 6
        for _ in range(prop_count):
            if pos + 5 > len(blob):
                raise PropError(f"object {obj_index}: truncated property header")
            name_hash = struct.unpack_from("<I", blob, pos)[0]
            type_id = blob[pos + 4]
            value_off = pos + 5
            end = self._value_end(blob, value_off, type_id)
            if end > len(blob):
                raise PropError(f"object {obj_index}: property overruns its object")
            out.append(PropHeader(name_hash, type_id, value_off, end))
            pos = end
        if pos != len(blob):
            raise PropError(
                f"object {obj_index}: parsed {pos:,} of {len(blob):,} bytes"
            )
        return out

    def find_property(self, obj_index: int, name_hash: int) -> PropHeader:
        """Find the first top-level property with ``name_hash``.

        We intentionally stop at the first match.  Root entry name/description
        are early properties; there is no need to walk opaque later types in
        order to edit them.
        """
        blob = self.objects[obj_index]
        prop_count = struct.unpack_from("<H", blob, 4)[0]
        pos = 6
        for _ in range(prop_count):
            if pos + 5 > len(blob):
                raise PropError(f"object {obj_index}: truncated property header")
            found = struct.unpack_from("<I", blob, pos)[0]
            type_id = blob[pos + 4]
            value_off = pos + 5
            end = self._value_end(blob, value_off, type_id)
            if end > len(blob):
                raise PropError(f"object {obj_index}: property overruns its object")
            if found == name_hash:
                return PropHeader(found, type_id, value_off, end)
            pos = end
        raise PropError(
            f"object {obj_index}: no property {name_hash:#010x} in its first "
            f"{prop_count} headers"
        )

    def get_string(self, obj_index: int, name_hash: int) -> bytes:
        prop = self.find_property(obj_index, name_hash)
        if prop.type != STRING_TYPE:
            raise PropError(
                f"object {obj_index}: property {name_hash:#010x} is type {prop.type}, not string"
            )
        blob = self.objects[obj_index]
        length = struct.unpack_from("<H", blob, prop.value_off)[0]
        return blob[prop.value_off + 2:prop.value_off + 2 + length]

    def set_string(self, obj_index: int, name_hash: int, value: bytes) -> None:
        if len(value) > STRING_MAX:
            raise PropError(f"string is {len(value):,} bytes, over the u16 limit")
        prop = self.find_property(obj_index, name_hash)
        if prop.type != STRING_TYPE:
            raise PropError(
                f"object {obj_index}: property {name_hash:#010x} is type {prop.type}, not string"
            )
        blob = self.objects[obj_index]
        self.objects[obj_index] = (
            blob[:prop.value_off]
            + struct.pack("<H", len(value))
            + value
            + blob[prop.end:]
        )

    # ------------------------------------------------------------- structural

    def replace_path_hash(self, old: int, new: int) -> int:
        """Replace a 32-bit path hash everywhere inside every object blob.

        This mirrors the vendor remap: the root object's path and the
        ObjectLink references to it both change.  Returns the number of blobs
        that changed.  Dependencies and class hashes are not touched.
        """
        old_bytes = struct.pack("<I", old)
        new_bytes = struct.pack("<I", new)
        changed = 0
        for index, blob in enumerate(self.objects):
            replaced = blob.replace(old_bytes, new_bytes)
            if replaced != blob:
                self.objects[index] = replaced
                changed += 1
        return changed

    def add_dependency(self, path: str | bytes) -> bool:
        dep = path.encode() if isinstance(path, str) else path
        if dep in self.dependencies:
            return False
        if len(dep) > STRING_MAX:
            raise PropError("dependency path is over the u16 limit")
        self.dependencies.append(dep)
        return True

    def append_dummy(self, string_len: int, path_index: int = 0) -> None:
        if not 0 <= string_len <= DUMMY_STRING_MAX:
            raise PropError(f"dummy string length {string_len} out of range")
        path_hash = DUMMY_PATH_BASE + path_index
        if any(self.object_path(i) == path_hash for i in range(len(self.objects))):
            raise PropError(f"dummy path hash {path_hash:#010x} already exists")
        blob = (
            struct.pack("<IH", path_hash, 1)
            + struct.pack("<IBH", DUMMY_FIELD_HASH, STRING_TYPE, string_len)
            + DUMMY_BYTE * string_len
        )
        self.objects.append(blob)
        self.classes.append(DUMMY_CLASS_HASH)

    def strip_to_skin_core(self, dep: str | bytes, root_hash: int, resolver_hash: int) -> bool:
        """Keep only root/resolver objects and a single dependency on the original skin bin."""
        keep = [
            i for i, cls in enumerate(self.classes)
            if cls in (0x9B67E9F6, 0xEF3A0F33)
            or self.object_path(i) in (root_hash, resolver_hash)
        ]
        if not keep:
            return False
        self.objects = [self.objects[i] for i in keep]
        self.classes = [self.classes[i] for i in keep]
        dep_bytes = dep.encode() if isinstance(dep, str) else dep
        self.dependencies = [dep_bytes]
        return True

    def append_dummy_count(self, count: int, string_len: int = DUMMY_STRING_MAX) -> None:
        for i in range(count):
            self.append_dummy(string_len, path_index=i)

    # ---------------------------------------------------------------- helpers

    @property
    def object_count(self) -> int:
        return len(self.objects)

    def summary(self) -> dict:
        return dict(
            version=self.version,
            dependencies=[d.decode("latin1") for d in self.dependencies],
            objects=self.object_count,
            classes=[f"{c:#010x}" for c in self.classes],
            bytes=len(self.to_bytes()),
        )


def fnv1a_32(text: str) -> int:
    """Riot's FNV-1a 32-bit path hash (lowercase)."""
    h = 0x811C9DC5
    for byte in text.lower().encode():
        h = ((h ^ byte) * 0x01000193) & 0xFFFFFFFF
    return h


def skin_root_hashes(champion: str, skin: int) -> tuple[int, int]:
    base = f"Characters/{champion}/Skins/Skin{skin}"
    return fnv1a_32(base), fnv1a_32(base + "/Resources")


def skin_dependency(champion: str, skin: int) -> str:
    return f"DATA/Characters/{champion}/Skins/Skin{skin}.bin"


def dummy_entry_cost(string_len: int = DUMMY_STRING_MAX) -> int:
    """Bytes added per dummy object, including its class hash."""
    return 4 + 4 + 4 + 2 + 5 + 2 + string_len


def build_skin_payload(
    source_bin: bytes,
    target_bin: bytes,
    champion: str,
    from_skin: int,
    to_skin: int,
    target_size: int,
    *,
    dummy_string_len: int = DUMMY_STRING_MAX,
    copy_target_name: bool = True,
) -> tuple[bytes, dict]:
    """Rebuild a source skin bin as a target-slot payload of exactly target_size.

    This is the standard structural construction:

    * remap ``Characters/<champion>/Skins/Skin<from>[/Resources]`` to the target
      slot, including internal ObjectLink references,
    * append the source bin as a dependency,
    * use the target slot's root entry name,
    * expand the root description with ASCII spaces,
    * append dummy PROP objects until the target ``usz`` is exact.

    Returns ``(payload, metadata)``.  The metadata is JSON-safe and intended for
    the proof-of-work manifest.
    """
    if not 0 <= from_skin <= 999 or not 0 <= to_skin <= 999:
        raise PropError("skin indices must be between 0 and 999")
    src = PropBin.parse(source_bin)
    tgt = PropBin.parse(target_bin) if copy_target_name else None
    if src.object_count == 0:
        raise PropError("source bin has no objects")

    old0, old1 = skin_root_hashes(champion, from_skin)
    new0, new1 = skin_root_hashes(champion, to_skin)
    remap_counts = {
        f"{old0:#010x}->{new0:#010x}": src.replace_path_hash(old0, new0),
        f"{old1:#010x}->{new1:#010x}": src.replace_path_hash(old1, new1),
    }

    dep = skin_dependency(champion, from_skin)
    dep_added = src.add_dependency(dep)

    src_root = 0
    try:
        src_root = src.find_object(new0)
    except PropError:
        if src.object_path(0) != new0:
            raise PropError(
                f"source bin has no root object for {champion} skin {to_skin} "
                f"({new0:#010x})"
            ) from None

    target_name = None
    if tgt is not None:
        try:
            tgt_root = tgt.find_object(new0)
        except PropError:
            tgt_root = 0
        try:
            target_name = tgt.get_string(tgt_root, NAME_HASH)
        except PropError:
            target_name = None
    if target_name is not None:
        src.set_string(src_root, NAME_HASH, target_name)

    try:
        description = src.get_string(src_root, DESCRIPTION_HASH)
    except PropError:
        description = None

    def current_size() -> int:
        return len(src.to_bytes())

    # Choose the largest reasonable number of full dummy objects, leaving the
    # remainder in the description string (the vendor's 25,701 spaces).
    extra = target_size - current_size()
    stripped = False
    if extra < 0:
        stripped = src.strip_to_skin_core(dep, new0, new1)
        if stripped:
            dep_added = True
            src_root = src.find_object(new0)
            extra = target_size - current_size()
    if extra < 0:
        raise PropError(
            f"source bin is already {current_size():,} bytes after the structural "
            f"edits, larger than the {target_size:,}-byte target slot"
        )

    dummy_cost = dummy_entry_cost(dummy_string_len)
    if description is not None:
        desc_room = STRING_MAX - len(description)
    else:
        desc_room = 0

    if extra <= desc_room:
        dummy_count = 0
        desc_pad = extra
    else:
        if desc_room < 0:
            raise PropError("source description already exceeds the u16 limit")
        dummy_count = (extra - desc_room + dummy_cost - 1) // dummy_cost
        desc_pad = extra - dummy_count * dummy_cost
        if desc_pad < 0:
            # Should not happen, but prefer an extra dummy over a negative pad.
            dummy_count += 1
            desc_pad = extra - dummy_count * dummy_cost
        if desc_pad < 0 or desc_pad > desc_room:
            raise PropError(
                f"cannot pad {extra:,} bytes with {dummy_count} dummies "
                f"(description room {desc_room:,})"
            )

    if desc_pad:
        if description is None:
            raise PropError("target needs padding but the root object has no description")
        src.set_string(src_root, DESCRIPTION_HASH, description + b" " * desc_pad)

    if dummy_count:
        src.append_dummy_count(dummy_count, dummy_string_len)

    payload = src.to_bytes()
    if len(payload) != target_size:
        raise PropError(
            f"internal error: rebuilt payload is {len(payload):,} bytes, "
            f"expected {target_size:,}"
        )
    try:
        check = PropBin.parse(payload)
    except PropError as ex:
        raise PropError(f"rebuilt payload does not parse: {ex}") from None
    if check.object_count != src.object_count:
        raise PropError("rebuilt payload lost objects")

    meta = dict(
        mode=("prop-structural-stripped" if stripped else "prop-structural"),
        source_bin_bytes=len(source_bin),
        target_bin_bytes=len(target_bin),
        payload_bytes=len(payload),
        target_slot_bytes=target_size,
        dependencies_added=[dep] if dep_added else [],
        dependency_count=len(src.dependencies),
        path_remap={k: v for k, v in remap_counts.items()},
        root_object=src_root,
        target_name=(target_name.decode("latin1") if target_name is not None else None),
        description_original_bytes=(len(description) if description is not None else None),
        description_pad_bytes=desc_pad,
        dummy_objects=dummy_count,
        dummy_string_bytes=(dummy_count * dummy_string_len),
        class_hashes=len(src.classes),
        object_count=src.object_count,
    )
    return payload, meta


CEREMONY_CLASS = 0x1FF0E246
FINISHER_FIELD = 0xF10BFF42
HASH_TYPE = 0x11
NEXUS_FINISHER_CLASS = fnv1a_32("NexusFinisher")
FINISHER_FOLDER_RE = re.compile(rb"NexusFinishers/([A-Za-z0-9_]{1,64})/", re.I)


def discover_finishers(catalog_bin: bytes) -> list[str]:
    """Return the finisher folder names defined in Global's Loadouts/NexusFinishers BIN."""
    pb = PropBin.parse(catalog_bin)
    folders: list[str] = []
    seen: set[str] = set()
    for i in range(pb.object_count):
        if pb.classes[i] != NEXUS_FINISHER_CLASS:
            continue
        ph = pb.object_path(i)
        for m in FINISHER_FOLDER_RE.finditer(pb.objects[i]):
            cand = m.group(1).decode("ascii")
            if fnv1a_32(f"Loadouts/NexusFinishers/{cand}") == ph and cand not in seen:
                seen.add(cand)
                folders.append(cand)
                break
    return folders


def build_finisher_payload(
    map_bin: bytes,
    folder: str,
    target_size: int,
) -> tuple[bytes, dict]:
    """Patch a map BIN in-place to activate Nexus Finisher `folder` at exact `target_size`."""
    pb = PropBin.parse(map_bin)
    ceremonies = [i for i, cls in enumerate(pb.classes) if cls == CEREMONY_CLASS]
    if len(ceremonies) != 1:
        raise PropError(f"expected 1 ceremony object ({CEREMONY_CLASS:#010x}), found {len(ceremonies)}")
    cer_idx = ceremonies[0]

    definition = fnv1a_32(f"Loadouts/NexusFinishers/{folder}")
    blob = pb.objects[cer_idx]
    try:
        prop = pb.find_property(cer_idx, FINISHER_FIELD)
        if prop.type != HASH_TYPE:
            raise PropError(f"ceremony finisher field has unexpected type {prop.type}")
        pb.objects[cer_idx] = (
            blob[:prop.value_off]
            + struct.pack("<I", definition)
            + blob[prop.end:]
        )
    except PropError:
        prop_count = struct.unpack_from("<H", blob, 4)[0]
        pb.objects[cer_idx] = (
            blob[:4]
            + struct.pack("<H", prop_count + 1)
            + blob[6:]
            + struct.pack("<IBI", FINISHER_FIELD, HASH_TYPE, definition)
        )

    deps = [
        "Loadouts/NexusFinishers",
        f"Loadouts/NexusFinishers/{folder}/ResourceBin",
    ]
    deps_added = [d for d in deps if pb.add_dependency(d)]

    diff = len(pb.to_bytes()) - target_size
    trimmed = 0
    if diff > 0:
        rem = diff
        for i in range(pb.object_count):
            if rem == 0:
                break
            if pb.classes[i] != DUMMY_CLASS_HASH:
                continue
            try:
                val = pb.get_string(i, DUMMY_FIELD_HASH)
            except PropError:
                continue
            if not val:
                continue
            take = min(len(val), rem)
            pb.set_string(i, DUMMY_FIELD_HASH, val[:-take])
            rem -= take
            trimmed += take
        if rem > 0:
            raise PropError(
                f"map bin grew by {diff:,} bytes, but only {trimmed:,} bytes of "
                f"particleName metadata were available to trim"
            )
    elif diff < 0:
        need = -diff
        for i in range(pb.object_count):
            if pb.classes[i] != DUMMY_CLASS_HASH:
                continue
            try:
                val = pb.get_string(i, DUMMY_FIELD_HASH)
            except PropError:
                continue
            if len(val) + need <= STRING_MAX:
                pb.set_string(i, DUMMY_FIELD_HASH, val + b" " * need)
                diff = 0
                break
        if diff < 0:
            raise PropError(f"could not pad {-diff:,} bytes into map bin")

    payload = pb.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt map bin is {len(payload):,} bytes, expected {target_size:,}")
    check = PropBin.parse(payload)
    if check.object_count != pb.object_count:
        raise PropError("rebuilt map bin lost objects")

    meta = dict(
        mode="finisher-in-place",
        folder=folder,
        definition=f"{definition:#010x}",
        ceremony_object=cer_idx,
        dependencies_added=deps_added,
        trimmed_bytes=trimmed,
        payload_bytes=len(payload),
    )
    return payload, meta


def build_finisher_ui_payload(
    uibase_bin: bytes,
    folder: str,
    target_size: int,
) -> tuple[bytes, dict]:
    """Update UIBase in UI.wad.client in-place to link the finisher's HUD loadable.

    Keeps EndOfGameMainScene and system overlay scenes untouched,
    drops only the unused IGNB scene objects, and pads ConnectionError_DetectedText's
    name string with spaces to match exact target_size without adding foreign classes.
    """
    pb = PropBin.parse(uibase_bin)
    dep = f"ClientStates/Gameplay/UX/LoL/NexusFinisher/{folder}/{folder}Loadable"
    dep_added = pb.add_dependency(dep)

    ui_name_hash = fnv1a_32("name")
    keep: list[int] = []
    pad_idx: int | None = None
    dropped = 0
    for i in range(pb.object_count):
        try:
            name = pb.get_string(i, ui_name_hash).decode("latin1")
        except PropError:
            name = ""
        if "/IGNB" in name:
            dropped += 1
            continue
        if "ConnectionError_DetectedText" in name:
            pad_idx = len(keep)
        keep.append(i)

    if pad_idx is None:
        raise PropError("UIBase has no ConnectionError_DetectedText object to pad")
    pb.objects = [pb.objects[i] for i in keep]
    pb.classes = [pb.classes[i] for i in keep]

    need = target_size - len(pb.to_bytes())
    if need < 0:
        raise PropError(f"UIBase still exceeds target_size by {-need} bytes after dropping {dropped} IGNB objects")
    orig_name = pb.get_string(pad_idx, ui_name_hash)
    if len(orig_name) + need > STRING_MAX:
        raise PropError(f"UIBase pad ({need} B) exceeds u16 string limit")
    pb.set_string(pad_idx, ui_name_hash, orig_name + b" " * need)

    payload = pb.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt UIBase is {len(payload):,} bytes, expected {target_size:,}")
    check = PropBin.parse(payload)
    if check.object_count != pb.object_count:
        raise PropError("rebuilt UIBase lost objects")

    meta = dict(
        mode="finisher-ui-in-place",
        folder=folder,
        dependencies_added=[dep] if dep_added else [],
        dropped_ignb_objects=dropped,
        pad_spaces=need,
        payload_bytes=len(payload),
    )
    return payload, meta


EMOTE_ID_HASH = 0xB0341F56  # summonerEmoteId
EMOTE_DESC_HASH = 0x346F3B69
ICON_ID_HASH = fnv1a_32("iconId")
ICON_TEX_HASH = fnv1a_32("gameTexture")
ICON_TAG_HASH = 0x4158AEED
CATALOG_ENTRY_HASH = fnv1a_32("catalogEntry")
ITEM_ID_HASH = fnv1a_32("itemID")
LOCALIZED_NAME_HASH = fnv1a_32("LocalizedName")
TITLE_ACQ_HASH = 0x43EBA213
U32_TYPE = 0x07
EMBED_TYPE = 0x83


def _get_u32(pb: PropBin, obj_idx: int, name_hash: int) -> int | None:
    try:
        prop = pb.find_property(obj_idx, name_hash)
    except PropError:
        return None
    if prop.type != U32_TYPE:
        return None
    return struct.unpack_from("<I", pb.objects[obj_idx], prop.value_off)[0]


def _set_u32(pb: PropBin, obj_idx: int, name_hash: int, value: int) -> None:
    prop = pb.find_property(obj_idx, name_hash)
    if prop.type != U32_TYPE:
        raise PropError(f"property {name_hash:#010x} is type {prop.type}, expected u32")
    blob = pb.objects[obj_idx]
    pb.objects[obj_idx] = (
        blob[:prop.value_off] + struct.pack("<I", value) + blob[prop.end:]
    )


def _get_embed_item_id(pb: PropBin, obj_idx: int) -> int | None:
    """Read catalogEntry.itemID (u32) from an embed property."""
    try:
        prop = pb.find_property(obj_idx, CATALOG_ENTRY_HASH)
    except PropError:
        return None
    if prop.type != EMBED_TYPE:
        return None
    blob = pb.objects[obj_idx]
    pos = prop.value_off
    # embed: u32 class_hash, u32 size, u16 field_count, fields...
    if pos + 10 > prop.end:
        return None
    fcnt = struct.unpack_from("<H", blob, pos + 8)[0]
    pos += 10
    for _ in range(fcnt):
        if pos + 5 > prop.end:
            return None
        fh = struct.unpack_from("<I", blob, pos)[0]
        ft = blob[pos + 4]
        voff = pos + 5
        vend = pb._value_end(blob, voff, ft)
        if fh == ITEM_ID_HASH and ft == U32_TYPE:
            return struct.unpack_from("<I", blob, voff)[0]
        pos = vend
    return None


def _rebalance_string_field(
    pb: PropBin,
    target_size: int,
    field_hash: int,
    protected: set[int],
    *,
    min_clear_bytes: int = 0,
) -> tuple[int, int]:
    """Clear `field_hash` strings on unrelated objects, then pad one with spaces to hit target_size.

    Clearing `min_clear_bytes` extra bytes (then replacing them with spaces) creates
    zstd RLE headroom without dropping any objects or adding foreign classes.
    Returns (cleared_bytes, pad_spaces).
    """
    cleared = 0
    pad_idx: int | None = None
    for i in range(pb.object_count):
        if i in protected:
            continue
        try:
            val = pb.get_string(i, field_hash)
        except PropError:
            continue
        if pad_idx is None:
            pad_idx = i
        if not val:
            continue
        cur_diff = len(pb.to_bytes()) - target_size
        if cur_diff <= 0 and cleared >= min_clear_bytes:
            break
        pb.set_string(i, field_hash, b"")
        cleared += len(val)

    need = target_size - len(pb.to_bytes())
    if need < 0 or pad_idx is None:
        raise PropError(
            f"could not rebalance catalog bin to {target_size:,} bytes "
            f"(delta {need:+,}, cleared {cleared:,} B)"
        )
    if need > 0:
        cur = pb.get_string(pad_idx, field_hash)
        if len(cur) + need > STRING_MAX:
            # Spread spaces across multiple unrelated objects if > 65,535
            rem = need
            for i in range(pb.object_count):
                if rem == 0:
                    break
                if i in protected:
                    continue
                try:
                    c = pb.get_string(i, field_hash)
                except PropError:
                    continue
                room = STRING_MAX - len(c)
                if room <= 0:
                    continue
                take = min(room, rem)
                pb.set_string(i, field_hash, c + b" " * take)
                rem -= take
            if rem > 0:
                raise PropError(f"could not pad remaining {rem:,} bytes")
        else:
            pb.set_string(pad_idx, field_hash, cur + b" " * need)
    return cleared, need


def build_emote_payload(
    emotes_bin: bytes,
    target_id: int,
    source_id: int,
    target_size: int,
    *,
    headroom_bytes: int = 12288,
) -> tuple[bytes, dict]:
    """Swap emote `target_id` to display `source_id` in Global's loadouts/summoneremotes."""
    if target_id == source_id:
        raise PropError(f"target and source emote IDs are identical ({target_id})")
    pb = PropBin.parse(emotes_bin)
    tgt_hash = fnv1a_32(f"Loadouts/SummonerEmotes/{target_id}")
    src_hash = fnv1a_32(f"Loadouts/SummonerEmotes/{source_id}")
    tgt_idx = pb.find_object(tgt_hash)
    src_idx = pb.find_object(src_hash)
    if _get_u32(pb, tgt_idx, EMOTE_ID_HASH) != target_id:
        raise PropError(f"emote {target_id} entry does not hold summonerEmoteId={target_id}")
    if _get_u32(pb, src_idx, EMOTE_ID_HASH) != source_id:
        raise PropError(f"emote {source_id} entry does not hold summonerEmoteId={source_id}")

    src_blob = pb.objects[src_idx]
    pb.objects[tgt_idx] = struct.pack("<I", tgt_hash) + src_blob[4:]
    pb.classes[tgt_idx] = pb.classes[src_idx]
    _set_u32(pb, tgt_idx, EMOTE_ID_HASH, target_id)

    cleared, padded = _rebalance_string_field(
        pb, target_size, EMOTE_DESC_HASH, {tgt_idx, src_idx}, min_clear_bytes=headroom_bytes
    )
    payload = pb.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt emotes bin is {len(payload):,} bytes, expected {target_size:,}")
    PropBin.parse(payload)
    return payload, dict(
        mode="emote-in-place",
        target_id=target_id,
        source_id=source_id,
        cleared_bytes=cleared,
        pad_spaces=padded,
        payload_bytes=len(payload),
    )


def build_icon_payload(
    icons_bin: bytes,
    target_id: int,
    source_id: int,
    target_size: int,
    *,
    headroom_bytes: int = 3072,
) -> tuple[bytes, dict]:
    """Swap summoner icon `target_id` to display `source_id` in Global's lcu/collectibles/summonericons."""
    if target_id == source_id:
        raise PropError(f"target and source icon IDs are identical ({target_id})")
    pb = PropBin.parse(icons_bin)
    tgt_idx = src_idx = None
    for i in range(pb.object_count):
        iid = _get_u32(pb, i, ICON_ID_HASH)
        if iid is None:
            continue
        try:
            pb.find_property(i, ICON_TEX_HASH)
        except PropError:
            continue
        if iid == target_id:
            tgt_idx = i
        elif iid == source_id:
            src_idx = i
        if tgt_idx is not None and src_idx is not None:
            break
    if tgt_idx is None:
        raise PropError(f"carrier icon ID {target_id} not found in summonericons")
    if src_idx is None:
        raise PropError(f"source icon ID {source_id} not found in summonericons")

    tgt_hash = pb.object_path(tgt_idx)
    src_blob = pb.objects[src_idx]
    pb.objects[tgt_idx] = struct.pack("<I", tgt_hash) + src_blob[4:]
    pb.classes[tgt_idx] = pb.classes[src_idx]
    _set_u32(pb, tgt_idx, ICON_ID_HASH, target_id)

    cleared, padded = _rebalance_string_field(
        pb, target_size, ICON_TAG_HASH, {tgt_idx, src_idx}, min_clear_bytes=headroom_bytes
    )
    payload = pb.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt icons bin is {len(payload):,} bytes, expected {target_size:,}")
    PropBin.parse(payload)
    return payload, dict(
        mode="icon-in-place",
        target_id=target_id,
        source_id=source_id,
        cleared_bytes=cleared,
        pad_spaces=padded,
        payload_bytes=len(payload),
    )


def build_title_payload(
    titles_bins: dict[str, bytes],
    target_id: int,
    source_id: int,
    *,
    headroom_bytes: int = 16384,
) -> tuple[str, bytes, dict]:
    """Swap title `target_id` to display `source_id`'s LocalizedName across playertitles/challenges."""
    if target_id == source_id:
        raise PropError(f"target and source title IDs are identical ({target_id})")
    parsed = {path: PropBin.parse(data) for path, data in titles_bins.items()}
    tgt_loc = src_name = None
    for path, pb in parsed.items():
        for i in range(pb.object_count):
            iid = _get_embed_item_id(pb, i)
            if iid is None:
                continue
            try:
                loc = pb.get_string(i, LOCALIZED_NAME_HASH)
            except PropError:
                continue
            if iid == target_id:
                tgt_loc = (path, i)
            if iid == source_id:
                src_name = loc
    if tgt_loc is None:
        raise PropError(f"carrier title ID {target_id} not found in playertitles/challenges")
    if src_name is None:
        raise PropError(f"source title ID {source_id} not found in playertitles/challenges")

    tgt_path, tgt_idx = tgt_loc
    pb = parsed[tgt_path]
    target_size = len(titles_bins[tgt_path])
    pb.set_string(tgt_idx, LOCALIZED_NAME_HASH, src_name)

    # Pick a non-LocalizedName string field on unrelated entries to rebalance
    trim_field = TITLE_ACQ_HASH
    cleared, padded = 0, 0
    try:
        cleared, padded = _rebalance_string_field(
            pb, target_size, trim_field, {tgt_idx}, min_clear_bytes=headroom_bytes
        )
    except PropError:
        cleared = 0

    if cleared < 2048:
        # e.g. lcu/challenges has very few TITLE_ACQ_HASH strings; drop a handful of
        # non-title objects (keeping every title object intact) and pad with spaces.
        pb = PropBin.parse(titles_bins[tgt_path])
        pb.set_string(tgt_idx, LOCALIZED_NAME_HASH, src_name)
        title_cls = pb.classes[tgt_idx]
        pad_obj_path = None
        for i in range(pb.object_count):
            if i == tgt_idx:
                continue
            try:
                pb.get_string(i, TITLE_ACQ_HASH)
                pad_obj_path = pb.object_path(i)
                break
            except PropError:
                continue
        keep: list[int] = []
        dropped_bytes = 0
        for i in range(pb.object_count):
            if i != tgt_idx and pb.classes[i] != title_cls and dropped_bytes < 4096:
                dropped_bytes += len(pb.objects[i]) + 8
                continue
            keep.append(i)
        pb.objects = [pb.objects[i] for i in keep]
        pb.classes = [pb.classes[i] for i in keep]
        need = target_size - len(pb.to_bytes())
        if pad_obj_path is not None:
            pad_idx = pb.find_object(pad_obj_path)
            cur = pb.get_string(pad_idx, TITLE_ACQ_HASH)
            pb.set_string(pad_idx, TITLE_ACQ_HASH, cur + b" " * need)
        else:
            overhead = dummy_entry_cost(0)
            pb.append_dummy(need - overhead, path_index=0)
        cleared, padded = dropped_bytes, need

    payload = pb.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt {tgt_path} is {len(payload):,} bytes, expected {target_size:,}")
    PropBin.parse(payload)
    return tgt_path, payload, dict(
        mode="title-in-place",
        title_bin=tgt_path,
        target_id=target_id,
        source_id=source_id,
        cleared_bytes=cleared,
        pad_spaces=padded,
        payload_bytes=len(payload),
    )


def build_companion_payload(
    source_bin: bytes,
    target_bin: bytes,
    source_char: str,
    source_skin: int,
    target_char: str,
    target_skin: int,
    target_size: int,
) -> tuple[bytes, dict]:
    """Rebuild a companion (Little Legend) skin BIN into a carrier companion slot."""
    src = PropBin.parse(source_bin)
    tgt = PropBin.parse(target_bin)
    old0, old1 = skin_root_hashes(source_char, source_skin)
    new0, new1 = skin_root_hashes(target_char, target_skin)
    remap = {
        f"{old0:#010x}->{new0:#010x}": src.replace_path_hash(old0, new0),
        f"{old1:#010x}->{new1:#010x}": src.replace_path_hash(old1, new1),
    }
    dep = f"DATA/Characters/{source_char}/Skins/Skin{source_skin}.bin"
    src.strip_to_skin_core(dep, new0, new1)
    if source_char.lower() != target_char.lower():
        # Preserve carrier links before wanted skin's link (unit spawned is carrier's)
        carrier_deps = [d for d in tgt.dependencies if d.lower() != dep.encode().lower()]
        src.dependencies = carrier_deps + [dep.encode()]

    need = target_size - len(src.to_bytes())
    if need < 0:
        raise PropError(
            f"stripped companion bin is {len(src.to_bytes()):,} B, larger than {target_size:,} B slot"
        )
    overhead = dummy_entry_cost(0)
    if need > 0:
        if need < overhead:
            raise PropError(f"cannot pad companion bin by {need} B (min dummy {overhead} B)")
        max_str = DUMMY_STRING_MAX
        max_per = overhead + max_str
        k = (need + max_per - 1) // max_per
        rem = need - overhead * k
        for i in range(k):
            slen = min(max_str, rem)
            rem -= slen
            src.append_dummy(slen, path_index=i)

    payload = src.to_bytes()
    if len(payload) != target_size:
        raise PropError(f"rebuilt companion bin is {len(payload):,} B, expected {target_size:,} B")
    PropBin.parse(payload)
    return payload, dict(
        mode="companion-in-place",
        source=f"{source_char}/Skin{source_skin}",
        target=f"{target_char}/Skin{target_skin}",
        path_remap=remap,
        dependencies_added=[dep],
        payload_bytes=len(payload),
    )


__all__ = [
    "PropBin",
    "PropError",
    "build_companion_payload",
    "build_emote_payload",
    "build_finisher_payload",
    "build_finisher_ui_payload",
    "build_icon_payload",
    "build_skin_payload",
    "build_title_payload",
    "discover_finishers",
    "dummy_entry_cost",
    "fnv1a_32",
    "skin_dependency",
    "skin_root_hashes",
]
