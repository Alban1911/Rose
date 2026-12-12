"""A mod's GameData: declared edits of the game's BINs (LeagueToolkit's format).

A mod layer can carry, beside files, edits of BINs the game ships: "in this
BIN, set this property of this object to this value". They come in a .fantome
as the GameData field of a layer in META/info.json, or as the YAML file
META/game_data/<layer>/game_data.yaml. The reference is LeagueToolkit's
league-mod, docs/design/game-data.md and the ltk_game_data crate.

What is applied here, as LTK Manager applies it with no class schema:

- target modules (one BIN, by game path or chunk hash) and entries modules
  (each named object, in every BIN that declares it);
- property edits: dotted paths with [index] and {key} subscripts, hash-form
  names, block descent into structs, set / + / - on lists and maps;
- values coerced to the type the BIN holds, type pins, struct pins, and
  references to a value in the game's own copy of an object;
- links (+links, -links: the BIN's dependency list);
- object edits (objects): an object cloned from one of the BIN or built of a
  class the BIN holds, then its set applied as its entry edits; an object
  removed after the entry edits.

Binary .ptch overrides are applied before a module’s declarative edits when
an override reader is supplied.
A property the BIN does not have is created only when a pin, a struct pin or
a reference says its type (LTK Manager reads it from its schema).
"""
from __future__ import annotations

import json
import re
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import xxhash

from utils.core.logging import get_logger

from .bintree import (
    BOOL,
    CONTAINERS,
    F32,
    FILE,
    FLAG,
    FLOAT_COUNTS,
    HASH,
    INT_FORMATS,
    KIND_NAMES,
    LINK,
    MAP,
    OPTION,
    POINTER,
    RGBA,
    STRING,
    STRUCTS,
    BinObject,
    BinTreeError,
    Field,
    Struct,
    Value,
    _read_value,
    clone,
    decode_object,
    encode_object,
    fnv1a,
)
from .propbin import PropBin

log = get_logger()

_MAX_OVERRIDE_BYTES = 64 * 1024 * 1024
_HASH8 = re.compile(r"^0x[0-9a-fA-F]{8}$")
_HASH16 = re.compile(r"^0x[0-9a-fA-F]{16}$")
_CHUNK = re.compile(r"^[0-9a-fA-F]{16}$")
_BINDINGS = ("overrides", "objects", "links", "+links", "-links")
_INT_RANGES = {kind: (-(1 << (8 * struct.calcsize(fmt) - 1)), (1 << (8 * struct.calcsize(fmt) - 1)) - 1)
               if fmt[1].islower() else (0, (1 << (8 * struct.calcsize(fmt))) - 1)
               for kind, fmt in INT_FORMATS.items()}


class Skip(Exception):
    """One edit that cannot apply, and why (LTK's reason codes)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}{': ' + detail if detail else ''}")
        self.reason = reason


# ------------------------------------------------------------------ declarations

@dataclass
class Module:
    """One module of a layer: what it edits, and its batches of edits in order."""
    layer: str
    name: str
    target: Optional[str] = None  # a game path, or a chunk hash as 16 hex digits
    entries: Optional[Dict[str, dict]] = None  # entry name -> entry body
    edits: List[dict] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.layer}: {self.name}" if self.name else self.layer

    def target_hash(self) -> int:
        """The target's chunk hash: XXH64 of the lowercased path, or the hash spelled."""
        if _CHUNK.match(self.target):
            return int(self.target, 16)
        return xxhash.xxh64_intdigest(self.target.lower().encode("utf-8"))


def entry_hash(name: str) -> int:
    """An entry's object hash: the hash spelled, or FNV-1a of its lowercased path."""
    return int(name, 16) if _HASH8.match(name) else fnv1a(name)


def _yaml_load(text: str):
    """YAML with LTK's local tags: !ref, a type pin (!f32), a struct tag
    (!pointer(C), !embed), and an object class tag (!C)."""
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):
        if isinstance(node, yaml.MappingNode):
            value = loader.construct_mapping(node, deep=True)
        elif isinstance(node, yaml.SequenceNode):
            value = loader.construct_sequence(node, deep=True)
        else:
            value = loader.construct_scalar(node)
            value = None if value in ("", "~", "null") and node.style is None else yaml.safe_load(value) \
                if suffix not in ("ref", "string") else value
        tag = suffix
        klass = None
        if "(" in tag and tag.endswith(")"):
            tag, klass = tag[:tag.index("(")], tag[tag.index("(") + 1:-1]
        if tag == "ref":
            return {"ref": value}
        if tag in ("pointer", "embed"):
            body = {}
            if klass:
                body["class"] = klass
            if value is not None:
                body["set"] = value
            return {tag: body or None}
        if tag in KIND_NAMES:
            return {tag: value}
        return {"class": tag, "set": value} if value is not None else {"class": tag}

    Loader.add_multi_constructor("!", tagged)
    return yaml.load(text, Loader=Loader)  # noqa: S506 - SafeLoader with LTK's tags only


def _modules_of(layer: str, document) -> List[Module]:
    """The modules of one layer's declarations (the info.json document or the YAML manifest)."""
    if not isinstance(document, dict) or not document:
        return []
    if document.get("version", 1) != 1:
        raise ValueError(f"declarations version {document.get('version')!r} is not supported")
    modules = []
    for raw in document.get("modules") or []:
        if not isinstance(raw, dict):
            raise ValueError("a module is not a mapping")
        name = raw.get("name") or ""
        if "entries" in raw:
            modules.append(Module(layer, name, entries=dict(raw["entries"] or {})))
            continue
        if "target" not in raw:
            raise ValueError(f"module {name!r} has neither a target nor entries")
        if "edits" in raw:
            edits = list(raw["edits"] or [])
        else:  # a compact body: the module's own keys
            edits = [{k: v for k, v in raw.items() if k not in ("target", "name", "origin")}]
        modules.append(Module(layer, name, target=str(raw["target"]), edits=edits))
    return modules


