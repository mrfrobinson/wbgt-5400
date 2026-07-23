#!/usr/bin/env bash
# wbgt-logger.sh – Log Extech HT30 WBGT meter readings to date-stamped CSV files.
#
# HT30 serial format: W{wbgt}C:T{air}C:T{globe}C:H{humidity}%
# Example:            W25.3C:T27.1C:T38.6C:H54.2%
#
# GPS is optional. If WBGT_GPS_DEVICE is set and the device exists, latitude
# and longitude are populated; otherwise those columns are left blank.

set -euo pipefail

DEVICE="${WBGT_DEVICE:-/dev/ttyUSB0}"
GPS_DEVICE="${WBGT_GPS_DEVICE:-/dev/ttyACM0}"
OUTPUT_DIR="${WBGT_OUTPUT_DIR:-$(cd "$(dirname "$0")" && pwd)/output}"
INTERVAL="${WBGT_INTERVAL:-60}"
BAUD=9600
HOSTNAME_VAL="$(hostname -s)"
CSV_HEADERS="timestamp,wbgt_c,air_temp_c,globe_temp_c,relative_humidity_pct,latitude,longitude,device_name,raw_line"

# Persist the last known GPS fix across loop iterations.
LAST_LAT=""
LAST_LON=""

die() { echo "ERROR: $*" >&2; exit 1; }

configure_serial() {
    stty -F "$DEVICE" "$BAUD" raw -echo -echoe -echok cs8 -cstopb -parenb
}

# Flush stale buffer, then wait up to 10 s for a valid HT30 line.
read_ht30() {
    timeout 1 cat "$DEVICE" > /dev/null 2>&1 || true
    timeout 10 grep -m 1 -E 'W-?[0-9]+(\.[0-9]+)?C:T' "$DEVICE" 2>/dev/null \
        | tr -d '\r'
}

# Pull a single named field from a raw HT30 line.
# Line structure: W{wbgt}C:T{air}C:T{globe}C:H{humidity}%
parse_field() {
    local raw="$1" field="$2"
    case "$field" in
        wbgt)     echo "$raw" | sed 's/W\(-\?[0-9.]*\)C:.*/\1/' ;;
        air)      echo "$raw" | sed 's/.*C:T\(-\?[0-9.]*\)C:T.*/\1/' ;;
        globe)    echo "$raw" | sed 's/.*:T\(-\?[0-9.]*\)C:H.*/\1/' ;;
        humidity) echo "$raw" | sed 's/.*H\(-\?[0-9.]*\)%.*/\1/' ;;
    esac
}

