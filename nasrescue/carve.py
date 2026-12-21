"""Recover Office files that lost their name, using only their own content.

Works for files stored in one piece, which is normal for spreadsheets on ext4.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
from datetime import datetime, timezone

MB = 1024 * 1024
LIMIT = 64 * MB


def carve(view, position: int, kind: str) -> dict | None:
    """Return {size, extension, modified, status, reason} for content starting at `position`."""
    if kind in ("xlsx", "zip"):
        return _zip(view, position)
    if kind == "ole":
        return _ole(view, position)
    return None


def _zip(view, position: int) -> dict | None:
    size = _zip_size(view, position)
    if not size:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(view.pread(position, size))) as archive:
            if archive.testzip():
                return None
            names = set(archive.namelist())
            extension = next((e for part, e in (("xl/", "xlsx"), ("word/", "docx"), ("ppt/", "pptx"))
                              if any(n.startswith(part) for n in names)), "zip")
            if "xl/vbaProject.bin" in names:
                extension = "xlsm"
            details, modified = _workbook_details(archive, names)
    except Exception:  # noqa: BLE001 - not a complete file, so there is nothing to recover
        return None
    return {"size": size, "extension": extension, "modified": modified, "status": "GOOD",
            "reason": "name lost; content opened and every checksum matched" + details}


def _zip_size(view, position: int) -> int:
    """The end record of a zip file states where it must be, which rules out false matches."""
    read, step, tail = 0, 256 * 1024, b""
    while read < LIMIT:
        data = view.pread(position + read, step)
        if not data:
            return 0
        window, origin = tail + data, read - len(tail)
        at = window.find(b"PK\x05\x06")
        while at >= 0 and at + 22 <= len(window):
            length, start, comment = struct.unpack_from("<IIH", window, at + 12)
            if start + length == origin + at:
                return origin + at + 22 + comment
            at = window.find(b"PK\x05\x06", at + 1)
        tail, read, step = window[-21:], read + len(data), min(step * 2, 8 * MB)
    return 0


def _workbook_details(archive: zipfile.ZipFile, names: set[str]) -> tuple[str, int]:
    modified, details = 0, ""
    if "docProps/core.xml" in names:
        match = re.search(rb"<dcterms:modified[^>]*>([0-9T:-]{19})", archive.read("docProps/core.xml"))
        if match:
            try:
                modified = int(datetime.fromisoformat(match[1].decode()).replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                modified = 0
    if "xl/workbook.xml" in names:
        text = archive.read("xl/workbook.xml").decode("utf-8", "replace")
        sheets = re.findall(r"<sheet\b[^>]*?\bname=[\"']([^\"']+)", text)
        if sheets:
            details = "; sheets: " + ", ".join(sheets[:8])
    return details, modified


def _ole(view, position: int) -> dict | None:
    """Old .xls/.doc files: the allocation table at the start tells how long the file is."""
    head = view.pread(position, 512)
    if len(head) < 512:
        return None
    shift, = struct.unpack_from("<H", head, 30)
    tables, = struct.unpack_from("<I", head, 44)
    if shift not in (9, 12) or not 0 < tables <= 109:
        return None
    sector = 1 << shift
    used = 0
    for i in range(tables):
        where, = struct.unpack_from("<I", head, 76 + 4 * i)
        raw = view.pread(position + (where + 1) * sector, sector)
        if len(raw) < sector or (where + 1) * sector > LIMIT:
            return None
        for j, value in enumerate(struct.unpack(f"<{sector // 4}I", raw)):
            if value != 0xFFFFFFFF:
                used = i * (sector // 4) + j + 1
    size = (used + 1) * sector
    if not used or size > LIMIT:
        return None
    body = view.pread(position, size)
    if "Workbook".encode("utf-16-le") in body or "Book\0".encode("utf-16-le") in body:
        extension = "xls"
    elif "WordDocument".encode("utf-16-le") in body:
        extension = "doc"
    else:
        extension = "ole"
    return {"size": size, "extension": extension, "modified": 0, "status": "LIKELY",
            "reason": "name lost; structure is intact, open it to confirm"}


class CarvedFile:
    """Gives carved content the same reading interface as a file with a content map."""

    def __init__(self, view, position: int, size: int):
        self.view, self.position, self.size = view, position, size

    def stream(self, _node, _extents):
        for at in range(0, self.size, 4 * MB):
            yield self.view.pread(self.position + at, min(4 * MB, self.size - at))
