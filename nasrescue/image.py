"""Copy a whole disk into an image file. The disk is read-only here; only the image is written."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from .blockio import RawSource, SourceError, is_device_path, real_path

STEP = 4 * 1024 * 1024
SAVE_EVERY = 1024 ** 3


def copy_disk(source_path: str, target: Path, say=print) -> dict:
    """Copy `source_path` to `target`. Running it again continues an interrupted copy."""
    if is_device_path(real_path(str(target))) or str(target).startswith("/dev/"):
        raise SourceError("The target must be a normal file, never a disk")
    if target.exists() and not target.is_file():
        raise SourceError(f"{target} is not a normal file")
    source = RawSource(source_path)
    try:
        return _copy_to(source, target, say)
    finally:
        source.close()


def _copy_to(source: RawSource, target: Path, say) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    notes = Notes(target.with_name(target.name + ".badmap.json"), source)
    done = 0
    if target.exists():
        done = notes.resume_point(target)
    free = shutil.disk_usage(target.parent).free
    if free < source.size - done:
        raise SourceError(f"Not enough space: need {(source.size - done) / 1e9:.0f} GB, {free / 1e9:.0f} GB free")
    if source.bad:
        _retry_bad(source, target, say)
    notes.save(done)
    digest = _hash_existing(target, done, say)
    _copy(source, target, done, digest, notes, say)
    return notes.save(source.size, digest.hexdigest())


class Notes:
    """The small file next to an image that records progress and unreadable spots."""

    def __init__(self, path: Path, source: RawSource):
        self.path, self.source, self.identity = path, source, _identity(source)

    def resume_point(self, target: Path) -> int:
        try:
            old = json.loads(self.path.read_text())
            same = old["identity"] == self.identity
        except (OSError, ValueError, KeyError):
            same = False
        if not same:
            raise SourceError(f"{target} already exists and is not an unfinished copy of this disk. Choose another name.")
        done = min(old["copied"], target.stat().st_size)
        done = done if done == self.source.size else done // STEP * STEP
        self.source.bad = [(start, length) for start, length in old["bad"] if start < done]
        return done

    def save(self, copied: int, sha256: str = "") -> dict:
        result = {
            "source": self.source.path, "size": self.source.size, "identity": self.identity, "copied": copied,
            "finished": bool(sha256), "sha256": sha256, "bad": self.source.bad, "bad_bytes": self.source.bad_bytes,
        }
        fresh = self.path.with_name(self.path.name + ".new")
        fresh.write_text(json.dumps(result, indent=1))
        os.replace(fresh, self.path)
        return result


def _identity(source: RawSource) -> str:
    sample = hashlib.sha256(str(source.size).encode())
    sample.update(source.pread(0, 1024 * 1024))
    sample.update(source.pread(max(0, source.size - 1024 * 1024), 1024 * 1024))
    source.bad = []
    return sample.hexdigest()


def _retry_bad(source: RawSource, target: Path, say) -> None:
    """Earlier read errors may have been a loose cable, so try those spots again."""
    earlier, source.bad = source.bad, []
    say(f"Trying {sum(n for _, n in earlier):,} unreadable bytes again")
    with open(target, "r+b") as out:
        for start, length in earlier:
            for at in range(start, start + length, STEP):
                out.seek(at)
                out.write(source.pread(at, min(STEP, start + length - at)))
        out.flush()
        os.fsync(out.fileno())


def _hash_existing(target: Path, done: int, say):
    digest = hashlib.sha256()
    if done:
        say(f"Continuing: re-reading the {done / 1e9:.1f} GB already copied")
        with open(target, "rb") as fh:
            left = done
            while left:
                part = fh.read(min(STEP, left))
                digest.update(part)
                left -= len(part)
    return digest


def _copy(source: RawSource, target: Path, position: int, digest, notes: Notes, say) -> None:
    began, began_at, spoke, saved = time.monotonic(), position, 0.0, position
    with open(target, "r+b" if target.exists() else "xb") as out:
        out.seek(position)
        out.truncate()
        while position < source.size:
            bad_before = source.bad_bytes
            data = source.pread(position, min(STEP, source.size - position))
            out.write(data)
            digest.update(data)
            position += len(data)
            if source.bad_bytes > bad_before:
                say(f"WARNING: unreadable spot near {position / 1e9:.2f} GB ({source.bad_bytes:,} bytes so far)")
            if position - saved >= SAVE_EVERY or source.bad_bytes > bad_before or position >= source.size:
                out.flush()
                os.fsync(out.fileno())  # only record progress that is really on the disk
                notes.save(position)
                saved = position
            now = time.monotonic()
            if now - spoke > 15 or position >= source.size:
                speed = (position - began_at) / max(now - began, 1e-6)
                left = (source.size - position) / max(speed, 1) / 3600
                say(f"Copied {position / 1e9:.1f} of {source.size / 1e9:.1f} GB, {speed / 1e6:.0f} MB/s, about {left:.1f} h left")
                spoke = now
