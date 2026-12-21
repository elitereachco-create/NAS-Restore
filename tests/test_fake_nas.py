"""End-to-end: scan fake NAS disks after an initialization and compare with the original files."""

import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
STOCK_FILES = {"สต็อกวัตถุดิบ 2025.xlsx", "Stock Balance.xlsx", "movement.csv", "erp.bak", "stock.accdb", "old.xls"}


def run(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "nasrescue", *map(str, args)], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", check=False)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeNas(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)

    def unpack(self, name: str) -> tuple[list[Path], dict[str, str]]:
        with tarfile.open(FIXTURES / f"{name}.tar.xz") as archive:
            archive.extractall(self.work, filter="data")
        truth = json.loads((self.work / "truth.json").read_text(encoding="utf-8"))
        return sorted(self.work.glob("disk*.img")), {Path(k).name: v for k, v in truth.items()}

    def recover(self, disks: list[Path], *extra) -> dict[str, str]:
        before = [digest(d) for d in disks if d != "missing"]
        scan = run("scan", *disks, "--out", self.work / "scan", *extra)
        self.assertEqual(scan.returncode, 0, scan.stderr)
        self.output = scan.stdout
        pull = run("pull", *disks, "--out", self.work / "scan", "--to", self.work / "saved", "--limit", 100000, *extra)
        self.assertEqual(pull.returncode, 0, pull.stderr)
        self.assertEqual(before, [digest(d) for d in disks if d != "missing"], "the disks were changed")
        return {p.name: digest(p) for p in (self.work / "saved").rglob("*") if p.is_file()}

    def assert_stock_recovered(self, name: str, drop: tuple[int, ...] = (), reverse: bool = False):
        disks, truth = self.unpack(name)
        disks = [d for i, d in enumerate(disks) if i not in drop]
        saved = self.recover(disks[::-1] if reverse else disks)
        self.assertEqual({n: saved.get(n) for n in STOCK_FILES}, {n: truth[n] for n in STOCK_FILES})
        wrong = [n for n, value in saved.items() if n in truth and truth[n] != value]
        self.assertEqual(wrong, [], "files were reported as intact but differ from the originals")

    def test_raid5(self):
        self.assert_stock_recovered("raid5-quick")

    def test_raid5_with_a_disk_missing(self):
        self.assert_stock_recovered("raid5-quick", drop=(1,))
        self.assertIn("1 disk(s) of this RAID are not connected", self.output)

    def test_raid5_with_disks_in_the_wrong_order(self):
        self.assert_stock_recovered("raid5-quick", reverse=True)

    def test_raid1(self):
        self.assert_stock_recovered("raid1-quick")

    def test_raid1_from_one_disk(self):
        self.assert_stock_recovered("raid1-quick", drop=(0,))

    def test_raid6(self):
        self.assert_stock_recovered("raid6-quick")

    def test_raid6_with_a_disk_missing(self):
        self.assert_stock_recovered("raid6-quick", drop=(2,))

    def test_raid10(self):
        self.assert_stock_recovered("raid10-quick")

    def test_raid10_with_a_disk_missing(self):
        self.assert_stock_recovered("raid10-quick", drop=(0,))

    def test_raid0(self):
        self.assert_stock_recovered("raid0-quick")

    def test_spanned_disks(self):
        self.assert_stock_recovered("linear-quick")

    def test_arm_model_with_32k_blocks(self):
        self.assert_stock_recovered("arm32k-quick")
        self.assertIn("block size: 32 KB", self.output)

    def test_full_wipe_still_yields_workbooks_and_names(self):
        disks, truth = self.unpack("raid5-full")
        saved = self.recover(disks)
        books = {truth["สต็อกวัตถุดิบ 2025.xlsx"], truth["Stock Balance.xlsx"]}
        self.assertLessEqual(books, set(saved.values()))
        listing = (self.work / "scan" / "files.csv").read_text(encoding="utf-8-sig")
        for name in STOCK_FILES:
            self.assertIn(name, listing)

    def test_interrupted_scan_continues_and_gives_the_same_list(self):
        disks, _ = self.unpack("raid5-quick")
        run("scan", *disks, "--out", self.work / "a")
        run("scan", *disks, "--out", self.work / "b", "--first-gb", "0.15")
        run("scan", *disks, "--out", self.work / "b")
        self.assertEqual((self.work / "a" / "files.csv").read_bytes(), (self.work / "b" / "files.csv").read_bytes())

    def test_saving_with_other_raid_settings_is_refused(self):
        disks, _ = self.unpack("raid5-quick")
        run("scan", *disks, "--out", self.work / "scan")
        done = run("pull", *disks, "--raid", 5, "--chunk", 64, "--out", self.work / "scan", "--to", self.work / "saved")
        self.assertEqual(done.returncode, 2)
        self.assertFalse((self.work / "saved").exists())

    def test_partial_scan_cannot_be_used_for_saving(self):
        disks, _ = self.unpack("raid5-quick")
        run("scan", *disks, "--out", self.work / "scan", "--first-gb", "0.15")
        self.assertEqual(run("pull", *disks, "--out", self.work / "scan", "--to", self.work / "saved").returncode, 2)

    def test_raid_given_by_hand_with_a_missing_disk(self):
        disks, truth = self.unpack("raid5-quick")
        saved = self.recover([disks[0], "missing", disks[2]], "--raid", 5, "--chunk", 512)
        self.assertEqual({n: saved.get(n) for n in STOCK_FILES}, {n: truth[n] for n in STOCK_FILES})

    def test_scan_folder_of_other_disks_is_refused(self):
        disks, _ = self.unpack("raid5-quick")
        run("scan", *disks, "--out", self.work / "scan")
        self.unpack("raid5-full")
        self.assertEqual(run("scan", *disks, "--out", self.work / "scan").returncode, 2)


if __name__ == "__main__":
    unittest.main()