def read_declarations(path: Path) -> List[Module]:
    """Every layer's modules, in the order they apply: the base layer, then the
    others by priority (then name). A .fantome's or a .modpkg's."""
    from utils.core.modpkg import ModPackage, is_modpkg

    if is_modpkg(path):
        with ModPackage.open(path) as pkg:
            documents = pkg.layer_game_data()
            order = sorted(pkg.layers, key=lambda lp: (0 if lp[0].lower() == "base" else 1, lp[1], lp[0]))
        modules = []
        for layer, _priority in order:
            doc = documents.get(layer)
            if isinstance(doc, (str, bytes)):
                doc = _yaml_load(doc.decode("utf-8") if isinstance(doc, bytes) else doc)
            modules += _modules_of(layer, doc)
        return modules
    with zipfile.ZipFile(path) as zf:
        names = {n.replace("\\", "/").lower(): n for n in zf.namelist()}
        try:
            info = json.loads(zf.read(names["meta/info.json"]).decode("utf-8-sig"))
        except (KeyError, ValueError):
            info = {}
        layers = info.get("Layers") or {}
        order = sorted(layers.items(), key=lambda kv: (
            0 if kv[0] == "base" else 1, (kv[1] or {}).get("Priority", 0), kv[0]))
        seen = {n.split("/")[2] for n in names if n.startswith("meta/game_data/") and n.count("/") >= 3}
        for extra in sorted(seen - {k.lower() for k in layers}):
            order.append((extra, {}))
        modules = []
        for layer, meta in order:
            yaml_name = f"meta/game_data/{layer.lower()}/game_data.yaml"
            yaml_name = yaml_name if yaml_name in names else yaml_name[:-1] if yaml_name[:-1] in names else None
            if yaml_name:
                document = _yaml_load(zf.read(names[yaml_name]).decode("utf-8-sig"))
            else:
                document = (meta or {}).get("GameData")
            modules += _modules_of(layer, document)
        return modules


# ------------------------------------------------------------------ paths

Segment = Tuple[int, List[Tuple[str, object]]]  # field hash, subscripts ("index", int) / ("key", str)


def parse_path(text: str) -> List[Segment]:
    """Riot's property path: dot-separated names, each with [index] or {key} subscripts."""
    segments: List[Segment] = []
    i, n = 0, len(text)
    while True:
        start = i
        while i < n and text[i] not in ".[{":
            i += 1
        name = text[start:i]
        if not name:
            raise Skip("InvalidPath", text)
        subs: List[Tuple[str, object]] = []
        while i < n and text[i] in "[{":
            close = "]" if text[i] == "[" else "}"
            j = text.find(close, i + 1)
            if j < 0:
                raise Skip("InvalidPath", text)
            inner = text[i + 1:j]
            if close == "]":
                if not inner.isdigit():
                    raise Skip("InvalidPath", text)
                subs.append(("index", int(inner)))
            else:
                subs.append(("key", inner))
            i = j + 1
        segments.append((int(name, 16) if _HASH8.match(name) else fnv1a(name), subs))
        if i == n:
            return segments
        if text[i] != ".":
            raise Skip("InvalidPath", text)
        i += 1


def _fields_of(value) -> List[Field]:
    if isinstance(value, (BinObject, Struct)):
        return value.fields
    if isinstance(value, Value) and value.kind in STRUCTS:
        if value.data is None:
            raise Skip("NullPointer")
        return value.data.fields
    raise Skip("CannotDescend")


def _key_value(literal, kind: int, width: int = 4) -> Value:
    """A map key from its spelling in a {key} subscript or a mapping key."""
    text = str(literal)
    if kind in INT_FORMATS:
        try:
            return _int_value(int(text, 0), kind)
        except ValueError as e:
            raise Skip("InvalidKey", text) from e
    if kind in (HASH, LINK, FILE) and text.isdigit():
        n = int(text)
        return Value(kind, n.to_bytes(8 if kind == FILE or width == 8 else 4, "little"))
    if kind == BOOL:
        return Value(kind, bytes([text.lower() == "true"]))
    if kind == F32:
        return Value(kind, struct.pack("<f", float(text)))
    return _from_string(text, kind, width)


def _subscript(container: Value, sub: Tuple[str, object]):
    """(the value at the subscript, a setter of it)."""
    what, arg = sub
    if what == "index":
        if container.kind not in CONTAINERS and container.kind != OPTION:
            raise Skip("NotIndexable")
        items = container.data[1]
        if arg >= len(items):
            raise Skip("IndexOutOfRange", str(arg))

        def put(v, items=items, i=arg):
            items[i] = v
        return items[arg], put
    if container.kind != MAP:
        raise Skip("NotIndexable")
    key_kind, _vk, pairs = container.data
    width = len(pairs[0][0].data) if pairs and key_kind == HASH else 4
    key = _key_value(arg, key_kind, width)
    i = _map_index(pairs).get((key.kind, key.data))
    if i is None:
        raise Skip("KeyNotFound", str(arg))

    def put(nv, pairs=pairs, i=i):
        pairs[i] = (pairs[i][0], nv)
    return pairs[i][1], put


