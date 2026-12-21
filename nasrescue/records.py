"""Find files whose name is gone but whose file record survived.

A re-initialized volume overwrites the start of the old one first. That is where folder listings live, so names
can be lost while the records (size, date, location of the content) and the content itself are still there.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator

from .carve import CarvedFile
from .catalog import ORDER, USABLE, Found
from .ext4 import Ext4, Inode
from .filetypes import STOCK_EXTENSIONS, judge, kind_of

STEP = 65536
FIRST_FREE = 11  # lower record numbers belong to the file system itself
EXTENSIONS = {"xlsx": "xlsx", "zip": "zip", "ole": "xls", "jet": "accdb", "mdf": "mdf", "sqlbak": "bak",
              "sqlite": "sqlite", "pdf": "pdf", "rar": "rar", "7z": "7z"}


def _is_table(head: bytes) -> bool:
    """Rows with the same number of separators, such as CSV exports."""
    lines = [line for line in head.replace(b"\r", b"").split(b"\n")[:-1] if line][:5]
    return len(lines) >= 3 and any(len({line.count(mark) for line in lines}) == 1 and lines[0].count(mark) for mark in b",;\t|")


def _extension(head: bytes) -> str | None:
    kind = kind_of(head.ljust(64, b"\0"))
    if kind:
        return EXTENSIONS[kind]
    if not head.strip(b"\0") or judge("txt", len(head), lambda at, n: head[at:at + n])[0] != "GOOD":
        return None
    return "csv" if _is_table(head) else "txt"


def _numbers(fs: Ext4, is_new) -> Iterator[int]:
    """Record numbers of regular files in every table piece that still belongs to the old volume."""
    size = fs.sb.inode_size
    for group, table in enumerate(fs.tables):
        start = fs.base + table * fs.sb.block_size
        for inner in range(0, fs.sb.inodes_per_group * size if table else 0, STEP):
            if is_new(start + inner, STEP):
                continue
            raw = fs.view.pread(start + inner, min(STEP, fs.sb.inodes_per_group * size - inner))
            if not raw.strip(b"\0"):
                continue
            for at in range(0, len(raw) - size + 1, size):
                if struct.unpack_from("<H", raw, at)[0] & 0xF000 == 0x8000:
                    yield group * fs.sb.inodes_per_group + (inner + at) // size + 1


def _file(fs: Ext4, number: int, node: Inode) -> Found | None:
    try:
        extents = fs.extents(node)
    except struct.error:
        return None
    if not extents:
        return None

    def read(offset: int, length: int) -> bytes:
        return fs.read(node, extents, offset, length)

    extension = _extension(read(0, min(node.size, 4096)))
    if not extension:
        return None
    status, reason = judge(extension, node.size, read)
    name = f"record-{number}.{extension}"
    return Found(f"(name lost)/{name}", name, extension, number, status, reason, node.size, node.modified,
                 extension in STOCK_EXTENSIONS and extension != "txt", False, fs, node, extents)


def add_nameless(found: dict, readers: list[Ext4], is_new=lambda _at, _length: False, say=print) -> dict:
    """Add files that have a record but no name to a catalog. `is_new` tells which places the new volume took."""
    named = {f.inode for f in found["files"] if f.inode and f.status in USABLE}
    extra: dict[int, Found] = {}
    for fs in readers:
        for number in _numbers(fs, is_new):
            node = fs.inode(number) if number >= FIRST_FREE and number not in named and number not in extra else None
            if node and node.size and node.links and not node.deleted:
                file = _file(fs, number, node)
                if file:
                    extra[number] = file
    if extra:
        say(f"Found {len(extra):,} files that have a record but no name")
    starts = {f.fs.base + f.extents[0][1] * f.fs.sb.block_size: f for f in extra.values() if f.status in USABLE}
    kept = []
    for file in found["files"]:
        twin = starts.get(file.fs.position) if isinstance(file.fs, CarvedFile) else None
        if twin and ORDER[file.status] <= ORDER[twin.status]:
            twin.reason = file.reason  # the content search also knows the sheet names
        if not twin:
            kept.append(file)
    return {**found, "files": kept + list(extra.values())}
