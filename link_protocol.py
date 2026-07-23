"""
link_protocol.py -- Implementation of the Nielsen-Kellerman (NK) "LiNK"
serial protocol for talking to a Kestrel 5400 over the NK USB-IR cable.

Built from NK document 355204 - LiNK Communications Protocol, Rev AC
(Dec 19, 2025) -- this is the *actual* core protocol spec. It ships as one
of the uploaded PDFs but is 157 pages / ~3MB and did not make it into the
chat context as extracted text; it WAS read directly off disk with
pdftotext during development, and every detail below is taken from it
directly (page numbers noted where useful). See NOTES_FOR_CLAUDE.md for
the full account of what was verified and how.

-------------------------------------------------------------------------
CONFIRMED FROM 355204 Rev AC (not guessed):

  * HDLC framing exactly as implemented here (355204 p.23, "Overview of
    HDLC Framing"): FCS = standard CRC-16 (RFC 1662 / CRC-16/X-25,
    poly 0x1021, init 0xFFFF, refin/refout, xorout 0xFFFF), appended
    little-endian, THEN the whole thing (payload+FCS) is byte-stuffed
    (0x7E and 0x7D bytes -> 0x7D, byte XOR 0x20), wrapped in 0x7E flags.
    The doc's own worked example (p.24, Table 7 and Table 8) was
    reproduced byte-for-byte by this module during testing.

  * Packet header (355204 p.20, Table 1): [2B type LE][2B data_size LE][data]
  * Packet Type Codes (355204 p.24, Table 9):
        Command=0, Metadata Start=1, Metadata=2, Data=3, Ack=4, Nack=5
    ("Metadata" packets append to previously-received field descriptors;
    "Metadata Start" packets discard old descriptors and start fresh --
    doesn't matter for a single Get Data Snapshot exchange, so both are
    treated the same way here.)
  * Ack payload = 2-byte command code being acked, or 0xFFFF if N/A
    (355204 p.21, Table 2).
  * Nack payload = 2B command code + 2B reason code + optional info
    (355204 p.21, Table 3). Reason codes in 355204 p.24 Table 10.
  * Command packet code 18 = "Data: End of Data" (355204 p.25, Table 11).
  * Metadata packet fields (355204 p.22, Table 5): repeating
        [2B Field Name Code][2B Field Units Code][2B Field Size]
  * Field Name Codes (355204 p.33-36, Table 12) -- this is the ACTUAL
    field code table. Confirms (among others):
        0  Timestamp                 2  Dry Bulb Temp
        4  6-in Globe Temp           5  Relative Humidity
        10 Heat Index                11 Dew Point
        27 Wet Bulb Globe Temperature (WBGT)
        31 1-in Globe Temp           71 CRC Checksum
        78 Latitude
  * Field Unit Codes (355204 p.37-39, Table 13) -- these are the
    "format_code" values seen in metadata descriptors, e.g.:
        27 = Percent * 100 (uint16)      28 = Degrees C * 100 (int16)
        36 = Bluetooth Date Time (uint56, i.e. 7 bytes)
    Decoding is now done generically FROM this table rather than by
    guessing divisors per field -- see FORMAT_TABLE / decode_field_value().
  * IR interface (355204 p.106, "IR Port"): the NK USB-IR cable operates
    at **38400 baud**, not 9600. (The original HT30-era code/comments
    assumed 9600 -- that was wrong for the 5400's IR cable specifically.)
    "If you have not communicated with the K5 in more than 10 seconds, a
    garbage 'wakeup' byte must be sent prior to actual data ... NK
    recommends sending 0x41 (ASCII 'A')." This module always sends that
    wakeup byte before the first command of a session, since we can't
    know the device's idle state across script invocations.
  * Kestrel 5000-family (5400 included) IR packet timeout: 1 second
    (355204 p.65, Appendix A "Kestrel 5000 Statistics" -- the 5400 is a
    5000-family device per the model table on p.77/Table 86). Max HDLC
    frame length 512 bytes.
  * The Mass Data / IR transfer itself is NOT encrypted and requires NO
    authentication under normal operation (355204 p.105, Appendix E).
    The separate LiNK Security Protocol document (355205) is an optional
    add-on for third-party BLE accessories authenticating themselves TO a
    Kestrel -- it does not apply to a host reading data FROM the meter
    over the IR cable, so no AES/challenge-response handshake is needed
    here.

STILL UNVERIFIED AGAINST REAL HARDWARE (see NOTES_FOR_CLAUDE.md):
  * Whether the 5400 you have actually reports field code 4 ("6-in Globe
    Temp") vs 31 ("1-in Globe Temp") for its physical globe sensor, and
    whether it reports WBGT (27) directly or expects the host to compute
    it from Dry Bulb / Globe / RH. Table 12 lists both globe variants and
    doesn't say which the 5400 uses -- 355204 didn't have a per-model
    field list the way 355207 did for the 5000/DROP/Basic. RUN `diagnose`
    (see wbgt-logger.py) AGAINST THE REAL METER FIRST and confirm the
    codes it actually reports before trusting `collect`/`once`.
  * Whether Get Data Snapshot on the 5400 IR port is gated behind any
    device-side "connect"/wake sequence beyond the single wakeup byte.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import hid

# ---------------------------------------------------------------------------
# HDLC framing + CRC-16/X-25 FCS  (355204 p.23-24)
# ---------------------------------------------------------------------------

FLAG = 0x7E
ESC = 0x7D
ESC_XOR = 0x20

WAKEUP_BYTE = b"\x41"  # ASCII 'A', per 355204 p.106 "IR Port"

# Packet Type Codes (355204 p.24, Table 9)
PT_COMMAND = 0x0000
PT_METADATA_START = 0x0001
PT_METADATA = 0x0002
PT_DATA = 0x0003
PT_ACK = 0x0004
PT_NACK = 0x0005

# Command Codes (355204 p.25, Table 11) relevant to us
CMD_GET_DATA_SNAPSHOT = 0x0000  # "RESERVED - See 355207" == Get Data Snapshot (355207 Table 3)
CMD_END_OF_DATA = 0x0012        # 18 decimal, "Data: End of Data"

NACK_REASONS = {  # 355204 p.24, Table 10
    0: "Bad Checksum/Resend Packet", 1: "Short Packet", 2: "Packet Timeout",
    3: "Bad Command", 4: "Unexpected Packet Type", 5: "Bootloader: Not in Bootloader Mode",
    6: "Invalid Packet Sequence", 7: "Bootloader: Flash I/O Error", 8: "Bootloader Model #Error",
    9: "Bootloader Serial # Error", 10: "Feature Not Present", 11: "Bad Data",
    12: "Data Not Available", 13: "Feature Not Available", 14: "Unspecified Error",
    15: "Invalid Advertising Data", 16: "SoftDevice Busy", 17: "Invalid State",
}


def crc16_x25(data: bytes) -> int:
    """CRC-16/X-25 == the CRC-16 used by RFC 1662 HDLC framing that 355204
    p.23 points to. poly=0x1021, init=0xFFFF, refin=True, refout=True,
    xorout=0xFFFF. Verified byte-for-byte against 355204's own worked
    examples (p.24, Tables 7 & 8) during development."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0x8408  # reversed poly 0x1021
            else:
                crc >>= 1
    return (~crc) & 0xFFFF


