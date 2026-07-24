#!/usr/bin/env python3
"""
wbgt-logger.py – Log WBGT meter readings to date-stamped CSV files.

Supported meters (set in wbgt.conf):
  ht30        – Extech HT30  (RS-232/USB, 9600 8N1)
                Serial format: W{wbgt}C:T{air}C:T{globe}C:H{humidity}%
  kestrel5400 – Kestrel 5400 (NK IR-Link USB cable), speaking the NK "LiNK"
                protocol over HDLC-framed serial (see link_protocol.py).
                *** READ NOTES_FOR_CLAUDE.md -- some framing/field-code
                    details are reverse-engineered from NK docs and NOT yet
                    confirmed against real hardware. Run `diagnose` first. ***

GPS is optional.  If the GPS device is missing or produces no fix the
latitude/longitude columns are written as "null".
"""

from __future__ import annotations

import argparse
import configparser
import csv
import re
import signal
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import hid
import serial

import link_protocol

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = Path(__file__).with_name("wbgt.conf")

CSV_HEADERS = [
    "timestamp",
    "wbgt_c",
    "air_temp_c",
    "globe_temp_c",
    "relative_humidity_pct",
    "latitude",
    "longitude",
    "device_name",
    "raw_line",
]

# HT30 line pattern: W25.3C:T27.1C:T38.6C:H54.2%
_HT30_RE = re.compile(
    r"W(?P<wbgt>-?\d+(?:\.\d+)?)C:"
    r"T(?P<air>-?\d+(?:\.\d+)?)C:"
    r"T(?P<globe>-?\d+(?:\.\d+)?)C:"
    r"H(?P<humidity>-?\d+(?:\.\d+)?)%"
)

# NMEA active fix sentence (GPRMC or GNRMC)
_NMEA_RE = re.compile(r"^\$(GPRMC|GNRMC),\d+(?:\.\d+)?,A,")


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class MeterReading:
    wbgt_c: float
    air_temp_c: float
    globe_temp_c: float
    relative_humidity_pct: float
    raw_line: str


@dataclass
class GpsFix:
    latitude: float
    longitude: float


# ---------------------------------------------------------------------------
# Serial helpers
# ---------------------------------------------------------------------------

def _open_serial(port: str, baud: int, timeout: float = 1.0) -> serial.Serial:
    return serial.Serial(port, baudrate=baud, timeout=timeout)


# ---------------------------------------------------------------------------
# HT30 parser
# ---------------------------------------------------------------------------

def read_ht30(port: str, deadline: float, cfg: configparser.ConfigParser) -> MeterReading:
    """Read one valid line from the HT30 and return a MeterReading."""
    with _open_serial(port, 9600) as ser:
        ser.reset_input_buffer()
        while time.monotonic() < deadline:
            try:
                raw = ser.readline().decode("ascii", errors="ignore").strip()
            except serial.SerialException as exc:
                raise RuntimeError(f"HT30 serial error: {exc}") from exc
            if not raw:
                continue
            m = _HT30_RE.search(raw)
            if m:
                return MeterReading(
                    wbgt_c=float(m.group("wbgt")),
                    air_temp_c=float(m.group("air")),
                    globe_temp_c=float(m.group("globe")),
                    relative_humidity_pct=float(m.group("humidity")),
                    raw_line=raw,
                )
    raise RuntimeError("HT30: timed out waiting for a valid reading")


# ---------------------------------------------------------------------------
# Kestrel 5400 parser
# ---------------------------------------------------------------------------
# Talks the NK "LiNK" protocol (HDLC framing + CRC-16/X-25) implemented in
# link_protocol.py. Sends "Get Data Snapshot" (command 0) and maps the
# returned fields to a MeterReading using field codes configured in
# wbgt.conf's [kestrel5400] section (since the WBGT/Globe Temp field codes
# are NOT documented in the NK PDFs we have -- see NOTES_FOR_CLAUDE.md).
#
# BEFORE first real use: run
#     python3 wbgt-logger.py diagnose
# against the connected 5400 to print every field code/name/value it
# actually reports, then fill in field_wbgt / field_globe_temp (and confirm
# field_air_temp / field_rh) in wbgt.conf.

