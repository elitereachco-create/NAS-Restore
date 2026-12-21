"""Read the whole array once and note every trace of the old file system in a small database."""

from __future__ import annotations

import sqlite3
import struct
import time
from pathlib import Path

from .ext4 import parse_dir_block, parse_super
from .filetypes import MAGICS, kind_of

UNIT = 4096
CHUNK = 8 * 1024 * 1024
SAVE_EVERY = 1024 ** 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS info(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS supers(position INTEGER PRIMARY KEY, raw BLOB);
CREATE TABLE IF NOT EXISTS dirs(position INTEGER PRIMARY KEY, self INTEGER, parent INTEGER);
CREATE TABLE IF NOT EXISTS entries(dir_position INTEGER, inode INTEGER, kind INTEGER, name BLOB,
    PRIMARY KEY(dir_position, inode, name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS heads(position INTEGER PRIMARY KEY, kind TEXT);
"""


def open_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def get_info(db: sqlite3.Connection, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM info WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_info(db: sqlite3.Connection, **values) -> None:
    db.executemany("INSERT OR REPLACE INTO info VALUES(?,?)", [(k, str(v)) for k, v in values.items()])


def fingerprint(view) -> str:
    """Tells one array from another so a resumed scan never mixes two different sets of disks."""
    import hashlib

    digest = hashlib.sha256(str(view.size).encode())
    for part in range(16):
        digest.update(view.pread(view.size // 16 * part // UNIT * UNIT, 65536))
    return digest.hexdigest()


def find_block_size(view, starts: list[int]) -> int:
    """Block size of the file system, or 0 if no label is found near the likely volume starts.

    QNAP models with Intel or AMD processors use 4 KB blocks. Some ARM models use 32 KB.
    """
    for start in starts:
        data = view.pread(start // UNIT * UNIT, 16 * CHUNK)
        at = data.find(b"\x53\xef")
        while at >= 0:
            if at >= 56 and (at - 56) % 1024 == 0:
                sb = parse_super(data[at - 56:at + 968])
                if sb and sb.block_size >= UNIT:
                    return sb.block_size
            at = data.find(b"\x53\xef", at + 1)
    return 0


def _dir_entries(data: bytes, at: int, sizes: tuple[int, ...]):
    for size in sizes:
        block = data[at:at + size]
        entries = parse_dir_block(block) if len(block) == size else None
        if entries:
            return entries
    return None


def _plausible_dir(word: int, block_size: int) -> bool:
    rec_len, name_len, kind = word & 0xFFFF, word >> 16 & 0xFF, word >> 24
    return 1 <= kind <= 7 and name_len > 0 and not rec_len & 3 and name_len + 8 <= rec_len <= block_size


def _examine(data: bytes, start: int, sizes: tuple[int, ...], limit: int):
    """Yield ('super'|'dir'|'head', position, payload) for one chunk.

    `data` may run past `limit` so that large directory blocks at the edge are complete.
    """
    usable = len(data) // UNIT * UNIT
    words = memoryview(data)[:usable].cast("I")
    first, second = words[0::1024].tolist(), words[1::1024].tolist()
    magic_a, magic_b = words[14::1024].tolist(), words[270::1024].tolist()
    for i in range(min(len(first), -(-limit // UNIT))):
        a, b = first[i], second[i]
        if magic_a[i] & 0xFFFF == 0xEF53 or magic_b[i] & 0xFFFF == 0xEF53:
            for at in (i * UNIT, i * UNIT + 1024):
                raw = data[at:at + 1024]
                if parse_super(raw):
                    yield "super", start + at, raw
        if not a and not b:
            continue
        if a in MAGICS:
            kind = kind_of(data[i * UNIT:(i + 1) * UNIT])
            if kind:
                yield "head", start + i * UNIT, kind
        if _plausible_dir(b, sizes[-1]):
            entries = _dir_entries(data, i * UNIT, sizes)
            if entries:
                yield "dir", start + i * UNIT, entries


def _store(db: sqlite3.Connection, found) -> None:
    for what, position, payload in found:
        if what == "super":
            db.execute("INSERT OR REPLACE INTO supers VALUES(?,?)", (position, payload))
        elif what == "head":
            db.execute("INSERT OR REPLACE INTO heads VALUES(?,?)", (position, payload))
        else:
            own = parent = None
            if len(payload) >= 2 and payload[0][2] == b"." and payload[1][2] == b"..":
                own, parent, payload = payload[0][0], payload[1][0], payload[2:]
            db.execute("INSERT OR REPLACE INTO dirs VALUES(?,?,?)", (position, own, parent))
            db.executemany("INSERT OR IGNORE INTO entries VALUES(?,?,?,?)", [(position, *e) for e in payload])


def sweep(view, db: sqlite3.Connection, say=print, stop_at: int | None = None, starts: tuple[int, ...] = ()) -> None:
    """Scan the view. Safe to interrupt: running it again continues where it stopped."""
    mark = fingerprint(view)
    known = get_info(db, "fingerprint")
    if known and known != mark:
        raise ValueError("This output folder belongs to a scan of different disks. Choose a new --out folder.")
    block_size = int(get_info(db, "block_size", "0")) or find_block_size(view, [0, *starts])
    say(f"File system block size: {block_size // 1024} KB" if block_size else "Block size unknown; trying all common sizes")
    sizes = (block_size,) if block_size else (4096, 8192, 16384, 32768, 65536)
    set_info(db, fingerprint=mark, block_size=block_size, size=view.size)
    db.commit()
    end = min(view.size, stop_at or view.size)
    position = int(get_info(db, "position", "0"))
    if position:
        say(f"Continuing at {position / 1e9:.1f} GB of {end / 1e9:.1f} GB")
    began, began_at, saved, spoke = time.monotonic(), position, position, 0.0
    extra = sizes[-1] - UNIT
    while position < end:
        length = min(CHUNK, end - position)
        data = view.pread(position, length + extra)
        if not data:
            break
        _store(db, _examine(data, position, sizes, length))
        position += length
        if position - saved >= SAVE_EVERY or position >= end:
            set_info(db, position=position)
            db.commit()
            saved = position
        now = time.monotonic()
        if now - spoke > 15 or position >= end:
            speed = (position - began_at) / max(now - began, 1e-6)
            left = (end - position) / max(speed, 1)
            say(f"Scanned {position / 1e9:.1f} of {end / 1e9:.1f} GB ({position * 100 // end}%), "
                f"{speed / 1e6:.0f} MB/s, about {left / 3600:.1f} h left")
            spoke = now
