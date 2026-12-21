"""Turn the traces found by the sweep into a list of files with a verdict for each."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

from .carve import CarvedFile, carve
from .ext4 import Ext4, Inode, Super, parse_super
from .generation import Generation
from .filetypes import KEYWORDS, KIND_NAMES, NOT_STOCK, STOCK_EXTENSIONS, judge

ROOT = 2
SYSTEM_DIRS = ("@", ".")
ORDER = {"GOOD": 0, "LIKELY": 1, "FOUND": 2, "DAMAGED": 3, "NAME ONLY": 4}
USABLE = ("GOOD", "LIKELY", "FOUND")


@dataclass
class FileSystem:
    sb: Super
    base: int
    copies: list[int]

    @property
    def has_backups(self) -> bool:
        return any(self.copies)


@dataclass(slots=True)
class Found:
    path: str
    name: str
    extension: str
    inode: int
    status: str
    reason: str
    size: int = 0
    modified: int = 0
    is_stock: bool = False
    is_named: bool = False  # the name or folder contains a stock word
    fs: Ext4 | None = None
    node: Inode | None = None
    extents: list | None = None


def file_systems(db: sqlite3.Connection) -> list[FileSystem]:
    """File systems by superblock copies, the one with the most surviving copies first."""
    groups: dict[tuple, list[tuple[Super, int]]] = defaultdict(list)
    for position, raw in db.execute("SELECT position, raw FROM supers ORDER BY position"):
        sb = parse_super(raw)
        base = sb.base_for(position)
        if base >= 0:
            groups[(sb.uuid, base)].append((sb, position))
    # The ext4 journal holds stray copies of the main label. They sit inside the volume they describe
    # and point to a wrong start, so drop them.
    groups = {key: copies for key, copies in groups.items()
              if any(sb.group for sb, _ in copies) or not _inside_itself(key, copies[0][0], groups)}
    found = [
        FileSystem(max(copies, key=lambda c: c[0].written)[0], key[1], [sb.group for sb, _ in copies])
        for key, copies in groups.items()
    ]
    return sorted(found, key=lambda f: len(f.copies), reverse=True)


def _inside_itself(key: tuple[str, int], sb: Super, groups: dict) -> bool:
    length = sb.blocks * sb.block_size
    return any(uuid == key[0] and base < key[1] < base + length for uuid, base in groups)


class Tree:
    """Folder names and paths rebuilt from directory blocks alone."""

    def __init__(self, db: sqlite3.Connection, filesystems: list[Ext4]):
        self.db = db
        self.parents: dict[int, set[int]] = defaultdict(set)
        self.owner: dict[int, int] = {}
        self.listed: set[int] = set()
        for position, own, parent in db.execute("SELECT position, self, parent FROM dirs"):
            if own:
                self.owner[position] = own
                self.parents[own].add(parent)
                self.listed.add(own)
        self._claim_by_map(filesystems)
        self._claim_by_children()
        self.names: dict[int, tuple[str, int]] = {}
        self._name_folders()

    def _claim_by_map(self, filesystems: list[Ext4]) -> None:
        """Large folders span several blocks; the folder's own record says which ones."""
        loose = {p for p, in self.db.execute("SELECT position FROM dirs WHERE self IS NULL")}
        if not loose:
            return
        folders = set(self.parents) | {i for i, in self.db.execute("SELECT DISTINCT inode FROM entries WHERE kind=2")}
        for number in sorted(folders):  # in disk order, so the disk does not have to jump around
            for fs in filesystems:
                node = fs.inode(number)
                extents = fs.extents(node) if node and node.is_dir else None
                for _, disk, count in extents or []:
                    for i in range(count):
                        position = fs.base + (disk + i) * fs.sb.block_size
                        if position in loose:
                            self.owner[position] = number

    def _claim_by_children(self) -> None:
        """Otherwise, sub-folders know their parent, so they can identify a loose block."""
        votes: dict[int, Counter] = defaultdict(Counter)
        rows = self.db.execute(
            "SELECT e.dir_position, e.inode FROM entries e JOIN dirs d ON d.position=e.dir_position "
            "WHERE d.self IS NULL AND e.kind=2")
        for position, child in rows:
            if position not in self.owner:
                votes[position].update(self.parents.get(child, ()))
        for position, count in votes.items():
            if count:
                self.owner[position] = count.most_common(1)[0][0]

    def _name_folders(self) -> None:
        for position, child, name in self.db.execute("SELECT dir_position, inode, name FROM entries WHERE kind=2"):
            parent = self.owner.get(position)
            if parent is None or child == parent:
                continue
            agrees = parent in self.parents.get(child, ())
            if agrees or child not in self.names:
                self.names[child] = (name.decode("utf-8", "replace"), parent)

    def folder(self, number: int | None) -> str:
        if number is None:
            return "(unknown folder)"
        parts, seen = [], set()
        while number != ROOT:
            if number in seen or len(parts) > 60:
                parts.append("(loop)")
                break
            seen.add(number)
            if number not in self.names:
                parts.append(f"(folder {number})")
                above = [p for p in self.parents.get(number, ()) if p == ROOT or p not in self.listed]
                if not above:  # a parent whose listing omits this folder is a newer folder with a reused number
                    break
                number = min(above)
                continue
            name, number = self.names[number]
            parts.append(name)
        return "/".join(reversed(parts))