def hdlc_stuff(payload: bytes) -> bytes:
    out = bytearray()
    for b in payload:
        if b in (FLAG, ESC):
            out.append(ESC)
            out.append(b ^ ESC_XOR)
        else:
            out.append(b)
    return bytes(out)


def hdlc_unstuff(payload: bytes) -> bytes:
    out = bytearray()
    it = iter(payload)
    for b in it:
        if b == ESC:
            nxt = next(it, None)
            if nxt is None:
                break
            out.append(nxt ^ ESC_XOR)
        else:
            out.append(b)
    return bytes(out)


def encode_frame(packet_type: int, data: bytes) -> bytes:
    """Build a full HDLC frame: 7E <stuffed(type+len+data+fcs)> 7E."""
    header = packet_type.to_bytes(2, "little") + len(data).to_bytes(2, "little")
    body = header + data
    fcs = crc16_x25(body)
    body_with_fcs = body + fcs.to_bytes(2, "little")
    stuffed = hdlc_stuff(body_with_fcs)
    return bytes([FLAG]) + stuffed + bytes([FLAG])


@dataclass
class LinkPacket:
    packet_type: int
    data: bytes


class FrameError(Exception):
    pass


def decode_frame(raw_frame: bytes) -> LinkPacket:
    """Decode a single HDLC frame's contents (WITHOUT the surrounding 0x7E flags)."""
    unstuffed = hdlc_unstuff(raw_frame)
    if len(unstuffed) < 6:
        raise FrameError(f"frame too short: {unstuffed.hex()}")
    packet_type = int.from_bytes(unstuffed[0:2], "little")
    length = int.from_bytes(unstuffed[2:4], "little")
    data = unstuffed[4:4 + length]
    fcs_received = int.from_bytes(unstuffed[4 + length:4 + length + 2], "little")
    if len(data) != length:
        raise FrameError(f"length mismatch: expected {length}, got {len(data)}")
    fcs_calc = crc16_x25(unstuffed[0:4 + length])
    if fcs_calc != fcs_received:
        raise FrameError(
            f"FCS mismatch: calc=0x{fcs_calc:04x} recv=0x{fcs_received:04x} "
            f"raw={unstuffed.hex()}"
        )
    return LinkPacket(packet_type=packet_type, data=data)


