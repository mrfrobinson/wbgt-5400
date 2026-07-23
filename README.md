# WBGT CSV Logger

Logs WBGT (Wet Bulb Globe Temperature) meter readings to date-stamped CSV
files, with optional GPS tagging. Written in Python.

## Supported meters

Set in `wbgt.conf`:

| Meter | `model =` value | Notes |
|---|---|---|
| Extech HT30 | `ht30` | Plain USB-serial text protocol |
| Kestrel 5400 (NK USB-IR cable) | `kestrel5400` | See "How the Kestrel 5400 connection works" below |

---

## Quick start

```bash
# 1. Clone and enter the repo
git clone <this-repo-url> wbgt-5400
cd wbgt-5400

# 2. Add your user to the groups needed for serial + HID device access,
#    then re-login (or reboot) for it to take effect
sudo usermod -aG dialout,plugdev "$USER"

# 3. Install Python dependencies
python3 -m pip install --user -r requirements.txt
# or: sudo apt-get install -y python3-serial python3-hid

# 4. Create your local config from the template
cp wbgt.conf.example wbgt.conf

# 5. Plug in your meter (and GPS, if using one), then auto-detect ports
python3 detect_devices.py

# 6. Test a single reading
python3 wbgt-logger.py once

# 7. (Kestrel 5400 only, first time) confirm field codes against the meter's
#    own display -- see "Diagnosing Kestrel 5400 field codes" below
python3 wbgt-logger.py diagnose

# 8. Install as a systemd user service for continuous logging
mkdir -p ~/.config/systemd/user
cp wbgt-csv.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now wbgt-csv.service

# 9. Let it keep running after you log out / across reboots
sudo loginctl enable-linger "$USER"
```

---

## How the Kestrel 5400 connection works

The Kestrel 5400 doesn't speak a simple text protocol like the HT30 -- it
speaks Nielsen-Kellerman's binary "LiNK" protocol (HDLC framing + CRC-16,
request/response commands), implemented in `link_protocol.py`.

