import hashlib
import io
import json
import random
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from nasrescue import image, layout, pull  # noqa: E402
from nasrescue.blockio import DiskFailing, RaidView, RawSource, SourceError  # noqa: E402
from nasrescue.carve import carve  # noqa: E402
from nasrescue.ext4 import Ext4, parse_dir_block  # noqa: E402
from nasrescue.filetypes import judge  # noqa: E402


class Memory:
    def __init__(self, data: bytes):
        self.data, self.size = data, len(data)

    def pread(self, offset: int, length: int) -> bytes:
        return self.data[offset:offset + length]


class FlakySource(RawSource):
    """A disk with one unreadable 4 KB sector."""

    BAD = 5 * 4096

    def read_exact(self, offset, length):
        if offset <= self.BAD < offset + length:
            raise OSError("bad sector")
        return super().read_exact(offset, length)


def workbook() -> bytes:
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("[Content_Types].xml", "x")
        z.writestr("xl/workbook.xml", '<sheets><sheet name="คลัง A"/></sheets>')
    return body.getvalue()


class Sources(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "disk.bin"
        self.data = random.Random(1).randbytes(3 * 1024 * 1024 + 512)
        self.path.write_bytes(self.data)

    def test_unaligned_reads_return_the_right_bytes(self):
        source = RawSource(str(self.path))
        self.addCleanup(source.close)
        for offset, length in ((0, 10), (4095, 2), (1000, 9000), (len(self.data) - 5, 100), (len(self.data), 10)):
            self.assertEqual(source.pread(offset, length), self.data[offset:offset + length])

    def test_bad_sector_costs_only_that_sector(self):
        source = FlakySource(str(self.path))
        self.addCleanup(source.close)
        got = source.pread(0, 1024 * 1024)
        want = bytearray(self.data[:1024 * 1024])
        want[FlakySource.BAD:FlakySource.BAD + 4096] = bytes(4096)
        self.assertEqual(got, bytes(want))
        self.assertEqual(source.bad, [(FlakySource.BAD, 4096)])

    def test_image_is_identical_and_resumes(self):
        target = Path(self.folder.name) / "copy.img"
        first = image.copy_disk(str(self.path), target, say=lambda *_: None)
        self.assertEqual(target.read_bytes(), self.data)
        target.write_bytes(self.data[:1_500_000])  # as if interrupted
        again = image.copy_disk(str(self.path), target, say=lambda *_: None)
        self.assertEqual(target.read_bytes(), self.data)
        self.assertEqual(first["sha256"], again["sha256"])

    def test_image_never_overwrites_another_file_or_a_disk(self):
        target = Path(self.folder.name) / "precious.xlsx"
        target.write_bytes(b"keep me")
        for bad in (target, Path("/dev/null"), Path(r"\\.\PhysicalDrive1")):
            with self.assertRaises(SourceError):
                image.copy_disk(str(self.path), bad, say=lambda *_: None)
        self.assertEqual(target.read_bytes(), b"keep me")


    def test_unplugged_disk_stops_the_copy_and_a_retry_completes_it(self):
        big = Path(self.folder.name) / "big.bin"
        data = random.Random(4).randbytes(40 * 1024 * 1024)
        big.write_bytes(data)
        target = Path(self.folder.name) / "new folder" / "big.img"
        real, plugged_in = RawSource.read_exact, False

        def read(source, offset, length):
            if not plugged_in and 8 * 1024 * 1024 < offset + length < 39 * 1024 * 1024:
                raise OSError("device gone")
            return real(source, offset, length)

        with mock.patch.object(RawSource, "read_exact", read):
            with self.assertRaises(DiskFailing):
                image.copy_disk(str(big), target, say=lambda *_: None)
            notes = json.loads(target.with_name("big.img.badmap.json").read_text())
            self.assertFalse(notes["finished"])
            plugged_in = True
            result = image.copy_disk(str(big), target, say=lambda *_: None)
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual((result["bad"], target.read_bytes() == data), ([], True))


class Checks(unittest.TestCase):
    def test_disk_that_left_the_raid_earlier_is_not_used(self):
        def label(slot, events):
            return layout.MdLabel(slot, 3, "1.0", "u", "", 0, 0, events, 5, 2, 65536, 3, slot, 0, 1 << 20, 1 << 20, 0)
        array = layout.MdArray("u", [label(0, 52000), label(1, 310), label(2, 51999)])
        disks = [Memory(bytes(1 << 20))] * 3
        parts = [layout.Partition(i, 3, 0, 1 << 20, "") for i in range(3)]
        self.assertIsNone(layout.open_array(disks, parts, array).members[1])
        self.assertEqual([x.slot for x in array.stale], [1])

    def test_broken_content_map_does_not_crash(self):
        fs = object.__new__(Ext4)
        fs.view, fs.base = Memory(bytes(4096)), 0
        fs.sb = mock.Mock(blocks=1000, block_size=4096)
        node = struct.pack("<HHHHI", 0xF30A, 1, 4, 1, 0) + struct.pack("<IIHH", 0, 900, 0, 0)
        self.assertFalse(fs._walk(node, [], 5))

    def test_overwritten_unicode_text_is_not_good(self):
        body = "sku\tqty\n".encode("utf-16") * 1 + "ก\t1\n".encode("utf-16-le") * 500
        self.assertEqual(judge("csv", len(body), lambda a, n: body[a:a + n])[0], "GOOD")
        for junk in (bytes(5000), random.Random(5).randbytes(5000)):
            broken = body + junk
            self.assertEqual(judge("csv", len(broken), lambda a, n, b=broken: b[a:a + n])[0], "DAMAGED")

    def test_failed_save_leaves_nothing_behind_and_the_rest_continues(self):
        def bad_stream(*_):
            yield b"x" * 1000
            raise OSError("read failed")
        bad = mock.Mock(path="a/stock.xlsx", size=9, modified=0, status="GOOD", fs=mock.Mock(stream=bad_stream))
        good = mock.Mock(path="a/ok.xlsx", size=2, modified=0, status="GOOD", fs=mock.Mock(stream=lambda *_: [b"ok"]))
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(pull.pull([bad, good], Path(folder), say=lambda *_: None), (1, 1))
            self.assertEqual([p.name for p in Path(folder).rglob("*") if p.is_file()], ["ok.xlsx"])

    def test_partition_reaches_its_last_sector(self):
        disk = bytearray(1024 * 1024)
        disk[512:520] = b"EFI PART"
        struct.pack_into("<QII", disk, 512 + 72, 2, 4, 128)
        disk[1024:1040] = b"\1" * 16
        struct.pack_into("<QQ", disk, 1024 + 32, 100, 199)
        self.assertEqual(layout.partitions(Memory(bytes(disk)), 0)[0].size, 100 * 512)

    def test_raid_refuses_what_it_cannot_read(self):
        disk = Memory(bytes(1024 * 1024))
        for members, level in (([disk, None, None], 5), ([disk, None], 0)):
            with self.assertRaises(SourceError):
                RaidView(members, level, 65536)

    def test_random_data_is_not_a_folder(self):
        rng = random.Random(2)
        self.assertFalse(any(parse_dir_block(rng.randbytes(4096)) for _ in range(2000)))

    def test_damaged_workbook_is_reported_as_damaged(self):
        good = workbook()
        broken = good[:60] + bytes(20) + good[80:]
        self.assertEqual(judge("xlsx", len(good), lambda a, n: good[a:a + n])[0], "GOOD")
        self.assertEqual(judge("xlsx", len(good), lambda a, n: broken[a:a + n])[0], "DAMAGED")

    def test_partly_overwritten_text_is_not_good(self):
        body = b"sku,qty\n" * 2000 + bytes(8192)
        self.assertEqual(judge("csv", len(body), lambda a, n: body[a:a + n])[0], "DAMAGED")

    def test_nameless_workbook_is_cut_out_exactly(self):
        book = workbook()
        disk = Memory(bytes(4096) + book + random.Random(3).randbytes(100_000))
        found = carve(disk, 4096, "xlsx")
        self.assertEqual((found["size"], found["extension"]), (len(book), "xlsx"))
        self.assertIn("คลัง A", found["reason"])

    def test_saved_names_are_safe_on_windows(self):
        self.assertEqual(pull.safe_part(".."), "_")
        self.assertEqual(pull.safe_part("con.xlsx"), "_con.xlsx")
        self.assertEqual(pull.safe_part('a:b*"c'), "a_b__c")
        self.assertEqual(pull.safe_part("สต็อก.xlsx"), "สต็อก.xlsx")
        self.assertTrue(pull.safe_part("ก" * 250 + ".xlsx").endswith("ก.xlsx"))


if __name__ == "__main__":
    unittest.main()
