"""Read-only access to disks and disk images.

Nothing in this module can write: sources are only ever opened with mode "rb".
Every view offers `.size` and `.pread(offset, length)`.
"""

from __future__ import annotations

import os
import re
import stat
import struct
import sys

GIVE_UP_AFTER = 16 * 1024 * 1024  # this much unreadable in a row means the disk is failing or was unplugged
SECTOR = 4096  # raw devices need aligned reads; 4096 suits 512e and 4Kn disks


class SourceError(Exception):
    """A source disk or image cannot be used."""


class DiskFailing(SourceError):
    """The disk stopped answering. Going on would only fill the result with zeros."""


def real_path(name: str) -> str:
    """On Windows, `disk1` stands for \\\\.\\PhysicalDrive1, which shells tend to mangle."""
    match = re.fullmatch(r"disk(\d+)", name, re.IGNORECASE)
    return rf"\\.\PhysicalDrive{match[1]}" if match and sys.platform == "win32" else name


def is_device_path(path: str) -> bool:
    normal = path.replace("/", "\\").lower()
    return normal.startswith(("\\\\.\\", "\\\\?\\physicaldrive", "\\dev\\"))


def _windows_device_size(fd: int) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    IOCTL_DISK_GET_LENGTH_INFO = 0x7405C
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    length, returned = ctypes.c_longlong(0), wintypes.DWORD(0)
    ok = kernel32.DeviceIoControl(
        msvcrt.get_osfhandle(fd), IOCTL_DISK_GET_LENGTH_INFO, None, 0,
        ctypes.byref(length), ctypes.sizeof(length), ctypes.byref(returned), None,
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return length.value


def _mac_device_size(fd: int) -> int:
    import fcntl

    DKIOCGETBLOCKSIZE, DKIOCGETBLOCKCOUNT = 0x40046418, 0x40086419
    block = struct.unpack("I", fcntl.ioctl(fd, DKIOCGETBLOCKSIZE, b"\0" * 4))[0]
    count = struct.unpack("Q", fcntl.ioctl(fd, DKIOCGETBLOCKCOUNT, b"\0" * 8))[0]
    return block * count


class RawSource:
    """A physical disk or an image file, opened read-only."""

    def __init__(self, path: str):
        self.path = path = real_path(path)
        self.bad: list[tuple[int, int]] = []  # merged (offset, length) ranges, in the order they were met
        try:
            self._fh = open(path, "rb", buffering=0)
        except PermissionError as err:
            raise SourceError(
                f"No permission to read {path}. Run the terminal as Administrator (Windows) or use sudo."
            ) from err
        except OSError as err:
            raise SourceError(f"Cannot open {path}: {err}") from err
        self.size = self._find_size()
        if self.size <= 0:
            raise SourceError(f"{path} reports a size of zero")

    def _find_size(self) -> int:
        fd = self._fh.fileno()
        if is_device_path(self.path):
            if sys.platform == "win32":
                return _windows_device_size(fd)
            if sys.platform == "darwin" and not stat.S_ISREG(os.fstat(fd).st_mode):
                return _mac_device_size(fd)
        return self._fh.seek(0, os.SEEK_END)

    def read_exact(self, offset: int, length: int) -> bytes:
        """Aligned read that raises OSError when the disk cannot deliver the data."""
        self._fh.seek(offset)
        parts, left = [], length
        while left:
            part = self._fh.read(left)
            if not part:
                raise OSError(f"short read at {offset + length - left}")
            parts.append(part)
            left -= len(part)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def read_tolerant(self, offset: int, length: int) -> bytes:
        """Aligned read; unreadable sectors come back as zeros and are recorded in `bad`."""
        try:
            return self.read_exact(offset, length)
        except OSError:
            if length <= SECTOR:
                self._note_bad(offset, length)
                return b"\0" * length
        half = max(SECTOR, (length // 2) // SECTOR * SECTOR)
        return self.read_tolerant(offset, half) + self.read_tolerant(offset + half, length - half)

    def _note_bad(self, offset: int, length: int) -> None:
        if self.bad and self.bad[-1][0] + self.bad[-1][1] == offset:
            self.bad[-1] = (self.bad[-1][0], self.bad[-1][1] + length)
        elif not any(start <= offset < start + size for start, size in self.bad):
            self.bad.append((offset, length))
        if self.bad[-1][1] >= GIVE_UP_AFTER:
            raise DiskFailing(
                f"{self.path} stopped answering near {offset / 1e9:.2f} GB. Check the cable and power, then run the same "
                "command again. If it happens again, stop: the disk is failing and belongs in a recovery lab.")

    @property
    def bad_bytes(self) -> int:
        return sum(length for _, length in self.bad)

    def pread(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset >= self.size or length <= 0:
            return b""
        end = min(offset + length, self.size)
        start = offset // SECTOR * SECTOR
        stop = min(-(-end // SECTOR) * SECTOR, self.size)
        data = self.read_tolerant(start, stop - start)
        return data if (start, stop) == (offset, end) else data[offset - start:end - start]

    def close(self) -> None:
        self._fh.close()


class Slice:
    """Part of another view, such as one partition."""

    def __init__(self, source, offset: int, size: int):
        self.source, self.offset = source, offset
        self.size = max(0, min(size, source.size - offset))

    def pread(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset >= self.size:
            return b""
        return self.source.pread(self.offset + offset, min(length, self.size - offset))


def _xor(blocks: list[bytes]) -> bytes:
    value = 0
    for block in blocks:
        value ^= int.from_bytes(block, "little")
    return value.to_bytes(len(blocks[0]), "little")


class RaidView:
    """Virtual RAID array (Linux md layouts). `members` is in slot order, None = missing disk."""

    LAYOUTS = {0: "left-asymmetric", 1: "right-asymmetric", 2: "left-symmetric", 3: "right-symmetric"}

    def __init__(self, members: list, level: int, chunk: int, layout: int = 2, member_size: int | None = None):
        self.members, self.level, self.chunk, self.layout = members, level, chunk, layout
        self.n = len(members)
        present = [m for m in members if m is not None]
        if not present:
            raise SourceError("RAID has no readable disks")
        self.member_size = min([m.size for m in present] + ([member_size] if member_size else []))
        missing = self.n - len(present)
        if level in (0, 4, 5, 6, 10) and (not chunk or chunk % 4096):
            raise SourceError(f"RAID {level} needs a chunk size, got {chunk}")
        if level in (4, 5, 6, 10):
            self.member_size = self.member_size // chunk * chunk
        if level in (0, -1) and missing:
            raise SourceError(f"RAID level {level} cannot be read with a disk missing")
        if level in (4, 5, 6) and missing > 1:
            raise SourceError(f"RAID {level} with {missing} disks missing is not supported here; use UFS Explorer")
        if level in (5, 6) and layout not in self.LAYOUTS:
            raise SourceError(f"RAID {level} layout {layout} is not supported here; use UFS Explorer")
        self.size = self._array_size()

    def _array_size(self) -> int:
        if self.level == 1:
            return self.member_size
        if self.level == -1:
            return sum(m.size for m in self.members)
        if self.level == 0:
            if len({m.size // self.chunk for m in self.members}) != 1:
                raise SourceError("RAID 0 with unequal disks is not supported here; use UFS Explorer")
            return self.members[0].size // self.chunk * self.chunk * self.n
        if self.level in (4, 5):
            return self.member_size * (self.n - 1)
        if self.level == 6:
            return self.member_size * (self.n - 2)
        if self.level == 10:
            self.copies = self.layout & 0xFF
            if self.layout >> 8 != 1 or self.copies < 1:
                raise SourceError("Only 'near' RAID 10 layouts are supported here; use UFS Explorer")
            return self.member_size // self.chunk * self.n // self.copies * self.chunk
        raise SourceError(f"RAID level {self.level} is not supported here; use UFS Explorer")

    def _locate(self, number: int) -> tuple[int, int, int | None]:
        """Chunk number -> (disk slot, stripe, Q slot). Mirrors raid5_compute_sector in Linux."""
        n = self.n
        if self.level == 0:
            return number % n, number // n, None
        data = n - (2 if self.level == 6 else 1)
        stripe, d = divmod(number, data)
        if self.level == 4:
            return d, stripe, None
        p = stripe % n if self.layout & 1 else n - 1 - stripe % n
        if self.level == 5:
            if self.layout >= 2:
                return (p + 1 + d) % n, stripe, None
            return d + (d >= p), stripe, None
        q = (p + 1) % n
        if self.layout >= 2:
            return (p + 2 + d) % n, stripe, q
        if p == n - 1:
            return d + 1, stripe, q
        return d + (2 if d >= p else 0), stripe, q

    def _read_chunk(self, number: int, inner: int, length: int) -> bytes:
        if self.level == 10:
            first = number * self.copies
            for copy in range(self.copies):
                stripe, slot = divmod(first + copy, self.n)
                if self.members[slot] is not None:
                    return self.members[slot].pread(stripe * self.chunk + inner, length)
            raise SourceError("Both copies of a RAID 10 chunk are missing")
        slot, stripe, q = self._locate(number)
        at = stripe * self.chunk + inner
        if self.members[slot] is not None:
            return self.members[slot].pread(at, length)
        # One disk is missing: rebuild its data from the other disks and the parity.
        return _xor([m.pread(at, length) for i, m in enumerate(self.members) if i not in (slot, q)])

    def pread(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset >= self.size or length <= 0:
            return b""
        length = min(length, self.size - offset)
        if self.level == 1:
            return next(m for m in self.members if m is not None).pread(offset, length)
        if self.level == -1:
            return self._read_linear(offset, length)
        parts = []
        while length:
            number, inner = divmod(offset, self.chunk)
            step = min(length, self.chunk - inner)
            parts.append(self._read_chunk(number, inner, step))
            offset, length = offset + step, length - step
        return b"".join(parts)

    def _read_linear(self, offset: int, length: int) -> bytes:
        parts = []
        for member in self.members:
            if length and offset < member.size:
                part = member.pread(offset, length)
                parts.append(part)
                offset, length = offset + len(part), length - len(part)
            offset -= member.size
        return b"".join(parts)
