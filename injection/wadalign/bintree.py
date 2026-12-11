"""Typed reading and writing of the objects of a PROP (property bin) file.

propbin keeps each object as opaque bytes; editing one property needs its
tree: fields, nested structs, lists, maps. Only the objects an edit touches are
decoded (decode_object), and encode_object writes them back with every size
recomputed. Fixed-size values keep their raw bytes, so a value no edit touches
comes back bit for bit (float NaNs included).

Value kinds (the type byte of the format):

    0 none  1 bool  2 i8  3 u8  4 i16  5 u16  6 i32  7 u32  8 i64  9 u64
    10 f32  11 vec2  12 vec3  13 vec4  14 mtx44  15 rgba  16 string
    17 hash (FNV-1a 32, or since patch 26.21 also 8 bytes: an XXH3)  18 file (XXH64)
    128 list  129 list2  130 pointer  131 embed  132 link  133 option
    134 map  135 flag

The file does not store a hash's width. As LeagueToolkit's ltk_meta does, each
sized region (an object, a struct, a list, a map) resolves its own: a list's
hashes from its size and count, a map's keys and values by the one combination
that ends at its size, and the fields of an object or struct by trying 4 bytes
then 8 in file order, backtracking until they end at the region's size.
"""
from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union

NONE, BOOL, I8, U8, I16, U16, I32, U32, I64, U64 = range(10)
F32, VEC2, VEC3, VEC4, MTX44, RGBA, STRING, HASH, FILE = range(10, 19)
LIST, LIST2, POINTER, EMBED, LINK, OPTION, MAP, FLAG = range(128, 136)

FIXED_SIZES = {
    NONE: 0, BOOL: 1, I8: 1, U8: 1, I16: 2, U16: 2, I32: 4, U32: 4, I64: 8, U64: 8,
    F32: 4, VEC2: 8, VEC3: 12, VEC4: 16, MTX44: 64, RGBA: 4, FILE: 8, LINK: 4, FLAG: 1,
}
HASH_WIDTHS = (4, 8)
INT_FORMATS = {I8: "<b", U8: "<B", I16: "<h", U16: "<H", I32: "<i", U32: "<I", I64: "<q", U64: "<Q"}
FLOAT_COUNTS = {F32: 1, VEC2: 2, VEC3: 3, VEC4: 4, MTX44: 16}
CONTAINERS = (LIST, LIST2)
STRUCTS = (POINTER, EMBED)

KIND_NAMES = {
    "none": NONE, "bool": BOOL, "i8": I8, "u8": U8, "i16": I16, "u16": U16, "i32": I32, "u32": U32,
    "i64": I64, "u64": U64, "f32": F32, "vec2": VEC2, "vec3": VEC3, "vec4": VEC4, "mtx44": MTX44,
    "rgba": RGBA, "string": STRING, "hash": HASH, "file": FILE, "list": LIST, "list2": LIST2,
    "pointer": POINTER, "embed": EMBED, "link": LINK, "option": OPTION, "map": MAP, "flag": FLAG,
}


class BinTreeError(ValueError):
    pass


def fnv1a(text: str) -> int:
    """The 32-bit hash of a name, a class, an object path or a link (ASCII-lowercased)."""
    h = 0x811C9DC5
    for c in text.lower().encode("utf-8"):
        h = ((h ^ c) * 0x01000193) & 0xFFFFFFFF
    return h


@dataclass
class Struct:
    """The value of a pointer or an embed: a class and its fields, in order."""
    class_hash: int
    fields: List["Field"] = field(default_factory=list)

    def get(self, name_hash: int) -> Optional["Field"]:
        return next((f for f in self.fields if f.name == name_hash), None)


@dataclass
class Field:
    name: int  # FNV-1a of the field's name
    value: "Value"


