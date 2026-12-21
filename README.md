# NAS-Restore

Finds old files on the disks of a QNAP NAS that was initialized by mistake. It only reads the disks. Claude Code runs it on a Windows PC and explains the result.

> **Stop first.** Turn the NAS off and leave it off. When Windows asks to **Initialize** or **Format** a disk, always click **Cancel**.
>
> **ปิดเครื่อง NAS ทันทีและอย่าเปิดอีก** ถ้า Windows ถามให้ Initialize หรือ Format ดิสก์ ให้กด **Cancel** ทุกครั้ง

## What you need

- A Windows 10 or 11 PC with 8 GB of memory or more.
- One powered USB 3.0-to-SATA adapter or dock slot for each NAS disk. A USB cable from the NAS itself does not work.
- Empty storage bigger than all the NAS disks together, for the safety copies. It must not be one of the NAS disks.

## Set up the PC (before connecting any NAS disk)

1. Open **Terminal (Admin)**: right-click the Start button to find it.
2. Paste these one at a time:

   ```powershell
   winget install Git.Git
   winget install Python.Python.3.12
   irm https://claude.ai/install.ps1 | iex
   mountvol /N
   ```

   `mountvol /N` stops Windows from opening newly connected disks. Undo it after the job with `mountvol /E`.
3. Close the window, open **Terminal (Admin)** again, then:

   ```powershell
   git clone https://github.com/elitereachco-create/NAS-Restore.git
   cd NAS-Restore
   claude
   ```

4. Tell Claude: **"Start the NAS recovery."** It reads [HANDOFF.md](HANDOFF.md) and [CLAUDE.md](CLAUDE.md), and tells you when to connect the disks.

## What the result means

| Status | Meaning |
|---|---|
| GOOD | The content was tested and is intact |
| LIKELY | The start of the file is right; open it to confirm |
| FOUND | The file was located but not tested; open it to check |
| DAMAGED | The content is overwritten or incomplete |
| NAME ONLY | The name survived, but not the record that locates the content |

Excel files that lost their name appear under `(name lost)` with their sheet names.

## Limits

- Reads RAID 0, 1, 5, 6 and 10, JBOD and single disks with ext4, which is what QNAP QTS uses.
- Reads volumes stored in scattered pieces (thin volumes) as long as their map is still on the disks. An initialization starts a new map; the scan looks for what is left of the old one.
- Does not read QuTS hero (ZFS) or encrypted volumes. It says so when it finds one. Use [UFS Explorer Professional](https://www.ufsexplorer.com/ufs-explorer-professional-recovery/) for those.
- Cannot bring back data that was overwritten. If a disk clicks, disappears or gives read errors, stop and use a recovery lab.

## Tests

`python -m unittest discover tests` checks the tool against small fake NAS disks in `tests/fixtures`. They were made with real Linux RAID, LVM and ext4, then initialized ([how](tests/fakenas/build.sh)).

This repository is public. Scan results and disk copies are ignored by git; keep it that way.
