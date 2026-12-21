"""Create the made-up company files that go on the fake NAS, plus a list of their checksums."""

import hashlib
import json
import os
import random
import sys
import zipfile
from pathlib import Path

STAMP = 1_760_000_000  # 2025-10-09


def workbook(path: Path, rng: random.Random, rows: int) -> None:
    cells = "".join(f"<row r='{i}'><c r='A{i}'><v>{rng.randrange(10**6)}</v></c></row>" for i in range(1, rows + 1))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in {
            "[Content_Types].xml": "<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'/>",
            "xl/workbook.xml": "<workbook><sheets><sheet name='สต็อก' sheetId='1'/></sheets></workbook>",
            "xl/worksheets/sheet1.xml": f"<worksheet><sheetData>{cells}</sheetData></worksheet>",
        }.items():
            z.writestr(zipfile.ZipInfo(name, (2025, 10, 9, 0, 0, 0)), text, zipfile.ZIP_DEFLATED)


def main(root: Path, manifest: Path) -> None:
    rng = random.Random(7)
    stock, archive = root / "Company" / "คลังสินค้า", root / "Company" / "archive"
    stock.mkdir(parents=True)
    archive.mkdir()
    workbook(stock / "สต็อกวัตถุดิบ 2025.xlsx", rng, 40000)
    workbook(stock / "Stock Balance.xlsx", rng, 3000)
    (stock / "movement.csv").write_text("sku,qty\n" + "".join(f"A{i},{rng.randrange(500)}\n" for i in range(20000)))
    (stock / "erp.bak").write_bytes(b"TAPE\0\0\3\0" + bytes(504) + rng.randbytes(700_000))
    (stock / "stock.accdb").write_bytes(b"\0\1\0\0Standard ACE DB\0" + rng.randbytes(120_000))
    (stock / "old.xls").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + rng.randbytes(60_000))
    for i in range(700):  # enough names to need several directory blocks
        (archive / f"delivery note number {i:04d} of the year.txt").write_text(f"note {i}\n" * 5)
    truth = {}
    for path in sorted(root.rglob("*")):
        os.utime(path, (STAMP, STAMP))
        if path.is_file():
            truth[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(truth, ensure_ascii=False, indent=0), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
