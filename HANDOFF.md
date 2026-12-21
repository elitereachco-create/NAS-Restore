# HANDOFF: NAS-Restore, for Claude Code on the Windows PC

**Last updated:** 2026-12-21
**State:** the tool is built and passes its tests on macOS. It has never run on Windows, and no real NAS disk has been read yet. **You are at step 1.**

## What this project is

A read-only scanner that finds old files on the disks of a QNAP NAS that was initialized by mistake. You run it for someone who is not a technician. [CLAUDE.md](CLAUDE.md) holds the rules and the detailed steps. It is the source of truth: follow it, do not redesign it. This file only says where things stand.

## Where things stand

| Part | Status | Notes |
|---|---|---|
| Find and copy disks (`disks`, `image`) | ⏳ | Works on macOS. The Windows disk access is **untested**; step 1 checks it |
| Quick look (`check`) | ✅ | Reads RAID 0, 1, 5, 6, 10 and spanned disks |
| Scan and save, ordinary volumes (`scan`, `pull`) | ✅ | 4 KB and 32 KB blocks (some ARM models) |
| Scan and save, scattered (thin) volumes | ✅ | Tested on a volume wiped by a real Linux kernel: 705 of 706 files came back exactly, most of them without their names |
| QNAP's tiered pools (`tier-thin-pool`) | ⏳ | The layout is understood from a real record, but never tried on a real disk |
| ZFS (QuTS hero), encrypted volumes | ⛔ | Not supported. The tool says so; use UFS Explorer Professional |
| The real recovery | ⛔ | Not started |

✅ done · ⏳ partly tested · ⛔ not available or not started

## Git and session state

- **Branch:** `main`. **This repository is public.** Do not commit or push anything from this PC.
- **Keep your notes in `work/STATUS.md`.** Git ignores `work/`. After each step write down what ran, what it said, and what comes next, so a new session can continue. If that file exists, read it now and continue from there.
- **What everything waits for:** the person has to connect the NAS disks. You cannot do that.

## The critical path

1. **Test this PC, with no NAS disk connected:**
   - `python -m unittest discover tests` must end with `OK`. It takes a few minutes and about 2 GB of free space.
   - `python -m nasrescue check disk0` reads the PC's own disk. "No RAID label found" is the right answer.
   - If either fails, stop. See "If a test fails on Windows" below.
2. **[PERSON ONLY]** Confirm that the NAS is **off and unplugged**. Every hour it runs can overwrite old data.
3. **Ask the questions** in CLAUDE.md step 2. None of the answers are known yet, except that the NAS looks like a 2-bay TS-231P2.
4. **[PERSON ONLY]** Label the disks 1 and 2 (bay 1 is on the left), take them out, and connect them with powered USB 3.0-to-SATA adapters. **If Windows offers to Initialize or Format, click Cancel.**
5. `python -m nasrescue disks`, then `python -m nasrescue check disk1 disk2` with the right numbers. This shows which case you have:

   | `check` says | Meaning |
   |---|---|
   | Volumes marked `(striped)`, no "Scattered volume" line | The simple case, with the best odds |
   | "Old map 1 recovered" | Scattered, and it can be put back in order |
   | "No old map survived" | Scattered files are probably lost to this tool. Say so before anyone waits hours for a scan |
   | `STOP`, ZFS or encrypted | Use other software or a lab |

6. **Copy both disks** (`image`), then disconnect the originals and store them safely. Allow roughly 2 hours per TB.
7. **Scan the copies** (`scan`), never the originals.
8. **Show the report and stop.** Nothing is recovered in the first run.
9. **[PERSON ONLY]** Say yes to recovering. Then `pull` a few files, have them opened, and only then do the rest.

## If a test fails on Windows

The tests were only ever run on macOS, so a failure can be a harmless Windows difference or a real fault.

- Fixing code under `nasrescue/` or `tests/` is allowed **only while no NAS disk is connected**. Run all tests again afterwards.
- Never weaken `blockio.py` (it opens disks read-only), the guard in `.claude/hooks/guard.py`, or the deny list in `.claude/settings.json` to get past a problem.
- Never skip or delete a test about wrong or damaged files. Those stop the tool from handing over wrong stock data.

## Repo map

```
CLAUDE.md            rules and detailed steps
README.md            setup and what the results mean
nasrescue/
  __main__.py        the commands: disks, image, check, scan, pull
  blockio.py         read-only disk access and RAID
  disks.py image.py  list disks, copy a disk
  layout.py          partitions, RAID labels, volume records
  thin.py            puts scattered volumes back in order
  ext4.py sweep.py   the file system reader and the full scan
  catalog.py         file list with a verdict for each file
  generation.py      tells old files from new ones
  records.py         files whose name is lost but whose record survived
  carve.py           Excel files found by content alone
  pull.py report.py  saving files, the report
.claude/             guard hook and blocked commands
tests/               tests and small fake NAS disks
```

## Open questions for the person

- [ ] Disk sizes, and HDD or SSD? Decides how much empty storage to buy. **Blocks step 6.**
- [ ] When was it initialized, which button was clicked, and how long did it run afterwards? Sets the odds.
- [ ] Is the stock data in Excel or an ERP database? What was the folder called? Use it for `--keyword`.
- [ ] Is each lost day worth more than a recovery lab's fee? If so, recommend the lab first.

## Not obvious from the files

- **Biggest risk:** Windows writing to a NAS disk. That is why `mountvol /N` comes before connecting anything.
- **A file listed as GOOD was tested. LIKELY and FOUND were not.** Have the person open them before production relies on them.
- **Names like `(name lost)/record-620.bak` are good finds.** Date, size and content are right; only the name is gone. The newest and largest are usually the ones to open first.
- **A scattered volume makes several databases** (`scan-1.db`, `scan-2.db`...) in the scan folder. That is normal.
