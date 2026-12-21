"""Tell old records from new ones after a re-format.

A re-initialized NAS reuses the same record (inode) numbers. An old file name can therefore point at a
record that now belongs to a new system file. Reporting that as recovered would hand over wrong data.
"""

from __future__ import annotations

from bisect import bisect_right

from .ext4 import Ext4, Inode

CLOCK_SLACK = 2  # seconds


class Generation:
    """Judges records of one file system reader."""

    def __init__(self, fs: Ext4, inodes: list[int]):
        self.fs = fs
        self.made = fs.sb.made
        self._folders: dict[int, tuple[int, frozenset[int]] | None] = {}
        # A file changed before the file system was made can only come from the one that was there earlier.
        self.reformatted = any(
            node and node.is_file and 0 < node.changed < self.made - CLOCK_SLACK for node in map(fs.inode, inodes))
        self._new: list[tuple[int, int]] = []
        self._index: tuple[list[int], list[int]] | None = None

    def _folder(self, number: int) -> tuple[int, frozenset[int]] | None:
        """(last change, positions of its blocks) from the folder's own record."""
        if number not in self._folders:
            node = self.fs.inode(number)
            extents = self.fs.extents(node) if node and node.is_dir else None
            self._folders[number] = None if extents is None else (node.changed, frozenset(
                self.fs.base + (disk + i) * self.fs.sb.block_size for _, disk, count in extents if disk for i in range(count)))
        return self._folders[number]

    def is_new(self, node: Inode) -> bool:
        return self.reformatted and node.changed >= self.made - CLOCK_SLACK

    def belongs(self, node: Inode, folder: int | None, position: int) -> bool:
        """Can the name at `position`, inside `folder`, really refer to this record?"""
        known = self._folder(folder) if folder else None
        if known and position in known[1]:
            # Creating or moving a file into a folder updates the folder, so the file cannot be younger.
            return not node.created or node.created <= known[0] + CLOCK_SLACK
        return not self.is_new(node)

    def note_new(self, extents: list[tuple[int, int, int]]) -> None:
        self._new.extend((disk, disk + count) for _, disk, count in extents if disk)

    def _new_spans(self) -> tuple[list[int], list[int]]:
        if self._index is None:
            spans, reach = sorted(self._new), []
            for _, stop in spans:
                reach.append(max(stop, reach[-1] if reach else 0))
            self._index = [start for start, _ in spans], reach
        return self._index

    def overwritten(self, extents: list[tuple[int, int, int]]) -> bool:
        """Does a new file now occupy part of this old file's space?"""
        if not self._new:
            return False
        starts, reach = self._new_spans()
        for _, disk, count in extents:
            at = bisect_right(starts, disk + count - 1) - 1
            if disk and at >= 0 and reach[at] > disk:
                return True
        return False
