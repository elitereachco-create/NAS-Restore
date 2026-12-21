"""Put volumes back together that the NAS stored in scattered pieces (LVM thin pools).

A pool keeps a map: piece number of the volume -> place on the disks. An initialization starts a new, empty map,
but it does not erase the old one. Old map pages stay readable until something else is written over them.
This module reads the current map, looks for old map pages, and offers each volume as a normal read-only view.
"""

from __future__ import annotations

import re
import struct
from array import array
from collections import Counter
from dataclasses import dataclass, field

from .carve import CarvedFile
from .catalog import ORDER, SYSTEM_DIRS, USABLE
from .catalog import _readers as readers
from .records import add_nameless

MB = 1024 * 1024
PAGE_SIZES = (8192, 4096)  # QNAP's own Linux uses 8 KB map pages, standard Linux 4 KB
BATCH = 4 * MB
GIVE_UP_AFTER = 1024 * MB  # the map area can be 64 GB, but it fills from the start
SUPER_MAGIC, SUPER_XOR, NODE_XOR = 27022010, 160774, 121107
INTERNAL, LEAF = 1, 2
POOL_TYPES, VOLUME_TYPES = ("thin-pool", "tier-thin-pool"), ("thin", "thick")
MOST_OF_POOL, SMALL_PART = 0.5, 0.05
MAX_OLD_MAPS, TINY_PART = 8, 0.005  # each old map costs a scan of its own
MAP_ERRORS = (struct.error, LookupError, ArithmeticError, TypeError, ValueError, MemoryError)  # what damaged data can cause
TEXT = ("csv", "txt", "sql", "xml")  # "readable text" does not prove that it is the right text


# --- Volume records -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Pool:
    kind: str
    chunk: int
    meta: tuple[tuple[int, int], ...]  # (start, size) pieces on the data area
    data: tuple[tuple[int, int], ...]
    volumes: tuple[tuple[int, str, int], ...]  # (device number, name, size)


def parse_record(text: str) -> dict:
    """LVM's text format -> nested dicts. A damaged record gives an incomplete dict, never an exception."""
    root: dict = {}
    stack = [root]
    token = re.compile(r'\s*(?:#[^\n]*|([\w.+-]+)\s*\{|(\})|([\w.+-]+)\s*=\s*(\[[^\]]*\]|"[^"]*"|-?\d+))')
    at = 0
    while match := token.match(text, at):
        at = match.end()
        if match[1]:
            stack[-1][match[1]] = section = {}
            stack.append(section)
        elif match[2]:
            if len(stack) == 1:
                break
            stack.pop()
        elif match[3]:
            stack[-1][match[3]] = _value(match[4])
    return root


def _value(raw: str):
    if raw.startswith("["):
        return [a if a else int(b) for a, b in re.findall(r'"([^"]*)"|(-?\d+)', raw)]
    return raw[1:-1] if raw.startswith('"') else int(raw)


def _segments(volume: dict) -> list[dict]:
    found = [v for k, v in volume.items() if re.fullmatch(r"segment\d+", k) and isinstance(v, dict)]
    return sorted(found, key=lambda s: s.get("start_extent", 0))


def _place(group: dict, name: str, depth: int = 0) -> tuple[tuple[int, int], ...]:
    """Where a volume lies on the data area; empty when it cannot be told."""
    extent = group["extent_size"] * 512
    first = next(iter(group["physical_volumes"].values()))["pe_start"] * 512
    pieces = []
    for segment in _segments(group["logical_volumes"][name]):
        if segment["type"] == "flashcache" and depth < 3:  # QNAP's SSD cache layer; the data is in its origin
            return _place(group, segment["origin"], depth + 1)
        if segment["type"] != "striped" or segment["stripe_count"] != 1:
            return ()
        pieces.append((first + segment["stripes"][1] * extent, segment["extent_count"] * extent))
    return tuple(pieces)