# Try to get a GPS fix from a GPRMC/GNRMC NMEA sentence (up to 12 s).
# Sets LAST_LAT / LAST_LON on success; leaves them unchanged on failure.
# Returns the current lat/lon (possibly blank) via stdout: "lat lon"
read_gps() {
    if [ ! -e "$GPS_DEVICE" ]; then
        echo "$LAST_LAT $LAST_LON"
        return 0
    fi
    stty -F "$GPS_DEVICE" 9600 raw -echo -echoe -echok cs8 -cstopb -parenb 2>/dev/null || true

    local sentence
    sentence=$(timeout 12 grep -m 1 -E '^\$(GPRMC|GNRMC),[0-9]+(\.[0-9]+)?,A,' \
        "$GPS_DEVICE" 2>/dev/null | tr -d '\r') || true

    if [ -z "$sentence" ]; then
        echo "$LAST_LAT $LAST_LON"
        return 0
    fi

    # Convert NMEA DDDMM.MMMM + hemisphere to signed decimal degrees via awk.
    local coords
    coords=$(echo "$sentence" | awk -F, '
    function nmea2dec(val, hemi,    deg, mins) {
        deg  = int(val / 100)
        mins = val - deg * 100
        dec  = deg + mins / 60
        if (hemi == "S" || hemi == "W") dec *= -1
        return dec
    }
    {
        printf "%.6f %.6f", nmea2dec($4+0, $5), nmea2dec($6+0, $7)
    }') || true

    if [ -n "$coords" ]; then
        LAST_LAT="${coords%% *}"
        LAST_LON="${coords##* }"
    fi
    echo "$LAST_LAT $LAST_LON"
}

append_csv() {
    local ts="$1" wbgt="$2" air="$3" globe="$4" hum="$5" lat="$6" lon="$7" raw="$8"
    local date_part csv_path
    date_part=$(date -d "@$ts" +%Y%m%d)
    csv_path="$OUTPUT_DIR/wbgt_${date_part}.csv"
    mkdir -p "$OUTPUT_DIR"
    [ -f "$csv_path" ] || echo "$CSV_HEADERS" > "$csv_path"
    # Sanitise raw line: replace any embedded double-quotes with single-quotes.
    raw="${raw//\"/\'}"
    printf '%s,%s,%s,%s,%s,%s,%s,%s,"%s"\n' \
        "$ts" "$wbgt" "$air" "$globe" "$hum" "$lat" "$lon" "$HOSTNAME_VAL" "$raw" \
        >> "$csv_path"
    echo "$csv_path"
}

collect_once() {
    [ -e "$DEVICE" ] || die "device not found: $DEVICE"
    configure_serial
    local raw ts wbgt air globe hum gps_coords lat lon csv_path
    raw=$(read_ht30)
    if [ -z "$raw" ]; then
        echo "WARNING: no valid reading received within timeout" >&2
        return 1
    fi
    ts=$(date +%s)
    wbgt=$(parse_field  "$raw" wbgt)
    air=$(parse_field   "$raw" air)
    globe=$(parse_field "$raw" globe)
    hum=$(parse_field   "$raw" humidity)
    gps_coords=$(read_gps)
    lat="${gps_coords%% *}"
    lon="${gps_coords##* }"
    # Use "null" when no fix is available so CSV columns are never blank.
    [ -z "$lat" ] && lat="null"
    [ -z "$lon" ] && lon="null"
    csv_path=$(append_csv "$ts" "$wbgt" "$air" "$globe" "$hum" "$lat" "$lon" "$raw")
    printf '[%s] WBGT=%sC  Air=%sC  Globe=%sC  RH=%s%%  GPS=%s,%s  host=%s  →  %s\n' \
        "$(date -d "@$ts" '+%Y-%m-%d %H:%M:%S')" \
        "$wbgt" "$air" "$globe" "$hum" "$lat" "$lon" "$HOSTNAME_VAL" "$csv_path"
}

run_collect() {
    echo "Starting WBGT logger  device=$DEVICE  gps=$GPS_DEVICE  interval=${INTERVAL}s  output=$OUTPUT_DIR  host=$HOSTNAME_VAL"
    mkdir -p "$OUTPUT_DIR"
    trap 'echo "Stopping WBGT logger."; exit 0' SIGINT SIGTERM
    while true; do
        local tick_start next_tick sleep_for
        tick_start=$(date +%s)
        collect_once || true
        next_tick=$(( (tick_start / INTERVAL + 1) * INTERVAL ))
        sleep_for=$(( next_tick - $(date +%s) ))
        [ "$sleep_for" -gt 0 ] && sleep "$sleep_for" || true
    done
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [collect|once]

Commands:
  collect   Run continuous logging at WBGT_INTERVAL-second intervals (default)
  once      Capture a single reading and exit

Environment variables:
  WBGT_DEVICE      HT30 serial device        (default: /dev/ttyUSB0)
  WBGT_GPS_DEVICE  GPS serial device          (default: /dev/ttyACM0, optional)
  WBGT_OUTPUT_DIR  CSV output directory       (default: ./output)
  WBGT_INTERVAL    Seconds between reads      (default: 60)

GPS is optional. If WBGT_GPS_DEVICE does not exist the logger continues
without coordinates. The last known fix is reused until a new one arrives.
EOF
}

case "${1:-collect}" in
    collect)        run_collect ;;
    once)           collect_once ;;
    -h|--help|help) usage ;;
    *) usage >&2; exit 1 ;;
esac
