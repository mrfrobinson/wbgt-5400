#!/usr/bin/env python3
"""
detect_devices.py -- Auto-detect the connected WBGT meter / GPS hardware and
update wbgt.conf accordingly.

Usage:
    python3 detect_devices.py              # detect and write changes
    python3 detect_devices.py --dry-run    # detect and print, don't write
    python3 detect_devices.py --config /path/to/other.conf

What it detects:
  * Kestrel 5400 (NK USB-IR cable): a Silicon Labs CP2110 HID-to-UART
    bridge, USB vendor:product 0x10c4:0x0892. This is NOT a serial port --
    see link_protocol.Cp2110Port. Detected via the `hid` (hidapi) module.
  * Extech HT30: any generic USB-serial adapter (FTDI/CP210x/CH340/etc.)
    showing up as /dev/ttyUSB*. Since the HT30 doesn't identify itself over
    USB, this is a best-effort guess -- if you have other USB-serial
    devices attached, verify the port manually.
  * GPS receiver: looks for a u-blox USB vendor ID (0x1546) first, then
    falls back to matching "gps"/"gnss"/"u-blox" in the port description.

This script only ever edits the [device]/[gps] `model`/`port`/`enabled`
values -- it never touches [kestrel5400] field codes, [logging], or
comments elsewhere in the file.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

try:
    import hid
except ImportError:
    hid = None

try:
    import serial.tools.list_ports as list_ports
except ImportError:
    print("ERROR: pyserial is required (pip install -r requirements.txt)", file=sys.stderr)
    raise SystemExit(1)

KESTREL_VID = 0x10C4
KESTREL_PID = 0x0892

UBLOX_VID = 0x1546

GPS_DESC_HINTS = ("gps", "gnss", "u-blox", "ublox")

DEFAULT_CONFIG = Path(__file__).with_name("wbgt.conf")


def find_kestrel_cable() -> bool:
    """Return True if the NK USB-IR cable (CP2110 bridge) is plugged in."""
    if hid is None:
        return False
    for dev in hid.enumerate():
        if dev.get("vendor_id") == KESTREL_VID and dev.get("product_id") == KESTREL_PID:
            return True
    return False


def find_gps_port() -> str | None:
    """Return the device path of a likely GPS receiver, or None."""
    candidates = list(list_ports.comports())
    # Prefer an exact u-blox vendor ID match.
    for p in candidates:
        if p.vid == UBLOX_VID:
            return p.device
    # Fall back to a description match.
    for p in candidates:
        desc = (p.description or "") + " " + (p.manufacturer or "")
        if any(hint in desc.lower() for hint in GPS_DESC_HINTS):
            return p.device
    return None


def find_ht30_port(exclude: set[str]) -> str | None:
    """Best-effort: first /dev/ttyUSB* not already claimed by something else."""
    for p in list_ports.comports():
        if p.device in exclude:
            continue
        if "ttyUSB" in p.device:
            return p.device
    return None


def read_conf_text(path: Path) -> str:
    if not path.exists():
        print(f"ERROR: config file not found: {path}", file=sys.stderr)
        raise SystemExit(1)
    return path.read_text()


def set_key(text: str, section: str, key: str, value: str) -> str:
    """Replace `key = ...` inside `[section]` with `key = value`, preserving
    every other line (comments included) verbatim. Adds the key at the end
    of the section if it isn't already present."""
    lines = text.splitlines(keepends=True)
    section_header = f"[{section}]"
    in_section = False
    section_start = None
    section_end = len(lines)
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=.*$")

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == section_header:
            in_section = True
            section_start = i
            continue
        if in_section and stripped.startswith("[") and stripped.endswith("]"):
            section_end = i
            break
        if in_section and key_re.match(line):
            lines[i] = f"{key} = {value}\n"
            return "".join(lines)

    if section_start is None:
        # Section doesn't exist -- append it.
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"\n[{section}]\n{key} = {value}\n")
        return "".join(lines)

    # Section exists but key doesn't -- insert just before section_end.
    lines.insert(section_end, f"{key} = {value}\n")
    return "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--dry-run", action="store_true", help="Detect and print only, don't write the config")
    args = parser.parse_args()

    print("Scanning USB devices...")
    for p in list_ports.comports():
        print(f"  serial: {p.device:20s} vid={p.vid} pid={p.pid} {p.manufacturer or ''} {p.description or ''}")
    if hid is not None:
        for d in hid.enumerate():
            print(f"  hid:    vid=0x{d['vendor_id']:04x} pid=0x{d['product_id']:04x} "
                  f"{d.get('manufacturer_string') or ''} {d.get('product_string') or ''}")
    else:
        print("  (hid module not installed -- can't detect the Kestrel cable; pip install hid)")
    print()

    text = read_conf_text(args.config)
    changes: list[str] = []

    kestrel_found = find_kestrel_cable()
    gps_port = find_gps_port()

    if kestrel_found:
        print("Found: Kestrel 5400 USB-IR cable (CP2110 bridge, 0x10c4:0x0892)")
        text = set_key(text, "device", "model", "kestrel5400")
        changes.append("device.model = kestrel5400")
    else:
        ht30_port = find_ht30_port(exclude={gps_port} if gps_port else set())
        if ht30_port:
            print(f"No Kestrel cable found. Found a generic USB-serial adapter at {ht30_port} "
                  f"-- assuming HT30 (verify manually if you have other USB-serial devices attached).")
            text = set_key(text, "device", "model", "ht30")
            text = set_key(text, "device", "port", ht30_port)
            changes.append("device.model = ht30")
            changes.append(f"device.port = {ht30_port}")
        else:
            print("No Kestrel cable and no USB-serial adapter found. "
                  "Leaving [device] section unchanged -- connect your meter and re-run.")

    if gps_port:
        print(f"Found: GPS receiver at {gps_port}")
        text = set_key(text, "gps", "port", gps_port)
        text = set_key(text, "gps", "enabled", "true")
        changes.append(f"gps.port = {gps_port}")
        changes.append("gps.enabled = true")
    else:
        print("No GPS receiver found. Leaving [gps] section unchanged.")

    print()
    if not changes:
        print("Nothing to update.")
        return 0

    print("Changes:")
    for c in changes:
        print(f"  {c}")

    if args.dry_run:
        print(f"\n(--dry-run: not writing to {args.config})")
        return 0

    args.config.write_text(text)
    print(f"\nWrote {args.config}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
