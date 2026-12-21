"""Minimal, forgiving, read-only ext2/3/4 reader (the file system QNAP QTS uses)."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from functools import lru_cache

EXTENTS_FLAG, INLINE_FLAG = 0x80000, 0x10000000
MAX_EXTENTS = 2_000_000


@dataclass(frozen=True)
class Super:
    uuid: str
    label: str
    mounted_on: str
    made: int
    written: int
    blocks: int
    inodes: int
    block_size: int
    first_block: int
    blocks_per_group: int
    inodes_per_group: int
    inode_size: int
    desc_size: int
    group: int
    meta_bg: bool
    first_meta_bg: int
    sparse: bool

    @property
    def groups(self) -> int:
        return -(-(self.blocks - self.first_block) // self.blocks_per_group)

    def base_for(self, position: int) -> int:
        """Where the file system starts, given where this copy of the superblock was found."""
        if self.group == 0:
            return position - 1024
        return position - (self.group * self.blocks_per_group + self.first_block) * self.block_size


def parse_super(raw: bytes) -> Super | None:
    if len(raw) < 1024 or raw[56:58] != b"\x53\xef":
        return None
    u32 = lambda at: struct.unpack_from("<I", raw, at)[0]  # noqa: E731
    u16 = lambda at: struct.unpack_from("<H", raw, at)[0]  # noqa: E731
    incompat, log_block = u32(96), u32(24)
    wide = bool(incompat & 0x80)
    if log_block > 6:
        return None
    block_size = 1024 << log_block
    sb = Super(
        uuid=raw[104:120].hex(), label=_text(raw[120:136]), mounted_on=_text(raw[136:200]),
        made=u32(264), written=u32(48), blocks=u32(4) | (u32(336) << 32 if wide else 0), inodes=u32(0),
        block_size=block_size, first_block=u32(20), blocks_per_group=u32(32), inodes_per_group=u32(40),
        inode_size=u16(88) if u32(76) else 128, desc_size=max(32, u16(254)) if wide else 32,
        group=u16(90), meta_bg=bool(incompat & 0x10), first_meta_bg=u32(260), sparse=bool(u32(100) & 1),
    )
    sane = (
        sb.blocks and sb.inodes and 0 < sb.blocks_per_group <= 8 * block_size
        and 0 < sb.inodes_per_group <= 8 * block_size and sb.first_block == (1 if block_size == 1024 else 0)
        and sb.inode_size in (128, 256, 512, 1024, 2048, 4096) and sb.desc_size in (32, 64, 128)
        and abs(sb.groups * sb.inodes_per_group - sb.inodes) <= sb.inodes_per_group and sb.group < max(sb.groups, 1)
    )
    return sb if sane else None


def _text(raw: bytes) -> str:
    return raw.split(b"\0")[0].decode("utf-8", "replace")


@dataclass(frozen=True, slots=True)
class Inode:
    number: int
    mode: int
    size: int
    modified: int
    changed: int
    created: int
    deleted: int
    links: int
    flags: int
    block: bytes

    @property
    def is_file(self) -> bool:
        return self.mode & 0xF000 == 0x8000

    @property
    def is_dir(self) -> bool:
        return self.mode & 0xF000 == 0x4000


class Ext4:
    """One file system at `base` inside a view, described by any surviving superblock copy."""

    def __init__(self, view, base: int, sb: Super, positions: list[int] | None = None):
        self.view, self.base, self.sb = view, base, sb
        self.tables = self._inode_tables(positions or [])
        self._table_piece = lru_cache(maxsize=512)(self._read_table_piece)

    def _inode_tables(self, positions: list[int]) -> list[int]:
        """Inode table block of every group; 0 where unknown. Uses the first sound descriptor copy."""
        sb, best = self.sb, []
        for group in sorted({0, *positions}):
            tables = self._descriptors(group)
            if sum(map(bool, tables)) > sum(map(bool, best)):
                best = tables
            if len(best) == sb.groups and all(best):
                break
        return best

    def _descriptors(self, copy: int) -> list[int]:
        sb = self.sb
        per_block, tables = sb.block_size // sb.desc_size, []
        for number in range(-(-sb.groups // per_block)):
            if sb.meta_bg and number >= sb.first_meta_bg:
                # Volumes that were enlarged keep these descriptors in the group range they describe.
                group = number * per_block
                block = group * sb.blocks_per_group + sb.first_block + self._has_super(group)
            else:
                block = copy * sb.blocks_per_group + sb.first_block + 1 + number
            raw = self._block(block).ljust(sb.block_size, b"\0")
            for i in range(min(per_block, sb.groups - len(tables))):
                table = struct.unpack_from("<I", raw, i * sb.desc_size + 8)[0]
                if sb.desc_size >= 64:
                    table |= struct.unpack_from("<I", raw, i * sb.desc_size + 0x28)[0] << 32
                tables.append(table if sb.first_block < table < sb.blocks else 0)
        return tables

    def _has_super(self, group: int) -> bool:
        if group <= 1 or not self.sb.sparse:
            return True
        return any(group == base ** power for base in (3, 5, 7) for power in range(1, 21))

    def _read_table_piece(self, position: int) -> bytes:
        return self.view.pread(position, 65536)

    def inode(self, number: int) -> Inode | None:
        group, index = divmod(number - 1, self.sb.inodes_per_group)
        if number < 1 or group >= len(self.tables) or not self.tables[group]:
            return None
        at = self.base + self.tables[group] * self.sb.block_size + index * self.sb.inode_size
        if at < 0:
            return None
        piece, inner = divmod(at, 65536)
        raw = self._table_piece(piece * 65536)[inner:inner + self.sb.inode_size]
        if len(raw) < 128 or raw[:2] == b"\0\0":
            return None
        mode, _, size_lo, _, changed, modified, deleted, _, links = struct.unpack_from("<HHIIIIIHH", raw)
        flags, = struct.unpack_from("<I", raw, 32)
        size = size_lo | struct.unpack_from("<I", raw, 108)[0] << 32
        created = 0
        if len(raw) >= 160 and struct.unpack_from("<H", raw, 128)[0] >= 24:
            created = struct.unpack_from("<I", raw, 144)[0]
        return Inode(number, mode, size, modified, changed, created, deleted, links, flags, raw[40:100])

    def extents(self, inode: Inode) -> list[tuple[int, int, int]] | None:
        """[(file block, disk block or 0 for a hole, count)], or None when the map is broken."""
        if inode.flags & INLINE_FLAG:
            return None
        found: list[tuple[int, int, int]] = []
        sound = self._walk(inode.block, found, 5) if inode.flags & EXTENTS_FLAG else self._classic(inode, found)
        if not sound:
            return None
        if any(disk + count > self.sb.blocks for _, disk, count in found):
            return None
        return sorted(found)

    def _block(self, number: int) -> bytes:
        return self.view.pread(self.base + number * self.sb.block_size, self.sb.block_size)

    def _walk(self, node: bytes, found: list, depth_left: int) -> bool:
        if len(node) < 12:
            return False
        magic, entries, _, depth = struct.unpack_from("<HHHH", node)
        if magic != 0xF30A or depth_left < 0 or depth > 5 or 12 + entries * 12 > len(node):
            return False
        for i in range(entries):
            first, a, b, c = struct.unpack_from("<IHHI", node, 12 + 12 * i)
            if depth:
                child = (a | b << 16) | (c & 0xFFFF) << 32
                if not 0 < child < self.sb.blocks or not self._walk(self._block(child), found, depth_left - 1):
                    return False
            else:
                unwritten = a > 32768
                found.append((first, 0 if unwritten else b << 32 | c, a - 32768 if unwritten else a))
            if len(found) > MAX_EXTENTS:
                return False
        return True

    def _classic(self, inode: Inode, found: list) -> bool:
        """Old ext2/3 style block map (direct, single, double and triple indirect)."""
        per = self.sb.block_size // 4
        pointers = struct.unpack("<15I", inode.block)
        need = -(-inode.size // self.sb.block_size)

        def visit(pointer: int, depth: int, first: int) -> bool:
            if not pointer or first >= need:
                return True
            if pointer >= self.sb.blocks or len(found) > MAX_EXTENTS:
                return False
            if depth == 0:
                if found and found[-1][0] + found[-1][2] == first and found[-1][1] + found[-1][2] == pointer:
                    found[-1] = (found[-1][0], found[-1][1], found[-1][2] + 1)
                else:
                    found.append((first, pointer, 1))
                return True
            raw = self._block(pointer)
            if len(raw) < self.sb.block_size:
                return False
            step = per ** (depth - 1)
            return all(visit(p, depth - 1, first + i * step) for i, p in enumerate(struct.unpack(f"<{per}I", raw)))

        if not all(visit(p, 0, i) for i, p in enumerate(pointers[:12])):
            return False
        first = 12
        for depth in (1, 2, 3):
            if not visit(pointers[11 + depth], depth, first):
                return False
            first += per ** depth
        return True

    def read(self, inode: Inode, extents: list, offset: int = 0, length: int | None = None) -> bytes:
        return b"".join(self.stream(inode, extents, offset, length))

    def stream(self, inode: Inode, extents: list, offset: int = 0, length: int | None = None):
        """Yield file content in pieces of at most 4 MiB; holes come back as zeros."""
        bs, step = self.sb.block_size, 4 * 1024 * 1024
        end = inode.size if length is None else min(inode.size, offset + length)
        for first, disk, count in [*extents, (1 << 60, 0, 0)]:
            start, stop = first * bs, (first + count) * bs
            while offset < min(start, end):
                size = min(step, min(start, end) - offset)
                yield b"\0" * size
                offset += size
            while offset < min(stop, end):
                size = min(step, min(stop, end) - offset)
                data = self.view.pread(self.base + disk * bs + offset - start, size) if disk else b"\0" * size
                yield data.ljust(size, b"\0")
                offset += size
            if offset >= end:
                return


def parse_dir_block(block: bytes) -> list[tuple[int, int, bytes]] | None:
    """[(inode, type, name)] if the block is a well-formed directory block, else None."""
    at, size, found = 0, len(block), []
    while at < size:
        if at + 8 > size:
            return None
        inode, rec_len, name_len, kind = struct.unpack_from("<IHBB", block, at)
        if rec_len < 8 or rec_len & 3 or at + rec_len > size or name_len + 8 > rec_len:
            if not (inode == 0 and kind == 0xDE and rec_len == 12):
                return None
        if inode:
            name = block[at + 8:at + 8 + name_len]
            if not name_len or kind > 7 or b"/" in name or b"\0" in name:
                return None
            found.append((inode, kind, name))
        at += rec_len
    return found