# The key index of the maps looked up (a reference into a map of thousands of
# items reads it once): by the pairs list, checked against its length and keys
_MAP_INDEXES: Dict[int, Tuple[list, int, Dict[tuple, int]]] = {}


def _map_index(pairs: list) -> Dict[tuple, int]:
    hit = _MAP_INDEXES.get(id(pairs))
    if hit is not None and hit[0] is pairs and hit[1] == len(pairs):
        return hit[2]
    index = {}
    for i, (k, _v) in enumerate(pairs):
        index.setdefault((k.kind, k.data), i)
    if len(_MAP_INDEXES) > 4096:
        _MAP_INDEXES.clear()
    _MAP_INDEXES[id(pairs)] = (pairs, len(pairs), index)
    return index


def resolve(root, segments: List[Segment]) -> Value:
    """The value at *segments* in an object or struct."""
    value = root
    for name, subs in segments:
        f = next((f for f in _fields_of(value) if f.name == name), None)
        if f is None:
            raise Skip("MissingProperty")
        value = f.value
        for sub in subs:
            value, _put = _subscript(value, sub)
    return value


def _locate(root, segments: List[Segment]):
    """(the value at *segments* or None when only its last field is missing,
    a setter of it)."""
    owner = root
    for n, (name, subs) in enumerate(segments):
        fields = _fields_of(owner)
        f = next((f for f in fields if f.name == name), None)
        last = n == len(segments) - 1
        if f is None:
            if last and not subs:
                return None, lambda v, fields=fields, name=name: fields.append(Field(name, v))
            raise Skip("MissingProperty")

        def put_field(v, f=f):
            f.value = v
        value, put = f.value, put_field
        for sub in subs:
            value, put = _subscript(value, sub)
        owner = value
    return owner, put


# ------------------------------------------------------------------ values

@dataclass
class Shape:
    kind: int
    item: Optional[int] = None  # list, list2, option: the items; map: the values
    key: Optional[int] = None  # map: the keys
    width: int = 4  # hash: 4 or 8 bytes (map: of the values; key_width: of the keys)
    key_width: int = 4
    template: Optional[Value] = None  # the value the BIN holds there, if any

    @classmethod
    def of(cls, value: Value) -> "Shape":
        kind, data = value.kind, value.data
        if kind in CONTAINERS or kind == OPTION:
            item, items = data
            width = len(items[0].data) if items and item == HASH else 4
            return cls(kind, item=item, width=width, template=value)
        if kind == MAP:
            kk, vk, pairs = data
            return cls(kind, item=vk, key=kk, template=value,
                       width=len(pairs[0][1].data) if pairs and vk == HASH else 4,
                       key_width=len(pairs[0][0].data) if pairs and kk == HASH else 4)
        return cls(kind, width=len(data) if kind == HASH else 4, template=value)

    def item_shape(self) -> "Shape":
        """The shape of one item (a list's, an option's, a map's value)."""
        template = None
        if self.template is not None:
            if self.kind == MAP:
                template = self.template.data[2][0][1] if self.template.data[2] else None
            elif self.template.data[1]:
                template = self.template.data[1][0]
        return Shape(self.item, width=self.width, template=template)


def _is_pin(value) -> Optional[str]:
    if isinstance(value, dict) and len(value) == 1:
        (k,), = [tuple(value)]
        if k in KIND_NAMES:
            return k
    return None


def _ref_of(value) -> Optional[str]:
    if isinstance(value, dict) and len(value) == 1 and "ref" in value and isinstance(value["ref"], str):
        return value["ref"]
    return None


def _int_value(n: int, kind: int) -> Value:
    lo, hi = _INT_RANGES[kind]
    if not lo <= n <= hi:
        raise Skip("OutOfRange", str(n))
    return Value(kind, struct.pack(INT_FORMATS[kind], n))


def _f32(x) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise Skip("KindMismatch", repr(x))
    if isinstance(x, int) and float(struct.unpack("<f", struct.pack("<f", x))[0]) != x:
        raise Skip("PrecisionLoss", str(x))
    return float(x)


def _from_string(text: str, kind: int, width: int = 4) -> Value:
    if kind == STRING:
        return Value(kind, text.encode("utf-8"))
    if kind == HASH and width == 8:
        if _HASH8.match(text):
            raise Skip("KindMismatch", text)
        n = int(text, 16) if _HASH16.match(text) else 0 if not text else xxhash.xxh3_64_intdigest(text.lower().encode("utf-8"))
        return Value(kind, n.to_bytes(8, "little"))
    if kind == HASH:
        if _HASH16.match(text):
            return Value(kind, int(text, 16).to_bytes(8, "little"))
        n = int(text, 16) if _HASH8.match(text) else 0 if not text else fnv1a(text)
        return Value(kind, n.to_bytes(4, "little"))
    if kind == LINK:
        n = int(text, 16) if _HASH8.match(text) else 0 if not text else fnv1a(text)
        return Value(kind, n.to_bytes(4, "little"))
    if kind == FILE:
        n = int(text, 16) if _HASH16.match(text) else 0 if not text else xxhash.xxh64_intdigest(text.lower().encode("utf-8"))
        return Value(kind, n.to_bytes(8, "little"))
    raise Skip("KindMismatch", f"a string for kind {kind}")