@dataclass
class Value:
    """One property value.

    data by kind: fixed-size kinds hold their raw bytes; string its bytes;
    list, list2 and option (item kind, [values]); map (key kind, value kind,
    [(key, value)]); pointer and embed a Struct, or None for the null one.
    """
    kind: int
    data: object

    # -- reading fixed-size values as Python ones

    def as_int(self) -> int:
        if self.kind in INT_FORMATS:
            return struct.unpack(INT_FORMATS[self.kind], self.data)[0]
        if self.kind == HASH:
            return int.from_bytes(self.data, "little")
        if self.kind == LINK:
            return struct.unpack("<I", self.data)[0]
        if self.kind == FILE:
            return struct.unpack("<Q", self.data)[0]
        if self.kind in (BOOL, FLAG):
            return self.data[0]
        raise BinTreeError(f"kind {self.kind} is not an integer")

    def __eq__(self, other) -> bool:
        return isinstance(other, Value) and self.kind == other.kind and self.data == other.data


@dataclass
class BinObject:
    """A decoded object: its path hash, class and top-level fields."""
    path_hash: int
    class_hash: int
    fields: List[Field] = field(default_factory=list)

    def get(self, name_hash: int) -> Optional[Field]:
        return next((f for f in self.fields if f.name == name_hash), None)

    @property
    def as_struct(self) -> Struct:
        """The object as a struct sharing its fields (a path walks both alike)."""
        return Struct(self.class_hash, self.fields)


# -------------------------------------------------------------------- reading

def _read_value(buf: bytes, off: int, kind: int, hash_width: int = 4) -> Tuple[Value, int]:
    size = FIXED_SIZES.get(kind)
    if size is not None:
        end = off + size
        if end > len(buf):
            raise BinTreeError(f"truncated value of kind {kind} at {off}")
        return Value(kind, bytes(buf[off:end])), end
    if kind == HASH:
        end = off + hash_width
        if end > len(buf):
            raise BinTreeError(f"truncated hash at {off}")
        return Value(kind, bytes(buf[off:end])), end
    if kind == STRING:
        n = struct.unpack_from("<H", buf, off)[0]
        end = off + 2 + n
        if end > len(buf):
            raise BinTreeError(f"truncated string at {off}")
        return Value(kind, bytes(buf[off + 2:end])), end
    if kind in CONTAINERS:
        item, size, count = struct.unpack_from("<BII", buf, off)
        pos, end = off + 9, off + 5 + size
        width = 4
        if item == HASH and count:
            width = (size - 4) // count
            if width not in HASH_WIDTHS or width * count != size - 4:
                raise BinTreeError(f"list of hashes at {off}: {size - 4} bytes for {count} items")
        items = []
        for _ in range(count):
            v, pos = _read_value(buf, pos, item, width)
            items.append(v)
        if pos != end:
            raise BinTreeError(f"list at {off}: {pos - end:+d} bytes off its size")
        return Value(kind, (item, items)), end
    if kind in STRUCTS:
        class_hash = struct.unpack_from("<I", buf, off)[0]
        if class_hash == 0:
            return Value(kind, None), off + 4
        size, count = struct.unpack_from("<IH", buf, off + 4)
        end = off + 8 + size
        if end > len(buf):
            raise BinTreeError(f"struct at {off} runs past its container")
        return Value(kind, Struct(class_hash, _read_fields(buf, off + 10, end, count))), end
    if kind == OPTION:
        item, count = struct.unpack_from("<BB", buf, off)
        pos = off + 2
        items = []
        for _ in range(count):
            v, pos = _read_value(buf, pos, item, hash_width)
            items.append(v)
        return Value(kind, (item, items)), pos
    if kind == MAP:
        key_kind, value_kind, size, count = struct.unpack_from("<BBII", buf, off)
        end = off + 6 + size
        combos = [(k, v) for k in (HASH_WIDTHS if key_kind == HASH else (4,))
                  for v in (HASH_WIDTHS if value_kind == HASH else (4,))]
        found = []
        for key_width, value_width in combos:  # 4/4 first: it wins when it fits
            try:
                pos, pairs = off + 10, []
                for _ in range(count):
                    k, pos = _read_value(buf, pos, key_kind, key_width)
                    v, pos = _read_value(buf, pos, value_kind, value_width)
                    pairs.append((k, v))
            except (BinTreeError, struct.error):
                continue
            if pos == end:
                found.append(pairs)
                if (key_width, value_width) == (4, 4):
                    break
        if len(found) != 1:
            raise BinTreeError(f"map at {off}: {'no' if not found else 'more than one'} reading ends at its size")
        return Value(kind, (key_kind, value_kind, found[0])), end
    raise BinTreeError(f"unknown value kind {kind} at {off}")


