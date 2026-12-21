"""Command line: python -m nasrescue disks | image | check | scan | pull"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from . import catalog, layout, report, thin
from .blockio import RawSource, SourceError
from .disks import list_disks
from .image import copy_disk
from .pull import choose, pull
from .sweep import fingerprint, get_info, open_db, set_info, sweep

GB = 1e9
UFS = "Use UFS Explorer Professional for this one."


def cmd_disks(_args) -> int:
    for disk in list_disks():
        mark = "  <- THIS COMPUTER'S OWN DISK, do not use" if disk["system"] else ""
        short = re.sub(r"^\\\\\.\\PhysicalDrive", "disk", disk["path"])
        print(f"{short:14} {disk['size'] / GB:8.0f} GB  {disk['bus']:6} {disk['model']}  {disk['serial']}{mark}")
    return 0


def cmd_image(args) -> int:
    result = copy_disk(args.disk, Path(args.target))
    print(f"Finished. SHA-256 {result['sha256']}")
    if result["bad"]:
        print(f"WARNING: {result['bad_bytes']:,} bytes could not be read. This disk is failing; consider a recovery lab.")
        return 3
    return 0


def _open(args):
    """Return (view of the data area, notes about what was found)."""
    if "missing" in args.sources and args.raid is None:
        raise SourceError("Use 'missing' only together with --raid")
    sources = [None if path == "missing" else RawSource(path) for path in args.sources]
    args.opened = [s for s in sources if s]
    parts = [p for i, s in enumerate(sources) if s for p in layout.partitions(s, i)]
    notes = [f"Disk {i + 1}: {s.size / GB:.0f} GB, {sum(p.disk == i for p in parts)} partitions ({args.sources[i]})"
             for i, s in enumerate(sources) if s]
    notes += [note for path in args.sources for note in _copy_warnings(Path(path + ".badmap.json"))]
    if args.raid is not None:
        view = layout.manual_array(sources, parts, args.raid, args.chunk, args.layout, args.partition)
        notes.append(f"RAID {args.raid} built by hand: chunk {args.chunk} KB, {args.layout}, partition {args.partition}")
        return view, notes
    arrays = layout.find_arrays(sources, parts)
    if not arrays:
        if len(sources) == 1:
            size = max(parts, key=lambda p: p.size) if parts else None
            notes.append("No RAID label found; reading the largest partition of this disk directly")
            return (layout.Slice(sources[0], size.offset, size.size) if size else sources[0]), notes
        raise SourceError("No RAID label found on these disks. Give the RAID by hand (--raid 5 --chunk 512), or scan one disk "
                          "at a time to at least list file names. " + UFS)
    for array in arrays[:1] if not args.verbose else arrays:
        notes.extend(_describe(array))
    return layout.open_array(sources, parts, arrays[0]), notes


def _copy_warnings(notes_file: Path) -> list[str]:
    """What the copy step recorded about this image."""
    if not notes_file.is_file():
        return []
    try:
        copied = json.loads(notes_file.read_text())
        found = [] if copied["finished"] else [f"WARNING: {notes_file.name}: this copy is not finished"]
        if copied["bad_bytes"]:
            found.append(f"WARNING: {notes_file.name}: {copied['bad_bytes']:,} bytes could not be read and are blank here")
        return found
    except (OSError, ValueError, KeyError):
        return [f"WARNING: {notes_file.name} is not readable"]


def _report_bad(args) -> list[str]:
    return [f"WARNING: {s.path}: {s.bad_bytes:,} bytes could not be read. Files in those spots are damaged even if they "
            "are not marked so" for s in args.opened if s.bad]


def _describe(array) -> list[str]:
    best = array.best
    level = "JBOD (spanned)" if best.level == -1 else f"RAID {best.level}"
    notes = [f"{level} '{best.name}' of {best.raid_disks} disks, created {report.when(best.created)}, "
             f"last changed {report.when(best.updated)}"]
    if array.missing > 0:
        notes.append(f"WARNING: {array.missing} disk(s) of this RAID are not connected")
    for label in array.stale:
        notes.append(f"WARNING: disk {label.disk + 1} dropped out of the RAID on {report.when(label.updated)} and holds old data, "
                     "so it is not used")
    if best.reshaping:
        notes.append("STOP: the RAID was being converted when it stopped. Its layout is mixed. " + UFS)
    if best.level in (4, 5, 6) and best.resync_offset < best.member_size // 512:
        notes.append("The NAS was still rebuilding this RAID when it was switched off")
    return notes


def _inspect(view) -> list[str]:
    notes = []
    for kind in layout.special_formats(view):
        if kind == "zfs":
            notes.append("STOP: this is a ZFS system (QuTS hero), which this tool cannot read. " + UFS)
        else:
            notes.append("Encrypted volume found. The password is needed. " + UFS)
    history = layout.lvm_history(view)
    for entry in history[-6:]:
        volumes = ", ".join(entry["volumes"][:8]) or "no volumes"
        notes.append(f"Volume record from {report.when(entry['written'])}: {entry['group']} with {volumes}")
    return notes


def cmd_check(args) -> int:
    view, notes = _open(args)
    notes += _inspect(view) + thin.open_areas(view)[1]
    print("\n".join(notes))
    print(f"Data area: {view.size / GB:.1f} GB. Nothing was changed on the disks.")
    return 0


def _describe_systems(found: dict) -> list[str]:
    notes = []
    bases: dict[str, set] = {}
    for system in found["systems"]:
        if system.has_backups:
            bases.setdefault(system.sb.uuid, set()).add(system.base)
    for system in sorted(found["systems"], key=lambda s: s.sb.made)[:12]:
        sb = system.sb
        notes.append(f"File system '{sb.label or 'no name'}' formatted {report.when(sb.made)}, last used {report.when(sb.written)}, "
                     f"{sb.blocks * sb.block_size / GB:.1f} GB, {len(system.copies)} label copies left")
    if not found["systems"]:
        notes.append("No ext4 label survived")
    if any(len(places) > 1 for places in bases.values()):
        notes.append("WARNING: the volume is stored in scattered pieces (thin volume). Some files will look damaged here "
                     "although they are fine. " + UFS)
    return notes


def _catalog(args, view, db):
    return catalog.build(db, view, tuple(args.keyword or ()))


def _areas(view) -> tuple[list[thin.Area], list[str]]:
    """What to scan: the whole data area, or each scattered (thin) volume put back in order."""
    starts = tuple(layout.volume_starts(view))
    areas, notes = thin.open_areas(view, starts)
    return areas or [thin.Area("", view, starts=starts)], notes


def _scan_area(args, area: thin.Area, out: Path) -> dict:
    db = open_db(out / area.database)
    set_info(db, finished="", unreadable="")
    try:
        sweep(area.view, db, stop_at=int(args.first_gb * GB) if args.first_gb else None, starts=area.starts)
        found = area.settle(_catalog(args, area.view, db))
    except thin.MAP_ERRORS:
        db.rollback()
        set_info(db, unreadable="yes" if area.is_old else "")
        db.commit()
        raise
    if int(get_info(db, "position", "0")) >= area.view.size:
        set_info(db, finished=datetime.now().isoformat())
    db.commit()
    return found


def cmd_scan(args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    view, notes = _open(args)
    areas, more = _areas(view)
    notes += _inspect(view) + more
    print("\n".join(notes), flush=True)
    results, summary = [], []
    for area in areas:
        if area.name:
            print(f"\nScanning {area.name}", flush=True)
        try:
            results.append(_scan_area(args, area, out))
        except thin.MAP_ERRORS as err:
            if not area.is_old:
                raise
            summary.append(f"WARNING: {area.name} could not be scanned ({type(err).__name__}: {err})")
            continue
        summary += [f"{area.name}: {note}" if area.name else note for note in _describe_systems(results[-1])]
    found = thin.merge(results)
    summary += _report_bad(args)
    notes += summary
    if args.first_gb:
        notes.append(f"Only the first {args.first_gb} GB were scanned")
    report.write_csv(found["files"], out / "files.csv")
    report.write_html(found, notes, out / "report.html")
    print("\n".join(summary))
    print(f"\n{report.verdict(found)}\nOpen {out / 'report.html'} (full list: {out / 'files.csv'})")
    return 0


def _scanned(args, area: thin.Area) -> dict | None:
    path = Path(args.out) / area.database
    if not path.exists():
        raise SourceError(f"No scan of these disks found in {args.out}. Run scan first.")
    db = open_db(path)
    if not get_info(db, "finished"):
        if get_info(db, "unreadable"):
            return None  # the report already says that this old volume could not be scanned
        raise SourceError("The scan has not finished yet. Run the same scan command again to complete it.")
    if get_info(db, "fingerprint") != fingerprint(area.view):
        raise SourceError("These disks or RAID settings differ from the ones that were scanned. Use exactly the same ones.")
    return area.settle(_catalog(args, area.view, db))


def cmd_pull(args) -> int:
    view, _ = _open(args)
    results = [found for found in (_scanned(args, area) for area in _areas(view)[0]) if found]
    statuses = {"GOOD", "LIKELY", "FOUND"} | ({"DAMAGED"} if args.damaged else set())
    chosen = choose(thin.merge(results)["files"], args.match, statuses)
    print(f"{len(chosen):,} files match; saving {min(len(chosen), args.limit):,}")
    saved, failed = pull(chosen[:args.limit], Path(args.to))
    print("\n".join([f"Saved {saved:,} files to {args.to}" + (f"; {failed:,} failed" if failed else ""), *_report_bad(args)]))
    return 1 if failed else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nasrescue", description="Read-only search for old files on QNAP NAS disks.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("disks", help="list connected disks").set_defaults(run=cmd_disks)
    image = sub.add_parser("image", help="copy one disk to an image file (continues if interrupted)")
    image.add_argument("disk")
    image.add_argument("target")
    image.set_defaults(run=cmd_image)
    for name, run, text in (("check", cmd_check, "one-minute look at what happened to the disks"),
                            ("scan", cmd_scan, "full scan; writes report.html and files.csv"),
                            ("pull", cmd_pull, "copy found files to a folder on this computer")):
        p = sub.add_parser(name, help=text)
        p.add_argument("sources", nargs="+", help="disk images or disks (disk1, disk2...), in bay order; "
                                               "'missing' for an absent disk with --raid")
        p.add_argument("--raid", type=int, choices=(0, 1, 5, 6, 10), help="only when the RAID label is gone")
        p.add_argument("--chunk", type=int, default=512, help="KB, for --raid (older QNAP: 64)")
        p.add_argument("--layout", default="left-symmetric", help="for --raid",
                       choices=("left-symmetric", "left-asymmetric", "right-symmetric", "right-asymmetric"))
        p.add_argument("--partition", type=int, default=3, help="for --raid (QNAP data is on partition 3)")
        p.add_argument("--verbose", action="store_true", help="also describe the small system arrays")
        if name != "check":
            p.add_argument("--out", required=True, help="folder for the scan result")
            p.add_argument("--keyword", action="append", help="extra word that marks a stock file; repeatable")
        if name == "scan":
            p.add_argument("--first-gb", type=float, help="quick trial on the first part only")
        if name == "pull":
            p.add_argument("--to", required=True, help="folder to save into")
            p.add_argument("--match", default="*", help="file name or path pattern, e.g. '*stock*.xlsx'")
            p.add_argument("--limit", type=int, default=5)
            p.add_argument("--damaged", action="store_true", help="include damaged files")
        p.set_defaults(run=run)
    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    args = _parser().parse_args()
    try:
        return args.run(args)
    except (SourceError, ValueError, RuntimeError, OSError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
