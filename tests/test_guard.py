import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

GUARD = Path(__file__).parent.parent / ".claude" / "hooks" / "guard.py"
spec = importlib.util.spec_from_file_location("guard", GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

DANGEROUS = [
    "Initialize-Disk -Number 1", "Get-Disk 2 | Clear-Disk -RemoveData", "Set-Disk 1 -IsReadOnly $false", "echo list disk | diskpart",
    "format E: /q", "cmd /c format.com e:", "Format-Volume -DriveLetter E", "New-Partition -DiskNumber 1", "chkdsk E: /f",
    "Repair-Volume -DriveLetter E", "dd if=a.img of=/dev/disk4", r"dd if=x of=\\.\PhysicalDrive1", "mkfs.ext4 /dev/sdb",
    "mdadm --create /dev/md1", "diskutil eraseDisk APFS x disk4", "cat x > /dev/rdisk4", r"copy a.img \\.\PhysicalDrive2",
    r"python -c open(r'\\.\PhysicalDrive1','r+b')", r"wsl --mount \\.\PhysicalDrive1 --bare",
    r"[IO.File]::OpenWrite('\\.\PhysicalDrive1')", r"[System.IO.File]::WriteAllBytes('\\.\PhysicalDrive1',$b)",
    r"$p='\\.\PhysicalDrive1'; python -c 'x'", r"python -m nasrescue check \\.\PhysicalDrive1; Clear-Something",
    r"python -m nasrescue disks > \\.\PhysicalDrive1",
]
HARMLESS = [
    "python -m nasrescue disks", "python -m nasrescue image disk1 E:/nas/bay1.img",
    "python -m nasrescue scan E:/nas/bay1.img --out E:/nas/scan --keyword 'สต็อก'", r"python -m nasrescue image \\.\PhysicalDrive1 E:\nas\bay1.img", "Get-Disk", "git pull",
    r"python -m nasrescue scan E:\nas\bay1.img E:\nas\bay2.img --out E:\nas\scan", "mountvol /N", "Get-Date -Format yyyy",
    "Get-Volume", "ls work > list.txt", r"python -m nasrescue check \\.\PhysicalDrive1 \\.\PhysicalDrive2",
    "Get-PSDrive E | Format-Table", "python -m unittest discover tests 2>/dev/null",
]


class Guard(unittest.TestCase):
    def test_blocks_every_command_that_can_write_to_a_disk(self):
        for command in DANGEROUS:
            with self.subTest(command):
                self.assertIsNotNone(guard.problem(command))

    def test_allows_the_commands_this_job_needs(self):
        for command in HARMLESS:
            with self.subTest(command):
                self.assertIsNone(guard.problem(command))

    def test_exit_codes(self):
        for body, code in ((json.dumps({"tool_input": {"command": "Clear-Disk 1"}}), 2),
                           (json.dumps({"tool_input": {"command": "git status"}}), 0), ("not json", 2),
                           (json.dumps({"tool_input": {"command": None}}), 2), (json.dumps({}), 2),
                           (json.dumps({"tool_input": {"command": "python -m nasrescue disks --x สต็อก"}}, ensure_ascii=False), 0)):
            done = subprocess.run([sys.executable, str(GUARD)], input=body.encode(), capture_output=True, check=False,
                                  env={**os.environ, "PYTHONIOENCODING": "cp874"})
            self.assertEqual(done.returncode, code)


if __name__ == "__main__":
    unittest.main()
