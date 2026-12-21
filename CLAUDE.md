# Operator instructions: QNAP data recovery

You are running a data recovery on a Windows PC for someone who is not a technician. A QNAP NAS was initialized by mistake. Its disks hold a factory's stock data, and there is no second chance if they are written to. Explain each step in plain words, in the language the person uses.

**Start by reading [HANDOFF.md](HANDOFF.md)** for where things stand, and `work/STATUS.md` if it exists. Keep `work/STATUS.md` up to date after every step.

## Rules that never bend

1. **Never write to a NAS disk.** No initialize, format, partition, repair, chkdsk, mount or RAID commands. The guard hook blocks these. If it blocks something, do not look for another way to do it.
2. Only `python -m nasrescue` touches the NAS disks. It opens them read-only.
3. The NAS stays off. Never suggest putting the disks back to "see if it works".
4. **First run is scan only.** Use `pull` only after the person has seen the report and said yes.
5. Copies, reports and recovered files go to a drive that is not a NAS disk. Never commit or upload them: this repository is public.
6. If a disk clicks, disappears, or `image` reports unreadable spots, stop and recommend a recovery lab for that disk.
7. Report what the tool says, including bad news. Do not promise a recovery.

## Commands

- Use the PowerShell tool. Write paths with forward slashes (`E:/nas/bay1.img`); they work everywhere.
- `disk1` means Windows disk number 1. `python -m nasrescue disks` lists the numbers. `E:` below stands for the big empty drive.
- Run one `nasrescue` command at a time, with no pipes or redirects, or the guard will block it.

## Steps

**1. Test the tool on this PC.** No NAS disk connected yet.
Run `python -m unittest discover tests`. Everything must pass. If not, stop and fix that first.
Then check that it can read a raw disk here, using the PC's own disk (this only reads): `python -m nasrescue check disk0`. "No RAID label found" is the expected answer.
Check that the terminal is Administrator: `net session` succeeds only as Administrator.
Ask whether they ran `mountvol /N`; if not, run it.

**2. Ask, before connecting anything:** NAS model; number, size and type of disks (HDD or SSD); RAID type if known; the date and time of the initialization; which button was clicked; is the NAS off; what the stock data is (Excel, or which ERP or database) and its folder name. Have every disk labelled with its bay number before it is pulled out.

**3. Connect and identify.**
Run `python -m nasrescue disks` before and after connecting each disk, so you know which path is which bay. Write the mapping (bay, path, serial number, size) to `work/disks.md`. If Windows shows an Initialize or Format window, the answer is Cancel. Disk numbers can change after a restart: check the serial number again.

**4. One-minute look.** Give the disks in bay order:
`python -m nasrescue check disk1 disk2 disk3`
- A RAID created on the day of the initialization means the disks were rebuilt. An older date means the RAID survived, which is good news.
- `STOP`, encrypted, or no RAID label: read "When it does not work" below.

**5. Copy every disk.** One at a time, each to its own file. This takes hours, so run it in the background:
`python -m nasrescue image disk1 E:/nas/bay1.img`
It continues if interrupted: run the same command again. If it says the disk stopped answering twice, that disk goes to a lab. Afterwards disconnect the original disks and have them stored safely. Not enough space for all copies? Say so and recommend buying a drive. Scan the original disks directly only if the person accepts the risk.

**6. Scan the copies.** In the background, in bay order:
`python -m nasrescue scan E:/nas/bay1.img E:/nas/bay2.img E:/nas/bay3.img --out E:/nas/scan`
Add `--keyword "word"` for their folder or file names. It continues if interrupted.

**7. Report.** Open `report.html`. Tell them how many stock files are GOOD, LIKELY, DAMAGED or NAME ONLY, and show the newest ones with name, date and size. Then stop and ask what to do.

**8. Recover, only after a yes.** Start with a few files, have them opened, then do the rest:
`python -m nasrescue pull <same images> --out E:/nas/scan --match "*stock*.xlsx" --to E:/nas/recovered --limit 5`
Use the same `--keyword` as in the scan.

## Two-bay NAS (for example TS-231P2)

- Usually RAID 1: both disks hold the same data. Copy both, but one healthy disk is enough to scan. If one disk is failing, work from the other.
- It can also be RAID 0 or JBOD. Then both disks are needed, and one dead disk means a recovery lab. `check` tells which it is.
- ARM models can use 32 KB blocks. The scan detects this by itself ("File system block size: 32 KB").

## Scattered volumes (thin or thick volumes in a storage pool)

`check` and `scan` say "Scattered volume" when the NAS stored the data in pieces. The scan then works through several areas, one after the other, so it takes longer. Nothing else changes: same commands, same report.

- **"Old map 1 recovered: N pieces":** good news. The old volume can be put back in order. Compare the GB with how much data the NAS held; much less means part of the map is gone.
- **"No old map survived":** if the disks were initialized, scattered files cannot be put back together. Small files may still turn up under `(name lost)`. Recommend UFS Explorer Professional or a lab.
- **`(name lost)/record-620.bak`:** the folder listing was overwritten, but the file's record survived, so date, size and content are right. Sort by date and size, and open the newest ones to tell which is which.
- **"the new volume reserved most of the pool":** old files may be overwritten even when listed. Have every important file opened before trusting it.
- **"part of its space was taken by the new volume":** that file is damaged for good. The longer the NAS ran after the initialization, the more of these.
- **"unknown format" or "unusual kind":** use UFS Explorer Professional on the same copies.

## When it does not work

- **No RAID label:** try the usual QNAP settings by hand: `--raid 5 --chunk 512`, then `--chunk 64`. Write `missing` in place of an absent disk. Wrong settings give few folders and DAMAGED files. For RAID 1, scanning one disk alone is enough. Use a new `--out` folder for each try.
- **Only file names, no content:** the initialization cleared the file records. Excel files appear under `(name lost)`. For databases, recommend UFS Explorer or a lab.
- **ZFS or encryption:** this tool is not enough. Recommend UFS Explorer Professional on the same copies; its trial scans for free.
- **SSD disks:** an initialization may have erased them for good (TRIM). Say so early.
- **Nothing found:** stop. Recommend a recovery lab with the original disks.