def _read_fields(buf: bytes, pos: int, end: int, count: int) -> List[Field]:
    """*count* fields from *pos*, ending exactly at *end*: a hash field (or an
    option of one) is read as 4 bytes, else 8, backtracking in file order."""
    fields: List[Field] = []
    steps = [1024 + 16 * max(0, end - pos)]

    def walk(start: int) -> bool:
        if len(fields) == count:
            return start == end
        steps[0] -= 1
        if steps[0] < 0:
            raise BinTreeError(f"fields at {pos}: too many hash width combinations")
        try:
            name, kind = struct.unpack_from("<IB", buf, start)
        except struct.error:
            return False
        for width in (HASH_WIDTHS if _holds_hash(buf, start) else (4,)):
            try:
                value, after = _read_value(buf, start + 5, kind, width)
            except (BinTreeError, struct.error):
                continue
            if after > end:
                continue
            fields.append(Field(name, value))
            if walk(after):
                return True
            fields.pop()
        return False

    if not walk(pos):
        raise BinTreeError(f"fields at {pos}: no reading ends at offset {end}")
    return fields


def _holds_hash(buf: bytes, start: int) -> bool:
    """Whether the field at *start* is a hash, or an option holding one: it has a second width."""
    try:
        kind = buf[start + 4]
        return kind == HASH or (kind == OPTION and buf[start + 5] == HASH and buf[start + 6] == 1)
    except IndexError:
        return False


def decode_object(class_hash: int, blob: bytes) -> BinObject:
    """The object stored as *blob* (path hash, field count, fields), of class *class_hash*."""
    try:
        path_hash, count = struct.unpack_from("<IH", blob, 0)
    except struct.error as e:
        raise BinTreeError(f"truncated object: {e}") from e
    return BinObject(path_hash, class_hash, _read_fields(blob, 6, len(blob), count))


# -------------------------------------------------------------------- writing

def _write_value(out: bytearray, value: Value) -> None:
    kind, data = value.kind, value.data
    size = FIXED_SIZES.get(kind)
    if size is not None:
        if len(data) != size:
            raise BinTreeError(f"value of kind {kind} holds {len(data)} bytes, not {size}")
        out += data
    elif kind == HASH:
        if len(data) not in HASH_WIDTHS:
            raise BinTreeError(f"a hash of {len(data)} bytes")
        out += data
    elif kind == STRING:
        if len(data) > 0xFFFF:
            raise BinTreeError("string longer than 65,535 bytes")
        out += struct.pack("<H", len(data)) + data
    elif kind in CONTAINERS:
        item, items = data
        start = len(out)
        out += struct.pack("<BII", item, 0, len(items))
        for v in items:
            _check_kind(v, item)
            _write_value(out, v)
        struct.pack_into("<I", out, start + 1, len(out) - start - 5)
    elif kind in STRUCTS:
        if data is None:
            out += b"\0\0\0\0"
            return
        start = len(out)
        out += struct.pack("<IIH", data.class_hash, 0, len(data.fields))
        for f in data.fields:
            _write_field(out, f)
        struct.pack_into("<I", out, start + 4, len(out) - start - 8)
    elif kind == OPTION:
        item, items = data
        if len(items) > 1:
            raise BinTreeError("an option holds at most one value")
        out += struct.pack("<BB", item, len(items))
        for v in items:
            _check_kind(v, item)
            _write_value(out, v)
    elif kind == MAP:
        key_kind, value_kind, pairs = data
        start = len(out)
        out += struct.pack("<BBII", key_kind, value_kind, 0, len(pairs))
        for k, v in pairs:
            _check_kind(k, key_kind)
            _check_kind(v, value_kind)
            _write_value(out, k)
            _write_value(out, v)
        struct.pack_into("<I", out, start + 2, len(out) - start - 6)
    else:
        raise BinTreeError(f"unknown value kind {kind}")