# ---------------------------------------------------------------------------
# Serial framing reader -- pulls raw 0x7E-delimited frames off the wire
# ---------------------------------------------------------------------------

class FrameReader:
    """Reads raw bytes from a serial port and yields de-stuffed LinkPacket
    objects as complete 0x7E ... 0x7E frames arrive."""

    def __init__(self, ser: "Cp2110Port"):
        self.ser = ser
        self._buf = bytearray()

    def read_packet(self, timeout: float) -> Optional[LinkPacket]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.ser.read(64)
            if chunk:
                self._buf.extend(chunk)
            while True:
                start = self._buf.find(bytes([FLAG]))
                if start == -1:
                    self._buf.clear()
                    break
                end = self._buf.find(bytes([FLAG]), start + 1)
                if end == -1:
                    del self._buf[:start]
                    break
                raw = bytes(self._buf[start + 1:end])
                del self._buf[:end + 1]
                if not raw:
                    continue  # consecutive flags (idle fill) -- keep scanning
                try:
                    return decode_frame(raw)
                except FrameError:
                    continue  # corrupt frame -- drop and keep looking
        return None


# ---------------------------------------------------------------------------
# Field Name Codes (355204 p.33-36, Table 12) -- the FULL table as printed.
# ---------------------------------------------------------------------------

FIELD_NAMES: dict[int, str] = {
    0: "timestamp", 1: "battery_percentage", 2: "dry_bulb_temp_c",
    3: "wet_bulb_temp_c", 4: "globe_temp_6in_c", 5: "relative_humidity_pct",
    6: "barometric_pressure", 7: "altitude", 8: "station_pressure",
    9: "wind_speed", 10: "heat_index_c", 11: "dew_point_c",
    12: "moisture_content", 13: "humidity_ratio", 14: "density_altitude",
    15: "relative_air_density", 16: "air_flow", 18: "air_speed",
    20: "crosswind", 21: "evaporation_rate", 22: "headwind",
    23: "compass_magnetic_direction", 24: "na_wet_bulb_temp_c",
    25: "compass_true_direction", 26: "thermal_work_limit",
    27: "wbgt_c", 28: "wind_chill_c", 29: "delta_t", 30: "air_density",
    31: "globe_temp_1in_c", 58: "thi", 59: "heat_load_index",
    60: "range", 61: "inclination_angle", 62: "direction_of_fire",
    63: "elevation", 64: "windage", 65: "pig", 66: "thi_nrc", 67: "thi_yousef",
    68: "ahlu_1", 69: "ahlu_2", 70: "ahlu_3", 71: "crc_checksum",
    72: "byte_pad", 73: "discomfort_index", 74: "max_wind_speed",
    75: "avg_wind_speed", 76: "raw_rh", 77: "temp_corrected_rh",
    78: "latitude", 95: "flags_16", 96: "battery_voltage",
    97: "battery_temperature", 98: "battery_charge_current",
    99: "processor_temperature", 143: "dry_bulb_raw_counts",
    144: "globe_raw_counts", 145: "hs_dry_bulb_temp_kmet",
    146: "vapor_pressure_deficit", 151: "humidex_canada",
    0xFFFF: "none",
}

