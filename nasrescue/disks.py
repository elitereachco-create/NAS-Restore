"""List the disks attached to this computer without touching them."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys


def _run(command: list[str]) -> bytes:
    done = subprocess.run(command, capture_output=True, timeout=120, check=False)
    if done.returncode:
        raise RuntimeError(f"{command[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def list_disks() -> list[dict]:
    if sys.platform == "win32":
        return _windows()
    if sys.platform == "darwin":
        return _mac()
    return _linux()


def _windows() -> list[dict]:
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "@(Get-Disk | Select-Object Number,FriendlyName,SerialNumber,Size,"
        "@{n='Bus';e={\"$($_.BusType)\"}},@{n='Style';e={\"$($_.PartitionStyle)\"}},IsBoot,IsSystem) | ConvertTo-Json"
    )
    raw = json.loads(_run(["powershell", "-NoProfile", "-Command", script]).decode("utf-8-sig") or "[]")
    return [
        {
            "path": rf"\\.\PhysicalDrive{d['Number']}", "model": d["FriendlyName"] or "", "serial": (d["SerialNumber"] or "").strip(),
            "size": d["Size"], "bus": d["Bus"], "system": bool(d["IsBoot"] or d["IsSystem"]),
        }
        for d in (raw if isinstance(raw, list) else [raw])
    ]


def _mac() -> list[dict]:
    listing = plistlib.loads(_run(["diskutil", "list", "-plist", "physical"]))
    found = []
    for name in listing["WholeDisks"]:
        info = plistlib.loads(_run(["diskutil", "info", "-plist", name]))
        found.append({
            "path": f"/dev/r{name}", "model": info.get("MediaName", ""), "serial": "", "size": info.get("TotalSize", 0),
            "bus": info.get("BusProtocol", ""), "system": bool(info.get("Internal")),
        })
    return found


def _linux() -> list[dict]:
    raw = json.loads(_run(["lsblk", "-J", "-b", "-d", "-o", "PATH,MODEL,SERIAL,SIZE,TRAN,TYPE"]))
    return [
        {"path": d["path"], "model": d["model"] or "", "serial": d["serial"] or "", "size": int(d["size"]),
         "bus": d["tran"] or "", "system": False}
        for d in raw["blockdevices"] if d["type"] == "disk"
    ]