def build(db: sqlite3.Connection, view, keywords: tuple[str, ...] = (), say=print) -> dict:
    """Return the catalog: file systems, files (best first) and nameless content."""
    systems = file_systems(db)
    readers = _readers(view, systems)
    tree = Tree(db, readers)
    words = tuple(w.lower() for w in (*KEYWORDS, *keywords))
    rows = [
        (inode, tree.owner.get(position), name.decode("utf-8", "replace"), position)
        for position, inode, name in db.execute("SELECT dir_position, inode, name FROM entries WHERE kind=1 ORDER BY inode")
    ]
    say(f"Checking {len(rows):,} file names against their records on disk")
    generations = [Generation(fs, [row[0] for row in rows]) for fs in readers]
    _note_new_files(generations, rows, tree)
    best: dict[tuple[str, int], Found] = {}  # the journal holds extra copies of folders, so names repeat
    for inode, owner, name, position in rows:
        folder = tree.folder(owner)
        path = f"{folder}/{name}" if folder else name
        known = best.get((path, inode))
        if known and known.status in USABLE:
            continue
        found = _look_up(generations, (inode, owner, position), path, name, words)
        if not known or ORDER[found.status] < ORDER[known.status]:
            best[(path, inode)] = found
    files, claimed = list(best.values()), set()
    for found in files:
        if found.extents and found.status != "DAMAGED":
            first = next((disk for logical, disk, _ in found.extents if logical == 0 and disk), 0)
            if first:
                claimed.add(found.fs.base + first * found.fs.sb.block_size)
    nameless = Counter()
    loose = [(p, k) for p, k in db.execute("SELECT position, kind FROM heads ORDER BY position") if p not in claimed]
    if loose:
        say(f"Checking {len(loose):,} pieces of content that have no name")
    for position, kind in loose:
        nameless[KIND_NAMES[kind]] += 1
        found = _carved(view, position, kind)
        if found:
            files.append(found)
    files.sort(key=lambda f: (not f.is_stock, f.path.startswith(SYSTEM_DIRS), ORDER[f.status], not f.is_named, -f.modified, f.path))
    return {"systems": systems, "files": files, "nameless": nameless}


def _carved(view, position: int, kind: str) -> Found | None:
    result = carve(view, position, kind)
    if not result:
        return None
    extension = result["extension"]
    name = f"{extension}-{position:014d}.{extension}"
    return Found(f"(name lost)/{name}", name, extension, 0, result["status"], result["reason"], result["size"],
                 result["modified"], extension in STOCK_EXTENSIONS, False, CarvedFile(view, position, result["size"]), None, [])


def _readers(view, systems: list[FileSystem]) -> list[Ext4]:
    """One reader per distinct geometry. Older file systems first, so old records win."""
    readers, seen = [], set()
    for system in sorted(systems, key=lambda s: s.sb.made):
        reader = Ext4(view, system.base, system.sb, system.copies)
        shape = (system.base, system.sb.inode_size, system.sb.inodes_per_group, tuple(reader.tables))
        if shape not in seen and any(reader.tables):
            seen.add(shape)
            readers.append(reader)
    return readers


def _note_new_files(generations: list[Generation], rows: list[tuple], tree: Tree) -> None:
    """Remember the space taken by files and folders made after the re-format."""
    folders = set(tree.owner.values())
    for generation in generations:
        if not generation.reformatted:
            continue
        for number in {row[0] for row in rows} | folders:
            node = generation.fs.inode(number)
            if node and generation.is_new(node) and (node.is_file or node.is_dir):
                generation.note_new(generation.fs.extents(node) or [])


def _look_up(generations: list[Generation], where: tuple, path: str, name: str, words: tuple) -> Found:
    inode, owner, position = where
    extension = name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""
    lowered = path.lower()
    named = any(word in lowered for word in words)
    is_stock = name.lower() not in NOT_STOCK and (named or extension in STOCK_EXTENSIONS)
    result = Found(path, name, extension, inode, "NAME ONLY", "the record that locates the content was erased",
                   is_stock=is_stock, is_named=named)
    for generation in generations:
        fs = generation.fs
        node = fs.inode(inode)
        if not node or not node.is_file or node.deleted and not node.links:
            continue
        if not generation.belongs(node, owner, position):
            result.reason = "the record that locates the content was reused by a newer file"
            continue
        extents = fs.extents(node)
        candidate = Found(path, name, extension, inode, "DAMAGED", "the content map is broken", node.size,
                          node.modified, is_stock, named, fs, node, extents)
        if extents is not None and not generation.is_new(node) and generation.overwritten(extents):
            candidate.reason = "a newer file was written over part of the content"
        elif extents is not None:
            candidate.status, candidate.reason = _verdict(candidate)
        if ORDER[candidate.status] < ORDER[result.status]:
            result = candidate
        if result.status in USABLE:
            break
    return result


def _verdict(file: Found) -> tuple[str, str]:
    if file.size == 0:
        return "FOUND", "empty file"
    if file.size > file.fs.sb.blocks * file.fs.sb.block_size:
        return "DAMAGED", "the recorded size is impossible"
    if not file.is_stock:
        return "FOUND", "content map found; not tested"
    return judge(file.extension, file.size, lambda at, n: file.fs.read(file.node, file.extents, at, n))