# Field Unit Codes (355204 p.37-39, Table 13) -- (label, signed, divisor).
# The actual byte size always comes from the metadata descriptor's
# byte_size field, not from this table.
FORMAT_TABLE: dict[int, tuple[str, bool, float]] = {
    0: ("uint8", False, 1), 1: ("int8", True, 1),
    2: ("uint16", False, 1), 3: ("int16", True, 1),
    4: ("uint32", False, 1), 5: ("int32", True, 1),
    6: ("uint64", False, 1), 7: ("int64", True, 1),
    8: ("float32", False, 1), 9: ("float64", False, 1),
    10: ("ascii_string", False, 1),
    25: ("seconds", False, 1), 26: ("gps_time", False, 1),
    27: ("percent_x100", False, 100), 28: ("degrees_c_x100", True, 100),
    31: ("millibars_x10", False, 10), 36: ("bluetooth_datetime", False, 1),
    37: ("meters_x100_int24", True, 100), 38: ("g_per_kg_x100_uint24", False, 100),
    39: ("kg_per_m3_x1000", False, 1000), 40: ("newtons_x10", True, 10),
    41: ("arc_degrees_x100", True, 100), 42: ("arc_degrees_per_sec_x100", True, 100),
    43: ("milliseconds", False, 1), 44: ("m3_per_s_x1000_uint24", False, 1000),
    45: ("joules_x10", False, 10), 46: ("arc_degrees_int8", True, 1),
    47: ("arc_degrees_uint8", False, 1), 48: ("watts_x10", False, 10),
    53: ("kg_per_m2_h_x100", False, 100), 56: ("m_per_s_x1000", False, 1000),
    57: ("percent_x10", False, 10), 59: ("degrees_direction", False, 1),
    60: ("meters_x10_int24", True, 10), 61: ("w_per_m2_x10", False, 10),
    62: ("degrees_c_x100_int24", True, 100), 63: ("m_per_s_x1000_int24", True, 1000),
    64: ("diff_degrees_c_x100", True, 100), 65: ("centimeters_x10", False, 10),
    66: ("meters_x100_uint24", False, 100), 68: ("degrees_x1000_int24", True, 1000),
    69: ("unitless_x100", True, 100), 93: ("uint24", False, 1),
    94: ("meters_int16", True, 1), 96: ("celsius", True, 1),
    97: ("fahrenheit", True, 1), 98: ("celsius_diff", True, 1),
    99: ("fahrenheit_diff", True, 1), 101: ("percent", False, 1),
    120: ("unitless_thi", False, 1), 121: ("unitless_ahlu", False, 1),
    0xFFFF: ("none", False, 1),
}


def decode_field_value(raw: bytes, field_code: int, format_code: int):
    """Decode a raw field value using the Field Unit Code (format_code)
    from the metadata descriptor, per 355204 Table 13. Falls back to a
    raw-hex string for formats we haven't tabulated (e.g. ASCII strings,
    Bluetooth Date Time) or unexpected sizes."""
    label, signed, divisor = FORMAT_TABLE.get(format_code, (None, None, None))

    if format_code == 36:  # Bluetooth Date Time -- surface as hex, not needed for WBGT
        return raw.hex()
    if format_code == 10:  # ASCII string
        return raw.decode("ascii", errors="replace").rstrip("\x00")
    if label is None or len(raw) not in (1, 2, 3, 4, 8):
        return raw.hex()

    val = int.from_bytes(raw, "little", signed=bool(signed))
    if divisor and divisor != 1:
        return val / divisor
    return val


# ---------------------------------------------------------------------------
# CP2110 HID-to-UART transport
# ---------------------------------------------------------------------------
# The NK USB-IR cable does NOT enumerate as a CDC-ACM/FTDI-style serial port
# (there is no /dev/ttyUSB* for it) -- confirmed on real hardware. It shows
# up as a HID device (`lsusb`: "Silicon Labs Kestrel Infrared to USB
# Interface", vendor 0x10c4, product 0x0892, manufacturer string
# "Nielsen-Kellerman") because it's built on a Silicon Labs CP2110
# HID-to-UART bridge chip with a custom PID/strings. Confirmed by reading
# the CP2110 "Get Version" feature report (0x46), which returned part
# number 0x0A -- exactly the CP2110's own signature per Silicon Labs AN434
# ("CP2110/4 HID USB-to-UART API Specification"). pyserial can't open this
# device at all, so Kestrel5400 talks to it directly via HID feature/data
# reports instead of a serial.Serial port.

CP2110_VID = 0x10C4
CP2110_PID = 0x0892

_CP2110_REPORT_UART_ENABLE = 0x41    # Get/Set Feature, 1 data byte
_CP2110_REPORT_UART_CONFIG = 0x50    # Get/Set Feature, 8 data bytes
# UART Data reports use Report IDs 0x01-0x3F directly (per Silicon Labs
# AN434 sec. 6: "Report IDs 0x01-0x3F are used to transmit UART data...
# the report ID indicates the number of data bytes being transferred, not
# including the Report ID itself"). There is NO separate length byte --
# the Report ID *is* the byte count. (An earlier version of this code
# wrongly added an extra length byte after a fixed Report ID 0x01, which
# silently corrupted every frame sent to the meter -- confirmed against
# AN434's own report tables after two different physical 5400 units +
# cables both got zero response with the old framing.)
_CP2110_MAX_DATA_BYTES = 0x3F  # 63