def _pool(group: dict, name: str, segment: dict) -> Pool | None:
    volumes = group["logical_volumes"]
    if segment["type"] == "thin-pool":
        holders = [segment["pool"]]
    else:
        holders = [t for t in segment["tiers"] if isinstance(t, str) and _segments(volumes[t])[0]["type"] != "zero"]
    if len(holders) != 1 or len(group["physical_volumes"]) != 1:
        return None
    meta, data = _place(group, segment["metadata"]), _place(group, holders[0])
    if not meta or not data:
        return None
    extent = group["extent_size"] * 512
    members = []
    for title, volume in volumes.items():
        parts = _segments(volume)
        if parts and parts[0].get("type") in VOLUME_TYPES and parts[0].get("thin_pool") == name and "origin" not in parts[0]:
            members.append((parts[0]["device_id"], title, sum(p["extent_count"] for p in parts) * extent))
    return Pool(segment["type"], segment["chunk_size"] * 512, meta, data, tuple(sorted(members)))


def find_pools(view) -> tuple[list[Pool], bool]:
    """(pools from every surviving volume record, newest first; whether a pool was seen that cannot be read)."""
    head = view.pread(0, 8 * MB)
    if b"LABELONE" not in head[:4096]:
        return [], False
    found, unreadable = [], False
    for match in re.finditer(rb"[\w.+-]+ \{\nid = \"[\w-]+\"\nseqno = \d+", head):
        text = head[match.start():match.start() + 256 * 1024].split(b"\0", 1)[0].decode("utf-8", "replace")
        record = parse_record(text)
        group = next((v for v in record.values() if isinstance(v, dict)), {})
        for name, volume in group.get("logical_volumes", {}).items():
            for segment in _segments(volume) if isinstance(volume, dict) else []:
                if segment.get("type") not in POOL_TYPES:
                    continue
                try:
                    pool = _pool(group, name, segment)
                except (KeyError, IndexError, TypeError, StopIteration):  # record cut off or overwritten
                    pool = None
                if pool:
                    found.append((record.get("creation_time", 0), group.get("seqno", 0), pool))
                else:
                    unreadable = True
    found.sort(key=lambda f: f[:2], reverse=True)
    return list(dict.fromkeys(pool for _, _, pool in found)), unreadable and not found


# --- The map --------------------------------------------------------------------------------------------------

def _crc_table() -> tuple[int, ...]:
    table = []
    for i in range(256):
        for _ in range(8):
            i = i >> 1 ^ (0x82F63B78 if i & 1 else 0)
        table.append(i)
    return tuple(table)


_TABLE = _crc_table()


def checksum(raw: bytes, xor: int) -> int:
    crc, table = 0xFFFFFFFF, _TABLE
    for byte in raw:
        crc = table[(crc ^ byte) & 255] ^ crc >> 8
    return crc ^ xor


class Pieces:
    """Several stretches of another view, one after the other."""

    def __init__(self, view, pieces: tuple[tuple[int, int], ...]):
        self.view, self.pieces = view, pieces
        self.size = sum(size for _, size in pieces)

    def pread(self, offset: int, length: int) -> bytes:
        parts = []
        for start, size in self.pieces:
            if length > 0 and 0 <= offset < size:
                step = min(length, size - offset)
                parts.append(self.view.pread(start + offset, step).ljust(step, b"\0"))
                offset, length = offset + step, length - step
            offset -= size
        return b"".join(parts)


@dataclass(frozen=True)
class Node:
    flags: int
    keys: array
    values: array


def _numbers(raw: bytes) -> array:
    found = array("Q")
    found.frombytes(raw)
    return found


def _parse(raw: bytes) -> Node:
    _, flags, _, count, room, _ = struct.unpack_from("<IIQIII", raw)
    at = 32 + 8 * room
    return Node(flags, _numbers(raw[32:32 + 8 * count]), _numbers(raw[at:at + 8 * count]))


def _node(raw: bytes, number: int) -> Node | None:
    crc, flags, own, count, room, width = struct.unpack_from("<IIQIII", raw)
    if own != number or flags not in (INTERNAL, LEAF) or width != 8 or not 0 < count <= room <= (len(raw) - 32) // 16:
        return None
    return _parse(raw) if checksum(raw[4:], NODE_XOR) == crc else None