def _check_kind(value: Value, kind: int) -> None:
    if value.kind != kind:
        raise BinTreeError(f"a value of kind {value.kind} where kind {kind} goes")


def _write_field(out: bytearray, f: Field) -> None:
    out += struct.pack("<IB", f.name, f.value.kind)
    _write_value(out, f.value)


def encode_object(obj: BinObject) -> bytes:
    """The bytes propbin stores for *obj* (its class is stored apart)."""
    out = bytearray(struct.pack("<IH", obj.path_hash, len(obj.fields)))
    for f in obj.fields:
        _write_field(out, f)
    return bytes(out)


def encode_value(value: Value) -> bytes:
    out = bytearray()
    _write_value(out, value)
    return bytes(out)


def clone(value):
    """A copy of a Value, Struct, Field or BinObject sharing nothing mutable
    (bytes are shared: they cannot change)."""
    if isinstance(value, Value):
        kind, data = value.kind, value.data
        if kind in CONTAINERS or kind == OPTION:
            return Value(kind, (data[0], [clone(v) for v in data[1]]))
        if kind == MAP:
            return Value(kind, (data[0], data[1], [(clone(k), clone(v)) for k, v in data[2]]))
        if kind in STRUCTS:
            return Value(kind, None if data is None else clone(data))
        return Value(kind, data)
    if isinstance(value, Struct):
        return Struct(value.class_hash, [clone(f) for f in value.fields])
    if isinstance(value, Field):
        return Field(value.name, clone(value.value))
    if isinstance(value, BinObject):
        return BinObject(value.path_hash, value.class_hash, [clone(f) for f in value.fields])
    if isinstance(value, list):
        return [clone(v) for v in value]
    raise TypeError(f"cannot clone {type(value).__name__}")


# --------------------------------------------- rewriting strings without decoding

class _Mismatch(Exception):
    pass


def rewrite_paths(blob: bytes, strings: dict, files: dict, targets: Optional[List[int]] = None) -> Optional[bytes]:
    """*blob* (an object) with each string value whose lowercased text is in
    *strings* replaced by its value there, and each file value in *files* by
    its value there, every size around them fixed. Hashes are read as 4 bytes:
    None when the object does not read that way (decode_object then).

    *targets* (sorted offsets in *blob* of the values to replace) lets a list,
    map or struct holding none of them be copied as it is, unread."""
    out = bytearray()
    try:
        path_hash, count = struct.unpack_from("<IH", blob, 0)
        out += blob[:6]
        pos = 6
        for _ in range(count):
            out += blob[pos:pos + 5]
            pos = _rw(blob, pos + 5, blob[pos + 4], out, strings, files, targets)
        if pos != len(blob):
            return None
    except (_Mismatch, struct.error, IndexError):
        return None
    return bytes(out)


def _untouched(start: int, end: int, targets: Optional[List[int]]) -> bool:
    """Whether no target lies in [start, end) (always False without targets)."""
    if targets is None:
        return False
    i = bisect.bisect_left(targets, start)
    return i == len(targets) or targets[i] >= end