class Cp2110Port:
    """Minimal pyserial.Serial-compatible wrapper (write/read/flush/
    reset_input_buffer/context-manager) around a CP2110 HID-to-UART bridge,
    confirmed against the real NK USB-IR cable (see module docstring above).
    """

    def __init__(self, baudrate: int = 38400, timeout: float = 1.0):
        self.timeout = timeout
        try:
            self._dev = hid.Device(vid=CP2110_VID, pid=CP2110_PID)
        except hid.HIDException as exc:
            raise Kestrel5400Error(
                f"Kestrel USB-IR cable not found (expected HID device "
                f"vid=0x{CP2110_VID:04x} pid=0x{CP2110_PID:04x}, a Silicon "
                f"Labs CP2110 bridge). Check the cable is plugged in. "
                f"Original error: {exc}"
            ) from exc
        cfg = (
            bytes([_CP2110_REPORT_UART_CONFIG])
            + baudrate.to_bytes(4, "big")
            + bytes([0x00, 0x00, 0x03, 0x00])  # parity=none, flow=none, 8 data bits, 1 stop bit
        )
        self._dev.send_feature_report(cfg)
        self._dev.send_feature_report(bytes([_CP2110_REPORT_UART_ENABLE, 0x01]))
        self.reset_input_buffer()

    def write(self, data: bytes) -> int:
        for i in range(0, len(data), _CP2110_MAX_DATA_BYTES):
            chunk = data[i:i + _CP2110_MAX_DATA_BYTES]
            self._dev.write(bytes([len(chunk)]) + chunk)  # Report ID == byte count
        return len(data)

    def flush(self) -> None:
        pass  # HID output reports are sent synchronously by write()

    def reset_input_buffer(self) -> None:
        while self._dev.read(64, timeout=10):
            pass

    def read(self, size: int = 1) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + self.timeout
        while len(out) < size and time.monotonic() < deadline:
            remain_ms = max(1, int((deadline - time.monotonic()) * 1000))
            report = self._dev.read(64, timeout=remain_ms)
            if report:
                n = report[0]  # Report ID == byte count, no separate length byte
                out.extend(report[1:1 + n])
        return bytes(out)

    def close(self) -> None:
        try:
            self._dev.send_feature_report(bytes([_CP2110_REPORT_UART_ENABLE, 0x00]))
        except hid.HIDException:
            pass
        self._dev.close()

    def __enter__(self) -> "Cp2110Port":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Kestrel 5400 client
# ---------------------------------------------------------------------------

@dataclass
class SnapshotField:
    field_code: int
    format_code: int
    byte_size: int
    raw: bytes
    value: object
    name: str


class Kestrel5400Error(RuntimeError):
    pass