def read_kestrel5400(port: str, deadline: float, cfg: configparser.ConfigParser) -> MeterReading:
    baud = cfg.getint("kestrel5400", "baud", fallback=38400)
    field_wbgt = cfg.get("kestrel5400", "field_wbgt", fallback="").strip()
    field_air = cfg.get("kestrel5400", "field_air_temp", fallback="2").strip()
    field_globe = cfg.get("kestrel5400", "field_globe_temp", fallback="").strip()
    field_rh = cfg.get("kestrel5400", "field_rh", fallback="5").strip()

    missing = [name for name, val in
               [("field_wbgt", field_wbgt), ("field_globe_temp", field_globe)]
               if not val]
    if missing:
        raise RuntimeError(
            f"kestrel5400: {', '.join(missing)} not set in wbgt.conf. "
            f"Run 'python3 wbgt-logger.py diagnose' against the connected "
            f"meter to find the correct field codes, then add them to "
            f"the [kestrel5400] section of wbgt.conf."
        )

    client = link_protocol.Kestrel5400(port=port, baud=baud)

    # Retry on transient IR-link errors (NACKs, timeouts) -- confirmed on
    # real hardware that an occasional "Bad Checksum/Resend Packet" NACK or
    # timeout happens even on a well-aligned/shielded connection, since IR
    # is an inherently noisier physical medium than a wired link. A single
    # bad packet shouldn't cost a whole logging interval. Retry policy is
    # kept here (logger level) rather than inside link_protocol.py, which
    # only knows how to make one clean attempt.
    max_attempts = 3
    last_exc: Exception | None = None
    fields: list[link_protocol.SnapshotField] = []
    for attempt in range(1, max_attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        timeout = max(1.0, remaining)
        try:
            fields = client.get_data_snapshot(overall_timeout=timeout)
            last_exc = None
            break
        except (link_protocol.Kestrel5400Error, hid.HIDException) as exc:
            last_exc = exc
            if attempt < max_attempts and deadline - time.monotonic() > 1.0:
                time.sleep(0.5)
    if last_exc is not None:
        raise RuntimeError(f"Kestrel 5400: {last_exc} (after {max_attempts} attempts)") from last_exc

    by_code = {f.field_code: f for f in fields}

    def _get(code_str: str) -> float:
        code = int(code_str)
        f = by_code.get(code)
        if f is None:
            available = ", ".join(f"{c}={fld.name}" for c, fld in by_code.items())
            raise RuntimeError(
                f"Kestrel 5400: configured field code {code} not present in "
                f"snapshot. Fields returned: {available}"
            )
        return float(f.value)

    raw_summary = "; ".join(f"{c}:{fld.name}={fld.value}" for c, fld in by_code.items())

    return MeterReading(
        wbgt_c=_get(field_wbgt),
        air_temp_c=_get(field_air),
        globe_temp_c=_get(field_globe),
        relative_humidity_pct=_get(field_rh),
        raw_line=raw_summary,
    )


def diagnose_kestrel5400(port: str, cfg: configparser.ConfigParser) -> None:
    """Dump every field the Kestrel 5400 reports in a Get Data Snapshot,
    with field code, best-guess name, and decoded value. Use this to find
    the real field codes for WBGT / Globe Temp before running 'collect'."""
    baud = cfg.getint("kestrel5400", "baud", fallback=38400)
    client = link_protocol.Kestrel5400(port=port, baud=baud)
    print(f"Requesting Get Data Snapshot from {port} @ {baud} baud ...")
    fields = client.get_data_snapshot(overall_timeout=15.0)
    if not fields:
        print("No fields returned.")
        return
    print(f"{'code':>6}  {'format':>6}  {'bytes':>5}  {'raw':<20}  {'name':<28}  value")
    for f in fields:
        print(f"{f.field_code:>6}  {f.format_code:>6}  {f.byte_size:>5}  "
              f"{f.raw.hex():<20}  {f.name:<28}  {f.value}")
    print(
        "\nMatch the WBGT and Globe Temp rows above (compare against a "
        "reference reading on the meter's own display), then set "
        "field_wbgt / field_globe_temp in wbgt.conf's [kestrel5400] section."
    )


# ---------------------------------------------------------------------------
# Meter dispatcher
# ---------------------------------------------------------------------------

METER_READERS = {
    "ht30": read_ht30,
    "kestrel5400": read_kestrel5400,
}


def read_meter(model: str, port: str, cfg: configparser.ConfigParser, timeout: int = 10) -> MeterReading:
    reader = METER_READERS.get(model.lower())
    if reader is None:
        raise ValueError(f"Unknown meter model '{model}'. Choose: {list(METER_READERS)}")
    # kestrel5400's NK USB-IR cable is a HID device (CP2110 bridge), not a
    # tty -- there is no /dev/ttyUSB* path for it to check (see
    # link_protocol.Cp2110Port). Only path-based meters need this check.
    if model.lower() != "kestrel5400" and not Path(port).exists():
        raise RuntimeError(f"Meter device not found: {port}")
    return reader(port, time.monotonic() + timeout, cfg)


# ---------------------------------------------------------------------------
# GPS reader (optional)
# ---------------------------------------------------------------------------

def _nmea_to_decimal(value: str, hemisphere: str) -> float:
    raw = float(value)
    degrees = int(raw / 100)
    minutes = raw - degrees * 100
    decimal = degrees + minutes / 60
    if hemisphere in ("S", "W"):
        decimal *= -1
    return decimal


def read_gps(port: str, last_fix: Optional[GpsFix], timeout: int = 12) -> Optional[GpsFix]:
    """
    Try to read a GPS fix.  Returns the new fix, the last known fix, or None.
    Never raises — all errors are swallowed so GPS absence never kills the loop.
    """
    if not Path(port).exists():
        return last_fix
    try:
        with _open_serial(port, 9600) as ser:
            ser.reset_input_buffer()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = ser.readline().decode("ascii", errors="ignore").strip()
                if not _NMEA_RE.match(raw):
                    continue
                fields = raw.split(",")
                if len(fields) < 7:
                    continue
                try:
                    return GpsFix(
                        latitude=_nmea_to_decimal(fields[3], fields[4]),
                        longitude=_nmea_to_decimal(fields[5], fields[6]),
                    )
                except (ValueError, IndexError):
                    continue
    except Exception:  # noqa: BLE001 – GPS is optional
        pass
    return last_fix


# ---------------------------------------------------------------------------
# CSV writer
# ---------------------------------------------------------------------------

def append_csv(
    output_dir: Path,
    ts: int,
    reading: MeterReading,
    fix: Optional[GpsFix],
    hostname: str,
) -> Path:
    date_part = datetime.fromtimestamp(ts).strftime("%Y%m%d")
    csv_path = output_dir / f"wbgt1_{date_part}.csv"
    output_dir.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists()
    with csv_path.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADERS)
        if write_header:
            writer.writeheader()
        writer.writerow({
            "timestamp": ts,
            "wbgt_c": f"{reading.wbgt_c:.1f}",
            "air_temp_c": f"{reading.air_temp_c:.1f}",
            "globe_temp_c": f"{reading.globe_temp_c:.1f}",
            "relative_humidity_pct": f"{reading.relative_humidity_pct:.1f}",
            "latitude": f"{fix.latitude:.6f}" if fix else "null",
            "longitude": f"{fix.longitude:.6f}" if fix else "null",
            "device_name": hostname,
            "raw_line": reading.raw_line,
        })
    return csv_path


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def load_config(config_path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "device":  {"model": "ht30", "port": "/dev/ttyUSB0"},
        "gps":     {"enabled": "true", "port": "/dev/ttyACM0"},
        "logging": {"output_dir": "output", "interval": "60"},
        "kestrel5400": {
            # baud CONFIRMED from NK doc 355204 p.106 ("IR Port" operates
            # at 38400 baud) -- not the 9600 originally assumed for HT30.
            "baud": "38400",
            # field_air_temp / field_rh CONFIRMED against 355204 Table 12
            # (Field Name Codes): Dry Bulb Temp=2, Relative Humidity=5.
            "field_air_temp": "2",
            "field_rh": "5",
            # field_globe_temp / field_wbgt are PRE-FILLED best guesses from
            # 355204 Table 12 (globe: code 4 "6-in Globe Temp" is the more
            # likely match for a WBGT-calculating meter vs code 31 "1-in
            # Globe Temp"; wbgt: code 27 "Wet Bulb Globe Temperature" is
            # the only WBGT entry in the table) -- but WHICH globe code the
            # 5400 actually reports, and whether it reports WBGT directly
            # at all, is NOT confirmed. Run `diagnose` against the real
            # meter before trusting these for `collect`/`once`.
            "field_globe_temp": "4",
            "field_wbgt": "27",
        },
    })
    if config_path.exists():
        cfg.read(config_path)
    else:
        print(f"WARNING: config file not found ({config_path}), using defaults", file=sys.stderr)
    return cfg