class Pages:
    """Every intact map page, current or old. Only the pages that point to other pages stay in memory."""

    def __init__(self, meta, page: int):
        self.meta, self.page = meta, page
        self.flags: dict[int, int] = {}
        self.pointers: dict[int, Node] = {}
        last = 0
        for start in range(0, meta.size, BATCH):
            if start - last > GIVE_UP_AFTER:
                break
            raw = meta.pread(start, BATCH)
            for at in range(0, len(raw) - page + 1, page):
                number = (start + at) // page
                node = _node(raw[at:at + page], number)
                if node:
                    last, self.flags[number] = start + at, node.flags
                    if node.flags == INTERNAL or max(node.values) < 1 << 24:
                        self.pointers[number] = node

    def load(self, number: int) -> Node:
        return self.pointers.get(number) or _parse(self.meta.pread(number * self.page, self.page))

    def is_index(self, number: int) -> bool:
        """Is this a page that lists volumes? Then its values are the numbers of other map pages."""
        node = self.pointers.get(number)
        return node is not None and node.flags == LEAF and all(v in self.flags for v in node.values)


@dataclass
class Mapping:
    """places[piece of the volume] = piece of the pool, or -1."""

    places: array
    count: int = 0
    clashes: int = 0
    parts: int = 0  # unconnected groups of map pages that were joined

    @classmethod
    def empty(cls, pieces: int) -> Mapping:
        return cls(array("q", [-1]) * pieces)

    def add(self, leaf: Node, limit: int, longest: int) -> int:
        """Fill gaps from one page. Returns how many entries point outside the pool or the volume."""
        outside = 0
        for piece, value in zip(leaf.keys, leaf.values):
            place = value >> 24
            if place >= limit or piece >= longest:
                outside += 1
                continue
            if piece >= len(self.places):
                self.places.extend(array("q", [-1]) * (piece + 1 - len(self.places)))
            if self.places[piece] < 0:
                self.places[piece] = place
                self.count += 1
            elif self.places[piece] != place:
                self.clashes += 1
        return outside

    def fits(self, leaf: Node) -> bool:
        """False when the page contradicts this map, so it belongs to another volume."""
        size = len(self.places)
        return not any(k < size and 0 <= self.places[k] != v >> 24 for k, v in zip(leaf.keys, leaf.values))

    def shares(self, leaf: Node) -> bool:
        """True when both agree on a piece, which proves that they describe the same volume."""
        size = len(self.places)
        return any(k < size and self.places[k] == v >> 24 for k, v in zip(leaf.keys, leaf.values))

    def knows(self, leaf: Node) -> bool:
        size = len(self.places)
        return all(k < size and self.places[k] == v >> 24 for k, v in zip(leaf.keys, leaf.values))


def _leaves(pages: Pages, root: int, seen: set[int]) -> list[int]:
    """Numbers of the map pages below `root`, in order. Marks every visited page in `seen`."""
    found, todo = [], [root]
    while todo:
        number = todo.pop()
        if number not in pages.flags or number in seen:
            continue
        seen.add(number)
        if pages.flags[number] == INTERNAL:
            todo.extend(reversed(pages.pointers[number].values))
        else:
            found.append(number)
    return found


def _super(meta) -> tuple[int | None, int | None]:
    """(first page of the list of volumes, page size) of the current map."""
    for page in PAGE_SIZES:
        raw = meta.pread(0, page)
        if len(raw) == page and struct.unpack_from("<Q", raw, 32)[0] == SUPER_MAGIC \
                and checksum(raw[4:], SUPER_XOR) == struct.unpack_from("<I", raw)[0]:
            return struct.unpack_from("<Q", raw, 320)[0], page
    return None, None


def _index_entries(pages: Pages, root: int | None, seen: set[int]) -> list[tuple[int, int]]:
    """[(device number, its first map page)] from the list of volumes."""
    found, todo = [], [root]
    while todo:
        number = todo.pop()
        node = pages.pointers.get(number)
        if node is None or number in seen:
            continue
        seen.add(number)
        if node.flags == INTERNAL:
            todo.extend(node.values)
        else:
            found.extend(zip(node.keys, node.values))
    return found