class Coercer:
    """Reads literal values as the shape of their property (LTK's coercion table)."""

    def __init__(self, read_ref: Callable[[str], Value]):
        self.read_ref = read_ref

    def value(self, lit, shape: Shape) -> Value:
        ref = _ref_of(lit)
        if ref is not None:
            v = self.read_ref(ref)
            if v.kind != shape.kind or (shape.item is not None and v.kind in CONTAINERS + (OPTION,)
                                        and v.data[0] != shape.item):
                raise Skip("KindMismatch", f"{ref} holds kind {v.kind}, kind {shape.kind} goes here")
            return v
        pin = _is_pin(lit)
        if pin in ("pointer", "embed"):
            return self._struct_pin(pin, lit[pin], shape)
        if pin is not None:
            pinned = KIND_NAMES[pin]
            inner = lit[pin]
            if _ref_of(inner) is not None:
                raise Skip("PinMismatch", "a type pin over a reference")
            if shape.kind in CONTAINERS + (OPTION, MAP):
                if pinned != shape.item:
                    raise Skip("PinMismatch", pin)
                return self.value(inner, shape)
            if pinned != shape.kind:
                raise Skip("PinMismatch", pin)
            return self.value(inner, shape)
        kind = shape.kind
        if lit is None:
            if kind in (HASH, LINK, FILE):
                return Value(kind, bytes(8 if kind == FILE or (kind == HASH and shape.width == 8) else 4))
            if kind == POINTER:
                return Value(kind, None)
            if kind == OPTION:
                return Value(kind, (shape.item, []))
            raise Skip("KindMismatch", "null")
        if isinstance(lit, bool):
            if kind in (BOOL, FLAG):
                return Value(kind, bytes([lit]))
            raise Skip("KindMismatch", repr(lit))
        if isinstance(lit, int):
            if kind in INT_FORMATS:
                return _int_value(lit, kind)
            if kind == FLAG:
                if lit not in (0, 1):
                    raise Skip("OutOfRange", str(lit))
                return Value(kind, bytes([lit]))
            if kind == F32:
                return Value(kind, struct.pack("<f", _f32(lit)))
            if kind == OPTION:
                return Value(kind, (shape.item, [self.value(lit, shape.item_shape())]))
            raise Skip("KindMismatch", repr(lit))
        if isinstance(lit, float):
            if kind == F32:
                return Value(kind, struct.pack("<f", lit))
            if kind == OPTION:
                return Value(kind, (shape.item, [self.value(lit, shape.item_shape())]))
            raise Skip("KindMismatch", repr(lit))
        if isinstance(lit, str):
            if kind == OPTION:
                return Value(kind, (shape.item, [self.value(lit, shape.item_shape())]))
            return _from_string(lit, kind, shape.width)
        if isinstance(lit, list):
            if kind in CONTAINERS:
                return Value(kind, (shape.item, self._items(lit, shape)))
            if kind == OPTION:
                if len(lit) > 1:
                    raise Skip("ArityMismatch", "an option holds at most one value")
                return Value(kind, (shape.item, self._items(lit, shape)))
            if kind in FLOAT_COUNTS and kind != F32:
                if len(lit) != FLOAT_COUNTS[kind]:
                    raise Skip("ArityMismatch", f"{len(lit)} numbers")
                return Value(kind, struct.pack(f"<{len(lit)}f", *[_f32(x) for x in lit]))
            if kind == RGBA:
                if len(lit) != 4:
                    raise Skip("ArityMismatch", f"{len(lit)} numbers")
                if not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in lit):
                    raise Skip("OutOfRange", repr(lit))
                return Value(kind, bytes(lit))
            raise Skip("KindMismatch", "a list")
        if isinstance(lit, dict):
            if kind == MAP:
                return Value(kind, (shape.key, shape.item, self._pairs(lit, shape)))
            if kind in STRUCTS:
                # A mapping into a struct the BIN holds: its fields, set one by one
                if shape.template is None or shape.template.data is None:
                    raise Skip("Untypable", "a struct the BIN does not hold")
                v = clone(shape.template)
                for key, sub in lit.items():
                    segs = parse_path(key)
                    if len(segs) != 1 or segs[0][1]:
                        raise Skip("InvalidPath", key)
                    current, put = _locate(v, segs)
                    put(self.value(sub, self._shape_for(current, sub)))
                return v
            if kind == OPTION:
                return Value(kind, (shape.item, [self.value(lit, shape.item_shape())]))
            raise Skip("KindMismatch", "a mapping")
        raise Skip("KindMismatch", repr(lit))

    def _items(self, lits: list, shape: Shape) -> List[Value]:
        item_shape = shape.item_shape()
        return [self.value(x, item_shape) for x in lits]

    def _pairs(self, lit: dict, shape: Shape) -> List[Tuple[Value, Value]]:
        item_shape = shape.item_shape()
        return [(_key_value(k, shape.key, shape.key_width), self.value(v, item_shape)) for k, v in lit.items()]

    def _struct_pin(self, which: str, body, shape: Shape) -> Value:
        kind = KIND_NAMES[which]
        if shape.kind in CONTAINERS + (OPTION,) and shape.item == kind:
            return Value(shape.kind, (kind, [self._struct_pin(which, body, shape.item_shape())]))
        if shape.kind != kind:
            raise Skip("PinMismatch", which)
        if body is None or body == {}:
            if kind != POINTER:
                raise Skip("KindMismatch", "a null embed")
            return Value(kind, None)
        klass = body.get("class")
        template = shape.template.data if shape.template is not None else None
        class_hash = (entry_hash(klass) if isinstance(klass, str) else
                      template.class_hash if template is not None else None)
        if class_hash is None:
            raise Skip("UnknownClass", "a struct pin with no class, where the BIN holds none")
        same = template is not None and template.class_hash == class_hash
        s = Struct(class_hash, clone(template.fields) if same else [])
        for key, sub in (body.get("set") or {}).items():
            segs = parse_path(key)
            if len(segs) != 1 or segs[0][1]:
                raise Skip("InvalidPath", key)
            current, put = _locate(s, segs)
            put(self.value(sub, self._shape_for(current, sub)))
        return Value(kind, s)

    def _shape_for(self, current: Optional[Value], lit) -> Shape:
        """The shape of a property: the value the BIN holds, else what a pin or a reference says."""
        if current is not None:
            return Shape.of(current)
        ref = _ref_of(lit)
        if ref is not None:
            return Shape.of(self.read_ref(ref))
        pin = _is_pin(lit)
        if pin is not None:
            kind = KIND_NAMES[pin]
            if kind in STRUCTS:
                return Shape(kind)
            if kind in CONTAINERS + (OPTION, MAP):
                raise Skip("Untypable", "a pin on a container names its items, not the container")
            return Shape(kind)
        raise Skip("Untypable", "the BIN does not hold this property")


