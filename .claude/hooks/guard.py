"""Claude Code hook: block any command that could write to a disk. Exit code 2 = blocked.

Raw disks are off limits except for one plain `python -m nasrescue ...` command, which opens them read-only.
"""

import json
import re
import sys

BLOCKED = [
    (r"\bdiskpart\b", "diskpart can erase disks"),
    (r"\b(initialize|clear|set|reset|update|offline|repair)-(disk|physicaldisk|storagepool)\b", "changes a disk"),
    (r"\b(new|remove|set|resize|format|repair|optimize)-(partition|volume|virtualdisk|storagepool)\b", "changes a partition or volume"),
    (r"(^|[\s;&|(\"'])format(\.com|\.exe)?\s+[a-z]:", "formats a drive"),
    (r"\b(chkdsk|cipher\s+/w|sdelete|wipefs|blkdiscard|shred|testdisk)\b", "can write to a disk"),
    (r"\b(mkfs|mke2fs|e2fsck|fsck|tune2fs|resize2fs|debugfs|badblocks|parted|sgdisk|sfdisk|fdisk|gdisk)\b", "can write to a disk"),
    (r"\b(mdadm|pvcreate|vgcreate|lvcreate|vgcfgrestore|pvremove|vgchange|lvchange|lvconvert)\b", "can change RAID or volume records"),
    (r"\bdiskutil\s+(erase|partition|repair|zero|random|secure|unmount|mount|apfs|appleraid)", "changes a disk"),
    (r"\bdd\b[^\n]*\bof=\s*[\"']?(/dev/|\\\\)", "writes to a raw disk"),
    (r"(>|out-file|set-content|add-content|copy-item|\bcp\b|\bcopy\b|\btee\b)[^\n|;]*(\\\\[.?]\\|/dev/(r?disk|sd|nvme|mmcblk))", "writes to a raw disk"),
    (r"open\([^)]*(physicaldrive|/dev/)[^)]*,\s*[\"'][^\"']*[wa+x]", "opens a raw disk for writing"),
    (r"\bwsl\b[^\n]*--mount", "attaches a disk to Linux, which may write to it"),
    (r"(filestream|createfile)[^\n]*physicaldrive", "opens a raw disk directly; use nasrescue instead"),
]


RAW_DISK = re.compile(r"physicaldrive|harddisk\d|[\\/]{2}[.?][\\/]|/dev/(r?disk|sd|hd|nvme|mmcblk|mapper)", re.IGNORECASE)
OUR_TOOL = re.compile(r"\s*(python|py|python3)(\.exe)?\s+-m\s+nasrescue\s+(disks|image|check|scan|pull)\b[^;&|<>`$()\n]*")


def problem(command: str) -> str | None:
    if RAW_DISK.search(command) and not OUR_TOOL.fullmatch(command):
        return "touches a raw disk with something other than a plain nasrescue command"
    for pattern, why in BLOCKED:
        if re.search(pattern, command, re.IGNORECASE):
            return why
    return None


def main() -> int:
    try:
        command = json.loads(sys.stdin.buffer.read().decode("utf-8"))["tool_input"]["command"]
        why = problem(command)
    except Exception:  # noqa: BLE001 - whatever goes wrong, the answer must be "blocked"
        print("Blocked: the safety guard could not read the command.", file=sys.stderr)
        return 2
    if why:
        print(f"Blocked by the data-safety guard: this {why}. The NAS disks must stay untouched.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
