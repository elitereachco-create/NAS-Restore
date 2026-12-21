"""Write the scan result as a spreadsheet and a page that opens in any browser."""

from __future__ import annotations

import csv
import html
from collections import Counter
from datetime import datetime
from pathlib import Path

MEANING = {
    "GOOD": "Name, location and content all check out",
    "LIKELY": "Name and location found, start of the content is right; open it to confirm",
    "FOUND": "Name and location found, content not tested",
    "DAMAGED": "Name found, but the content is overwritten or incomplete",
    "NAME ONLY": "Name found, but the record that locates the content is gone",
}


def when(stamp: int) -> str:
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else ""
    except (OverflowError, OSError, ValueError):
        return ""


def _cell(text: str) -> str:
    """Stop a spreadsheet from running a file name as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def write_csv(files: list, path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        out = csv.writer(fh)
        out.writerow(["Status", "Stock data?", "Path", "Modified", "Size (bytes)", "Type", "Reason", "Inode"])
        for f in files:
            out.writerow([f.status, "yes" if f.is_stock else "", _cell(f.path), when(f.modified), f.size or "",
                          _cell(f.extension), f.reason, f.inode])


def verdict(catalog: dict) -> str:
    stock = [f for f in catalog["files"] if f.is_stock]
    count = Counter(f.status for f in stock)
    if count["GOOD"] + count["LIKELY"]:
        more = f" {count['FOUND']:,} more were located but not tested." if count["FOUND"] else ""
        return f"{count['GOOD'] + count['LIKELY']:,} possible stock files can be located and look intact.{more}"
    if count["FOUND"]:
        return f"{count['FOUND']:,} possible stock files were located, but not tested."
    if stock:
        return "Stock file names were found, but none of the contents could be confirmed."
    if sum(catalog["nameless"].values()):
        return "No stock file names were found, but there is file content without names."
    return "No trace of stock files was found in this scan."


def write_html(catalog: dict, notes: list[str], path: Path, top: int = 500) -> None:
    files, esc = catalog["files"], html.escape
    stock = [f for f in files if f.is_stock]
    count, every = Counter(f.status for f in stock), Counter(f.status for f in files)
    tally = "".join(
        f"<tr><th scope=row><b class='{s.split()[0].lower()}'>{s}</b></th><td class=n>{count[s]:,}</td>"
        f"<td class=n>{every[s]:,}</td><td>{m}</td></tr>" for s, m in MEANING.items())
    rows = "".join(
        f"<tr><td><b class='{f.status.split()[0].lower()}'>{f.status}</b></td><td>{esc(f.path)}</td>"
        f"<td class=n>{when(f.modified)}</td><td class=n>{f.size:,}</td><td>{esc(f.reason)}</td></tr>" for f in stock[:top])
    nameless = "".join(f"<li>{esc(k)}: {n:,}</li>" for k, n in catalog["nameless"].most_common()) or "<li>None</li>"
    path.write_text(f"""<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>NAS scan result</title><style>
:root{{color-scheme:light;--ink:#14231d;--mute:#5a6a63;--line:#d5ddd8;--paper:#f7f9f6}}
body{{font:16px/1.5 "Segoe UI","Leelawadee UI",Thonburi,sans-serif;color:var(--ink);background:var(--paper);margin:0 auto;max-width:1200px;padding:40px 24px}}
h1{{font-size:34px;line-height:1.2;margin:0 0 24px;max-width:24em}}h2{{font-size:20px;margin:48px 0 12px}}
.wrap{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:8px 16px 8px 0;border-bottom:1px solid var(--line);vertical-align:top}}
thead th{{color:var(--mute);font-weight:600;font-size:14px}}tbody th{{font-weight:400;white-space:nowrap}}td:nth-child(2){{overflow-wrap:anywhere}}.n{{font-variant-numeric:tabular-nums;white-space:nowrap}}
b.good{{color:#0b6b3a}}b.likely{{color:#2d6a1f}}b.found{{color:#33566e}}b.damaged{{color:#a32414}}b.name{{color:#8a5200}}p.sub{{color:var(--mute)}}</style>
<h1>{esc(verdict(catalog))}</h1>
<div class=wrap><table><thead><tr><th>Status<th>Stock files<th>All files<th>What it means</thead><tbody>{tally}</tbody></table></div>
<h2>What happened to the disks</h2><ul>{"".join(f"<li>{esc(n)}</li>" for n in notes)}</ul>
<h2>Possible stock files, best first</h2>
<p class=sub>Showing {min(top, len(stock)):,} of {len(stock):,}. The complete list is in files.csv.</p>
<div class=wrap><table><thead><tr><th>Status<th>Path<th>Modified<th>Bytes<th>Reason</thead><tbody>{rows}</tbody></table></div>
<h2>Content found without a name</h2><ul>{nameless}</ul></html>""", encoding="utf-8")