def _rw(buf: bytes, off: int, kind: int, out: bytearray, strings: dict, files: dict,
        targets: Optional[List[int]]) -> int:
    size = FIXED_SIZES.get(kind)
    if size is not None:
        if kind == FILE:
            v = struct.unpack_from("<Q", buf, off)[0]
            new = files.get(v)
            out += struct.pack("<Q", new) if new is not None else buf[off:off + 8]
        else:
            out += buf[off:off + size]
        if off + size > len(buf):
            raise _Mismatch()
        return off + size
    if kind == HASH:
        out += buf[off:off + 4]
        return off + 4
    if kind == STRING:
        n = struct.unpack_from("<H", buf, off)[0]
        end = off + 2 + n
        if end > len(buf):
            raise _Mismatch()
        new = strings.get(buf[off + 2:end].lower()) if strings else None
        if new is None:
            out += buf[off:end]
        else:
            out += struct.pack("<H", len(new)) + new
        return end
    if kind in CONTAINERS:
        item, size, count = struct.unpack_from("<BII", buf, off)
        end = off + 5 + size
        if _untouched(off, end, targets):
            out += buf[off:end]
            return end
        start = len(out)
        out += buf[off:off + 9]
        pos = off + 9
        for _ in range(count):
            pos = _rw(buf, pos, item, out, strings, files, targets)
        if pos != end:
            raise _Mismatch()
        struct.pack_into("<I", out, start + 1, len(out) - start - 5)
        return end
    if kind in STRUCTS:
        class_hash = struct.unpack_from("<I", buf, off)[0]
        if class_hash == 0:
            out += buf[off:off + 4]
            return off + 4
        size, count = struct.unpack_from("<IH", buf, off + 4)
        end = off + 8 + size
        if _untouched(off, end, targets):
            out += buf[off:end]
            return end
        start = len(out)
        out += buf[off:off + 10]
        pos = off + 10
        for _ in range(count):
            out += buf[pos:pos + 5]
            pos = _rw(buf, pos + 5, buf[pos + 4], out, strings, files, targets)
        if pos != end:
            raise _Mismatch()
        struct.pack_into("<I", out, start + 4, len(out) - start - 8)
        return end
    if kind == OPTION:
        item, count = struct.unpack_from("<BB", buf, off)
        out += buf[off:off + 2]
        pos = off + 2
        for _ in range(count):
            pos = _rw(buf, pos, item, out, strings, files, targets)
        return pos
    if kind == MAP:
        key_kind, value_kind, size, count = struct.unpack_from("<BBII", buf, off)
        end = off + 6 + size
        if _untouched(off, end, targets):
            out += buf[off:end]
            return end
        start = len(out)
        out += buf[off:off + 10]
        pos = off + 10
        for _ in range(count):
            pos = _rw(buf, pos, key_kind, out, strings, files, targets)
            pos = _rw(buf, pos, value_kind, out, strings, files, targets)
        if pos != end:
            raise _Mismatch()
        struct.pack_into("<I", out, start + 2, len(out) - start - 6)
        return end
    raise _Mismatch()


# ------------------------------------------------------ making values from Python

def scalar(kind: int, python: Union[int, float, bool, bytes, str, tuple, list]) -> Value:
    """A fixed-size or string value from a Python one (no range check beyond struct's)."""
    if kind in INT_FORMATS:
        return Value(kind, struct.pack(INT_FORMATS[kind], python))
    if kind in (BOOL, FLAG):
        return Value(kind, bytes([1 if python else 0]))
    if kind in FLOAT_COUNTS:
        items = [python] if kind == F32 else list(python)
        return Value(kind, struct.pack(f"<{FLOAT_COUNTS[kind]}f", *items))
    if kind == RGBA:
        return Value(kind, bytes(python))
    if kind == HASH:
        return Value(kind, python.to_bytes(8 if python > 0xFFFFFFFF else 4, "little"))
    if kind == LINK:
        return Value(kind, struct.pack("<I", python))
    if kind == FILE:
        return Value(kind, struct.pack("<Q", python))
    if kind == STRING:
        return Value(kind, python.encode("utf-8") if isinstance(python, str) else bytes(python))
    raise BinTreeError(f"kind {kind} is not a scalar")
