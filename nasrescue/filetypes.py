"""File signatures and the checks that tell whether a found file is really intact."""

from __future__ import annotations

import io
import struct
import zipfile

# First four bytes of a file (little-endian number) -> kind.
MAGICS = {
    0x04034B50: "zip", 0xE011CFD0: "ole", 0x00000100: "jet", 0x00000F01: "mdf", 0x45504154: "sqlbak",
    0x694C5153: "sqlite", 0x46445025: "pdf", 0x21726152: "rar", 0xAFBC7A37: "7z",
}
KIND_NAMES = {
    "xlsx": "Excel workbook", "zip": "Zip or Office file", "ole": "Excel/Word 97-2003 file",
    "jet": "Access database", "mdf": "SQL Server database", "sqlbak": "SQL Server backup",
    "sqlite": "SQLite database", "pdf": "PDF", "rar": "RAR archive", "7z": "7-Zip archive",
}
EXTENSIONS = {
    "xlsx": "zip", "xlsm": "zip", "xlsb": "zip", "docx": "zip", "ods": "zip", "zip": "zip",
    "xls": "ole", "mdb": "jet", "accdb": "jet", "mdf": "mdf", "ndf": "mdf", "pdf": "pdf",
    "sqlite": "sqlite", "sqlite3": "sqlite", "rar": "rar", "7z": "7z",
}
# File types that commonly hold stock, inventory or ERP data.
STOCK_EXTENSIONS = {
    "xlsx", "xlsm", "xlsb", "xls", "csv", "ods", "mdb", "accdb", "mdf", "ndf", "ldf", "bak", "sql", "fdb", "gdb",
    "dbf", "db", "sqlite", "sqlite3", "ibd", "frm", "myd", "myi", "dmp",
}
NOT_STOCK = {"thumbs.db"}
KEYWORDS = (
    "stock", "inventory", "warehouse", "store", "material", "สต็อก", "สต๊อก", "สต๊อค", "สต็อค", "สตอก", "สินค้า",
    "คลัง", "คงเหลือ", "วัตถุดิบ", "เบิก", "ผลิต",
)
FULL_TEST_LIMIT = 64 * 1024 * 1024


def kind_of(head: bytes) -> str | None:
    if len(head) < 64:
        return None
    kind = MAGICS.get(struct.unpack_from("<I", head)[0])
    if kind == "zip":
        return "xlsx" if b"xl/" in head or b"[Content_Types].xml" in head and b"word/" not in head and b"ppt/" not in head else "zip"
    if kind == "ole":
        return kind if head[4:8] == b"\xa1\xb1\x1a\xe1" else None
    if kind == "jet":
        return kind if head[4:15] in (b"Standard Je", b"Standard AC") else None
    if kind == "mdf":
        # A SQL Server file starts with page 0 of its file, and that page is a file header page (type 15).
        return kind if struct.unpack_from("<IH", head, 32)[0] == 0 and 0 < struct.unpack_from("<H", head, 36)[0] < 1000 else None
    if kind == "sqlite":
        return kind if head.startswith(b"SQLite format 3\0") else None
    return kind


def judge(extension: str, size: int, read) -> tuple[str, str]:
    """Return (status, reason). `read(offset, length)` returns file content."""
    head = read(0, 4096)
    if not head.strip(b"\0"):
        return "DAMAGED", "content is empty (overwritten or never written)"
    expected, actual = EXTENSIONS.get(extension), kind_of(head.ljust(64, b"\0"))
    if extension == "bak" and actual == "sqlbak":
        return "LIKELY", "SQL Server backup header is intact; restore it to confirm"
    if expected is None:
        if extension in ("csv", "txt", "sql", "xml"):
            status, reason = _judge_text(read(0, min(size, FULL_TEST_LIMIT)))
            if status == "GOOD" and size > FULL_TEST_LIMIT:
                return "LIKELY", "the first 64 MB is readable text; too big for the full test"
            return status, reason
        return "FOUND", "located, but there is no automatic test for this type; open it to check"
    if expected == "zip":
        if actual == "ole" and extension.startswith("xls"):
            return "LIKELY", "password-protected workbook; open it to confirm"
        if actual not in ("zip", "xlsx"):
            return "DAMAGED", "content does not match the file type"
        return _judge_zip(size, read)
    if actual != expected:
        # Excel also saves "xls" files that are really HTML, CSV or xlsx inside.
        if extension == "xls" and actual in ("xlsx", "zip"):
            return _judge_zip(size, read)
        if extension == "xls" and _judge_text(head)[0] == "GOOD":
            return "LIKELY", "text or HTML saved with an .xls name"
        return "DAMAGED", "content does not match the file type"
    return "LIKELY", f"{KIND_NAMES[expected]} header is intact; open it to confirm"


CONTROL = bytes(b for b in range(32) if b not in (9, 10, 11, 12, 13, 26))


def _judge_text(body: bytes) -> tuple[str, str]:
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            text = body[:len(body) // 2 * 2].decode("utf-16")
        except UnicodeDecodeError:
            return "DAMAGED", "content is not text"
        if any(ord(c) < 32 and c not in "\t\n\r\f\v\x1a" for c in text):
            return "DAMAGED", "content is not text"
        return "GOOD", "readable text from start to end"
    odd = len(body) - len(body.translate(None, CONTROL))
    if odd == 0:
        return "GOOD", "readable text from start to end"
    if odd <= len(body) // 1000:
        return "LIKELY", "mostly readable text"
    return "DAMAGED", "content is not text"


def _judge_zip(size: int, read) -> tuple[str, str]:
    if size > FULL_TEST_LIMIT:
        tail = read(max(0, size - 65557), 65557)
        found = b"PK\x05\x06" in tail
        return ("LIKELY", "start and end are intact; too big for the full test") if found else ("DAMAGED", "end of file is missing")
    try:
        with zipfile.ZipFile(io.BytesIO(read(0, size))) as archive:
            broken = archive.testzip()
    except Exception as err:  # noqa: BLE001 - any failure to parse means the file is damaged
        return "DAMAGED", f"does not open: {err}"
    return ("DAMAGED", f"broken part: {broken}") if broken else ("GOOD", "opened and every checksum matched")
