"""Copy chosen files out of the scan result into a normal folder on this computer."""

from __future__ import annotations

import errno
import os
import re
import sys
from fnmatch import fnmatch
from pathlib import Path

from .blockio import SourceError

MAX_PART = 120

RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10))}


def safe_part(name: str) -> str:
    """Make one path part legal on Windows and unable to climb out of the target folder."""
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ")
    stem, dot, suffix = clean.rpartition(".")
    if dot and len(suffix) <= 10:
        clean = f"{stem[:MAX_PART - len(suffix) - 1].rstrip()}.{suffix}"
    clean = clean[:MAX_PART].rstrip(". ") or "_"
    return f"_{clean}" if clean.split(".")[0].upper() in RESERVED else clean


def long_path(path: Path) -> Path:
    """Windows refuses paths over 260 characters unless they carry this prefix."""
    full = path.absolute()
    return Path(f"\\\\?\\{full}") if sys.platform == "win32" and not str(full).startswith("\\\\") else full


def choose(files: list, pattern: str, statuses: set[str]) -> list:
    pattern = pattern.lower()
    return [
        f for f in files
        if f.extents is not None and f.status in statuses
        and (fnmatch(f.name.lower(), pattern) or fnmatch(f.path.lower(), pattern))
    ]


def pull(files: list, target: Path, say=print) -> tuple[int, int]:
    """Save the files; returns (saved, failed). One failure does not stop the rest."""
    saved = failed = 0
    for f in files:
        out = long_path(target).joinpath(*(safe_part(p) for p in f.path.split("/")))
        try:
            out = _save(f, out)
        except (OSError, SourceError) as err:
            if isinstance(err, OSError) and err.errno == errno.ENOSPC:
                raise SourceError(f"The target drive is full. {saved:,} files were saved.") from err
            say(f"FAILED    {f.path}: {err}")
            failed += 1
            continue
        say(f"{f.status:9} {f.size:>14,}  {out}")
        saved += 1
    return saved, failed


def _save(f, out: Path) -> Path:
    """Write under a temporary name first, so a half-written file never looks like the real one."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out = _free_name(out)
    partial = out.with_name(out.name + ".part")
    try:
        with open(partial, "wb") as fh:
            for part in f.fs.stream(f.node, f.extents):
                fh.write(part)
        os.replace(partial, out)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if 0 < f.modified < 1 << 32:
        os.utime(out, (f.modified, f.modified))
    return out


def _free_name(path: Path) -> Path:
    candidate, number = path, 1
    while candidate.exists():
        number += 1
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
    return candidate