**Important:** the NK USB-IR cable is *not* a standard USB-serial adapter.
It enumerates as a **HID device** (`lsusb` shows "Silicon Labs Kestrel
Infrared to USB Interface", vendor `0x10c4` / product `0x0892`), built on a
Silicon Labs CP2110 HID-to-UART bridge chip -- confirmed by reading its
"Get Version" HID feature report, which returns part number `0x0A`, the
CP2110's own signature (Silicon Labs AN434). There is **no `/dev/ttyUSB0`**
for this cable at all. `link_protocol.Cp2110Port` talks to it directly via
HID reports (auto-detected by USB vendor/product ID -- no port
configuration needed), not through pyserial.

The IR port itself is on the **back of the Kestrel 5400 unit**. It needs
fairly close, direct line-of-sight alignment with the cable's IR window to
communicate, and works best out of direct sunlight (bright ambient IR/UV
can swamp the receiver). If `diagnose` or `collect` times out waiting for a
response:

1. Confirm the meter is powered on with an active reading on its display
   (not asleep or in a menu), and its data-link/IR setting isn't disabled.
2. Hold the cable tip flush against the back of the unit, in a dim area.
3. If you have another cable or unit, swap to help isolate a hardware
   fault vs. a positioning issue.
4. To confirm the cable is physically emitting at all: point a phone
   camera at the cable tip while `diagnose` is running -- phone camera
   sensors can see near-infrared light (the same trick used to test TV
   remotes), even though it's invisible to the naked eye.

### Field codes

The `[kestrel5400]` section of `wbgt.conf` maps NK's numeric field codes to
the CSV columns:

```ini
field_air_temp   = 2   # Dry Bulb Temp
field_rh         = 5   # Relative Humidity
field_globe_temp = 4   # 6-in Globe Temp
field_wbgt       = 27  # Wet Bulb Globe Temperature
```

These four values are confirmed correct against a real Kestrel 5400 (its
own on-screen WBGT/Globe Temp/Air/RH readings matched what `diagnose`
reported). They come from NK document 355204 ("LiNK Communications
Protocol", Table 12, "Field Name Codes") and should hold for the whole
5400 line, but if you ever see mismatched values, re-run `diagnose` and
compare against the meter's display -- NK's Table 12 lists two possible
globe-temp codes (`4` = "6-in Globe Temp", `31` = "1-in Globe Temp") for
different globe sizes.

---

## Auto-detecting ports (`detect_devices.py`)

```bash
python3 detect_devices.py           # detect hardware and update wbgt.conf
python3 detect_devices.py --dry-run # detect and print only, don't write
```

It looks for:
- The Kestrel 5400 USB-IR cable (HID vendor/product `0x10c4:0x0892`) -- if
  found, sets `model = kestrel5400`.
- Otherwise, a generic USB-serial adapter on `/dev/ttyUSB*` -- assumed to
  be an HT30, since the HT30 doesn't identify itself over USB. Verify
  manually if you have other USB-serial devices attached.
- A GPS receiver, preferring a u-blox USB vendor ID match, falling back to
  a description match ("gps"/"gnss"/"u-blox"). If found, sets `gps.port`
  and `gps.enabled = true`.

It only ever edits the `model`/`port`/`enabled` values -- all comments and
the rest of the file are left untouched.

---

## Configuration reference

```ini
[device]
model = ht30          # ht30 | kestrel5400
port  = /dev/ttyUSB0  # only used for ht30; ignored for kestrel5400

[gps]
enabled = true         # false = skip GPS entirely, no crash
port    = /dev/ttyACM0

[logging]
output_dir = output    # relative to this folder
interval   = 60        # seconds between readings

[kestrel5400]
baud             = 38400
field_air_temp   = 2
field_rh         = 5
field_globe_temp = 4
field_wbgt       = 27
```

GPS is optional -- if the device is missing or hasn't gotten a satellite
fix yet, the `latitude`/`longitude` CSV columns are written as `null` and
the logger keeps running. Note that a GPS receiver can be plugged in and
communicating perfectly while still reporting "no fix" (check
`$GPRMC`/`$GPGGA` NMEA sentences for the `A`/`V` fix-status flag) --  it
needs a clear view of the sky and can take a few minutes for a cold-start
lock outdoors.

---

## CSV output

Daily files written to `output/`:

```
output/wbgt1_YYYYMMDD.csv
```

| Column | Description |
|---|---|
| `timestamp` | Unix epoch (seconds) |
| `wbgt_c` | WBGT index (°C) |
| `air_temp_c` | Dry-bulb air temperature (°C) |
| `globe_temp_c` | Globe temperature (°C) |
| `relative_humidity_pct` | Relative humidity (%) |
| `latitude` | GPS latitude, or `null` if no fix |
| `longitude` | GPS longitude, or `null` if no fix |
| `device_name` | Hostname of the logging device |
| `raw_line` | Raw reading (HT30: raw serial line; Kestrel: full decoded field dump) |

---

## Run manually

```bash
# One reading and exit
python3 wbgt-logger.py once

# Continuous logging (Ctrl-C to stop)
python3 wbgt-logger.py collect

# Use an alternate config file
python3 wbgt-logger.py --config /path/to/other.conf collect
```

## Diagnosing Kestrel 5400 field codes

```bash
python3 wbgt-logger.py diagnose
```

Requires `model = kestrel5400` and the cable connected. Sends a live "Get
Data Snapshot" and prints every field the meter returns: field code, NK
unit/format code, raw bytes, decoded value, and best-guess name -- so you
can match them against the meter's own display and confirm
`field_globe_temp`/`field_wbgt` in `wbgt.conf`.

## Service management

```bash
# Check status
systemctl --user status wbgt-csv.service

# View live logs
journalctl --user -u wbgt-csv.service -f

# Restart after a config change
systemctl --user restart wbgt-csv.service

# Stop
systemctl --user stop wbgt-csv.service
```

If the service needs to keep running after you log out (e.g. a headless
Pi), enable linger once:

```bash
sudo loginctl enable-linger "$USER"
```

---

## Uploading CSVs elsewhere (optional)

`upload.sh.example` is a template for pushing yesterday's CSV to a remote
server over SFTP. Copy it to `upload.sh` (gitignored, so your real
host/credentials never get committed), fill in the remote details (or set
the matching `WBGT_UPLOAD_*` environment variables), and wire it into cron
or a systemd timer if you want a daily push.

---

## Troubleshooting

**"Meter device not found"** -- for `ht30`, check `port` in `wbgt.conf`
points at a real device (`ls /dev/ttyUSB*`). For `kestrel5400`, the cable
is auto-detected by USB ID and `port` is ignored; check `lsusb | grep
10c4` shows the cable, and re-run `detect_devices.py`.

**Kestrel 5400 `diagnose`/`collect` times out** -- see "How the Kestrel
5400 connection works" above; this is almost always alignment, ambient
light, or the meter being asleep, not a software issue, since the framing
is verified byte-for-byte against NK's own reference source and worked
examples.

**Works indoors but fails consistently outdoors in direct sun** --
confirmed on real hardware: direct sunlight is IR-rich enough to blind the
receiver outright (A/B tested repeatedly -- shielding the connection point
from direct sun with a hand/jacket made `diagnose` succeed immediately;
removing the shield made it fail again, every time). For a permanent
outdoor mount, put a small opaque hood/sleeve over the connection point
(heat-shrink tubing, dark tape, a small 3D-printed shade) that blocks
ambient sun without blocking the direct line-of-sight between the cable
tip and the meter's IR window, and orient the pair so the sun isn't
shining straight into the connector. `collect` already retries every
interval and just logs a warning on a failed cycle rather than crashing,
so once shaded it recovers on its own with no restart needed.

**Permission denied opening the HID device or serial port** -- make sure
your user is in the `dialout` (serial) and `plugdev` (HID) groups, then
log out and back in:

```bash
sudo usermod -aG dialout,plugdev "$USER"
```