@dataclass
class Maps:
    current: dict[int, Mapping] = field(default_factory=dict)  # by device number
    old: list[Mapping] = field(default_factory=list)
    outside: int = 0
    entries: int = 0
    dropped: int = 0  # old maps that are too small or too many to scan


def _families(pages: Pages, seen: set[int]) -> list[list[int]]:
    """Old map pages. Pages with a surviving parent stay together; largest family first."""
    left = [n for n in sorted(pages.flags) if n not in seen and not pages.is_index(n)]
    children = {v for n in left if pages.flags[n] == INTERNAL for v in pages.pointers[n].values}
    families = [_leaves(pages, n, seen) for n in left if n not in children]
    families += [_leaves(pages, n, seen) for n in left]  # pages that point to each other in a circle
    return sorted(filter(None, families), key=len, reverse=True)


def read_maps(pool: Pool, view, volumes: tuple[tuple[int, str, int], ...] = ()) -> Maps:
    """`volumes` lists every volume that any surviving record mentions, including deleted ones."""
    volumes = volumes or pool.volumes
    meta, limit = Pieces(view, pool.meta), sum(size for _, size in pool.data) // pool.chunk
    longest = max([limit * 4, *(size // pool.chunk for _, _, size in volumes)])
    root, page = _super(meta)
    pages = Pages(meta, page) if page else max((Pages(meta, size) for size in PAGE_SIZES), key=lambda p: len(p.flags))
    seen, maps = set(), Maps()
    sizes = {device: size // pool.chunk for device, _, size in pool.volumes}
    was_alone = len({device for device, _, _ in volumes}) <= 1

    def add(mapping: Mapping, leaf: Node) -> None:
        maps.outside += mapping.add(leaf, limit, longest)
        maps.entries += len(leaf.keys)

    for device, first in _index_entries(pages, root, seen):
        mapping, own = maps.current.setdefault(device, Mapping.empty(sizes.get(device, 0))), set()
        for number in _leaves(pages, first, own):  # a snapshot shares pages with its origin, so each volume gets its own `seen`
            add(mapping, pages.load(number))
        seen |= own
    for family in _families(pages, seen):
        fresh = [leaf for leaf in map(pages.load, family) if not any(m.knows(leaf) for m in maps.current.values())]
        if not fresh:
            continue
        home = next((m for m in maps.old if all(map(m.fits, fresh)) and (was_alone or any(map(m.shares, fresh)))), None)
        if home is None:
            if len(maps.old) >= MAX_OLD_MAPS:
                maps.dropped += 1
                continue
            home = Mapping.empty(0)
            maps.old.append(home)
        home.parts += not any(map(home.shares, fresh))
        for leaf in fresh:
            add(home, leaf)
    maps.old.sort(key=lambda m: m.count, reverse=True)
    largest = max((m.count for m in [*maps.old, *maps.current.values()]), default=0)
    kept = [m for m in maps.old if m.count > largest * TINY_PART]  # a stray entry is not a recovered map
    maps.dropped += len(maps.old) - len(kept)
    maps.old = kept
    return maps


# --- Views ----------------------------------------------------------------------------------------------------

class VolumeView:
    """A scattered volume in its proper order. Pieces without a place read as zeros."""

    def __init__(self, data, mapping: Mapping, chunk: int, size: int = 0):
        self.data, self.places, self.chunk = data, mapping.places, chunk
        self.size = size or len(mapping.places) * chunk

    def pread(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset >= self.size or length <= 0:
            return b""
        length, parts = min(length, self.size - offset), []
        while length:
            piece, inner = divmod(offset, self.chunk)
            place = self.places[piece] if piece < len(self.places) else -1
            run = 1  # neighbours on the disk are read in one go
            while run * self.chunk - inner < length and self._next(piece + run) == (place + run if place >= 0 else -1):
                run += 1
            step = min(length, run * self.chunk - inner)
            parts.append(self.data.pread(place * self.chunk + inner, step).ljust(step, b"\0") if place >= 0 else bytes(step))
            offset, length = offset + step, length - step
        return b"".join(parts)

    def _next(self, piece: int) -> int:
        return self.places[piece] if piece < len(self.places) else -1

    def places_of(self, offset: int, length: int) -> list[int]:
        """Pool pieces behind a stretch of the volume; -1 where the map has no entry."""
        return [self._next(piece) for piece in range(offset // self.chunk, -(-(offset + length) // self.chunk))]


class Rest:
    """The data area without the pieces that a volume already shows. Positions stay the same."""

    def __init__(self, view, data: tuple[tuple[int, int], ...], chunk: int, shown: bytearray):
        self.view, self.size, self.chunk = view, view.size, chunk
        self.hidden = []
        base = 0
        for start, size in data:
            self.hidden.append((start, size, base))
            base += size // chunk
        self.shown = shown

    def pread(self, offset: int, length: int) -> bytes:
        raw = bytearray(self.view.pread(offset, length))
        end = offset + len(raw)
        for start, size, base in self.hidden:
            first, last = max(offset, start), min(end, start + size)
            for piece in range((first - start) // self.chunk, -(-(last - start) // self.chunk)) if first < last else ():
                if base + piece < len(self.shown) and self.shown[base + piece]:
                    a, b = max(offset, start + piece * self.chunk), min(end, start + (piece + 1) * self.chunk)
                    raw[a - offset:b - offset] = bytes(b - a)
        return bytes(raw)


@dataclass
class Area:
    """One thing to scan, with its own small database."""

    name: str
    view: object
    database: str = "scan.db"
    starts: tuple[int, ...] = ()
    reused: bytearray = field(default_factory=bytearray)  # 1 for each pool piece that the new volume has taken

    mostly_reused: bool = False  # the new volume reserved most of the pool, which does not mean it wrote there
    is_old: bool = False

    def _is_new(self, offset: int, length: int) -> bool:
        return bool(self.reused) and any(p >= 0 and self.reused[p] for p in self.view.places_of(offset, length))

    def settle(self, found: dict) -> dict:
        """Add old files that lost their name, then correct the verdict of files on missing or taken pieces."""
        if not isinstance(self.view, VolumeView):
            return found
        if self.is_old:
            is_new = (lambda _at, _length: False) if self.mostly_reused else self._is_new
            found = add_nameless(found, readers(self.view, found["systems"]), is_new)
        for file in found["files"]:
            proven = file.status == "GOOD" and file.extension not in TEXT
            if file.status in USABLE and not proven:
                self._correct(file)
        found["files"].sort(key=_rank)
        return found

    def _correct(self, file) -> None:
        stretches = self._stretches(file)
        if any(-1 in self.view.places_of(*stretch) for stretch in stretches):
            file.status, file.reason = "DAMAGED", "the map no longer tells where part of it is"
        elif any(self._is_new(*stretch) for stretch in stretches):
            if self.mostly_reused:
                file.status, file.reason = "FOUND", "its space now belongs to the new volume and may be overwritten; open it to check"
            else:
                file.status, file.reason = "DAMAGED", "part of its space was taken by the new volume"

    @staticmethod
    def _stretches(file) -> list[tuple[int, int]]:
        if isinstance(file.fs, CarvedFile):
            return [(file.fs.position, file.fs.size)]
        if not file.fs or not file.extents:
            return []
        size = file.fs.sb.block_size
        return [(file.fs.base + disk * size, count * size) for _, disk, count in file.extents if disk]


def _has_label(view) -> bool:
    return view.pread(1024 + 56, 2) == b"\x53\xef"


def _old_volumes(pool: Pool, maps: Maps, data, sizes: list[int]) -> list[tuple[Mapping, VolumeView]]:
    found = []
    for mapping in maps.old:
        need = len(mapping.places) * pool.chunk
        found.append((mapping, VolumeView(data, mapping, pool.chunk, min((s for s in sizes if s >= need), default=need))))
    return found


def _mark(flags: bytearray, mapping: Mapping) -> None:
    for place in mapping.places:
        if place >= 0:
            flags[place] = 1


def _pool_areas(pool: Pool, view, volumes: tuple[tuple[int, str, int], ...]) -> tuple[list[Area], list[str], bytearray]:
    """(volumes of one pool, notes, which pool pieces they show)."""
    maps, notes, areas = read_maps(pool, view, volumes), [], []
    total, data = sum(size for _, size in pool.data) // pool.chunk, Pieces(view, pool.data)
    shown, taken = bytearray(total), bytearray(total)
    if maps.outside * 50 > maps.entries:
        return [], [f"WARNING: the map of this {pool.kind} uses an unknown format; it was not used"], shown
    names = {device: (name, size) for device, name, size in pool.volumes}
    for device, mapping in sorted(maps.current.items()):
        _mark(taken, mapping)
        if device not in names:
            notes.append(f"Snapshot or removed volume number {device} exists; it is not scanned")
            continue
        name, size = names[device]
        volume = VolumeView(data, mapping, pool.chunk, size)
        sure = "" if _has_label(volume) else "; WARNING: it does not start with a file system, so treat results with care"
        notes.append(f"Scattered volume {name} ({pool.kind}): current map has {mapping.count:,} pieces{sure}")
        areas.append(Area(f"current volume {name}", volume))
        if mapping.count > total * SMALL_PART:
            _mark(shown, mapping)
    mostly, sizes = sum(taken) >= total * MOST_OF_POOL, [size for _, _, size in volumes]
    for number, (mapping, volume) in enumerate(_old_volumes(pool, maps, data, sizes), 1):
        text = f"Old map {number} recovered: {mapping.count:,} pieces ({mapping.count * pool.chunk / 1e9:.2f} GB)"
        notes.append(text + (f", joined from {mapping.parts} separate parts" if mapping.parts > 1 else ""))
        areas.append(Area(f"old volume {number}", volume, reused=taken, mostly_reused=mostly, is_old=True))
        if mapping.count > total * SMALL_PART:
            _mark(shown, mapping)
    if maps.dropped:
        notes.append(f"{maps.dropped:,} more old map fragments exist; they are too small or too many to scan")
    if mostly and maps.old:
        notes.append("WARNING: the new volume reserved most of the pool. Old files may be overwritten even if they are listed")
    if not maps.old:
        notes.append(f"No old map survived for this {pool.kind}. If the current volume is the new, empty one, "
                     "only files that were stored in one piece can be found")
    return areas, notes, shown


def open_areas(view, starts: tuple[int, ...] = ()) -> tuple[list[Area], list[str]]:
    """What to scan on a data area with scattered volumes. No areas means: scan the data area as it is."""
    pools, unreadable = find_pools(view)
    notes = ["WARNING: a scattered volume (thin pool) of an unusual kind was found; its map cannot be read here"] if unreadable else []
    areas, rest, layouts = [], view, {}
    for pool in pools:  # several records can describe the same pool; the newest one comes first
        layouts.setdefault((pool.meta, pool.data, pool.chunk), []).append(pool)
    for same in layouts.values():
        volumes = tuple({volume: None for pool in same for volume in pool.volumes})
        found, more, shown = _pool_areas(same[0], view, volumes)
        areas, notes, rest = areas + found, notes + more, Rest(rest, same[0].data, same[0].chunk, shown)
    if not areas:
        return [], notes
    areas.append(Area("space outside the volumes", rest, starts=starts))
    for number, area in enumerate(areas, 1):
        area.database = f"scan-{number}.db"
    return areas, notes


def _rank(file) -> tuple:
    return not file.is_stock, file.path.startswith(SYSTEM_DIRS), ORDER[file.status], not file.is_named, -file.modified, file.path


def merge(results: list[dict]) -> dict:
    """One list from several areas. A file that is readable in one area is not also listed as lost in another."""
    if len(results) == 1:
        return results[0]
    files = sorted((f for found in results for f in found["files"]), key=_rank)
    readable = {(f.path, f.inode) for f in files if f.status in USABLE}
    best: dict[tuple, object] = {}
    for file in files:
        if file.status in USABLE or (file.path, file.inode) not in readable:
            best.setdefault((file.path, file.inode, file.size, file.modified, file.status), file)
    return {
        "systems": [system for found in results for system in found["systems"]],
        "files": list(best.values()),
        "nameless": sum((found["nameless"] for found in results), Counter()),
    }