class Kestrel5400:
    """Talks NK LiNK protocol to a Kestrel 5400 over the IR-Link USB cable.

    Default baud is 38400 (confirmed, 355204 p.106 "IR Port") -- override
    in wbgt.conf's [kestrel5400] `baud` setting if your specific cable/unit
    needs something different.
    """

    def __init__(self, port: str, baud: int = 38400, timeout: float = 1.0):
        self.port = port  # kept for logging/back-compat; the cable is a HID
        self.baud = baud  # device auto-detected by VID/PID, not a tty path
        self.timeout = timeout

    def _send_wakeup(self, ser: Cp2110Port) -> None:
        # 355204 p.106: send a garbage wakeup byte (0x41) if it's been more
        # than 10s since the last transmission, or the first byte of the
        # real command may be missed while the IR port wakes up. We always
        # send it since each script invocation opens a fresh connection.
        ser.write(WAKEUP_BYTE)
        ser.flush()
        time.sleep(0.05)

    def _send_command(self, ser: Cp2110Port, command_code: int) -> None:
        frame = encode_frame(PT_COMMAND, command_code.to_bytes(2, "little"))
        ser.write(frame)
        ser.flush()

    def _send_ack(self, ser: Cp2110Port, ack_data: bytes) -> None:
        frame = encode_frame(PT_ACK, ack_data)
        ser.write(frame)
        ser.flush()

    def get_data_snapshot(self, overall_timeout: float = 15.0) -> list[SnapshotField]:
        """Send 'Get Data Snapshot' (command 0, per 355207 Table 3) and
        return the decoded field list.

        Protocol sequence (355207 Rev G 'Get Data Snapshot' example,
        packet types per 355204 Table 9):
          host -> device: Command 0
          device -> host: Ack (data = 0x0000)
          device -> host: one or more Metadata Start/Metadata packets  (host Acks each)
          device -> host: one or more Data packets                     (host Acks each)
          device -> host: command packet, code 18 = End of Data        (host Acks it)
        """
        with Cp2110Port(baudrate=self.baud, timeout=self.timeout) as ser:
            ser.reset_input_buffer()
            self._send_wakeup(ser)
            reader = FrameReader(ser)
            deadline = time.monotonic() + overall_timeout

            self._send_command(ser, CMD_GET_DATA_SNAPSHOT)

            pkt = reader.read_packet(timeout=max(0.1, deadline - time.monotonic()))
            if pkt is None:
                raise Kestrel5400Error("timed out waiting for Ack of Get Data Snapshot")
            if pkt.packet_type == PT_NACK:
                raise Kestrel5400Error(f"device NACKed Get Data Snapshot: {_describe_nack(pkt.data)}")
            if pkt.packet_type != PT_ACK:
                raise Kestrel5400Error(f"expected Ack of Get Data Snapshot, got type={pkt.packet_type}")

            field_descriptors: list[tuple[int, int, int]] = []
            data_bytes = bytearray()
            got_end_of_data = False

            while time.monotonic() < deadline and not got_end_of_data:
                pkt = reader.read_packet(timeout=max(0.1, deadline - time.monotonic()))
                if pkt is None:
                    raise Kestrel5400Error("timed out waiting for snapshot data")

                if pkt.packet_type in (PT_METADATA_START, PT_METADATA):
                    if pkt.packet_type == PT_METADATA_START:
                        field_descriptors = []
                    body = pkt.data
                    # "Metadata" (not "Start") packets are prefixed with a
                    # 2-byte packet number (355204 Table 5); "Metadata
                    # Start" is not. Detect by whether the remainder
                    # divides evenly by 6.
                    if pkt.packet_type == PT_METADATA and len(body) % 6 != 0:
                        body = body[2:]
                    if len(body) % 6 != 0:
                        raise Kestrel5400Error(f"metadata packet not a multiple of 6 bytes: {pkt.data.hex()}")
                    for i in range(0, len(body), 6):
                        chunk = body[i:i + 6]
                        fcode = int.from_bytes(chunk[0:2], "little")
                        fmt = int.from_bytes(chunk[2:4], "little")
                        size = int.from_bytes(chunk[4:6], "little")
                        field_descriptors.append((fcode, fmt, size))
                    self._send_ack(ser, b"\xff\xff")

                elif pkt.packet_type == PT_DATA:
                    data_bytes.extend(pkt.data)
                    self._send_ack(ser, b"\xff\xff")

                elif pkt.packet_type == PT_NACK:
                    raise Kestrel5400Error(f"device NACKed mid-transfer: {_describe_nack(pkt.data)}")

                elif pkt.packet_type == PT_COMMAND:
                    command_code = int.from_bytes(pkt.data, "little")
                    self._send_ack(ser, pkt.data)
                    if command_code == CMD_END_OF_DATA:
                        got_end_of_data = True

                else:
                    pass  # unknown/ignorable packet type

            if not got_end_of_data:
                raise Kestrel5400Error("did not receive End of Data before timeout")

            results: list[SnapshotField] = []
            offset = 0
            for fcode, fmt, size in field_descriptors:
                raw = bytes(data_bytes[offset:offset + size])
                offset += size
                value = decode_field_value(raw, fcode, fmt)
                name = FIELD_NAMES.get(fcode, f"unknown_field_{fcode}")
                results.append(SnapshotField(
                    field_code=fcode, format_code=fmt, byte_size=size,
                    raw=raw, value=value, name=name,
                ))
            return results


def _describe_nack(data: bytes) -> str:
    if len(data) < 4:
        return data.hex()
    cmd = int.from_bytes(data[0:2], "little")
    reason = int.from_bytes(data[2:4], "little")
    reason_str = NACK_REASONS.get(reason, f"reason {reason}")
    return f"command=0x{cmd:04x} reason={reason_str}"