# ------------------------------------------------------------------ applying

@dataclass
class PtchRecord:
    object_hash: int
    path: str
    value: Value


@dataclass
class PtchData:
    deleted: List[int]
    objects: List[Tuple[int, bytes]]
    patches: List[PtchRecord]


def parse_ptch(data: bytes) -> PtchData:
    if len(data) > _MAX_OVERRIDE_BYTES:
        raise ValueError("override file exceeds size limit")
    if len(data) < 16 or data[:4] != b"PTCH":
        raise ValueError("not a PTCH file")
    pos = 4

    def u32():
        nonlocal pos
        if pos + 4 > len(data):
            raise ValueError("truncated PTCH")
        value = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        return value

    def hashes():
        nonlocal pos
        count = u32()
        if count > 100_000 or pos + count * 4 > len(data):
            raise ValueError("invalid PTCH hash count")
        values = list(struct.unpack_from(f"<{count}I", data, pos))
        pos += count * 4
        return values

    version = u32()
    if version != 1:
        raise ValueError(f"unsupported PTCH version {version}")
    deleted = hashes()
    if data[pos:pos + 4] != b"PROP":
        raise ValueError("missing PROP section in PTCH")
    pos += 4
    prop_version = u32()
    if not 1 <= prop_version <= 3:
        raise ValueError(f"unsupported PROP version {prop_version}")
    if prop_version >= 2:
        deps = u32()
        if deps:
            raise ValueError(f"PTCH cannot declare dependencies ({deps})")

    objects = []
    for class_hash in hashes():
        size = u32()
        if size < 6 or pos + size > len(data):
            raise ValueError("invalid PTCH object size")
        # A field needs its four-byte name and one-byte kind even when its
        # payload is empty. Do not interpret otherwise opaque replacements.
        nfields = struct.unpack_from("<H", data, pos + 4)[0]
        if nfields > (size - 6) // 5:
            raise ValueError("PTCH object cannot fit its declared field headers")
        objects.append((class_hash, data[pos:pos + size]))
        pos += size

    patches = []
    for _ in range(u32() if prop_version >= 3 else 0):
        obj_hash, size = u32(), u32()
        end = pos + size
        if size < 3 or end > len(data):
            raise ValueError("invalid PTCH record size")
        kind, path_len = struct.unpack_from("<BH", data, pos)
        cur = pos + 3 + path_len
        if cur > end:
            raise ValueError("truncated PTCH path")
        path = data[pos + 3:cur].decode("utf-8")
        width = 4
        if kind == HASH:
            width = end - cur
        elif kind == OPTION and cur + 2 <= end:
            item, count = data[cur:cur + 2]
            if count > 1:
                raise ValueError("a PTCH option holds at most one value")
            if item == HASH and count == 1:
                width = end - cur - 2
        if width not in (4, 8):
            raise ValueError(f"invalid PTCH hash width {width}")
        # A short value must not read succeeding records before we detect it.
        payload = memoryview(data)[cur:end]
        val, used = _read_value(payload, 0, kind, width)
        if used != len(payload):
            raise ValueError(f"PTCH record size mismatch ({used} != {len(payload)})")
        patches.append(PtchRecord(obj_hash, path, val))
        pos = end
    return PtchData(deleted, objects, patches)