# ---------------------------------------------------------------------------
# Main collector
# ---------------------------------------------------------------------------

class WbgtLogger:
    def __init__(self, cfg: configparser.ConfigParser, config_path: Path) -> None:
        self.cfg = cfg
        self.model = cfg.get("device", "model").strip().lower()
        self.meter_port = cfg.get("device", "port").strip()
        self.gps_enabled = cfg.getboolean("gps", "enabled")
        self.gps_port = cfg.get("gps", "port").strip()
        self.interval = cfg.getint("logging", "interval")
        output_rel = cfg.get("logging", "output_dir").strip()
        base = config_path.parent
        self.output_dir = (base / output_rel).resolve()
        self.hostname = socket.gethostname().split(".")[0]
        self.last_fix: Optional[GpsFix] = None
        self._stop = False
        signal.signal(signal.SIGINT, self._handle_stop)
        signal.signal(signal.SIGTERM, self._handle_stop)

    def _handle_stop(self, signum: int, _frame: object) -> None:
        self._stop = True

    def collect_once(self) -> None:
        reading = read_meter(self.model, self.meter_port, self.cfg)
        ts = int(time.time())
        if self.gps_enabled:
            self.last_fix = read_gps(self.gps_port, self.last_fix)
        csv_path = append_csv(self.output_dir, ts, reading, self.last_fix, self.hostname)
        gps_str = (
            f"{self.last_fix.latitude:.6f},{self.last_fix.longitude:.6f}"
            if self.last_fix else "null"
        )
        print(
            f"[{datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')}] "
            f"WBGT={reading.wbgt_c:.1f}C  Air={reading.air_temp_c:.1f}C  "
            f"Globe={reading.globe_temp_c:.1f}C  RH={reading.relative_humidity_pct:.1f}%  "
            f"GPS={gps_str}  host={self.hostname}  →  {csv_path}"
        )

    def run(self) -> int:
        print(
            f"Starting WBGT logger  model={self.model}  port={self.meter_port}  "
            f"gps_enabled={self.gps_enabled}  interval={self.interval}s  "
            f"output={self.output_dir}  host={self.hostname}"
        )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        while not self._stop:
            tick_start = time.time()
            try:
                self.collect_once()
            except Exception as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
            if self._stop:
                break
            next_tick = (int(tick_start) // self.interval + 1) * self.interval
            sleep_for = max(0.0, next_tick - time.time())
            time.sleep(sleep_for)
        print("WBGT logger stopped.")
        return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="WBGT CSV logger")
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG,
        help=f"Path to config file (default: {DEFAULT_CONFIG})",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("collect", help="Run continuous logging (default)")
    sub.add_parser("once", help="Capture one reading and exit")
    sub.add_parser(
        "diagnose",
        help="Kestrel 5400 only: dump every field code/name/value from a "
             "live snapshot, to identify field_wbgt/field_globe_temp for wbgt.conf",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)

    if args.cmd == "diagnose":
        model = cfg.get("device", "model").strip().lower()
        port = cfg.get("device", "port").strip()
        if model != "kestrel5400":
            print("diagnose is only meaningful for model=kestrel5400", file=sys.stderr)
            return 1
        diagnose_kestrel5400(port, cfg)
        return 0

    logger = WbgtLogger(cfg, args.config)

    if args.cmd == "once":
        logger.collect_once()
        return 0
    return logger.run()


if __name__ == "__main__":
    raise SystemExit(main())
