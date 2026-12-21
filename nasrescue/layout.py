"""Recognise partitions, Linux RAID labels and LVM records left on the disks."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

from .blockio import RaidView, Slice, SourceError

MD_MAGIC = 0xA92B4EFC
MB = 1024 * 1024


@dataclass(frozen=True)
class Partition:
    disk: int
    number: int
    offset: int
    size: int
    name: str


@dataclass(frozen=True)
class MdLabel:
    disk: int
    partition: int
    version: str
    uuid: str
    name: str
    created: int
    updated: int
    events: int
    level: int
    layout: int
    chunk: int
    raid_disks: int
    slot: int | None
    data_offset: int
    data_size: int
    member_size: int
    resync_offset: int
    reshaping: bool = False

    @property
    def space(self) -> int:
        """Bytes this disk gives to the RAID. Linux leaves member_size at 0 for RAID 0 and spanned disks."""
        return self.member_size or self.data_size


@dataclass
class MdArray:
    uuid: str
    labels: list[MdLabel] = field(default_factory=list)

    @property
    def best(self) -> MdLabel:
        return max(self.labels, key=lambda label: label.events)

    @property
    def stale(self) -> list[MdLabel]:
        """Disks that dropped out of the RAID earlier. Their data is old, so Linux would not use them."""
        return [x for x in self.labels if x.slot is not None and x.events < self.best.events - 1]

    @property
    def missing(self) -> int:
        return self.best.raid_disks - len({x.slot for x in self.labels if x.slot is not None})


def partitions(source, disk: int) -> list[Partition]:
    """GPT (primary, then the backup at the end of the disk), then plain MBR."""
    for sector in (512, 4096):
        for header_at in (sector, source.size - sector):
            found = _gpt(source, disk, sector, header_at)
            if found:
                return found
    mbr = source.pread(0, 512)
    if mbr[510:512] != b"\x55\xaa":
        return []
    found = []
    for i in range(4):
        kind, first, count = struct.unpack_from("<4xB3xII", mbr, 446 + 16 * i)
        if kind not in (0, 0xEE) and first and count and first * 512 < source.size:
            found.append(Partition(disk, i + 1, first * 512, count * 512, f"type {kind:#x}"))
    return found


def _gpt(source, disk: int, sector: int, header_at: int) -> list[Partition]:
    header = source.pread(header_at, 512)
    if header[:8] != b"EFI PART":
        return []
    table_lba, count, entry_size = struct.unpack_from("<QII", header, 72)
    if not (128 <= entry_size <= 4096 and 0 < count <= 1024):
        return []
    table = source.pread(table_lba * sector, count * entry_size)
    found = []
    for i in range(len(table) // entry_size):
        entry = table[i * entry_size:(i + 1) * entry_size]
        first, last = struct.unpack_from("<QQ", entry, 32)
        if entry[:16] == b"\0" * 16 or not first or last < first or first * sector >= source.size:
            continue
        name = entry[56:128].decode("utf-16-le", "ignore").split("\0")[0]
        # `last` is inclusive, so the size needs the +1 (the RAID label sits at the very end).
        found.append(Partition(disk, i + 1, first * sector, (last - first + 1) * sector, name))
    return found


def md_label(view, disk: int, partition: int) -> MdLabel | None:
    sectors = view.size // 512
    for at in (((sectors - 16) & ~7) * 512, 0, 4096):
        raw = view.pread(at, 4096) if at >= 0 else b""
        if len(raw) >= 1024 and struct.unpack_from("<II", raw) == (MD_MAGIC, 1):
            label = _md_v1(raw, at, disk, partition)
            if label:
                return label
    at = (view.size & ~0xFFFF) - 0x10000
    raw = view.pread(at, 4096) if at >= 0 else b""
    if len(raw) == 4096 and struct.unpack_from("<II", raw) == (MD_MAGIC, 0):
        return _md_v090(raw, at, disk, partition)
    return None


def _md_v1(raw: bytes, at: int, disk: int, partition: int) -> MdLabel | None:
    created, level, layout, size, chunk, raid_disks = struct.unpack_from("<QiIQII", raw, 64)
    data_offset, data_size, super_offset = struct.unpack_from("<QQQ", raw, 128)
    number, = struct.unpack_from("<I", raw, 160)
    updated, events, resync, _, max_dev = struct.unpack_from("<QQQII", raw, 192)
    if super_offset * 512 != at or not 0 < raid_disks <= 64 or number >= max(max_dev, 1):
        return None
    role = struct.unpack_from("<H", raw, 256 + 2 * number)[0] if 258 + 2 * number <= len(raw) else 0xFFFF
    return MdLabel(
        disk, partition, "1.0" if at > 4096 else "1.1" if at == 0 else "1.2", raw[16:32].hex(),
        raw[32:64].split(b"\0")[0].decode("utf-8", "replace"), created & 0xFFFFFFFFFF, updated & 0xFFFFFFFFFF,
        events, level, layout, chunk * 512, raid_disks, role if role < raid_disks else None,
        data_offset * 512, data_size * 512, size * 512, resync, bool(struct.unpack_from("<I", raw, 8)[0] & 4),
    )


def _md_v090(raw: bytes, at: int, disk: int, partition: int) -> MdLabel | None:
    w = struct.unpack("<1024I", raw)
    level = w[7] - (1 << 32) if w[7] >> 31 else w[7]
    size, raid_disks, slot = w[8] * 1024, w[10], w[995]
    if not 0 < raid_disks <= 27:
        return None
    return MdLabel(
        disk, partition, "0.90", struct.pack("<4I", w[5], *w[13:16]).hex(), f"md{w[11]}", w[6], w[32],
        w[40] << 32 | w[39], level, w[64], w[65], raid_disks,
        slot if slot < raid_disks else None, 0, size or at, size, (1 << 64) - 1,
    )


def find_arrays(sources: list, parts: list[Partition]) -> list[MdArray]:
    """All RAID arrays found on the disks, largest first."""
    arrays: dict[str, MdArray] = {}
    for part in parts:
        label = md_label(Slice(sources[part.disk], part.offset, part.size), part.disk, part.number)
        if label:
            arrays.setdefault(label.uuid, MdArray(label.uuid)).labels.append(label)
    return sorted(arrays.values(), key=lambda a: a.best.space * a.best.raid_disks, reverse=True)


def open_array(sources: list, parts: list[Partition], array: MdArray) -> RaidView:
    where = {(p.disk, p.number): p for p in parts}
    best = array.best
    active = sorted((x for x in array.labels if x.slot is not None), key=lambda x: x.events)
    if best.level == 1:
        # Every mirror holds the same data. Prefer the most recently updated disk.
        members: list = [_member(sources, where, label) for label in reversed(active)]
    else:
        members = [None] * best.raid_disks
        for label in active:
            if label in array.stale:
                continue
            members[label.slot] = _member(sources, where, label)
    return RaidView(members, best.level, best.chunk, best.layout, best.member_size or None)


def _member(sources: list, where: dict, label: MdLabel) -> Slice:
    part = where[(label.disk, label.partition)]
    size = min(label.data_size or part.size, part.size - label.data_offset)
    return Slice(sources[label.disk], part.offset + label.data_offset, size)


def manual_array(sources: list, parts: list[Partition], level: int, chunk_kb: int, layout: str, partition: int):
    """Build an array by hand when the RAID label is gone. Sources must be in bay order."""
    codes = {name: code for code, name in RaidView.LAYOUTS.items()}
    members = []
    for disk, source in enumerate(sources):
        if source is None:
            members.append(None)
            continue
        match = [p for p in parts if p.disk == disk and p.number == partition]
        if not match:
            raise SourceError(f"Disk {disk + 1} has no partition {partition}")
        members.append(Slice(source, match[0].offset, match[0].size))
    code = 0x102 if level == 10 else codes[layout]
    return RaidView(members, level, chunk_kb * 1024, code)


def special_formats(view) -> list[str]:
    """Formats that this tool cannot read but that decide what to do next."""
    head = view.pread(0, 4 * MB)
    notes = []
    if any(struct.unpack_from("<Q", head, at)[0] == 0x00BAB10C for at in range(128 * 1024, min(512 * 1024, len(head) - 8), 1024)):
        notes.append("zfs")
    if b"LUKS\xba\xbe" in head:
        notes.append("luks")
    return notes


def lvm_history(view) -> list[dict]:
    """LVM keeps a log of its own settings. Old entries often survive a re-initialization."""
    head = view.pread(0, 8 * MB)
    if b"LABELONE" not in head[:4096]:
        return []
    history = {}
    for match in re.finditer(rb"([A-Za-z0-9_.+-]+) \{\nid = \"([\w-]+)\"\nseqno = (\d+)", head):
        text = head[match.start():match.start() + 256 * 1024].split(b"\0", 1)[0].decode("utf-8", "replace")
        created = re.search(r"creation_time = (\d+)", text[text.find("# Generated"):] if "# Generated" in text else text)
        volumes = re.findall(r"\n(\S+) \{\nid = \"[\w-]+\"\nstatus = [^\n]*\n(?:.*\n)*?type = \"([^\"]+)\"", text)
        key = (match[2].decode(), int(match[3]))
        history[key] = {
            "group": match[1].decode(), "id": key[0], "revision": key[1],
            "written": int(created[1]) if created else 0,
            "volumes": sorted({f"{name} ({kind})" for name, kind in volumes}),
        }
    return sorted(history.values(), key=lambda h: (h["written"], h["revision"]))


def volume_starts(view) -> list[int]:
    """Where volumes begin or began, according to every LVM record that survives."""
    head = view.pread(0, 8 * MB)
    if b"LABELONE" not in head[:4096]:
        return []
    starts = set()
    for match in re.finditer(rb"\nseqno = \d+", head):
        text = head[match.start():match.start() + 256 * 1024].split(b"\0", 1)[0]
        extent, first = re.search(rb"\nextent_size = (\d+)", text), re.search(rb"\npe_start = (\d+)", text)
        if not extent or not first:
            continue
        for stripe in re.finditer(rb"stripes = \[\s*((?:\"[^\"]+\", \d+[,\s]*)+)\]", text):
            for number in re.findall(rb"\", (\d+)", stripe[1]):
                starts.add((int(first[1]) + int(number) * int(extent[1])) * 512)
    return sorted(at for at in starts if at < view.size)