def _validate_override_path(rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path.lower().endswith(".ptch") or "\\" in rel_path:
        raise ValueError(f"invalid override path {rel_path!r}")
    parts = rel_path.split("/")
    if ":" in parts[0] or len(parts[-1]) == 5 or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid override path {rel_path!r}")
    return rel_path


def make_override_reader(path: Path) -> Callable[[str, str], Optional[bytes]]:
    from utils.core.modpkg import ModPackage, is_modpkg

    if is_modpkg(path):
        def read_package(layer: str, rel_path: str) -> Optional[bytes]:
            wanted = _validate_override_path(rel_path).lower()
            with ModPackage.open(path) as pkg:
                for rec in pkg.records:
                    if rec.wad_index != 0xFFFFFFFF or rec.layer_index == 0xFFFFFFFF:
                        continue
                    if (pkg.layers[rec.layer_index][0].lower() == layer.lower() and
                            pkg.paths[rec.path_index].replace("\\", "/").lower() == wanted):
                        if rec.uncompressed_size > _MAX_OVERRIDE_BYTES:
                            raise ValueError("override file exceeds size limit")
                        return pkg.read(rec)
            return None

        return read_package

    def read_zip(layer: str, rel_path: str) -> Optional[bytes]:
        wanted = f"meta/game_data/{layer.lower()}/{_validate_override_path(rel_path).lower()}"
        with zipfile.ZipFile(path) as archive:
            # Use entries from this archive snapshot, not getinfo(name):
            # name lookup silently selects the last of two identical names.
            matches = (entry for entry in archive.infolist()
                       if entry.filename.replace("\\", "/").lower() == wanted)
            info = next(matches, None)
            if info is None:
                return None
            if next(matches, None) is not None:
                raise ValueError(f"ambiguous duplicate override entry {rel_path!r}")
            if info.file_size > _MAX_OVERRIDE_BYTES:
                raise ValueError("override file exceeds size limit")
            with archive.open(info) as fh:
                data = fh.read(_MAX_OVERRIDE_BYTES + 1)
            if len(data) > _MAX_OVERRIDE_BYTES:
                raise ValueError("override file exceeds size limit")
            return data

    return read_zip


@dataclass
class Report:
    properties: int = 0
    links: int = 0
    objects: int = 0  # created and removed
    skipped: List[str] = field(default_factory=list)
    records: int = 0

    def skip(self, where: str, why) -> None:
        self.skipped.append(f"{where}: {why}")


def _sign(key: str) -> Tuple[str, str]:
    if key[:1] in "+-":
        return key[0], key[1:]
    return "", key


class Editor:
    """Applies the edits of one BIN, reading references from the game's copies."""

    def __init__(self, data: bytes, read_entry: Callable[[int], Optional[BinObject]], report: Report,
                 read_override: Optional[Callable[[str, str], Optional[bytes]]] = None):
        self.pb = PropBin.parse(data)
        self.index = {self.pb.object_path(i): i for i in range(self.pb.object_count)}
        self.decoded: Dict[int, BinObject] = {}
        self.dropped: set = set()  # the positions of the objects removed
        self.read_override = read_override
        self.read_entry = read_entry
        self.report = report
        self.coercer = Coercer(self._read_ref)
        self._refs: Dict[int, Optional[BinObject]] = {}

    def _read_ref(self, text: str) -> Value:
        entry, sep, path = text.partition(":")
        if not sep or not entry or not path:
            raise Skip("InvalidPath", f"reference {text!r}")
        h = entry_hash(entry)
        if h not in self._refs:
            self._refs[h] = self.read_entry(h)
        obj = self._refs[h]
        if obj is None:
            raise Skip("ReferenceMissingEntry", entry)
        try:
            return clone(resolve(obj, parse_path(path)))
        except Skip as e:
            raise Skip("ReferenceUnresolved", f"{text} ({e})") from e

    def _object(self, h: int) -> Optional[BinObject]:
        if h not in self.decoded:
            i = self.index.get(h)
            if i is None:
                return None
            self.decoded[h] = decode_object(self.pb.classes[i], self.pb.objects[i])
        return self.decoded[h]

    def apply(self, body: dict, where: str, layer: str = "") -> None:
        if "overrides" in body:
            self._overrides(body["overrides"], where, layer)
        # The objects it creates first (each with its set), then the entry
        # edits, then the objects it removes
        removals = self._create(body["objects"], where) if "objects" in body else []
        for key, value in body.items():
            if key in ("links", "+links"):
                self._links(value, add=True, where=where)
            elif key == "-links":
                self._links(value, add=False, where=where)
            elif key not in ("objects", "overrides"):
                self.entry(key, value, where)
        for name in removals:
            self._remove_object(name, where)

    def _overrides(self, overrides, where: str, layer: str) -> None:
        label = f"{where} overrides"
        if isinstance(overrides, str):
            overrides = [overrides]
        if not isinstance(overrides, list):
            self.report.skip(label, f"OverrideInvalid: {overrides!r}")
            return
        for path in overrides:
            if not isinstance(path, str):
                self.report.skip(label, f"OverrideInvalid: {path!r}")
                continue
            source = f"{label} {path}"
            try:
                _validate_override_path(path)
            except ValueError as e:
                self.report.skip(source, f"OverrideInvalid: {e}")
                continue
            try:
                blob = self.read_override(layer, path) if self.read_override is not None else None
            except (OSError, ValueError, zipfile.BadZipFile):
                blob = None
            if blob is None:
                self.report.skip(source, "OverrideUnreadable")
                continue
            try:
                ptch = parse_ptch(blob)
            except (ValueError, BinTreeError, struct.error) as e:
                self.report.skip(source, f"OverrideInvalid: {e}")
                continue
            self._apply_override(ptch, source)

    def _apply_override(self, ptch: PtchData, source: str) -> None:
        deleted = set(ptch.deleted)
        for h in ptch.deleted:
            if h in self.index:
                self.dropped.add(self.index.pop(h))
                self.decoded.pop(h, None)
                self.report.objects += 1
        for class_hash, blob in ptch.objects:
            h = struct.unpack_from("<I", blob)[0]
            if h in deleted:
                continue
            if h in self.index:
                i = self.index[h]
                self.pb.classes[i], self.pb.objects[i] = class_hash, blob
                self.decoded.pop(h, None)
            else:
                self.index[h] = len(self.pb.objects)
                self.pb.classes.append(class_hash)
                self.pb.objects.append(blob)
            self.report.objects += 1
        for i, record in enumerate(ptch.patches):
            try:
                obj = self._object(record.object_hash)
                if obj is None:
                    self.report.skip(f"{source}[{i}]", f"OverrideRecordSkipped: MissingObject {record.object_hash:#010x}")
                    continue
                _, put = _locate(obj, parse_path(record.path))
                put(clone(record.value))
                self.report.records += 1
            except (Skip, BinTreeError) as e:
                self.report.skip(f"{source}[{i}]", f"OverrideRecordSkipped: {e}")

    # -- object edits

    def _create(self, objects, where: str) -> List[str]:
        """Creates the objects of an objects mapping, in its order: a clone of
        an object the BIN held when the phase began, or an object of a class
        (one the BIN holds: there is no schema to know the others), then runs
        each one's set as the entry edits of its name. The names to remove
        after the entry edits."""
        if not isinstance(objects, dict):
            self.report.skip(f"{where} objects", "ObjectBodyShape")
            return []
        held = set(self.index)
        classes = set(self.pb.classes)
        made: List[Tuple[str, object]] = []
        removals: List[str] = []
        for name, body in objects.items():
            name = str(name)
            label = f"{where} objects {name}"
            if not isinstance(body, dict):
                self.report.skip(label, "ObjectBodyShape")
                continue
            if set(body) == {"remove"} and body["remove"] is True:
                removals.append(name)
                continue
            if set(body) - {"clone", "class", "set"} or ("clone" in body) == ("class" in body):
                self.report.skip(label, "ObjectBodyShape")
                continue
            h = entry_hash(name)
            if h in self.index:
                self.report.skip(label, "ObjectExists")
                continue
            if "clone" in body:
                source = str(body["clone"])
                source_hash = entry_hash(source)
                if source_hash not in held:
                    self.report.skip(label, f"SourceMissing: {source}")
                    continue
                obj = clone(self._object(source_hash))
                obj.path_hash = h
                _rewrite_own_path(obj, source, source_hash, name, h)
            else:
                class_hash = entry_hash(str(body["class"]))
                if class_hash not in classes:
                    self.report.skip(label, f"UnknownClass: {body['class']}")
                    continue
                obj = BinObject(h, class_hash, [])
            self.pb.classes.append(obj.class_hash)
            self.pb.objects.append(encode_object(obj))
            self.index[h] = len(self.pb.objects) - 1
            self.decoded[h] = obj
            self.report.objects += 1
            made.append((name, body.get("set")))
        for name, set_body in made:
            if set_body:
                self.entry(name, set_body, f"{where} objects")
        return removals

    def _remove_object(self, name: str, where: str) -> None:
        h = entry_hash(name)
        i = self.index.pop(h, None)
        if i is None:
            self.report.skip(f"{where} objects {name}", "RemovalUnmatched")
            return
        self.decoded.pop(h, None)
        self.dropped.add(i)
        self.report.objects += 1

    def _links(self, paths, add: bool, where: str) -> None:
        deps = self.pb.dependencies
        for p in paths if isinstance(paths, list) else [paths]:
            low = str(p).lower().encode("utf-8")
            present = [d for d in deps if d.lower() == low]
            if add and not present:
                deps.append(str(p).encode("utf-8"))
                self.report.links += 1
            elif not add:
                if not present:
                    self.report.skip(f"{where} -links {p}", "RemovalUnmatched")
                for d in present:
                    deps.remove(d)
                    self.report.links += 1

    def entry(self, name: str, body, where: str) -> None:
        obj = self._object(entry_hash(name))
        if obj is None:
            self.report.skip(f"{where} {name}", "MissingObject")
            return
        if not isinstance(body, dict):
            self.report.skip(f"{where} {name}", "an entry body is a mapping")
            return
        if any(k in body for k in ("links", "+links", "-links")):
            for k in ("links", "+links", "-links"):
                if k in body:
                    self._links(body[k], add=k != "-links", where=where)
            body = {k: v for k, v in body.items() if k not in ("links", "+links", "-links")}
        # Leaf edits by path, in first-occurrence order: the set, then removals, then additions
        leaves: Dict[str, List[Tuple[str, List[Segment], object]]] = {}
        order: List[str] = []
        for display, sign, segs, value in self._lower(obj, [], "", body, where, name):
            if display not in leaves:
                leaves[display] = []
                order.append(display)
            leaves[display].append((sign, segs, value))
        for display in order:
            ops = sorted(leaves[display], key=lambda op: {"": 0, "-": 1, "+": 2}[op[0]])
            try:
                self._apply_path(obj, ops)
                self.report.properties += 1
            except Skip as e:
                self.report.skip(f"{where} {name}.{display}", e)
            except (BinTreeError, ValueError, TypeError, struct.error) as e:
                self.report.skip(f"{where} {name}.{display}", f"Unknown: {e}")

    def _lower(self, obj, prefix: List[Segment], prefix_text: str, body: dict, where: str, name: str):
        for key, value in body.items():
            sign, path = _sign(str(key))
            text = f"{prefix_text}.{path}" if prefix_text else path
            try:
                segs = prefix + parse_path(path)
            except Skip as e:
                self.report.skip(f"{where} {name}.{text}", e)
                continue
            if (sign == "" and isinstance(value, dict) and _is_pin(value) is None
                    and _ref_of(value) is None):
                try:
                    current = resolve(obj, segs)
                except Skip:
                    current = None
                if current is not None and current.kind in STRUCTS:
                    if current.data is None:
                        self.report.skip(f"{where} {name}.{text}", "NullPointer")
                        continue
                    yield from self._lower(obj, segs, text, value, where, name)
                    continue
            yield text, sign, segs, value

    def _apply_path(self, obj: BinObject, ops) -> None:
        segs = ops[0][1]
        current, put = _locate(obj, segs)
        result = current
        for sign, _segs, lit in ops:
            if sign == "":
                result = self.coercer.value(lit, self.coercer._shape_for(result, lit))
            elif sign == "-":
                if result is None:
                    raise Skip("ContainerAbsent")
                result = self._remove(result, lit)
            else:
                result = self._add(result, lit)
        if result is not None:
            put(result)

    def _remove(self, container: Value, lit) -> Value:
        lits = lit if isinstance(lit, list) else [lit]
        out = clone(container)
        shape = Shape.of(container)
        if container.kind in CONTAINERS:
            items = out.data[1]
            if container.data[0] in STRUCTS:
                drop = set()
                for i in lits:
                    if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(items):
                        raise Skip("RemovalUnmatched", repr(i))
                    drop.add(i)
                out.data = (out.data[0], [v for n, v in enumerate(items) if n not in drop])
            else:
                for x in lits:
                    v = self.coercer.value(x, shape.item_shape())
                    if v not in items:
                        raise Skip("RemovalUnmatched", repr(x))
                    out.data = (out.data[0], [i for i in out.data[1] if i != v])
            return out
        if container.kind == MAP:
            pairs = out.data[2]
            for x in lits:
                k = _key_value(x, shape.key, shape.key_width)
                if not any(pk == k for pk, _ in pairs):
                    raise Skip("RemovalUnmatched", repr(x))
                pairs[:] = [(pk, pv) for pk, pv in pairs if pk != k]
            return out
        raise Skip("SignOnScalar")

    def _add(self, container: Optional[Value], lit) -> Value:
        if container is None:
            raise Skip("Untypable", "an addition to a container the BIN does not hold")
        out = clone(container)
        shape = Shape.of(container)
        if container.kind in CONTAINERS:
            if isinstance(lit, list):
                items = self.coercer._items(lit, shape)
            elif _ref_of(lit) is not None:
                ref = self.coercer.value(lit, shape)  # a whole container
                items = ref.data[1]
            else:  # one item (a struct pin on a list of structs)
                items = [self.coercer.value(lit, shape.item_shape())]
            out.data = (out.data[0], out.data[1] + items)
            return out
        if container.kind == MAP:
            if _ref_of(lit) is not None:
                new = self.coercer.value(lit, shape).data[2]
            elif isinstance(lit, dict):
                new = self.coercer._pairs(lit, shape)
            else:
                raise Skip("KindMismatch", "an addition to a map is a mapping")
            pairs = out.data[2]
            at = {}
            for i, (pk, _pv) in enumerate(pairs):
                at.setdefault((pk.kind, pk.data), i)
            for k, v in new:
                i = at.get((k.kind, k.data))
                if i is None:
                    at[(k.kind, k.data)] = len(pairs)
                    pairs.append((k, v))
                else:
                    pairs[i] = (k, v)
            return out
        raise Skip("SignOnScalar")

    def to_bytes(self) -> bytes:
        for h, obj in self.decoded.items():
            self.pb.objects[self.index[h]] = encode_object(obj)
        if self.dropped:
            keep = [i for i in range(len(self.pb.objects)) if i not in self.dropped]
            self.pb.classes = [self.pb.classes[i] for i in keep]
            self.pb.objects = [self.pb.objects[i] for i in keep]
        return self.pb.to_bytes()


def _rewrite_own_path(obj: BinObject, source: str, source_hash: int, name: str, h: int) -> None:
    """A clone's top-level values that name its source name the clone
    instead: a 4-byte hash of the source's object hash, and, where both names
    are spelled as paths, an 8-byte hash of the XXH3 of the source's path and
    a string of the source's path (any case)."""
    as_paths = not _HASH8.match(source) and not _HASH8.match(name)
    source_xxh3 = xxhash.xxh3_64_intdigest(source.lower().encode("utf-8"))
    for f in obj.fields:
        v = f.value
        if v.kind == HASH and len(v.data) == 4 and int.from_bytes(v.data, "little") == source_hash:
            f.value = Value(HASH, h.to_bytes(4, "little"))
        elif (as_paths and v.kind == HASH and len(v.data) == 8
              and int.from_bytes(v.data, "little") == source_xxh3):
            f.value = Value(HASH, xxhash.xxh3_64_intdigest(name.lower().encode("utf-8")).to_bytes(8, "little"))
        elif as_paths and v.kind == STRING and bytes(v.data).lower() == source.lower().encode("utf-8"):
            f.value = Value(STRING, name.encode("utf-8"))


def apply_edits(data: bytes, bodies: Iterable[Tuple],
                read_entry: Callable[[int], Optional[BinObject]],
                read_override: Optional[Callable[[str, str], Optional[bytes]]] = None) -> Tuple[bytes, Report]:
    """*data* (a BIN) with each body applied in order, and what applied.

    *bodies* are (where, edit body) pairs or (where, edit body, layer) triples for the
    report. *read_entry* gives the game's own copy of an object by its hash,
    for references (None when the game has no such object).
    """
    report = Report()
    editor = Editor(data, read_entry, report, read_override)
    for batch in bodies:
        where, body, layer = (*batch, "") if len(batch) == 2 else batch
        if not isinstance(body, dict):
            report.skip(where, "an edit is a mapping")
            continue
        editor.apply(body, where, layer)
    if not report.properties and not report.links and not report.objects and not report.records:
        return data, report
    return editor.to_bytes(), report
