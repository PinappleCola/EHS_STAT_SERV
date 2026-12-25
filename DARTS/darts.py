# ==========================================
# DART-B CORE
# APP VERSION: v54
# ENTRYPOINT FILE: darts.py
# NOTE: The filename is retained for compatibility. Runtime versioning lives in
# the APP_VERSION constant below so comments and behavior cannot drift apart.
# ==========================================

import serial
import time
import datetime
import json
import logging
import math
import copy
import threading
import asyncio
import concurrent.futures
import websockets
import binascii
import hashlib
import sqlite3
import queue
import re
import os
import http.server
import uuid
import tempfile
import ipaddress
import subprocess
from urllib.parse import urlparse, parse_qs
try:
    from vdl2_feed import Vdl2JsonFeed
except ImportError:
    from DARTS.vdl2_feed import Vdl2JsonFeed
try:
    from vdl2_decoder import DEFAULT_DECODER_CONFIG, Vdl2Decoder, validate_decoder_config
except ImportError:
    from DARTS.vdl2_decoder import DEFAULT_DECODER_CONFIG, Vdl2Decoder, validate_decoder_config
try:
    from hosting_manager import HostingManager
except ImportError:
    from DARTS.hosting_manager import HostingManager
try:
    from trail_export3d import TRAIL_TELEMETRY_COLUMNS, Export3DStore, build_geojson3d, stream_geojson3d, parse_daily_time, run_daily_exports, next_scheduled_run, previous_scheduled_run
except ImportError:
    from DARTS.trail_export3d import TRAIL_TELEMETRY_COLUMNS, Export3DStore, build_geojson3d, stream_geojson3d, parse_daily_time, run_daily_exports, next_scheduled_run, previous_scheduled_run

APP_VERSION = "v57"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRACK_FRESHNESS_S = 8.0
HEADING_FRESHNESS_S = 12.0
TRAIL_TELEMETRY_FIELDS = (
    "speed", "track", "heading", "vert_rate", "vert_rate_baro",
    "vert_rate_inertial", "roll", "tas", "ias", "mach", "tcas_ra",
    "squawk", "rssi_dbfs",
)
REPO_ROOT = os.path.dirname(BASE_DIR)
CONFIG_PATH = os.path.join(BASE_DIR, "runtime_config.json")
ALTITUDE_COLOURS_PATH = os.path.join(BASE_DIR, "altitude_colours.json")
WAYPOINT_SCORING_LUT_PATH = os.path.join(BASE_DIR, "waypoint_scoring_lut.json")
TRAIL_CONFIG_PATH = os.path.join(BASE_DIR, "trail_config.json")
LIVE_MAP_PATH = os.path.join(BASE_DIR, "live_map.html")
LIVE_GRID_PATH = os.path.join(BASE_DIR, "live_grid.html")
SOUND_FILES_DIR = os.path.join(BASE_DIR, "SOUND_FILES")
SOUND_FILE_PATTERN = re.compile(r"^(?P<sound_id>\d{2})_(?P<label>.+)\.wav$", re.IGNORECASE)
AIRSPACE_GEOJSON_PATH = os.path.join(BASE_DIR, "AERODROME.geojson")
WAYPOINT_GEOJSON_PATHS = {
    "IFR": os.path.join(BASE_DIR, "IFR_WAYPOINTS.geojson"),
    "VFR": os.path.join(BASE_DIR, "VFR_WAYPOINTS.geojson"),
    "UNCLASSIFIED": os.path.join(BASE_DIR, "LANDMARKS.geojson"),
}
AUDIT_GEOJSON_PATH = os.path.join(BASE_DIR, "AUDIT_POINTS.geojson")
DEFAULT_VDL2_POSITION_DATA_COLOUR = "#ffff00"


def normalize_vdl2_position_data_colour(raw):
    if isinstance(raw, str) and re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", raw):
        return raw
    return DEFAULT_VDL2_POSITION_DATA_COLOUR

try:
    import pyModeS as pms
except ImportError:
    pms = None

DEFAULT_DATA_TAG_STYLE = {
    "font_family": "B612 Mono",
    "font_size_px": 11,
    "text_colour": None,
    "active_text_colour": None,
    "inactive_text_colour": None,
}


DEFAULT_ULTRA_STYLE = {
    "NO_SERVER_COLOUR": "#ffffff",
    "SERVER_NO_DATA_COLOUR": "#1e3a8a",
    "SERVER_ACTIVE_DATA_COLOUR": "#a8e6a3",
    "TIME_FONT": "Hornet Display",
    "TOGGLE_BUTTON_FONT": "Hornet Display",
    "OFF_TOGGLE_FILL_COLOUR": "#475569",
    "OFF_TOGGLE_FONT_COLOUR": "#ffffff",
    "ON_TOGGLE_FILL_COLOUR": "#e5e7eb",
    "ON_TOGGLE_FONT_COLOUR": "#111827",
}


def normalize_ultra_style(config):
    style = dict(DEFAULT_ULTRA_STYLE)
    for key, default in DEFAULT_ULTRA_STYLE.items():
        value = config.get(key, default)
        if key.endswith("_FONT"):
            valid = isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,99}", value.strip())
            if valid:
                style[key] = value.strip()
        else:
            valid = isinstance(value, str) and re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value)
            if valid:
                style[key] = value
        if not valid:
            print(f"WARNING: Invalid {key} in runtime_config.json; using {default}.")
    return style


def normalize_data_tag_style(raw):
    style = dict(DEFAULT_DATA_TAG_STYLE)
    if not isinstance(raw, dict):
        return style
    family = raw.get("font_family")
    if isinstance(family, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,99}", family.strip()):
        style["font_family"] = family.strip()
    size = raw.get("font_size_px")
    if isinstance(size, (int, float)) and not isinstance(size, bool) and 8 <= size <= 32 and math.isfinite(size):
        style["font_size_px"] = size
    for key in ("text_colour", "active_text_colour", "inactive_text_colour"):
        colour = raw.get(key)
        if isinstance(colour, str) and re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", colour):
            style[key] = colour
    return style


def load_runtime_config():
    # Use OS-appropriate default serial ports so the app works out-of-the-box on
    # both Windows (COMx) and Linux/Raspberry Pi (ADSBee 1090 is a USB CDC device
    # that enumerates as /dev/ttyACM0 on Pi 5).
    _default_port_a = "COM5"       if os.name == "nt" else "/dev/ttyACM0"
    _default_port_b = "COM4"       if os.name == "nt" else "/dev/ttyACM1"

    config = {
        "port": _default_port_a,
        "baud": 115200,
        "ws_host": "localhost",
        "ws_port": 8765,
        "http_port": 8766,
        "receiver_id": "ADSBEE-01",
        "rx_mode": "A",
        "receiver_a": {},
        "receiver_b": {},
        "3DGEO_AUTO_EXPORT_ENABLE": 1,
        "3DGEO_AUTO_EXPORT_DAILY_TIME": "2400",
        "3DGEO_AUTO_EXPORT_TIMEZONE": "Australia/Sydney",
        "brightness_map": 0.4,
        "brightness_elements": 0.4,
        "brightness_trails": 0.4,
        "vdl2_position_label_scale": 1,
        "vdl2_position_data_colour": DEFAULT_VDL2_POSITION_DATA_COLOUR,
    }

    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r") as config_file:
                loaded = json.load(config_file)
            if isinstance(loaded, dict):
                config.update({key: value for key, value in loaded.items() if value not in [None, ""]})
    except Exception as exc:
        print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.YELLOW}WARNING: runtime_config.json load failed: {exc}. Using defaults/environment.{ANSI.RESET}")

    config["port"] = os.getenv("EHS_PORT", config["port"])
    config["baud"] = int(os.getenv("EHS_BAUD", config["baud"]))
    config["ws_host"] = os.getenv("EHS_WS_HOST", config["ws_host"])
    config["ws_port"] = int(os.getenv("EHS_WS_PORT", config["ws_port"]))
    config["http_port"] = int(os.getenv("EHS_HTTP_PORT", config["http_port"]))
    config["receiver_id"] = os.getenv("EHS_RECEIVER_ID", config["receiver_id"])
    enabled = os.getenv("EHS_3DGEO_AUTO_EXPORT_ENABLE", config["3DGEO_AUTO_EXPORT_ENABLE"])
    config["3DGEO_AUTO_EXPORT_ENABLE"] = int(str(enabled).lower() in ("1", "true", "yes", "on"))
    daily_time = os.getenv("EHS_3DGEO_AUTO_EXPORT_DAILY_TIME", config["3DGEO_AUTO_EXPORT_DAILY_TIME"])
    hour, minute = parse_daily_time(daily_time)
    config["3DGEO_AUTO_EXPORT_DAILY_TIME"] = "2400" if (hour, minute) == (0, 0) else f"{hour:02d}{minute:02d}"
    if config["3DGEO_AUTO_EXPORT_TIMEZONE"] != "Australia/Sydney":
        print("WARNING: 3D exports use Australia/Sydney; ignoring unsupported timezone")
    config["3DGEO_AUTO_EXPORT_TIMEZONE"] = "Australia/Sydney"

    # Backward-compat: if receiver_a not explicitly set, inherit legacy port/baud/receiver_id
    if not config["receiver_a"].get("port"):
        config["receiver_a"] = {
            "port": config["port"],
            "baud": config["baud"],
            "receiver_id": config["receiver_id"],
        }
    if not config["receiver_b"].get("port"):
        config["receiver_b"] = {
            "port": _default_port_b,
            "baud": 115200,
            "receiver_id": "ADSBEE-02",
        }

    # Validate rx_mode
    if config.get("rx_mode") not in ("A", "B", "DUAL"):
        config["rx_mode"] = "A"

    config.update(normalize_ultra_style(config))
    config["data_tag_style"] = normalize_data_tag_style(config.get("data_tag_style"))
    config["vdl2_position_data_colour"] = normalize_vdl2_position_data_colour(
        config.get("vdl2_position_data_colour")
    )
    return config

# --- Windows ANSI Compatibility Hook ---
if os.name == "nt":
    os.system("color")

# --- Terminal ANSI Color Palette ---
class ANSI:
    RESET = '\033[0m'
    DIM = '\033[90m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    CYAN = '\033[96m'
    MAGENTA = '\033[95m'

DEFAULT_ALTITUDE_COLOUR_LEVELS = [
    {"altitude": 0, "colour": [56, 189, 248]},
    {"altitude": 10000, "colour": [52, 211, 153]},
    {"altitude": 20000, "colour": [168, 85, 247]},
    {"altitude": 30000, "colour": [251, 191, 36]},
    {"altitude": 40000, "colour": [244, 114, 182]},
]

DEFAULT_WAYPOINT_SCORING_LUT = [
    {"SCORE": 0, "COLOUR_STATE": [226, 232, 240]},
    {"SCORE": 5, "COLOUR_STATE": [74, 222, 128]},
    {"SCORE": 15, "COLOUR_STATE": [251, 191, 36]},
    {"SCORE": 30, "COLOUR_STATE": [248, 113, 113]},
]
DEFAULT_WAYPOINT_SCORING_CONFIG = {
    "SCORING_RAD_INNER": 0.5,
    "SCORING_RAD_OUTER": 1.0,
    "POINTS_DECAY_PER_HOUR": 6.0,
    "RAD_OUT_CROSS_AWARD": 1.0,
    "RAD_IN_CROSS_AWARD": 3.0,
    "SCORE_TABLE": [dict(entry) for entry in DEFAULT_WAYPOINT_SCORING_LUT],
}
DEFAULT_TRAIL_CONFIG = {
    "note": "Temporary standalone trail JSON config. JSON files will be consolidated later.",
    "maximum_window_minutes": 1440,
    "stale_position_threshold_seconds": 65.0,
    "adaptive_gap": {
        "enabled": True,
        "history_size": 20,
        "multiplier": 4.0,
        "min_seconds": 10.0,
        "max_seconds": 65.0,
    },
    "plausibility": {
        "max_airborne_speed_kt": 750.0,
        "max_ground_speed_kt": 80.0,
        "max_jump_nm": 10.0,
    },
    "persistence": {
        "db_path": "data/trails.db",
        "retention_hours": 26.0,
        "sample_interval_seconds": 1.0,
        "flush_interval_seconds": 5.0,
        "prune_interval_seconds": 3600.0,
        "batch_size": 500,
    },
    "export": {
        "filename_prefix": "darts_trails",
        "content_disposition": "attachment",
    },
    "render": {
        "default_mode": "lines",
        "alternate_mode": "dots",
    },
    "display": {
        "local_time": True,
    },
}

SQUAWK_SOUND_IDS = {
    "7500": "05",
    "7600": "06",
    "7700": "07",
}
SOUND_EVENT_RETENTION_S = 5.0
_sound_duplicate_warning_cache = set()


def normalise_sound_id(sound_id):
    if isinstance(sound_id, int):
        sound_id = f"{sound_id:02d}"
    else:
        sound_id = str(sound_id).strip()
    return sound_id if re.fullmatch(r"\d{2}", sound_id) else None


def discover_numbered_sound_files(sound_dir=None):
    sound_dir = sound_dir or SOUND_FILES_DIR
    candidates = {}
    warnings = []

    try:
        names = sorted(os.listdir(sound_dir), key=lambda value: (value.lower(), value))
    except FileNotFoundError:
        return {}, []
    except NotADirectoryError:
        return {}, [f"SOUND_FILES path is not a directory: {sound_dir}"]

    for name in names:
        full_path = os.path.join(sound_dir, name)
        if not os.path.isfile(full_path):
            continue
        match = SOUND_FILE_PATTERN.fullmatch(name)
        if not match:
            continue
        sound_id = match.group("sound_id")
        candidates.setdefault(sound_id, []).append({
            "sound_id": sound_id,
            "filename": name,
            "path": full_path,
        })

    selected = {}
    for sound_id, matches in sorted(candidates.items()):
        matches.sort(key=lambda item: (item["filename"].lower(), item["filename"]))
        selected[sound_id] = matches[0]
        if len(matches) > 1:
            ignored = ", ".join(item["filename"] for item in matches[1:])
            warnings.append(
                f"Multiple files match sound {sound_id}; using {matches[0]['filename']} and ignoring {ignored}"
            )
    return selected, warnings


def warn_sound_duplicates_once(warnings):
    for warning in warnings:
        if warning in _sound_duplicate_warning_cache:
            continue
        _sound_duplicate_warning_cache.add(warning)
        print(f"[SOUND] WARNING {warning}")


def resolve_numbered_sound_file(sound_id, sound_dir=None):
    sound_id = normalise_sound_id(sound_id)
    if sound_id is None:
        return None
    files, warnings = discover_numbered_sound_files(sound_dir)
    if sound_dir in (None, SOUND_FILES_DIR):
        warn_sound_duplicates_once(warnings)
    return files.get(sound_id)


def is_active_tcas_ra(value):
    return str(value or "").strip().upper() not in {"", "----", "CLEAN"}


def is_active_hazard(value):
    text = str(value or "").strip()
    if text in {"", "----"}:
        return False
    normalized = text.lower()
    return normalized not in {"normal", "nil", "turb nil"}


def merge_hazard_values(*values):
    merged = []
    for value in values:
        text = str(value or "").strip()
        if not is_active_hazard(text):
            continue
        for part in [segment.strip() for segment in text.split("|")]:
            if not is_active_hazard(part):
                continue
            if part not in merged:
                merged.append(part)
    return " | ".join(merged) if merged else "----"


def collect_aircraft_transition_sound_ids(previous_state, current_state):
    sound_ids = []
    if not is_active_tcas_ra(previous_state.get("tcas_ra")) and is_active_tcas_ra(current_state.get("tcas_ra")):
        sound_ids.append("03")
    if not is_active_hazard(previous_state.get("hazard")) and is_active_hazard(current_state.get("hazard")):
        sound_ids.append("04")

    previous_squawk = str(previous_state.get("squawk") or "").strip()
    current_squawk = str(current_state.get("squawk") or "").strip()
    squawk_sound_id = SQUAWK_SOUND_IDS.get(current_squawk)
    if squawk_sound_id and previous_squawk != current_squawk:
        sound_ids.append(squawk_sound_id)
    return sound_ids


def evaluate_audit_alert_entries(audit_points, aircraft_snapshot, previous_zone_occupants=None):
    previous_zone_occupants = previous_zone_occupants or {}
    active_alerts = []
    updated_zone_occupants = {}
    crossings = []

    for ap in audit_points:
        for perimeter_key, radius_key in [("OUTER", "outer_radius_nm"), ("INNER", "inner_radius_nm")]:
            zone_key = (ap["name"], perimeter_key)
            current_occupants = set()
            radius = ap[radius_key]

            for icao, data in sorted(aircraft_snapshot.items()):
                ac_lat = data.get("lat")
                ac_lon = data.get("lon")
                if ac_lat in (None, "----") or ac_lon in (None, "----"):
                    continue
                try:
                    distance_nm = haversine_nm(ap["lat"], ap["lon"], float(ac_lat), float(ac_lon))
                except (TypeError, ValueError):
                    continue
                if distance_nm > radius:
                    continue
                current_occupants.add(icao)
                active_alerts.append({
                    "point_name": ap["name"],
                    "perimeter": perimeter_key,
                    "icao": icao,
                    "callsign": str(data.get("callsign", "----")),
                })

            previous_occupants = previous_zone_occupants.get(zone_key, set())
            new_entries = current_occupants - previous_occupants
            updated_zone_occupants[zone_key] = current_occupants
            for icao in sorted(new_entries):
                crossings.append({
                    "icao": icao,
                    "point_name": ap["name"],
                    "perimeter": perimeter_key,
                })

    return active_alerts, updated_zone_occupants, crossings

# --- Optional pyModeS Support ---
MODE_S_POLY = 0xFFF409
VHF_MIN_MHZ = 118.0
VHF_MAX_MHZ = 152.112
VHF_833_MHZ_STEP = 25.0 / 3.0 / 1000.0

def mode_s_crc(message_hex):
    try:
        bit_length = len(message_hex) * 4
        working = int(message_hex[:-6] + "000000", 16)
        for shift in range(bit_length - 24):
            top_bit = 1 << (bit_length - 1 - shift)
            if working & top_bit:
                working ^= MODE_S_POLY << (bit_length - 25 - shift)
        return working & 0xFFFFFF
    except Exception:
        return None

def extract_icao_address(message_hex):
    try:
        df_int = int(message_hex[:2], 16) >> 3
    except Exception:
        return None

    if df_int in {11, 17, 18} and len(message_hex) >= 8:
        return message_hex[2:8].upper()

    if df_int in {20, 21} and len(message_hex) >= 28:
        crc = mode_s_crc(message_hex)
        if crc is None:
            return None
        parity = int(message_hex[-6:], 16)
        return f"{crc ^ parity:06X}"

    return None

def decode_legacy_altitude(message_hex, df_int):
    if pms is None:
        return None
    try:
        if df_int in (17, 18):
            return pms.adsb.altitude(message_hex)
        if df_int == 20:
            return pms.common.altcode(message_hex)
    except Exception:
        pass
    return None

def wrong_status(payload_int, status_bit, start_bit, bit_length):
    status = (payload_int >> (55 - status_bit)) & 0x1
    mask = (1 << bit_length) - 1
    value = (payload_int >> (55 - (start_bit + bit_length - 1))) & mask
    return status == 0 and value != 0

def signed_magnitude(raw_value, sign_bit):
    return -raw_value if sign_bit else raw_value

def normalise_angle(angle_deg):
    return angle_deg % 360.0

BDS40_TARGET_ALT_SOURCE = {
    0: "UNKNOWN",
    1: "AIRCRAFT ALT",
    2: "FCU/MCP",
    3: "FMS",
}

def is_bds40_payload(payload_int):
    if payload_int == 0:
        return False

    if wrong_status(payload_int, 0, 1, 12):
        return False
    if wrong_status(payload_int, 13, 14, 12):
        return False
    if wrong_status(payload_int, 26, 27, 12):
        return False
    if wrong_status(payload_int, 47, 48, 3):
        return False
    if wrong_status(payload_int, 53, 54, 2):
        return False

    if ((payload_int >> (55 - 46)) & 0xFF) != 0:
        return False
    if ((payload_int >> (55 - 52)) & 0x3) != 0:
        return False

    meaningful_status = [0, 13, 26, 47, 53]
    return any(((payload_int >> (55 - bit)) & 0x1) == 1 for bit in meaningful_status)

def decode_bds40_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        result["selected_altitude_mcp"] = ((payload_int >> (55 - 12)) & 0xFFF) * 16
    if (payload_int >> (55 - 13)) & 0x1:
        result["selected_altitude_fms"] = ((payload_int >> (55 - 25)) & 0xFFF) * 16
    if (payload_int >> (55 - 26)) & 0x1:
        result["baro_pressure_setting"] = (((payload_int >> (55 - 38)) & 0xFFF) * 0.1) + 800.0

    if (payload_int >> (55 - 47)) & 0x1:
        result["mcp_fcu_mode_active"] = True
        result["vnav_mode"] = bool((payload_int >> (55 - 48)) & 0x1)
        result["altitude_hold_mode"] = bool((payload_int >> (55 - 49)) & 0x1)
        result["approach_mode"] = bool((payload_int >> (55 - 50)) & 0x1)

    if (payload_int >> (55 - 53)) & 0x1:
        source_raw = (payload_int >> (55 - 55)) & 0x3
        result["target_altitude_source"] = BDS40_TARGET_ALT_SOURCE.get(source_raw, "UNKNOWN")

    return result

def decode_icao_charset(payload_int, start_bit, char_count):
    chars = []
    for idx in range(char_count):
        char_start = start_bit + (idx * 6)
        raw_char = (payload_int >> (55 - (char_start + 5))) & 0x3F
        symbol = ICAO_ALPHABET[raw_char] if 0 <= raw_char < len(ICAO_ALPHABET) else "#"
        chars.append(symbol)
    return "".join(chars).replace("_", " ").replace("#", "").strip()

def is_bds41_payload(payload_int):
    if payload_int == 0:
        return False
    if (payload_int & 0x1) != 0:  # bit 56 reserved
        return False
    if wrong_status(payload_int, 0, 1, 54):
        return False
    if ((payload_int >> (55 - 0)) & 0x1) == 0:
        return False
    waypoint = decode_icao_charset(payload_int, 1, 9)
    return len(waypoint) > 0

def decode_bds41_payload(payload_int):
    result = {}
    if (payload_int >> (55 - 0)) & 0x1:
        waypoint = decode_icao_charset(payload_int, 1, 9)
        if waypoint:
            result["next_waypoint"] = waypoint
    return result

def is_bds42_payload(payload_int):
    if payload_int == 0:
        return False
    if wrong_status(payload_int, 0, 1, 19):
        return False
    if wrong_status(payload_int, 20, 21, 19):
        return False
    if wrong_status(payload_int, 40, 41, 15):
        return False

    decoded = decode_bds42_payload(payload_int)
    lat = decoded.get("next_waypoint_lat")
    lon = decoded.get("next_waypoint_lon")
    if lat is not None and abs(lat) > 90:
        return False
    if lon is not None and abs(lon) > 180:
        return False
    return any(decoded.get(key) is not None for key in ("next_waypoint_lat", "next_waypoint_lon", "next_waypoint_crossing_alt"))

def decode_bds42_payload(payload_int):
    # ICAO Doc 9871 §A.2.2.2 specifies two's complement (TC) encoding for signed
    # fields. Some avionics use sign-magnitude (SM) instead.  We try SM first; if
    # the result is out of the valid geographic range we fall back to TC.  The same
    # encoding detected for latitude is applied to longitude for consistency.
    result = {}
    used_tc = False

    if (payload_int >> (55 - 0)) & 0x1:
        sign = (payload_int >> (55 - 1)) & 0x1
        mag  = (payload_int >> (55 - 19)) & ((1 << 18) - 1)
        lat  = signed_magnitude(mag, sign) * (90.0 / 131072.0)
        if sign and abs(lat) > 90.0:
            # SM out-of-range — try TC: negative = mag − 2^18
            tc_lat = (mag - (1 << 18)) * (90.0 / 131072.0)
            if abs(tc_lat) <= 90.0:
                lat = tc_lat
                used_tc = True
        if abs(lat) <= 90.0:
            result["next_waypoint_lat"] = lat

    if (payload_int >> (55 - 20)) & 0x1:
        sign = (payload_int >> (55 - 21)) & 0x1
        mag  = (payload_int >> (55 - 39)) & ((1 << 18) - 1)
        if used_tc:
            # Apply TC decode consistently with latitude; 180/262144 == 90/131072
            lon = ((mag - (1 << 18)) if sign else mag) * (180.0 / 262144.0)
        else:
            lon = signed_magnitude(mag, sign) * (180.0 / 262144.0)
        if abs(lon) <= 180.0:
            result["next_waypoint_lon"] = lon

    if (payload_int >> (55 - 40)) & 0x1:
        sign = (payload_int >> (55 - 41)) & 0x1
        mag = (payload_int >> (55 - 55)) & ((1 << 14) - 1)
        result["next_waypoint_crossing_alt"] = signed_magnitude(mag, sign) * 8

    return result

def is_bds43_payload(payload_int):
    if payload_int == 0:
        return False
    if wrong_status(payload_int, 0, 1, 11):
        return False
    if wrong_status(payload_int, 12, 13, 12):
        return False
    if wrong_status(payload_int, 25, 26, 17):
        return False

    decoded = decode_bds43_payload(payload_int)
    bearing = decoded.get("next_waypoint_bearing")
    time_to_go = decoded.get("next_waypoint_time_to_go_min")
    distance_to_go = decoded.get("next_waypoint_distance_to_go_nm")
    if bearing is not None and (bearing < 0 or bearing >= 360):
        return False
    if time_to_go is not None and time_to_go > 410:
        return False
    if distance_to_go is not None and distance_to_go > 6554:
        return False
    return any(decoded.get(key) is not None for key in ("next_waypoint_bearing", "next_waypoint_time_to_go_min", "next_waypoint_distance_to_go_nm"))

def decode_bds43_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        sign = (payload_int >> (55 - 1)) & 0x1
        mag = (payload_int >> (55 - 11)) & ((1 << 10) - 1)
        result["next_waypoint_bearing"] = normalise_angle(signed_magnitude(mag, sign) * (90.0 / 512.0))

    if (payload_int >> (55 - 12)) & 0x1:
        raw = (payload_int >> (55 - 24)) & ((1 << 12) - 1)
        result["next_waypoint_time_to_go_min"] = raw * 0.1

    if (payload_int >> (55 - 25)) & 0x1:
        raw = (payload_int >> (55 - 41)) & ((1 << 16) - 1)
        result["next_waypoint_distance_to_go_nm"] = raw * 0.1

    return result

def decode_vhf_channel(raw_value):
    if raw_value <= 0:
        return None
    # ICAO Doc 9871 BDS 4,8 channel encoding starts from 1 kHz indexing;
    # normalize to nearest operational aviation spacing for display robustness.
    mhz = VHF_MIN_MHZ + (raw_value * 0.001)
    mhz_25 = VHF_MIN_MHZ + (round((mhz - VHF_MIN_MHZ) / 0.025) * 0.025)
    mhz_833 = VHF_MIN_MHZ + (round((mhz - VHF_MIN_MHZ) / VHF_833_MHZ_STEP) * VHF_833_MHZ_STEP)
    mhz = mhz_25 if abs(mhz - mhz_25) <= abs(mhz - mhz_833) else mhz_833
    if mhz < VHF_MIN_MHZ or mhz > VHF_MAX_MHZ:
        return None
    return round(mhz, 3)

def decode_vhf_audio(raw_value):
    return {
        0: "UNKNOWN",
        1: "NOBODY",
        2: "HEADSET",
        3: "SPEAKER",
    }.get(raw_value, "UNKNOWN")

def is_bds48_payload(payload_int):
    if payload_int == 0:
        return False
    vhf1_status = (payload_int >> (55 - 15)) & 0x1
    vhf1_value = (payload_int >> (55 - 14)) & ((1 << 15) - 1)
    if vhf1_status == 0 and vhf1_value != 0:
        return False
    vhf2_status = (payload_int >> (55 - 33)) & 0x1
    vhf2_value = (payload_int >> (55 - 32)) & ((1 << 15) - 1)
    if vhf2_status == 0 and vhf2_value != 0:
        return False
    vhf3_status = (payload_int >> (55 - 51)) & 0x1
    vhf3_value = (payload_int >> (55 - 50)) & ((1 << 15) - 1)
    if vhf3_status == 0 and vhf3_value != 0:
        return False

    decoded = decode_bds48_payload(payload_int)
    has_channel = any(decoded.get(key) is not None for key in ("vhf1_mhz", "vhf2_mhz", "vhf3_mhz"))
    return has_channel

def decode_bds48_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 15)) & 0x1:
        raw = (payload_int >> (55 - 14)) & ((1 << 15) - 1)
        result["vhf1_mhz"] = decode_vhf_channel(raw)
    result["vhf1_audio"] = decode_vhf_audio((payload_int >> (55 - 17)) & 0x3)

    if (payload_int >> (55 - 33)) & 0x1:
        raw = (payload_int >> (55 - 32)) & ((1 << 15) - 1)
        result["vhf2_mhz"] = decode_vhf_channel(raw)
    result["vhf2_audio"] = decode_vhf_audio((payload_int >> (55 - 35)) & 0x3)

    if (payload_int >> (55 - 51)) & 0x1:
        raw = (payload_int >> (55 - 50)) & ((1 << 15) - 1)
        result["vhf3_mhz"] = decode_vhf_channel(raw)
    result["vhf3_audio"] = decode_vhf_audio((payload_int >> (55 - 53)) & 0x3)
    result["vhf_guard_audio"] = decode_vhf_audio((payload_int >> (55 - 55)) & 0x3)

    return result

def is_bds53_payload(payload_int):
    if payload_int == 0:
        return False
    if wrong_status(payload_int, 0, 1, 11):
        return False
    if wrong_status(payload_int, 12, 13, 10):
        return False
    if wrong_status(payload_int, 23, 24, 9):
        return False
    if wrong_status(payload_int, 33, 34, 12):
        return False
    if wrong_status(payload_int, 46, 47, 9):
        return False

    decoded = decode_bds53_payload(payload_int)
    heading = decoded.get("air_vector_heading")
    ias = decoded.get("air_vector_ias")
    mach = decoded.get("air_vector_mach")
    tas = decoded.get("air_vector_tas")
    vr = decoded.get("air_vector_vertical_rate")
    if heading is not None and (heading < 0 or heading >= 360):
        return False
    if ias is not None and ias > 1023:
        return False
    if mach is not None and mach > 4.2:
        return False
    if tas is not None and tas > 2048:
        return False
    if vr is not None and abs(vr) > 16384:
        return False
    return any(decoded.get(key) is not None for key in ("air_vector_heading", "air_vector_ias", "air_vector_mach", "air_vector_tas", "air_vector_vertical_rate"))

def decode_bds53_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        sign = (payload_int >> (55 - 1)) & 0x1
        mag = (payload_int >> (55 - 11)) & ((1 << 10) - 1)
        result["air_vector_heading"] = normalise_angle(signed_magnitude(mag, sign) * (90.0 / 512.0))

    if (payload_int >> (55 - 12)) & 0x1:
        result["air_vector_ias"] = (payload_int >> (55 - 22)) & ((1 << 10) - 1)

    if (payload_int >> (55 - 23)) & 0x1:
        raw = (payload_int >> (55 - 32)) & ((1 << 9) - 1)
        result["air_vector_mach"] = raw * 0.008

    if (payload_int >> (55 - 33)) & 0x1:
        raw = (payload_int >> (55 - 45)) & ((1 << 12) - 1)
        result["air_vector_tas"] = raw * 0.5

    if (payload_int >> (55 - 46)) & 0x1:
        sign = (payload_int >> (55 - 47)) & 0x1
        mag = (payload_int >> (55 - 55)) & ((1 << 8) - 1)
        result["air_vector_vertical_rate"] = signed_magnitude(mag, sign) * 64

    return result

def is_bds5f_payload(payload_int):
    if payload_int == 0:
        return False

    monitored_pairs = {
        "qsp_mcp_alt_change": (0, 1),
        "qsp_next_waypoint_change": (12, 13),
        "qsp_fms_vertical_mode_change": (16, 17),
        "qsp_vhf_channel_change": (18, 19),
        "qsp_meteo_hazard_change": (20, 21),
        "qsp_fms_alt_change": (22, 23),
        "qsp_baro_change": (24, 25),
    }
    used_bits = set()
    non_zero_pairs = 0
    for _, (msb, lsb) in monitored_pairs.items():
        used_bits.update({msb, lsb})
        value = ((payload_int >> (55 - msb)) & 0x1) << 1 | ((payload_int >> (55 - lsb)) & 0x1)
        if value != 0:
            non_zero_pairs += 1

    if non_zero_pairs == 0:
        return False

    for bit_index in range(56):
        if bit_index in used_bits:
            continue
        if ((payload_int >> (55 - bit_index)) & 0x1) != 0:
            return False
    return True

def decode_bds5f_payload(payload_int):
    def pair_value(msb, lsb):
        return (((payload_int >> (55 - msb)) & 0x1) << 1) | ((payload_int >> (55 - lsb)) & 0x1)

    return {
        "qsp_mcp_alt_change": pair_value(0, 1),
        "qsp_next_waypoint_change": pair_value(12, 13),
        "qsp_fms_vertical_mode_change": pair_value(16, 17),
        "qsp_vhf_channel_change": pair_value(18, 19),
        "qsp_meteo_hazard_change": pair_value(20, 21),
        "qsp_fms_alt_change": pair_value(22, 23),
        "qsp_baro_change": pair_value(24, 25),
    }

def is_bds50_payload(payload_int):
    if payload_int == 0:
        return False

    if wrong_status(payload_int, 0, 1, 10):
        return False
    if wrong_status(payload_int, 11, 12, 11):
        return False
    if wrong_status(payload_int, 23, 24, 10):
        return False
    if wrong_status(payload_int, 34, 35, 10):
        return False
    if wrong_status(payload_int, 45, 46, 10):
        return False

    roll_status = (payload_int >> (55 - 0)) & 0x1
    roll_sign = (payload_int >> (55 - 1)) & 0x1
    roll_mag = (payload_int >> (55 - 10)) & 0x1FF

    gs_status = (payload_int >> (55 - 23)) & 0x1
    gs_raw = (payload_int >> (55 - 33)) & 0x3FF

    tas_status = (payload_int >> (55 - 45)) & 0x1
    tas_raw = (payload_int >> (55 - 55)) & 0x3FF

    if roll_status:
        roll_deg = signed_magnitude(roll_mag, roll_sign) * 45.0 / 256.0
        if abs(roll_deg) > 35.0:
            return False

    if gs_status and gs_raw * 2 > 600:
        return False
    if tas_status and tas_raw * 2 > 600:
        return False
    if gs_status and tas_status and abs((tas_raw * 2) - (gs_raw * 2)) > 200:
        return False

    return True

def decode_bds50_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        sign = (payload_int >> (55 - 1)) & 0x1
        mag = (payload_int >> (55 - 10)) & 0x1FF
        result["roll"] = signed_magnitude(mag, sign) * 45.0 / 256.0

    if (payload_int >> (55 - 11)) & 0x1:
        sign = (payload_int >> (55 - 12)) & 0x1
        raw = (payload_int >> (55 - 22)) & 0x3FF
        result["true_track"] = normalise_angle(signed_magnitude(raw, sign) * 90.0 / 512.0)

    if (payload_int >> (55 - 23)) & 0x1:
        result["groundspeed"] = ((payload_int >> (55 - 33)) & 0x3FF) * 2

    if (payload_int >> (55 - 34)) & 0x1:
        sign = (payload_int >> (55 - 35)) & 0x1
        mag = (payload_int >> (55 - 44)) & 0x1FF
        result["track_rate"] = signed_magnitude(mag, sign) * 8.0 / 256.0

    if (payload_int >> (55 - 45)) & 0x1:
        result["true_airspeed"] = ((payload_int >> (55 - 55)) & 0x3FF) * 2

    return result

def is_bds60_payload(payload_int):
    if payload_int == 0:
        return False

    if wrong_status(payload_int, 0, 1, 11):
        return False
    if wrong_status(payload_int, 12, 13, 10):
        return False
    if wrong_status(payload_int, 23, 24, 10):
        return False
    if wrong_status(payload_int, 34, 35, 10):
        return False
    if wrong_status(payload_int, 45, 46, 10):
        return False

    ias_status = (payload_int >> (55 - 12)) & 0x1
    ias_raw = (payload_int >> (55 - 22)) & 0x3FF
    mach_status = (payload_int >> (55 - 23)) & 0x1
    mach_raw = (payload_int >> (55 - 33)) & 0x3FF
    vrb_status = (payload_int >> (55 - 34)) & 0x1
    vrb_sign = (payload_int >> (55 - 35)) & 0x1
    vrb_mag = (payload_int >> (55 - 44)) & 0x1FF
    vri_status = (payload_int >> (55 - 45)) & 0x1
    vri_sign = (payload_int >> (55 - 46)) & 0x1
    vri_mag = (payload_int >> (55 - 55)) & 0x1FF

    if ias_status and ias_raw > 500:
        return False
    if mach_status and (mach_raw * 2.048 / 512.0) > 1.0:
        return False
    if vrb_status and abs(signed_magnitude(vrb_mag, vrb_sign) * 32) > 6000:
        return False
    if vri_status and abs(signed_magnitude(vri_mag, vri_sign) * 32) > 6000:
        return False

    return True

def decode_bds60_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        sign = (payload_int >> (55 - 1)) & 0x1
        raw = (payload_int >> (55 - 11)) & 0x3FF
        result["magnetic_heading"] = normalise_angle(signed_magnitude(raw, sign) * 90.0 / 512.0)

    if (payload_int >> (55 - 12)) & 0x1:
        result["indicated_airspeed"] = (payload_int >> (55 - 22)) & 0x3FF

    if (payload_int >> (55 - 23)) & 0x1:
        result["mach"] = ((payload_int >> (55 - 33)) & 0x3FF) * 2.048 / 512.0

    if (payload_int >> (55 - 34)) & 0x1:
        sign = (payload_int >> (55 - 35)) & 0x1
        mag = (payload_int >> (55 - 44)) & 0x1FF
        result["baro_vertical_rate"] = signed_magnitude(mag, sign) * 32

    if (payload_int >> (55 - 45)) & 0x1:
        sign = (payload_int >> (55 - 46)) & 0x1
        mag = (payload_int >> (55 - 55)) & 0x1FF
        result["inertial_vertical_rate"] = signed_magnitude(mag, sign) * 32

    return result

def is_bds17_payload(payload_int):
    if payload_int == 0:
        return False
    if ((payload_int >> (55 - 6)) & 0x1) == 0:
        return False
    return (payload_int & ((1 << 32) - 1)) == 0

CAPABILITY_BDS = [
    "0,5", "0,6", "0,7", "0,8", "0,9", "0,A",
    "2,0", "2,1",
    "4,0", "4,1", "4,2", "4,3", "4,4", "4,5", "4,8",
    "5,0", "5,1", "5,2", "5,3", "5,4", "5,5", "5,6", "5,F",
    "6,0",
]

# ==========================================
# --- LIVE GRID FIELD REGISTRY (single source of truth) ---
# Each entry describes one selectable grid column.
# Fields marked defaultVisible=True form the initial default layout.
# 'key' must match the aircraft_state dict key (or a virtual aggregation key).
# Virtual keys (sys_mode, ias_mach, track_info, latlon, meteo) are computed
# in the frontend renderer from their constituent raw fields.
# ==========================================
FIELD_REGISTRY = [
    # --- Identification ---
    {"key": "icao",             "label": "ICAO",           "type": "text",   "unit": None,   "category": "IDENTIFICATION", "sortable": True,  "defaultVisible": True,  "source": "PI Parity"},
    {"key": "callsign",         "label": "CALLSIGN",       "type": "text",   "unit": None,   "category": "IDENTIFICATION", "sortable": True,  "defaultVisible": True,  "source": "DF17 TC:1-4"},
    {"key": "airline",          "label": "AIRLINE",        "type": "text",   "unit": None,   "category": "IDENTIFICATION", "sortable": True,  "defaultVisible": True,  "source": "DB Lookup"},
    {"key": "squawk",           "label": "SQUAWK",         "type": "text",   "unit": None,   "category": "IDENTIFICATION", "sortable": True,  "defaultVisible": True,  "source": "DF11 / DF21"},
    {"key": "air_ground",       "label": "AIR/GROUND",     "type": "text",   "unit": None,   "category": "IDENTIFICATION", "sortable": True,  "defaultVisible": False, "source": "DF17 TC / Mode S"},
    # --- Altitude ---
    {"key": "alt",              "label": "ALTITUDE",       "type": "number", "unit": "ft",   "category": "ALTITUDE",       "sortable": True,  "defaultVisible": True,  "source": "DF17 / DF20"},
    {"key": "target_alt",       "label": "TARGET ALT",     "type": "text",   "unit": "ft",   "category": "ALTITUDE",       "sortable": False, "defaultVisible": True,  "source": "BDS 4,0"},
    # --- Kinematics ---
    {"key": "vert_rate",        "label": "VERT RATE",      "type": "number", "unit": "ft/min", "category": "KINEMATICS",     "sortable": True,  "defaultVisible": True,  "source": "BDS 6,0"},
    # sys_mode and baro are placed here so the default column order matches the original live grid layout
    {"key": "sys_mode",         "label": "SYS MODE",       "type": "virtual","unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": True,  "source": "BDS 4,0/6,2/4,8"},
    {"key": "baro",             "label": "BARO SET",       "type": "text",   "unit": "hPa",  "category": "SYSTEM",         "sortable": False, "defaultVisible": True,  "source": "BDS 4,0"},
    {"key": "speed",            "label": "SPEED GS",       "type": "number", "unit": "kt",   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": True,  "source": "BDS 5,0 / TC19"},
    {"key": "tas",              "label": "TAS",            "type": "number", "unit": "kt",   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": True,  "source": "BDS 5,0"},
    {"key": "ias_mach",         "label": "IAS / MACH",     "type": "virtual","unit": None,   "category": "KINEMATICS",     "sortable": False, "defaultVisible": True,  "source": "BDS 6,0"},
    {"key": "ias",              "label": "IAS",            "type": "number", "unit": "kt",   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    {"key": "mach",             "label": "MACH",           "type": "number", "unit": None,   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    {"key": "heading",          "label": "MAG HDG",        "type": "angle",  "unit": "deg",  "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    {"key": "display_heading",   "label": "DISPLAY HDG",    "type": "angle",  "unit": "deg",  "category": "KINEMATICS",     "sortable": True,  "defaultVisible": True,  "source": "Arbitrated"},
    {"key": "track_info",       "label": "TRUE TRK / RATE","type": "virtual","unit": None,   "category": "KINEMATICS",     "sortable": False, "defaultVisible": True,  "source": "BDS 5,0"},
    {"key": "track",            "label": "TRUE TRK",       "type": "angle",  "unit": "deg",  "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,0"},
    {"key": "track_rate",       "label": "TRACK RATE",     "type": "number", "unit": "deg/s","category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,0"},
    {"key": "roll",             "label": "BANK INDEX",     "type": "angle",  "unit": "deg",  "category": "KINEMATICS",     "sortable": True,  "defaultVisible": True,  "source": "BDS 5,0"},
    # --- Additional system fields ---
    {"key": "discretes",        "label": "DISCRETES",      "type": "text",   "unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": False, "source": "BDS 6,2 / TC29"},
    {"key": "capability_summary","label":"CAPABILITIES",   "type": "text",   "unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": False, "source": "BDS 1,7"},
    {"key": "last_bds_hit",     "label": "LAST BDS HIT",   "type": "text",   "unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": False, "source": "Decoded"},
    {"key": "supported_bds",    "label": "SUPP BDS REGS",  "type": "text",   "unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": False, "source": "BDS 1,7"},
    # --- Safety ---
    {"key": "tcas_ra",          "label": "TCAS RA",        "type": "text",   "unit": None,   "category": "SAFETY",         "sortable": False, "defaultVisible": True,  "source": "BDS 3,0"},
    {"key": "hazard",           "label": "HAZARD",         "type": "text",   "unit": None,   "category": "SAFETY",         "sortable": False, "defaultVisible": False, "source": "BDS 4,4/4,5"},
    {"key": "wind_shear_level", "label": "WS LEVEL",       "type": "number", "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,5"},
    {"key": "microburst_level", "label": "MB LEVEL",       "type": "number", "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,5"},
    {"key": "icing_level",      "label": "ICING LEVEL",    "type": "number", "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,5"},
    {"key": "wake_vortex_level","label": "WV LEVEL",       "type": "number", "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,5"},
    # --- Position ---
    {"key": "gnss_qual",        "label": "GNSS QUAL",      "type": "text",   "unit": None,   "category": "POSITION",       "sortable": False, "defaultVisible": True,  "source": "DF17 TC:31"},
    {"key": "latlon",           "label": "LAT / LON",      "type": "virtual","unit": "deg",  "category": "POSITION",       "sortable": False, "defaultVisible": True,  "source": "Local CPR Math"},
    {"key": "lat",              "label": "LATITUDE",       "type": "number", "unit": "deg",  "category": "POSITION",       "sortable": True,  "defaultVisible": False, "source": "Local CPR Math"},
    {"key": "lon",              "label": "LONGITUDE",      "type": "number", "unit": "deg",  "category": "POSITION",       "sortable": True,  "defaultVisible": False, "source": "Local CPR Math"},
    # --- Meteorology ---
    {"key": "meteo",            "label": "METEO / SENSORS","type": "virtual","unit": None,   "category": "METEO",          "sortable": False, "defaultVisible": True,  "source": "BDS4,4 + Calc"},
    {"key": "wind",             "label": "WIND",           "type": "text",   "unit": None,   "category": "METEO",          "sortable": False, "defaultVisible": False, "source": "BDS 4,4 Calc"},
    {"key": "sat",              "label": "SAT TEMP",       "type": "text",   "unit": "°C",   "category": "METEO",          "sortable": False, "defaultVisible": False, "source": "BDS 4,4/4,5"},
    # --- Integrity / accuracy (BDS 6,2 / TC29) ---
    {"key": "selected_heading", "label": "SEL HDG",        "type": "number", "unit": "deg",  "category": "INTEGRITY",      "sortable": True,  "defaultVisible": False, "source": "BDS 6,2/TC29"},
    {"key": "selected_alt_source","label":"SEL ALT SRC",   "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 6,2/BDS 4,0"},
    {"key": "autopilot_mode",   "label": "AUTOPILOT",      "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 6,2"},
    {"key": "vnav_mode",        "label": "VNAV MODE",      "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 4,0/6,2"},
    {"key": "alt_hold_mode",    "label": "ALT HOLD",       "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 4,0/6,2"},
    {"key": "approach_mode",    "label": "APP MODE",       "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 4,0/6,2"},
    {"key": "lnav_mode",        "label": "LNAV MODE",      "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 6,2"},
    {"key": "tcas_operational", "label": "TCAS OPER",      "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 6,2"},
    {"key": "nac_p",            "label": "NACp",           "type": "number", "unit": None,   "category": "INTEGRITY",      "sortable": True,  "defaultVisible": False, "source": "BDS 6,2/TC29"},
    {"key": "sil",              "label": "SIL",            "type": "number", "unit": None,   "category": "INTEGRITY",      "sortable": True,  "defaultVisible": False, "source": "BDS 6,2/TC29"},
    {"key": "nic_baro",         "label": "NIC BARO",       "type": "text",   "unit": None,   "category": "INTEGRITY",      "sortable": False, "defaultVisible": False, "source": "BDS 6,2/TC29"},
    # --- Extended altitude (BDS 4,5) ---
    {"key": "radio_height",     "label": "RADIO ALT",      "type": "number", "unit": "ft",   "category": "ALTITUDE",       "sortable": True,  "defaultVisible": False, "source": "BDS 4,5"},
    # --- Extended meteorology (BDS 4,4) ---
    {"key": "humidity",         "label": "HUMIDITY",       "type": "number", "unit": "%",    "category": "METEO",          "sortable": False, "defaultVisible": False, "source": "BDS 4,4"},
    {"key": "meteo_source",     "label": "METEO SRC",      "type": "text",   "unit": None,   "category": "METEO",          "sortable": False, "defaultVisible": False, "source": "BDS 4,4"},
    # --- Extended kinematics (BDS 6,0 inertial VR) ---
    {"key": "inertial_vr",      "label": "INERTIAL VR",    "type": "number", "unit": "ft/min", "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    # --- Heading source provenance ---
    {"key": "display_heading_source", "label": "HDG SOURCE", "type": "text",  "unit": None,   "category": "KINEMATICS",     "sortable": False, "defaultVisible": False, "source": "Arbitration"},
    # --- Deep ADS-B / Mode S / EHS fields (expert opt-in) ---
    {"key": "vert_rate_baro",   "label": "BARO VR",        "type": "number", "unit": "ft/min", "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    {"key": "vert_rate_inertial","label": "INERT VR",      "type": "number", "unit": "ft/min", "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 6,0"},
    {"key": "alt_mcp",          "label": "ALT MCP",        "type": "number", "unit": "ft",   "category": "ALTITUDE",       "sortable": True,  "defaultVisible": False, "source": "BDS 4,0"},
    {"key": "alt_fms",          "label": "ALT FMS",        "type": "number", "unit": "ft",   "category": "ALTITUDE",       "sortable": True,  "defaultVisible": False, "source": "BDS 4,0"},
    {"key": "wind_speed",       "label": "WIND SPD",       "type": "number", "unit": "kt",   "category": "METEO",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,4"},
    {"key": "wind_direction",   "label": "WIND DIR",       "type": "number", "unit": "deg",  "category": "METEO",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,4"},
    {"key": "static_pressure",  "label": "STATIC P",       "type": "number", "unit": "hPa",  "category": "METEO",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,4/4,5"},
    {"key": "turbulence_level", "label": "TURB LVL",       "type": "number", "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,4"},
    {"key": "msg_count",        "label": "MSG COUNT",      "type": "number", "unit": None,   "category": "SURVEILLANCE",   "sortable": True,  "defaultVisible": False, "source": "Sys Counter"},
    {"key": "data_age_heading", "label": "HDG AGE",        "type": "number", "unit": "s",    "category": "SURVEILLANCE",   "sortable": True,  "defaultVisible": False, "source": "Sys Clock"},
    {"key": "data_age_position","label": "POS AGE",        "type": "number", "unit": "s",    "category": "SURVEILLANCE",   "sortable": True,  "defaultVisible": False, "source": "Sys Clock"},
    {"key": "rssi_dbfs",        "label": "RSSI",           "type": "number", "unit": "dBFS", "category": "SURVEILLANCE",   "sortable": True,  "defaultVisible": False, "source": "ADSBee Beast"},
    {"key": "threat_icao",      "label": "RA THREAT ICAO", "type": "text",   "unit": None,   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 3,0"},
    {"key": "threat_range_nm",  "label": "RA THREAT RNG",  "type": "number", "unit": "NM",   "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 3,0"},
    {"key": "threat_bearing_deg","label":"RA THREAT BRG",  "type": "number", "unit": "deg",  "category": "SAFETY",         "sortable": True,  "defaultVisible": False, "source": "BDS 3,0"},
    {"key": "intent_next_wp",   "label": "INTENT WP",      "type": "text",   "unit": None,   "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,1"},
    {"key": "intent_wp_lat",    "label": "INTENT LAT",     "type": "number", "unit": "deg",  "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,2"},
    {"key": "intent_wp_lon",    "label": "INTENT LON",     "type": "number", "unit": "deg",  "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,2"},
    {"key": "intent_wp_cross_alt","label":"INTENT X ALT",  "type": "number", "unit": "ft",   "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,2"},
    {"key": "intent_bearing",   "label": "INTENT BRG",     "type": "number", "unit": "deg",  "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,3"},
    {"key": "intent_time_to_go","label": "INTENT TTG",     "type": "number", "unit": "min",  "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,3"},
    {"key": "intent_dist_to_go","label": "INTENT DTG",     "type": "number", "unit": "NM",   "category": "INTENT",         "sortable": True,  "defaultVisible": False, "source": "BDS 4,3"},
    {"key": "vhf1_freq_mhz",    "label": "VHF1",           "type": "number", "unit": "MHz",  "category": "COMMS",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf2_freq_mhz",    "label": "VHF2",           "type": "number", "unit": "MHz",  "category": "COMMS",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf3_freq_mhz",    "label": "VHF3",           "type": "number", "unit": "MHz",  "category": "COMMS",          "sortable": True,  "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf1_audio",       "label": "VHF1 AUDIO",     "type": "text",   "unit": None,   "category": "COMMS",          "sortable": False, "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf2_audio",       "label": "VHF2 AUDIO",     "type": "text",   "unit": None,   "category": "COMMS",          "sortable": False, "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf3_audio",       "label": "VHF3 AUDIO",     "type": "text",   "unit": None,   "category": "COMMS",          "sortable": False, "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "vhf_guard_audio",  "label": "121.5 AUDIO",    "type": "text",   "unit": None,   "category": "COMMS",          "sortable": False, "defaultVisible": False, "source": "BDS 4,8"},
    {"key": "air_vector_heading","label":"AIRV HDG",       "type": "number", "unit": "deg",  "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,3"},
    {"key": "air_vector_ias",   "label": "AIRV IAS",       "type": "number", "unit": "kt",   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,3"},
    {"key": "air_vector_mach",  "label": "AIRV MACH",      "type": "number", "unit": None,   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,3"},
    {"key": "air_vector_tas",   "label": "AIRV TAS",       "type": "number", "unit": "kt",   "category": "KINEMATICS",     "sortable": True,  "defaultVisible": False, "source": "BDS 5,3"},
    {"key": "air_vector_vr",    "label": "AIRV VR",        "type": "number", "unit": "ft/min","category": "KINEMATICS",    "sortable": True,  "defaultVisible": False, "source": "BDS 5,3"},
    {"key": "qsp_mcp_alt_change","label":"QSP MCP ALT",    "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_next_wp_change","label":"QSP NEXT WP",    "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_fms_vmode_change","label":"QSP FMS VMODE","type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_vhf_change",   "label": "QSP VHF",        "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_meteo_change", "label": "QSP METEO",      "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_fms_alt_change","label":"QSP FMS ALT",    "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    {"key": "qsp_baro_change",  "label": "QSP BARO",       "type": "number", "unit": None,   "category": "SYSTEM",         "sortable": True,  "defaultVisible": False, "source": "BDS 5,F"},
    # --- System timing ---
    {"key": "age",              "label": "AGE",            "type": "number", "unit": "s",    "category": "SYSTEM",         "sortable": True,  "defaultVisible": True,  "source": "Sys Clock"},
    {"key": "first_seen",       "label": "FIRST SEEN",     "type": "text",   "unit": None,   "category": "SYSTEM",         "sortable": False, "defaultVisible": False, "source": "Sys Clock"},
]

def decode_bds17_payload(payload_int):
    supported = []
    for index, bds_code in enumerate(CAPABILITY_BDS):
        if (payload_int >> (55 - index)) & 0x1:
            supported.append(bds_code)
    return {"supported_bds": supported}

def is_bds30_payload(payload_int):
    if payload_int == 0:
        return False

    if (payload_int >> 48) & 0xFF != 0x30:
        return False

    ara_reserved = (payload_int >> (55 - 21)) & 0x7F
    if ara_reserved >= 48:
        return False

    threat_type = (payload_int >> (55 - 29)) & 0x3
    return threat_type != 0x3

def decode_bds30_payload(payload_int):
    result = {
        "threat_type_indicator": (payload_int >> (55 - 29)) & 0x3,
        "issued_ra": bool((payload_int >> (55 - 8)) & 0x1),
        "corrective": bool((payload_int >> (55 - 9)) & 0x1),
        "downward_sense": bool((payload_int >> (55 - 10)) & 0x1),
        "increased_rate": bool((payload_int >> (55 - 11)) & 0x1),
        "sense_reversal": bool((payload_int >> (55 - 12)) & 0x1),
        "altitude_crossing": bool((payload_int >> (55 - 13)) & 0x1),
        "positive": bool((payload_int >> (55 - 14)) & 0x1),
        "no_below": bool((payload_int >> (55 - 22)) & 0x1),
        "no_above": bool((payload_int >> (55 - 23)) & 0x1),
        "no_left": bool((payload_int >> (55 - 24)) & 0x1),
        "no_right": bool((payload_int >> (55 - 25)) & 0x1),
        "ra_terminated": bool((payload_int >> (55 - 26)) & 0x1),
        "multiple_threat": bool((payload_int >> (55 - 27)) & 0x1),
    }

    threat_type = result["threat_type_indicator"]
    if threat_type == 1:
        threat_icao = (payload_int >> 2) & 0xFFFFFF
        result["threat_icao"] = f"{threat_icao:06X}"
    elif threat_type == 2:
        range_raw = (payload_int >> 6) & 0x7F
        bearing_raw = payload_int & 0x3F
        result["threat_range_nm"] = round((range_raw - 1) / 10.0, 1) if range_raw > 0 else None
        result["threat_bearing_deg"] = (6 * (bearing_raw - 1) + 3) if bearing_raw > 0 else None

    return result

def decode_bds62_payload(payload_int):
    result = {"subtype": (payload_int >> 49) & 0x3}

    alt_source_bit = (payload_int >> 47) & 0x1
    alt_raw = (payload_int >> 36) & 0x7FF
    if alt_raw == 0:
        result["selected_altitude"] = None
        result["selected_altitude_source"] = "N/A"
    else:
        result["selected_altitude"] = (alt_raw - 1) * 32
        result["selected_altitude_source"] = "FMS" if alt_source_bit == 1 else "MCP/FCU"

    baro_raw = (payload_int >> 27) & 0x1FF
    result["baro_pressure_setting"] = None if baro_raw == 0 else 800 + (baro_raw - 1) * 0.8

    hdg_status = (payload_int >> 26) & 0x1
    hdg_raw = (payload_int >> 17) & 0x1FF
    result["selected_heading"] = None if hdg_status == 0 else hdg_raw * 360 / 512

    result["nac_p"] = (payload_int >> 13) & 0xF
    result["nic_baro"] = (payload_int >> 12) & 0x1
    result["sil"] = (payload_int >> 10) & 0x3

    mode_status = (payload_int >> 9) & 0x1
    if mode_status == 0:
        result["autopilot"] = None
        result["vnav_mode"] = None
        result["altitude_hold_mode"] = None
        result["approach_mode"] = None
        result["lnav_mode"] = None
    else:
        result["autopilot"] = bool((payload_int >> 8) & 0x1)
        result["vnav_mode"] = bool((payload_int >> 7) & 0x1)
        result["altitude_hold_mode"] = bool((payload_int >> 6) & 0x1)
        result["approach_mode"] = bool((payload_int >> 4) & 0x1)
        result["lnav_mode"] = bool((payload_int >> 2) & 0x1)

    result["tcas_operational"] = bool((payload_int >> 3) & 0x1)
    return result

def summarise_capabilities(supported_bds):
    if not supported_bds:
        return "----"

    buckets = []
    if any(code.startswith("4,") or code.startswith("5,") or code.startswith("6,") for code in supported_bds):
        buckets.append("EHS")
    if any(code in {"4,1", "4,2", "4,3"} for code in supported_bds):
        buckets.append("INT")
    if any(code in {"4,4", "4,5"} for code in supported_bds):
        buckets.append("MET")
    if any(code.startswith("0,") for code in supported_bds):
        buckets.append("ES")

    if not buckets:
        buckets.append("GICB")
    return "CAP:" + "/".join(buckets)

def summarise_target_state_modes(decoded_data):
    mode_flags = []
    if decoded_data.get("autopilot") is True:
        mode_flags.append("AP")
    if decoded_data.get("vnav_mode") is True:
        mode_flags.append("VNAV")
    if decoded_data.get("altitude_hold_mode") is True:
        mode_flags.append("ALTHLD")
    if decoded_data.get("approach_mode") is True:
        mode_flags.append("APP")
    if decoded_data.get("lnav_mode") is True:
        mode_flags.append("LNAV")
    if decoded_data.get("tcas_operational") is True:
        mode_flags.append("TCAS")

    if mode_flags:
        return "/".join(mode_flags)
    if decoded_data.get("autopilot") is False:
        return "MANUAL"
    return "----"

def summarise_target_state_quality(decoded_data):
    parts = []
    nac_p = decoded_data.get("nac_p")
    sil = decoded_data.get("sil")
    if nac_p is not None:
        parts.append(f"NACp:{nac_p}")
    if sil is not None:
        parts.append(f"SIL:{sil}")
    if decoded_data.get("nic_baro"):
        parts.append("NICbaro")
    return " / ".join(parts) if parts else "----"

def build_target_state_log(icao, decoded_data):
    segments = []
    if decoded_data.get("selected_altitude") is not None:
        segments.append(f"{decoded_data.get('selected_altitude_source', 'N/A')} {int(decoded_data['selected_altitude'])}ft")
    if decoded_data.get("selected_heading") is not None:
        segments.append(f"HDG {round(float(decoded_data['selected_heading']))}deg")

    mode_summary = summarise_target_state_modes(decoded_data)
    if mode_summary != "----":
        segments.append(mode_summary)

    quality_summary = summarise_target_state_quality(decoded_data)
    if quality_summary != "----":
        segments.append(quality_summary)

    if not segments:
        return None, None

    ui_time = get_ui_time()
    summary = " | ".join(segments)
    log_text = (
        f"> <span class=\"ts-badge\">[{ui_time}]</span> TARGET STATE: "
        f"<span class=\"icao-badge\">{icao}</span> {summary}"
    )
    return f"tc29_{icao}_{summary}", log_text

def summarise_tcas_ra(decoded_data):
    if decoded_data.get("issued_ra") is not True:
        return "RA TERM" if decoded_data.get("ra_terminated") else "CLEAN"

    parts = ["RA"]
    parts.append("DESC" if decoded_data.get("downward_sense") else "CLB")
    parts.append("CORR" if decoded_data.get("corrective") else "PREV")

    if decoded_data.get("increased_rate"):
        parts.append("INC")
    if decoded_data.get("sense_reversal"):
        parts.append("REV")
    if decoded_data.get("altitude_crossing"):
        parts.append("XING")
    if decoded_data.get("positive"):
        parts.append("POS")
    if decoded_data.get("multiple_threat"):
        parts.append("MULTI")

    return " ".join(parts)

def build_tcas_ra_log(icao, decoded_data):
    summary = summarise_tcas_ra(decoded_data)
    if summary == "CLEAN":
        return None, None

    segments = [summary]

    blocked = []
    if decoded_data.get("no_below"):
        blocked.append("NO-BELOW")
    if decoded_data.get("no_above"):
        blocked.append("NO-ABOVE")
    if decoded_data.get("no_left"):
        blocked.append("NO-LEFT")
    if decoded_data.get("no_right"):
        blocked.append("NO-RIGHT")
    if blocked:
        segments.append("/".join(blocked))

    threat_type = decoded_data.get("threat_type_indicator")
    if threat_type == 1 and decoded_data.get("threat_icao"):
        segments.append(f"THREAT {decoded_data['threat_icao']}")
    elif threat_type == 2:
        threat_parts = []
        if decoded_data.get("threat_range_nm") is not None:
            threat_parts.append(f"{decoded_data['threat_range_nm']}NM")
        if decoded_data.get("threat_bearing_deg") is not None:
            threat_parts.append(f"BRG {int(decoded_data['threat_bearing_deg'])}deg")
        if threat_parts:
            segments.append("THREAT " + " ".join(threat_parts))

    ui_time = get_ui_time()
    summary_text = " | ".join(segments)
    log_text = (
        f"> <span class=\"ts-badge\">[{ui_time}]</span> TCAS RA: "
        f"<span class=\"icao-badge\">{icao}</span> {summary_text}"
    )
    return f"ra_{icao}_{summary_text}", log_text

def is_bds44_payload(payload_int):
    if payload_int == 0:
        return False

    fom = (payload_int >> (55 - 3)) & 0xF
    if fom > 4:
        return False

    if ((payload_int >> (55 - 4)) & 0x1) == 0:
        return False

    if wrong_status(payload_int, 34, 35, 11):
        return False
    if wrong_status(payload_int, 46, 47, 2):
        return False
    if wrong_status(payload_int, 49, 50, 6):
        return False

    wind_speed = (payload_int >> (55 - 13)) & 0x1FF
    wind_dir_raw = (payload_int >> (55 - 22)) & 0x1FF
    temp_sign = (payload_int >> (55 - 23)) & 0x1
    temp_raw = (payload_int >> (55 - 33)) & 0x3FF
    temp_c = signed_magnitude(temp_raw, temp_sign) * 0.25

    if wind_speed > 250:
        return False
    if temp_c < -80.0 or temp_c > 60.0:
        return False

    return not (wind_speed == 0 and wind_dir_raw == 0 and temp_raw == 0)

def decode_bds44_payload(payload_int):
    result = {"figure_of_merit": (payload_int >> (55 - 3)) & 0xF}

    if (payload_int >> (55 - 4)) & 0x1:
        result["wind_speed"] = (payload_int >> (55 - 13)) & 0x1FF
        result["wind_direction"] = ((payload_int >> (55 - 22)) & 0x1FF) * (180.0 / 256.0)

    temp_sign = (payload_int >> (55 - 23)) & 0x1
    temp_raw = (payload_int >> (55 - 33)) & 0x3FF
    result["static_air_temperature"] = signed_magnitude(temp_raw, temp_sign) * 0.25

    if (payload_int >> (55 - 34)) & 0x1:
        result["static_pressure"] = (payload_int >> (55 - 45)) & 0x7FF
    if (payload_int >> (55 - 46)) & 0x1:
        result["turbulence"] = (payload_int >> (55 - 48)) & 0x3
    if (payload_int >> (55 - 49)) & 0x1:
        result["humidity"] = ((payload_int >> (55 - 55)) & 0x3F) * (100.0 / 64.0)

    return result

def is_bds45_payload(payload_int):
    if payload_int == 0:
        return False
    if is_bds17_payload(payload_int):
        return False
    if (payload_int & 0x1F) != 0:
        return False

    if wrong_status(payload_int, 0, 1, 2):
        return False
    if wrong_status(payload_int, 3, 4, 2):
        return False
    if wrong_status(payload_int, 6, 7, 2):
        return False
    if wrong_status(payload_int, 9, 10, 2):
        return False
    if wrong_status(payload_int, 12, 13, 2):
        return False
    if wrong_status(payload_int, 15, 16, 10):
        return False
    if wrong_status(payload_int, 26, 27, 11):
        return False
    if wrong_status(payload_int, 38, 39, 12):
        return False

    if (payload_int >> (55 - 15)) & 0x1:
        temp_sign = (payload_int >> (55 - 16)) & 0x1
        temp_mag = (payload_int >> (55 - 25)) & 0x1FF
        temp_c = signed_magnitude(temp_mag, temp_sign) * 0.25
        if temp_c < -80.0 or temp_c > 60.0:
            return False

    return True

def decode_bds45_payload(payload_int):
    result = {}

    if (payload_int >> (55 - 0)) & 0x1:
        result["turbulence"] = (payload_int >> (55 - 2)) & 0x3
    if (payload_int >> (55 - 3)) & 0x1:
        result["wind_shear"] = (payload_int >> (55 - 5)) & 0x3
    if (payload_int >> (55 - 6)) & 0x1:
        result["microburst"] = (payload_int >> (55 - 8)) & 0x3
    if (payload_int >> (55 - 9)) & 0x1:
        result["icing"] = (payload_int >> (55 - 11)) & 0x3
    if (payload_int >> (55 - 12)) & 0x1:
        result["wake_vortex"] = (payload_int >> (55 - 14)) & 0x3
    if (payload_int >> (55 - 15)) & 0x1:
        temp_sign = (payload_int >> (55 - 16)) & 0x1
        temp_mag = (payload_int >> (55 - 25)) & 0x1FF
        result["static_air_temperature"] = signed_magnitude(temp_mag, temp_sign) * 0.25
    if (payload_int >> (55 - 26)) & 0x1:
        result["static_pressure"] = (payload_int >> (55 - 37)) & 0x7FF
    if (payload_int >> (55 - 38)) & 0x1:
        result["radio_height"] = ((payload_int >> (55 - 50)) & 0xFFF) * 16

    return result

def format_temperature(temp_c):
    return f"{round(float(temp_c), 1)}C"

def turbulence_label(level):
    labels = {0: "TURB NIL", 1: "TURB LGT", 2: "TURB MOD", 3: "TURB SEV"}
    return labels.get(level)

def hazard_level_label(level):
    labels = {0: "NIL", 1: "LIGHT", 2: "MOD", 3: "SEV"}
    return labels.get(level)

def bds44_fom_label(value):
    labels = {
        0: "INVALID",
        1: "INS",
        2: "GNSS",
        3: "DME/DME",
        4: "VOR/DME",
    }
    return labels.get(value, "RESERVED")

def build_hazard_summary(decoded_data):
    labels = {
        "turbulence": {0: None, 1: "TURB LGT", 2: "TURB MOD", 3: "TURB SEV"},
        "wind_shear": {0: None, 1: "WS LGT", 2: "WS MOD", 3: "WS SEV"},
        "microburst": {0: None, 1: "MB LGT", 2: "MB MOD", 3: "MB SEV"},
        "icing": {0: None, 1: "ICE LGT", 2: "ICE MOD", 3: "ICE SEV"},
        "wake_vortex": {0: None, 1: "WV LGT", 2: "WV MOD", 3: "WV SEV"},
    }

    parts = []
    for field_name, field_labels in labels.items():
        value = decoded_data.get(field_name)
        if value is None:
            continue
        label = field_labels.get(value)
        if label:
            parts.append(label)
    return " | ".join(parts) if parts else "----"

def angular_difference(angle_a, angle_b):
    diff = abs(float(angle_a) - float(angle_b)) % 360.0
    return min(diff, 360.0 - diff)

def score_bds50(decoded_data, known_state):
    score = 0.0
    matched = 0

    known_speed = known_state.get("speed")
    if known_speed not in [None, "----"] and decoded_data.get("groundspeed") is not None:
        score += abs(float(decoded_data["groundspeed"]) - float(known_speed)) / 50.0
        matched += 1

    known_track = known_state.get("track")
    if known_track not in [None, "----"] and decoded_data.get("true_track") is not None:
        score += angular_difference(decoded_data["true_track"], known_track) / 30.0
        matched += 1

    known_tas = known_state.get("tas")
    if known_tas not in [None, "----"] and decoded_data.get("true_airspeed") is not None:
        score += abs(float(decoded_data["true_airspeed"]) - float(known_tas)) / 50.0
        matched += 1

    return score if matched > 0 else float("inf")

def score_bds60(decoded_data, known_state):
    score = 0.0
    matched = 0

    known_heading = known_state.get("heading")
    if known_heading not in [None, "----"] and decoded_data.get("magnetic_heading") is not None:
        score += angular_difference(decoded_data["magnetic_heading"], known_heading) / 30.0
        matched += 1

    known_ias = known_state.get("ias")
    if known_ias not in [None, "----"] and decoded_data.get("indicated_airspeed") is not None:
        score += abs(float(decoded_data["indicated_airspeed"]) - float(known_ias)) / 50.0
        matched += 1

    known_mach = known_state.get("mach")
    if known_mach not in [None, "----"] and decoded_data.get("mach") is not None:
        score += abs(float(decoded_data["mach"]) - float(known_mach)) / 0.1
        matched += 1

    return score if matched > 0 else float("inf")

def infer_comm_b_type(message_hex, known_state=None):
    try:
        df_int = int(message_hex[:2], 16) >> 3
        if df_int not in {20, 21}:
            return "UNKNOWN", {}
        mb_int = int(message_hex[8:22], 16)
    except Exception:
        return "UNKNOWN", {}

    if is_bds17_payload(mb_int):
        return "BDS17", decode_bds17_payload(mb_int)

    if is_bds30_payload(mb_int):
        return "BDS30", decode_bds30_payload(mb_int)

    if is_bds40_payload(mb_int):
        return "BDS40", decode_bds40_payload(mb_int)

    if is_bds44_payload(mb_int):
        return "BDS44", decode_bds44_payload(mb_int)

    if is_bds45_payload(mb_int):
        return "BDS45", decode_bds45_payload(mb_int)

    if is_bds41_payload(mb_int):
        return "BDS41", decode_bds41_payload(mb_int)

    if is_bds42_payload(mb_int):
        return "BDS42", decode_bds42_payload(mb_int)

    if is_bds43_payload(mb_int):
        return "BDS43", decode_bds43_payload(mb_int)

    if is_bds48_payload(mb_int):
        return "BDS48", decode_bds48_payload(mb_int)

    if is_bds53_payload(mb_int):
        return "BDS53", decode_bds53_payload(mb_int)

    if is_bds5f_payload(mb_int):
        return "BDS5F", decode_bds5f_payload(mb_int)

    bds50_ok = is_bds50_payload(mb_int)
    bds60_ok = is_bds60_payload(mb_int)

    if bds50_ok and not bds60_ok:
        return "BDS50", decode_bds50_payload(mb_int)
    if bds60_ok and not bds50_ok:
        return "BDS60", decode_bds60_payload(mb_int)
    if not bds50_ok and not bds60_ok:
        return "UNKNOWN", {}

    decoded_50 = decode_bds50_payload(mb_int)
    decoded_60 = decode_bds60_payload(mb_int)
    known_state = known_state or {}
    score_50 = score_bds50(decoded_50, known_state)
    score_60 = score_bds60(decoded_60, known_state)

    if score_50 < score_60:
        return "BDS50", decoded_50
    if score_60 < score_50:
        return "BDS60", decoded_60

    if score_50 == float("inf") and score_60 == float("inf"):
        return "UNKNOWN", {}

    return "BDS50", decoded_50

try:
    from pyModeS import PipeDecoder
except ImportError:
    try:
        from pyModeS.decoder import PipeDecoder
    except ImportError:
        class PipeDecoder:
            def __init__(self): pass
            def decode(self, payload, timestamp=None):
                icao = extract_icao_address(payload)
                if not icao:
                    return {}
                result = {"icao": icao}
                try:
                    df_int = int(payload[:2], 16) >> 3
                except Exception:
                    return result
                altitude = decode_legacy_altitude(payload, df_int)
                if altitude is not None:
                    result["altitude"] = altitude
                return result

# --- Configuration ---
RUNTIME_CONFIG = load_runtime_config()
PORT = RUNTIME_CONFIG["port"]
BAUD = RUNTIME_CONFIG["baud"]
WS_HOST = RUNTIME_CONFIG["ws_host"]
WS_PORT = RUNTIME_CONFIG["ws_port"]
HTTP_PORT = RUNTIME_CONFIG["http_port"]
HOSTING_MANAGER = HostingManager(BASE_DIR, HTTP_PORT, WS_PORT)
WS_LOOP = None
WS_CLIENTS = set()
UI_COMMANDS = (
    "toggle_map", "toggle_ifr", "toggle_vfr",
    "span_30m", "span_1h", "span_2h", "span_4h", "span_day",
    "toggle_night", "toggle_osd", "export_3d",
)
UI_STATE_BOOL_KEYS = ("mapEnabled", "ifrEnabled", "vfrEnabled", "nightMode", "osdVisible")
UI_STATE_KEYS = (
    *UI_STATE_BOOL_KEYS, "activeSpan", "exportState", "exportProgress",
)
UI_SPAN_KEYS = (None, "30m", "1h", "2h", "4h", "day")
UI_EXPORT_STATES = ("idle", "working", "done", "error")
UI_STATE_STALE_SEC = 6.0
UI_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# Live-map toggle state reported by browser map tabs (keyed by WebSocket).
# The earliest-reporting connected map is the controlling map for Stream Deck.
UI_STATE_LOCK = threading.Lock()
UI_MAP_REPORTS = {}
UI_STATE = {"seq": 0, "revision": 0, "signature": None}
RECEIVER_ID = RUNTIME_CONFIG["receiver_id"]
RX_MODE = RUNTIME_CONFIG["rx_mode"]
RECEIVER_A_CONFIG = RUNTIME_CONFIG["receiver_a"]
RECEIVER_B_CONFIG = RUNTIME_CONFIG["receiver_b"]
VDL2_FEED = Vdl2JsonFeed()
VDL2_DECODER = Vdl2Decoder(BASE_DIR)


def get_vdl2_feed_path():
    return VDL2_DECODER.feed_path or RUNTIME_CONFIG.get("vdl2_json_path", "")


def save_vdl2_runtime_config(updates):
    config = {**RUNTIME_CONFIG, **updates}
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(CONFIG_PATH),
                                         encoding="utf-8", delete=False) as config_file:
            temp_path = config_file.name
            json.dump(config, config_file, indent=4)
        os.replace(temp_path, CONFIG_PATH)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
    RUNTIME_CONFIG.update(updates)


def get_vdl2_feed_snapshot():
    with VDL2_DECODER.lock:
        return VDL2_FEED.snapshot(get_vdl2_feed_path())

# ==========================================
# --- DARTS HTTP API SERVER (field registry + grid config) ---
# Runs on HTTP_PORT (default 8766) alongside the WebSocket server.
# Provides CORS-enabled endpoints for the frontend column manager.
# ==========================================
class DARTSAPIHandler(http.server.BaseHTTPRequestHandler):
    """Lightweight HTTP handler serving field registry and grid config endpoints."""

    def _allow_hosting_control(self, require_origin=False):
        expected_host = f"localhost:{self.server.server_port}"
        origin = self.headers.get("Origin")
        allowed = (
            ipaddress.ip_address(self.client_address[0]).is_loopback
            and self.headers.get("Host", "").lower() == expected_host
            and self.headers.get("X-DARTS-Hosting") == "1"
            and (origin == f"http://{expected_host}" if origin or require_origin
                 else self.headers.get("Sec-Fetch-Site") == "same-origin")
        )
        if not allowed:
            self._send_json({"error": f"Open http://{expected_host}/map on this PC to manage hosting"}, status=403)
        return allowed

    def _allow_decoder_control(self):
        origin = self.headers.get("Origin")
        allowed_hosts = ("localhost", "127.0.0.1", "::1")
        try:
            host = urlparse(f"//{self.headers.get('Host', '')}").hostname
            permitted = (ipaddress.ip_address(self.client_address[0]).is_loopback
                         and host in allowed_hosts
                         and (origin is None or (
                             urlparse(origin).scheme in ("http", "https")
                             and urlparse(origin).hostname in allowed_hosts)))
        except ValueError:
            permitted = False
        if not permitted:
            self._send_json({"error": "Open the map at http://localhost:"
                             f"{HTTP_PORT}/map on the server PC to control dumpvdl2"}, status=403)
            return False
        return True

    def log_message(self, msg_format, *args):
        # Log 4xx/5xx only; suppress noisy 200/OPTIONS to keep console clean.
        # BaseHTTPRequestHandler passes (request_line, status_code, size) as args.
        # Extract status code defensively; fall back to full args string if layout differs.
        try:
            code = str(args[1]) if len(args) > 1 else ""
        except Exception:
            code = ""
        if code.startswith(("4", "5")):
            log_msg = " ".join(str(a) for a in args)
            print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.YELLOW}[HTTP API] {log_msg}{ANSI.RESET}")

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body, status=200, content_type="application/octet-stream", extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(str(key), str(value))
        self.end_headers()
        self.wfile.write(body)

    def _parse_request_target(self):
        parsed = urlparse(self.path)
        return parsed.path, parse_qs(parsed.query)

    def _serve_text_file(self, path, content_type="text/plain; charset=utf-8"):
        try:
            with open(path, "rb") as handle:
                self._send_bytes(handle.read(), content_type=content_type)
        except FileNotFoundError:
            self._send_json({"error": "Not found"}, status=404)

    def _serve_sound_file(self, sound_id):
        sound_file = resolve_numbered_sound_file(sound_id)
        if sound_file is None:
            self._send_json({"error": "Not found"}, status=404)
            return
        try:
            with open(sound_file["path"], "rb") as handle:
                self._send_bytes(handle.read(), content_type="audio/wav")
        except FileNotFoundError:
            self._send_json({"error": "Not found"}, status=404)

    def _parse_trail_range(self, query):
        trail_cfg = get_trail_config_snapshot()
        max_window_ms = int(trail_cfg["maximum_window_minutes"] * 60000)
        now_ms = int(time.time() * 1000)

        def _parse_ms(name, default):
            raw = query.get(name, [default])[0]
            try:
                return int(raw)
            except Exception:
                raise ValueError(f"Invalid '{name}' parameter")

        from_ms = _parse_ms("from", now_ms - max_window_ms)
        to_ms = _parse_ms("to", now_ms)
        if to_ms < from_ms:
            raise ValueError("'to' must be greater than or equal to 'from'")
        if (to_ms - from_ms) > max_window_ms:
            raise ValueError("Requested trail window exceeds configured maximum")
        icao = query.get("icao", [None])[0]
        if icao:
            icao = str(icao).strip().upper() or None
        return from_ms, to_ms, icao

    def _handle_get_trails(self, query):
        try:
            from_ms, to_ms, icao = self._parse_trail_range(query)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        rows = query_trail_rows(from_ms, to_ms, icao=icao)
        compact_rows = [
            [icao_row, int(ts_ms), lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type]
            for _row_id, icao_row, ts_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type in (row[:11] for row in rows)
        ]
        self._send_json({
            "from": from_ms,
            "to": to_ms,
            "fields": ["icao", "time", "lat", "lon", "altitude", "on_ground", "callsign", "source_label", "receiver_id", "marker_type"],
            "rows": compact_rows,
        })

    def _handle_export_trails_geojson(self, query):
        try:
            from_ms, to_ms, icao = self._parse_trail_range(query)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        payload = build_geojson_from_trail_rows(
            query_trail_rows(from_ms, to_ms, icao=icao, apply_backstop=False),
            apply_backstop=True,
        )
        trail_cfg = get_trail_config_snapshot()
        filename = f'{trail_cfg["export"]["filename_prefix"]}_{from_ms}_{to_ms}.geojson'
        self._send_bytes(
            json.dumps(payload).encode("utf-8"),
            content_type="application/geo+json",
            extra_headers={
                "Content-Disposition": f'{trail_cfg["export"]["content_disposition"]}; filename="{filename}"'
            },
        )

    def _handle_export_trails_geojson_3d(self, query):
        try:
            from_ms, to_ms, icao = self._parse_trail_range(query)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        try:
            path, filename = export_trails_3d(from_ms, to_ms, icao=icao)
        except Exception as exc:
            print(f"ERROR: manual 3D export failed: {exc}")
            self._send_json({"error": "3D export failed; see server log"}, status=500)
            return
        trail_cfg = get_trail_config_snapshot()
        with open(path, "rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", "application/geo+json")
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
            self.send_header("Content-Disposition",
                             f'{trail_cfg["export"]["content_disposition"]}; filename="{filename}"')
            self.end_headers()
            try:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                print(f"ERROR: manual 3D export download disconnected: {filename}")

    def do_OPTIONS(self):
        if urlparse(self.path).path == "/api/vdl2-decoder" and not self._allow_decoder_control():
            return
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path, query = self._parse_request_target()
        if path == "/api/hosting":
            if not self._allow_hosting_control():
                return
            try:
                self._send_json(HOSTING_MANAGER.status())
            except (OSError, ValueError) as exc:
                self._send_json({"error": str(exc)}, status=500)
        elif path == "/api/fields":
            # Return the complete field registry so frontends can build column pickers
            self._send_json(FIELD_REGISTRY)
        elif path == "/api/map-data":
            self._send_json(get_map_data_snapshot())
        elif path == "/api/visitor-map-data":
            self._send_json(get_map_data_snapshot(include_ifr=False))
        elif path == "/api/ultra-style":
            self._send_json(normalize_ultra_style(RUNTIME_CONFIG))
        elif path == "/api/data-tag-style":
            self._send_json(normalize_data_tag_style(RUNTIME_CONFIG.get("data_tag_style")))
        elif path in ("/", "/map"):
            self._serve_text_file(LIVE_MAP_PATH, content_type="text/html; charset=utf-8")
        elif path == "/grid":
            self._serve_text_file(LIVE_GRID_PATH, content_type="text/html; charset=utf-8")
        elif re.fullmatch(r"/sounds/\d{2}(?:\.wav)?", path, flags=re.IGNORECASE):
            sound_id = os.path.basename(path).split(".", 1)[0]
            self._serve_sound_file(sound_id)
        elif path == "/api/grid-config":
            # Returns the default config structure; user preferences are stored client-side
            default_cols = [f["key"] for f in FIELD_REGISTRY if f["defaultVisible"]]
            self._send_json({"columns": default_cols, "sortKey": None, "sortDir": "asc"})
        elif path == "/api/audit-config":
            with audit_config_lock:
                cfg = dict(audit_config_cache)
            self._send_json(cfg)
        elif path == "/api/audit-alerts":
            with audit_alerts_lock:
                alerts = list(audit_active_alerts)
            self._send_json(alerts)
        elif path == "/api/rx-config":
            self._send_json({
                "rx_mode": RX_MODE,
                "receiver_a": RECEIVER_A_CONFIG,
                "receiver_b": RECEIVER_B_CONFIG,
            })
        elif path == "/api/vdl2-config":
            label_scale = RUNTIME_CONFIG.get("vdl2_position_label_scale", 1)
            if (isinstance(label_scale, bool) or not isinstance(label_scale, (int, float))
                    or not math.isfinite(label_scale) or not 0.5 <= label_scale <= 3):
                label_scale = 1
            self._send_json({
                "json_path": get_vdl2_feed_path(),
                "position_label_scale": label_scale,
                "position_data_colour": normalize_vdl2_position_data_colour(
                    RUNTIME_CONFIG.get("vdl2_position_data_colour")
                ),
            })
        elif path == "/api/vdl2-decoder":
            if not self._allow_decoder_control():
                return
            with VDL2_DECODER.lock:
                self._send_json({
                    "config": RUNTIME_CONFIG.get("vdl2_decoder", DEFAULT_DECODER_CONFIG),
                    "status": VDL2_DECODER.status(),
                })
        elif path == "/api/vdl2-observer":
            params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            cursors, stream_ids = params.get("cursor"), params.get("stream_id")
            if cursors is None and stream_ids is None:
                observer = (None, None)
            elif (cursors is None or stream_ids is None or len(cursors) != 1
                  or len(stream_ids) != 1 or not re.fullmatch(r"[0-9]{1,18}", cursors[0])
                  or not re.fullmatch(r"[0-9a-f]{32}", stream_ids[0])):
                self._send_json({"error": "Invalid observer cursor or stream_id"}, status=400)
                return
            else:
                observer = (int(cursors[0]), stream_ids[0])
            try:
                with VDL2_DECODER.lock:
                    self._send_json(VDL2_FEED.snapshot(get_vdl2_feed_path(), observer=observer))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                print(f"ERROR: VDL2 observer read failed: {exc}")
                self._send_json({"error": "VDL2 observer read failed; see server log"}, status=503)
        elif path == "/api/vdl2-feed":
            self._send_json(get_vdl2_feed_snapshot())
        elif path == "/api/vdl2-history":
            params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            values = params.get("index")
            if values is not None and (len(values) != 1 or not re.fullmatch(r"[+-]?[0-9]+", values[0])):
                self._send_json({"error": "index must be an integer"}, status=400)
                return
            stream_ids = params.get("stream_id")
            if stream_ids is not None and (len(stream_ids) != 1 or not stream_ids[0]):
                self._send_json({"error": "stream_id must be nonempty"}, status=400)
                return
            index = None
            if values is not None:
                digits = values[0].lstrip("+-").lstrip("0") or "0"
                index = int(digits) if len(digits) <= 18 else 10**18
                if values[0].startswith("-"):
                    index = -index
            with VDL2_DECODER.lock:
                result = VDL2_FEED.history(get_vdl2_feed_path(), index, stream_ids[0] if stream_ids else None)
            status = 409 if result.get("error") == "stream_id mismatch" else (503 if "error" in result else 200)
            self._send_json(result, status=status)
        elif path == "/api/rx-status":
            now = time.time()
            status_out = {}
            with rx_status_lock:
                snapshot = {k: dict(v) for k, v in receiver_status.items()}
            for label in ("A", "B"):
                s = snapshot[label]
                last_t = s.get("last_frame_time", 0)
                age_ms = int((now - last_t) * 1000) if last_t > 0 else None
                last_adsb = s.get("last_adsb_frame_time", 0)
                adsb_age_ms = int((now - last_adsb) * 1000) if last_adsb > 0 else None
                status_out[label] = {
                    "connected": s.get("connected", False),
                    "port": s.get("port", ""),
                    "last_frame_age_ms": age_ms,
                    "last_adsb_frame_age_ms": adsb_age_ms,
                    "module_name": s.get("module_name", ""),
                    "module_id": s.get("module_id", ""),
                }
            self._send_json(status_out)
        elif path == "/api/altitude-colours":
            with altitude_colours_lock:
                levels = [
                    {"altitude": int(entry["altitude"]), "colour": [int(c) for c in entry["colour"]]}
                    for entry in ALTITUDE_COLOUR_LEVELS
                ]
            self._send_json({"levels": levels})
        elif path == "/api/trails":
            self._handle_get_trails(query)
        elif path == "/api/trails/export.geojson":
            self._handle_export_trails_geojson(query)
        elif path == "/api/trails/export3d.geojson":
            self._handle_export_trails_geojson_3d(query)
        elif path == "/api/trail-rules":
            cfg = get_trail_config_snapshot()
            cfg["persistence"]["db_path"] = get_trail_db_path()
            self._send_json(cfg)
        elif path == "/api/ui-state":
            self._send_json(get_ui_state_snapshot())
        elif path == "/api/night-config":
            self._send_json(get_night_config_snapshot())
        else:
            self._send_json({"error": "Not found"}, status=404)

    def do_POST(self):
        path, _query = self._parse_request_target()
        if path == "/api/hosting":
            if not self._allow_hosting_control(require_origin=True):
                return
            if self.headers.get_content_type() != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, status=400)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request length")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Invalid hosting request")
                if data.get("action") == "save":
                    HOSTING_MANAGER.save(data.get("config"))
                    state = HOSTING_MANAGER.status()
                elif data.get("action") == "start" and data.get("access_confirmed") is True:
                    state = HOSTING_MANAGER.start()
                elif data.get("action") == "stop":
                    state = HOSTING_MANAGER.stop()
                else:
                    raise ValueError("Choose save, stop, or start with Cloudflare Access confirmed")
                self._send_json(state)
            except (ValueError, UnicodeDecodeError) as exc:
                self._send_json({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=409)
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._send_json({"error": f"Hosting operation failed: {exc}"}, status=500)
        elif path == "/api/ui-command":
            try:
                length = int(self.headers.get("Content-Length", 0))
                if length < 0:
                    raise ValueError("Invalid Content-Length")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json({"error": "Invalid JSON"}, status=400)
                return

            command = data.get("command") if isinstance(data, dict) else None
            if command not in UI_COMMANDS:
                self._send_json({"error": f"command must be one of: {', '.join(UI_COMMANDS)}"}, status=400)
                return
            request_id = data.get("request_id")
            if request_id is not None and not is_valid_ui_request_id(request_id):
                self._send_json({"error": "request_id must be 1-64 characters of A-Z, a-z, 0-9, _ . : -"}, status=400)
                return
            loop = WS_LOOP
            if loop is None or not loop.is_running():
                self._send_json({"error": "WebSocket server unavailable"}, status=503)
                return
            send = broadcast_ui_command(command, request_id)
            try:
                future = asyncio.run_coroutine_threadsafe(send, loop)
            except RuntimeError:
                send.close()
                self._send_json({"error": "WebSocket server unavailable"}, status=503)
                return
            try:
                future.result(timeout=2)
            except concurrent.futures.TimeoutError:
                future.cancel()
                self._send_json({"error": "UI command delivery timed out"}, status=503)
                return
            response = {"ok": True, "command": command}
            if request_id is not None:
                response["request_id"] = request_id
            self._send_json(response)
        elif path == "/api/audit-config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_json({"error": "Invalid JSON"}, status=400)
                return

            point_name = data.get("point_name", "").strip()
            if not point_name:
                self._send_json({"error": "point_name is required"}, status=400)
                return
            outer_nm = float(data.get("outer_radius_nm", 0.3))
            inner_nm = float(data.get("inner_radius_nm", 0.1))
            colour_r = int(data.get("colour_r", 255))
            colour_g = int(data.get("colour_g", 165))
            colour_b = int(data.get("colour_b", 0))
            outer_nm = max(0.1, min(100.0, outer_nm))
            inner_nm = max(0.05, min(outer_nm, inner_nm))
            colour_r = max(0, min(255, colour_r))
            colour_g = max(0, min(255, colour_g))
            colour_b = max(0, min(255, colour_b))
            save_audit_point_config(point_name, outer_nm, inner_nm, colour_r, colour_g, colour_b)
            self._send_json({"ok": True, "point_name": point_name})
        elif path == "/api/vdl2-decoder":
            if not self._allow_decoder_control():
                return
            if self.headers.get_content_type() != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, status=400)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 16384:
                    raise ValueError("Decoder request must contain at most 16384 bytes")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(data, dict) or data.get("action") not in ("save", "start", "stop"):
                    raise ValueError("action must be save, start, or stop")
                with VDL2_DECODER.lock:
                    if data["action"] == "stop":
                        state = VDL2_DECODER.stop()
                    else:
                        if VDL2_DECODER.status()["running"]:
                            raise RuntimeError("Stop HYPER's dumpvdl2 before changing its settings")
                        config = validate_decoder_config(data.get("config"))
                        save_vdl2_runtime_config({"vdl2_decoder": config})
                        state = (VDL2_DECODER.start(config, VDL2_FEED.snapshot)
                                 if data["action"] == "start" else VDL2_DECODER.status())
                    self._send_json({"ok": True, "status": state})
            except (ValueError, UnicodeDecodeError) as exc:
                self._send_json({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=409)
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._send_json({"error": f"Decoder operation failed: {exc}"}, status=500)
        elif path == "/api/vdl2-config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json({"error": "Invalid JSON"}, status=400)
                return
            json_path = data.get("json_path") if isinstance(data, dict) else None
            if not isinstance(json_path, str) or len(json_path) > 2048:
                self._send_json({"error": "json_path must be a string of at most 2048 characters"}, status=400)
                return
            try:
                with VDL2_DECODER.lock:
                    if VDL2_DECODER.status()["running"]:
                        raise RuntimeError("Stop HYPER's dumpvdl2 before selecting an external JSON feed")
                    save_vdl2_runtime_config({"vdl2_json_path": json_path.strip()})
                    VDL2_DECODER.select_external_feed()
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=409)
                return
            except OSError as exc:
                self._send_json({"error": f"Failed to persist VDL2 path: {exc}"}, status=500)
                return
            self._send_json({"ok": True, "json_path": RUNTIME_CONFIG["vdl2_json_path"]})
        elif path == "/api/rx-config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_json({"error": "Invalid JSON"}, status=400)
                return

            global RX_MODE, RECEIVER_A_CONFIG, RECEIVER_B_CONFIG

            new_mode = data.get("rx_mode", RX_MODE)
            if new_mode not in ("A", "B", "DUAL"):
                self._send_json({"error": "Invalid rx_mode"}, status=400)
                return

            prev_mode = RX_MODE
            new_a = data.get("receiver_a", RECEIVER_A_CONFIG)
            new_b = data.get("receiver_b", RECEIVER_B_CONFIG)

            # Validate sub-configs
            for cfg in (new_a, new_b):
                if not isinstance(cfg, dict):
                    self._send_json({"error": "receiver_a/b must be objects"}, status=400)
                    return

            RX_MODE = new_mode
            RECEIVER_A_CONFIG = new_a
            RECEIVER_B_CONFIG = new_b

            # Persist to runtime_config.json
            try:
                RUNTIME_CONFIG.update({"rx_mode": RX_MODE, "receiver_a": RECEIVER_A_CONFIG, "receiver_b": RECEIVER_B_CONFIG})
                with open(CONFIG_PATH, "w") as f:
                    json.dump(RUNTIME_CONFIG, f, indent=4)
            except Exception as exc:
                print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.YELLOW}WARNING: Failed to persist rx-config: {exc}{ANSI.RESET}")

            # Determine which receivers to restart
            restart_flag = data.get("restart")
            if restart_flag == "A" or restart_flag == "BOTH":
                threading.Thread(target=restart_receiver, args=("A",), daemon=True).start()
            if restart_flag == "B" or restart_flag == "BOTH":
                threading.Thread(target=restart_receiver, args=("B",), daemon=True).start()
            if restart_flag is None:
                # Mode changed — restart threads for newly active receivers
                needs_a = new_mode in ("A", "DUAL")
                needs_b = new_mode in ("B", "DUAL")
                had_a = prev_mode in ("A", "DUAL")
                had_b = prev_mode in ("B", "DUAL")
                if needs_a and not had_a:
                    threading.Thread(target=restart_receiver, args=("A",), daemon=True).start()
                elif had_a and not needs_a:
                    receiver_stop_events["A"].set()
                    with rx_status_lock:
                        receiver_status["A"]["connected"] = False
                if needs_b and not had_b:
                    threading.Thread(target=restart_receiver, args=("B",), daemon=True).start()
                elif had_b and not needs_b:
                    receiver_stop_events["B"].set()
                    with rx_status_lock:
                        receiver_status["B"]["connected"] = False

            self._send_json({"ok": True, "rx_mode": RX_MODE})
        elif path == "/api/rx-console":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                data = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_json({"error": "Invalid JSON"}, status=400)
                return

            label = str(data.get("label", "")).upper().strip()
            command = str(data.get("command", "")).strip()
            timeout_s = data.get("timeout_s", 1.2)

            if label not in ("A", "B"):
                self._send_json({"error": "label must be A or B"}, status=400)
                return
            if not command:
                self._send_json({"error": "command is required"}, status=400)
                return
            if len(command) > 120:
                self._send_json({"error": "command too long"}, status=400)
                return
            if not is_allowed_console_at_command(command):
                self._send_json({"error": "Only read-only AT commands are allowed (AT, AT+HELP, AT+...?)"}, status=400)
                return
            try:
                timeout_s = float(timeout_s)
            except Exception:
                timeout_s = 1.2
            timeout_s = max(0.2, min(4.0, timeout_s))

            response = run_rx_console_command(label, command, timeout_s)
            self._send_json(response)
        else:
            self._send_json({"error": "Not found"}, status=404)

def run_http_server():
    """Run the DARTS HTTP API server bound to localhost only (security: no LAN exposure)."""
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), DARTSAPIHandler)
        server.serve_forever()
    except OSError as e:
        print(f"{ANSI.RED}[DARTS] HTTP API server failed to start on port {HTTP_PORT}: {e}{ANSI.RESET}")

# --- Bare-Metal ICAO 6-Bit Alphabet ---
ICAO_ALPHABET = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ#####_###############0123456789######"

def decode_baudot_string(mb_bin):
    try:
        callsign = ""
        for i in range(8, 56, 6):
            char_binary = mb_bin[i:i+6]
            char_index = int(char_binary, 2)
            callsign += ICAO_ALPHABET[char_index]
        return callsign.replace("_", " ").replace("#", "").strip()
    except Exception:
        return None

def get_iso_time():
    return datetime.datetime.now().isoformat(timespec='milliseconds')

def get_ui_time():
    return datetime.datetime.now().strftime('%H:%M:%S')


def _deep_merge_dict(base, override):
    merged = copy.deepcopy(base)
    if not isinstance(override, dict):
        return merged
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dict(merged[key], value)
        else:
            merged[key] = value
    return merged


def _safe_float(value, default, minimum=None, maximum=None):
    try:
        value = float(value)
    except Exception:
        value = float(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _safe_int(value, default, minimum=None, maximum=None):
    try:
        value = int(value)
    except Exception:
        value = int(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _safe_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return bool(default)


def _normalize_trail_config(raw_payload):
    cfg = _deep_merge_dict(DEFAULT_TRAIL_CONFIG, raw_payload if isinstance(raw_payload, dict) else {})
    cfg["note"] = str(cfg.get("note") or DEFAULT_TRAIL_CONFIG["note"])
    cfg["maximum_window_minutes"] = _safe_int(cfg.get("maximum_window_minutes"), DEFAULT_TRAIL_CONFIG["maximum_window_minutes"], minimum=1, maximum=1440)
    cfg["stale_position_threshold_seconds"] = _safe_float(
        cfg.get("stale_position_threshold_seconds"),
        DEFAULT_TRAIL_CONFIG["stale_position_threshold_seconds"],
        minimum=1.0,
        maximum=600.0,
    )

    adaptive = cfg.get("adaptive_gap", {})
    adaptive["enabled"] = _safe_bool(adaptive.get("enabled", True), default=True)
    adaptive["history_size"] = _safe_int(adaptive.get("history_size"), DEFAULT_TRAIL_CONFIG["adaptive_gap"]["history_size"], minimum=3, maximum=120)
    adaptive["multiplier"] = _safe_float(adaptive.get("multiplier"), DEFAULT_TRAIL_CONFIG["adaptive_gap"]["multiplier"], minimum=1.0, maximum=20.0)
    adaptive["min_seconds"] = _safe_float(adaptive.get("min_seconds"), DEFAULT_TRAIL_CONFIG["adaptive_gap"]["min_seconds"], minimum=1.0, maximum=600.0)
    adaptive["max_seconds"] = _safe_float(adaptive.get("max_seconds"), DEFAULT_TRAIL_CONFIG["adaptive_gap"]["max_seconds"], minimum=adaptive["min_seconds"], maximum=3600.0)
    adaptive["max_seconds"] = max(adaptive["max_seconds"], adaptive["min_seconds"])
    cfg["adaptive_gap"] = adaptive

    plausibility = cfg.get("plausibility", {})
    plausibility["max_airborne_speed_kt"] = _safe_float(plausibility.get("max_airborne_speed_kt"), DEFAULT_TRAIL_CONFIG["plausibility"]["max_airborne_speed_kt"], minimum=50.0, maximum=2000.0)
    plausibility["max_ground_speed_kt"] = _safe_float(plausibility.get("max_ground_speed_kt"), DEFAULT_TRAIL_CONFIG["plausibility"]["max_ground_speed_kt"], minimum=5.0, maximum=250.0)
    plausibility["max_jump_nm"] = _safe_float(plausibility.get("max_jump_nm"), DEFAULT_TRAIL_CONFIG["plausibility"]["max_jump_nm"], minimum=0.1, maximum=500.0)
    cfg["plausibility"] = plausibility

    persistence = cfg.get("persistence", {})
    db_path = str(persistence.get("db_path") or DEFAULT_TRAIL_CONFIG["persistence"]["db_path"]).strip() or DEFAULT_TRAIL_CONFIG["persistence"]["db_path"]
    persistence["db_path"] = db_path
    persistence["retention_hours"] = _safe_float(persistence.get("retention_hours"), DEFAULT_TRAIL_CONFIG["persistence"]["retention_hours"], minimum=1.0, maximum=168.0)
    persistence["sample_interval_seconds"] = _safe_float(persistence.get("sample_interval_seconds"), DEFAULT_TRAIL_CONFIG["persistence"]["sample_interval_seconds"], minimum=0.25, maximum=60.0)
    persistence["flush_interval_seconds"] = _safe_float(persistence.get("flush_interval_seconds"), DEFAULT_TRAIL_CONFIG["persistence"]["flush_interval_seconds"], minimum=0.25, maximum=300.0)
    persistence["prune_interval_seconds"] = _safe_float(persistence.get("prune_interval_seconds"), DEFAULT_TRAIL_CONFIG["persistence"]["prune_interval_seconds"], minimum=60.0, maximum=86400.0)
    persistence["batch_size"] = _safe_int(persistence.get("batch_size"), DEFAULT_TRAIL_CONFIG["persistence"]["batch_size"], minimum=1, maximum=50000)
    cfg["persistence"] = persistence

    export = cfg.get("export", {})
    export["filename_prefix"] = str(export.get("filename_prefix") or DEFAULT_TRAIL_CONFIG["export"]["filename_prefix"]).strip() or DEFAULT_TRAIL_CONFIG["export"]["filename_prefix"]
    disposition = str(export.get("content_disposition") or DEFAULT_TRAIL_CONFIG["export"]["content_disposition"]).strip().lower()
    export["content_disposition"] = disposition if disposition in {"attachment", "inline"} else DEFAULT_TRAIL_CONFIG["export"]["content_disposition"]
    cfg["export"] = export

    render = cfg.get("render", {})
    default_mode = str(render.get("default_mode") or DEFAULT_TRAIL_CONFIG["render"]["default_mode"]).strip().lower()
    alternate_mode = str(render.get("alternate_mode") or DEFAULT_TRAIL_CONFIG["render"]["alternate_mode"]).strip().lower()
    render["default_mode"] = default_mode if default_mode in {"lines", "dots"} else DEFAULT_TRAIL_CONFIG["render"]["default_mode"]
    render["alternate_mode"] = alternate_mode if alternate_mode in {"lines", "dots"} else DEFAULT_TRAIL_CONFIG["render"]["alternate_mode"]
    cfg["render"] = render

    display = cfg.get("display", {})
    display["local_time"] = _safe_bool(display.get("local_time", True), default=True)
    cfg["display"] = display
    return cfg


TRAIL_CONFIG = copy.deepcopy(DEFAULT_TRAIL_CONFIG)
trail_config_lock = threading.Lock()


def load_trail_config():
    global TRAIL_CONFIG
    iso_time = get_iso_time()
    cfg = copy.deepcopy(DEFAULT_TRAIL_CONFIG)
    try:
        if os.path.exists(TRAIL_CONFIG_PATH):
            with open(TRAIL_CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            cfg = _normalize_trail_config(loaded)
        else:
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.YELLOW}WARNING: 'trail_config.json' not found. Using defaults.{ANSI.RESET}")
    except Exception as exc:
        cfg = copy.deepcopy(DEFAULT_TRAIL_CONFIG)
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading 'trail_config.json': {exc}. Using defaults.{ANSI.RESET}")
    with trail_config_lock:
        TRAIL_CONFIG = cfg


def get_trail_config_snapshot():
    with trail_config_lock:
        return copy.deepcopy(TRAIL_CONFIG)

# ==========================================
# --- BARE-METAL CPR MATH ENGINE (NO DEPS) ---
# ==========================================
def cpr_nl(lat):
    lat = abs(lat)
    if lat == 0.0: return 59
    if lat == 87.0: return 2
    if lat > 87.0: return 1
    try:
        val = 1.0 - (1.0 - math.cos(math.pi / 30.0)) / (math.cos(math.radians(lat)) ** 2)
        val = max(-1.0, min(1.0, val))
        return max(1, math.floor(2 * math.pi / math.acos(val)))
    except Exception: return 1

def bare_metal_cpr_local(mb_bin, is_odd, lat_ref, lon_ref):
    try:
        cpr_lat = int(mb_bin[22:39], 2)
        cpr_lon = int(mb_bin[39:56], 2)
        
        dLat = 360.0 / 59.0 if is_odd else 360.0 / 60.0
        
        j = math.floor(lat_ref / dLat) + math.floor(0.5 + ((lat_ref % dLat) / dLat) - (cpr_lat / 131072.0))
        lat = dLat * (j + (cpr_lat / 131072.0))
        
        if lat > 90 or lat < -90: return None
        
        nl = cpr_nl(lat)
        ni = max(1, nl - 1) if is_odd else max(1, nl)
        dLon = 360.0 / ni
        
        m = math.floor(lon_ref / dLon) + math.floor(0.5 + ((lon_ref % dLon) / dLon) - (cpr_lon / 131072.0))
        lon = dLon * (m + (cpr_lon / 131072.0))
        
        return round(lat, 4), round(lon, 4)
    except Exception:
        return None


def bare_metal_cpr_global(even_mb_bin, odd_mb_bin, use_odd):
    try:
        even_lat = int(even_mb_bin[22:39], 2) / 131072.0
        even_lon = int(even_mb_bin[39:56], 2) / 131072.0
        odd_lat = int(odd_mb_bin[22:39], 2) / 131072.0
        odd_lon = int(odd_mb_bin[39:56], 2) / 131072.0

        j = math.floor(59 * even_lat - 60 * odd_lat + 0.5)
        lat_even = 6.0 * ((j % 60) + even_lat)
        lat_odd = (360.0 / 59.0) * ((j % 59) + odd_lat)
        if lat_even >= 270.0:
            lat_even -= 360.0
        if lat_odd >= 270.0:
            lat_odd -= 360.0
        if not (-90.0 <= lat_even <= 90.0 and -90.0 <= lat_odd <= 90.0):
            return None
        if cpr_nl(lat_even) != cpr_nl(lat_odd):
            return None

        lat = lat_odd if use_odd else lat_even
        nl = cpr_nl(lat)
        ni = max(nl - int(use_odd), 1)
        m = math.floor(even_lon * (nl - 1) - odd_lon * nl + 0.5)
        lon_fraction = odd_lon if use_odd else even_lon
        lon = (360.0 / ni) * ((m % ni) + lon_fraction)
        if lon >= 180.0:
            lon -= 360.0

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        return round(lat, 4), round(lon, 4)
    except Exception:
        return None


def decode_global_cpr_position(icao, mb_bin, is_odd, timestamp=None):
    timestamp = time.monotonic() if timestamp is None else timestamp
    parity = "odd" if is_odd else "even"
    other_parity = "even" if is_odd else "odd"
    with cpr_position_lock:
        frames = cpr_position_cache.setdefault(icao, {})
        if parity in frames and timestamp < frames[parity][1]:
            return None
        frames[parity] = (mb_bin, timestamp)
        other_frame = frames.get(other_parity)
        if other_frame is None:
            return None
        if abs(timestamp - other_frame[1]) > 10.0:
            frames.pop(other_parity if timestamp > other_frame[1] else parity)
            return None
        even_frame = frames["even"][0]
        odd_frame = frames["odd"][0]
        use_odd = is_odd if timestamp >= other_frame[1] else not is_odd
        return bare_metal_cpr_global(even_frame, odd_frame, use_odd)

# ==========================================
# --- MASSIVE TACTICAL AIRLINE REGISTRY  ---
# ==========================================
TACTICAL_AIRLINE_DB = {}
ALTITUDE_COLOUR_LEVELS = [dict(entry) for entry in DEFAULT_ALTITUDE_COLOUR_LEVELS]
altitude_colours_lock = threading.Lock()
WAYPOINT_SCORING_CONFIG = dict(DEFAULT_WAYPOINT_SCORING_CONFIG)
WAYPOINT_SCORING_TABLE = [dict(entry) for entry in DEFAULT_WAYPOINT_SCORING_LUT]
waypoint_scoring_config_lock = threading.Lock()

def _normalize_altitude_colour_levels(raw_levels):
    if not isinstance(raw_levels, list):
        raise ValueError("Expected a JSON array of altitude/colour entries.")

    sanitized = []
    for entry in raw_levels:
        if not isinstance(entry, dict):
            continue
        altitude = entry.get("altitude")
        colour = entry.get("colour")
        if not isinstance(colour, list) or len(colour) != 3:
            continue
        try:
            rgb = [max(0, min(255, int(channel))) for channel in colour]
            altitude_int = int(altitude)
        except Exception:
            continue
        sanitized.append({"altitude": altitude_int, "colour": rgb})

    if not sanitized:
        raise ValueError("No valid entries found.")

    sanitized.sort(key=lambda item: item["altitude"])
    deduped = {}
    for item in sanitized:
        deduped[item["altitude"]] = item["colour"]
    ordered = [{"altitude": alt, "colour": rgb} for alt, rgb in sorted(deduped.items(), key=lambda kv: kv[0])]

    if len(ordered) > 255:
        ordered = ordered[:255]
    return ordered

def load_altitude_colours():
    global ALTITUDE_COLOUR_LEVELS
    iso_time = get_iso_time()
    try:
        if os.path.exists(ALTITUDE_COLOURS_PATH):
            with open(ALTITUDE_COLOURS_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            levels = _normalize_altitude_colour_levels(loaded)
        else:
            levels = [dict(entry) for entry in DEFAULT_ALTITUDE_COLOUR_LEVELS]
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.YELLOW}WARNING: 'altitude_colours.json' not found. Using in-memory defaults.{ANSI.RESET}")
        with altitude_colours_lock:
            ALTITUDE_COLOUR_LEVELS = levels
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.GREEN}Altitude colour lookup loaded: {len(levels)} levels cached in RAM.{ANSI.RESET}")
    except Exception as e:
        with altitude_colours_lock:
            ALTITUDE_COLOUR_LEVELS = [dict(entry) for entry in DEFAULT_ALTITUDE_COLOUR_LEVELS]
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading 'altitude_colours.json': {e}. Using defaults.{ANSI.RESET}")

def _parse_colour_state(value):
    if isinstance(value, list) and len(value) == 3:
        try:
            rgb = [max(0, min(255, int(channel))) for channel in value]
            return rgb
        except Exception:
            return None
    if isinstance(value, str):
        match = re.match(r'^\s*rgb\s*\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)\s*$', value, re.IGNORECASE)
        if match:
            return [max(0, min(255, int(match.group(i)))) for i in (1, 2, 3)]
    return None

def _normalize_waypoint_scoring_lut(raw_payload):
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    raw_table = (
        payload.get("SCORE_TABLE")
        or payload.get("WAYPOINT_SCORING_TABLE")
        or payload.get("LUT")
        or payload.get("table")
    )
    if raw_table is None and isinstance(raw_payload, list):
        raw_table = raw_payload

    normalized_table = []
    if isinstance(raw_table, list):
        for entry in raw_table:
            if not isinstance(entry, dict):
                continue
            try:
                score = int(entry.get("SCORE"))
            except Exception:
                continue
            colour_rgb = _parse_colour_state(entry.get("COLOUR_STATE"))
            if colour_rgb is None:
                continue
            normalized_table.append({"SCORE": score, "COLOUR_STATE": colour_rgb})

    if not normalized_table:
        normalized_table = [dict(entry) for entry in DEFAULT_WAYPOINT_SCORING_LUT]

    deduped = {}
    for entry in normalized_table:
        deduped[int(entry["SCORE"])] = [int(c) for c in entry["COLOUR_STATE"]]
    normalized_table = [{"SCORE": score, "COLOUR_STATE": colour} for score, colour in sorted(deduped.items(), key=lambda kv: kv[0])]
    if normalized_table[0]["SCORE"] > 0:
        normalized_table.insert(0, {"SCORE": 0, "COLOUR_STATE": [226, 232, 240]})

    def _num(key, default, minimum=None, maximum=None):
        try:
            value = float(payload.get(key, default))
        except Exception:
            value = float(default)
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    cfg = {
        "SCORING_RAD_INNER": _num("SCORING_RAD_INNER", DEFAULT_WAYPOINT_SCORING_CONFIG["SCORING_RAD_INNER"], minimum=0.05, maximum=100.0),
        "SCORING_RAD_OUTER": _num("SCORING_RAD_OUTER", DEFAULT_WAYPOINT_SCORING_CONFIG["SCORING_RAD_OUTER"], minimum=0.1, maximum=100.0),
        "POINTS_DECAY_PER_HOUR": _num("POINTS_DECAY_PER_HOUR", DEFAULT_WAYPOINT_SCORING_CONFIG["POINTS_DECAY_PER_HOUR"], minimum=0.0, maximum=500.0),
        "RAD_OUT_CROSS_AWARD": _num("RAD_OUT_CROSS_AWARD", DEFAULT_WAYPOINT_SCORING_CONFIG["RAD_OUT_CROSS_AWARD"], minimum=0.0, maximum=100.0),
        "RAD_IN_CROSS_AWARD": _num("RAD_IN_CROSS_AWARD", DEFAULT_WAYPOINT_SCORING_CONFIG["RAD_IN_CROSS_AWARD"], minimum=0.0, maximum=100.0),
        "SCORE_TABLE": normalized_table,
    }
    cfg["SCORING_RAD_INNER"] = min(cfg["SCORING_RAD_INNER"], cfg["SCORING_RAD_OUTER"])
    return cfg

def load_waypoint_scoring_lut():
    global WAYPOINT_SCORING_CONFIG, WAYPOINT_SCORING_TABLE
    iso_time = get_iso_time()
    try:
        if os.path.exists(WAYPOINT_SCORING_LUT_PATH):
            with open(WAYPOINT_SCORING_LUT_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            cfg = _normalize_waypoint_scoring_lut(raw)
        else:
            cfg = dict(DEFAULT_WAYPOINT_SCORING_CONFIG)
            cfg["SCORE_TABLE"] = [dict(entry) for entry in DEFAULT_WAYPOINT_SCORING_LUT]
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.YELLOW}WARNING: 'waypoint_scoring_lut.json' not found. Using defaults.{ANSI.RESET}")
    except Exception as exc:
        cfg = dict(DEFAULT_WAYPOINT_SCORING_CONFIG)
        cfg["SCORE_TABLE"] = [dict(entry) for entry in DEFAULT_WAYPOINT_SCORING_LUT]
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading 'waypoint_scoring_lut.json': {exc}. Using defaults.{ANSI.RESET}")

    with waypoint_scoring_config_lock:
        WAYPOINT_SCORING_CONFIG = dict(cfg)
        WAYPOINT_SCORING_TABLE = [dict(entry) for entry in cfg["SCORE_TABLE"]]
    print(
        f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.GREEN}"
        f"Waypoint scoring LUT loaded: {len(WAYPOINT_SCORING_TABLE)} bands "
        f"(outer={cfg['SCORING_RAD_OUTER']}NM inner={cfg['SCORING_RAD_INNER']}NM decay={cfg['POINTS_DECAY_PER_HOUR']}/hr)."
        f"{ANSI.RESET}"
    )

def load_airline_db():
    global TACTICAL_AIRLINE_DB
    iso_time = get_iso_time()
    try:
        if os.path.exists("airline_lookup.json"):
            with open("airline_lookup.json", "r") as f:
                TACTICAL_AIRLINE_DB = json.load(f)
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.GREEN}Airline Registry Loaded: {len(TACTICAL_AIRLINE_DB)} signatures locked in RAM.{ANSI.RESET}")
        else:
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.YELLOW}WARNING: 'airline_lookup.json' not found. Proceeding with blank registry.{ANSI.RESET}")
    except Exception as e:
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading 'airline_lookup.json': {e}{ANSI.RESET}")

def resolve_airline(callsign):
    if not callsign or callsign == "----": return "----"
    match = re.match(r'^([A-Z]+)', callsign)
    if match:
        prefix = match.group(1)
        if prefix in TACTICAL_AIRLINE_DB:
            return TACTICAL_AIRLINE_DB[prefix]
    if callsign.startswith("VH"): return "CIVIL (AUS)"
    if re.match(r'^N\d', callsign): return "CIVIL (USA)"
    if callsign.startswith("ZK"): return "CIVIL (NZ)"
    if re.match(r'^G[A-Z]', callsign): return "CIVIL (UK)"
    if re.match(r'^C[A-Z]', callsign): return "CIVIL (CAN)"
    return "----"

# ==========================================
# --- GEOJSON MAP DATA SOURCES           ---
# ==========================================
MAP_DATA_LOCK = threading.RLock()
MAP_DATA_REVISION = 0
MAP_GEOJSON = {
    "airspace": {"type": "FeatureCollection", "features": []},
    "ifr_waypoints": {"type": "FeatureCollection", "features": []},
    "vfr_waypoints": {"type": "FeatureCollection", "features": []},
    "unclassified_waypoints": {"type": "FeatureCollection", "features": []},
    "audit_points": {"type": "FeatureCollection", "features": []},
}
# Kept as an alias for code paths that still refer to airspace during migration.
AIRSPACE_GEOJSON = MAP_GEOJSON["airspace"]
MAP_SOURCE_PATHS = {
    "airspace": AIRSPACE_GEOJSON_PATH,
    "ifr_waypoints": WAYPOINT_GEOJSON_PATHS["IFR"],
    "vfr_waypoints": WAYPOINT_GEOJSON_PATHS["VFR"],
    "unclassified_waypoints": WAYPOINT_GEOJSON_PATHS["UNCLASSIFIED"],
    "audit_points": AUDIT_GEOJSON_PATH,
}


def _empty_feature_collection():
    return {"type": "FeatureCollection", "features": []}


def _read_feature_collection(path):
    if not os.path.exists(path):
        return _empty_feature_collection()
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
        raise ValueError(f"{os.path.basename(path)} must be a GeoJSON FeatureCollection")
    features = payload.get("features")
    if not isinstance(features, list):
        raise ValueError(f"{os.path.basename(path)} must contain a features array")
    for feature in features:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError(f"{os.path.basename(path)} contains an invalid feature")
        geometry = feature.get("geometry")
        if not isinstance(geometry, dict) or geometry.get("type") not in {"Point", "LineString", "Polygon", "MultiPoint", "MultiLineString", "MultiPolygon"}:
            raise ValueError(f"{os.path.basename(path)} contains an unsupported geometry")
        if geometry["type"] == "Point":
            coordinates = geometry.get("coordinates")
            if not isinstance(coordinates, list) or len(coordinates) < 2:
                raise ValueError(f"{os.path.basename(path)} contains a Point without coordinates")
            try:
                lon, lat = float(coordinates[0]), float(coordinates[1])
            except (TypeError, ValueError):
                raise ValueError(f"{os.path.basename(path)} contains non-numeric Point coordinates")
            if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError(f"{os.path.basename(path)} contains out-of-range Point coordinates")
        feature.setdefault("properties", {})
        if not isinstance(feature["properties"], dict):
            raise ValueError(f"{os.path.basename(path)} feature properties must be an object")
    return {"type": "FeatureCollection", "features": features}


def _map_source_for_waypoint(feature):
    properties = feature.get("properties") or {}
    declared = str(properties.get("flight_rules") or properties.get("source") or "").strip().upper()
    if declared in {"IFR", "VFR"}:
        return f"{declared.lower()}_waypoints"
    return "unclassified_waypoints"


def _ensure_map_feature_ids(sources):
    for source, collection in sources.items():
        used_ids = set()
        for feature in collection["features"]:
            properties = feature.setdefault("properties", {})
            if not properties.get("feature_id"):
                identity = properties.get("id") or properties.get("name") or ""
                geometry = json.dumps(feature.get("geometry", {}), sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha1(f"{source}|{identity}|{geometry}".encode("utf-8")).hexdigest()[:16]
                properties["feature_id"] = f"{source}:{digest}"
            base_feature_id = str(properties["feature_id"])
            feature_id = base_feature_id
            duplicate_index = 2
            while feature_id in used_ids:
                feature_id = f"{base_feature_id}:{duplicate_index}"
                duplicate_index += 1
            properties["feature_id"] = feature_id
            used_ids.add(feature_id)
            geometry_obj = feature.get("geometry") or {}
            coords = geometry_obj.get("coordinates") or []
            category = str(properties.get("icon") or properties.get("type") or properties.get("id") or "").strip().upper()
            is_waypoint = source in {"ifr_waypoints", "vfr_waypoints"} or (
                source == "unclassified_waypoints" and category in {"WAYPOINT", "WPT"}
            )
            if is_waypoint and geometry_obj.get("type") == "Point" and len(coords) >= 2:
                source_label = source.removesuffix("_waypoints")
                properties["icon"] = "WAYPOINT"
                properties["flight_rules"] = source_label.upper()
                fix_id = properties.get("fix_id") or properties.get("canonical_id")
                if fix_id:
                    properties["scoring_key"] = f"fix:{str(fix_id).strip().upper()}"
                else:
                    name = str(properties.get("name") or properties.get("id") or "UNNAMED").strip().upper()
                    coord_token = ",".join(f"{float(value):.6f}" for value in coords[:2])
                    score_digest = hashlib.sha1(f"{name}|{coord_token}".encode("utf-8")).hexdigest()[:12]
                    properties["scoring_key"] = f"{source_label}:{name}:{score_digest}"
            elif source == "audit_points" and geometry_obj.get("type") == "Point":
                properties["icon"] = "AUDIT"


def _write_map_source(source):
    path = MAP_SOURCE_PATHS[source]
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(MAP_GEOJSON[source], handle, indent=4)
    os.replace(temp_path, path)


def load_map_data():
    """Load all spatial sources and migrate legacy waypoint/audit features safely."""
    global AIRSPACE_GEOJSON, MAP_DATA_REVISION, MAP_GEOJSON
    iso_time = get_iso_time()
    try:
        loaded = {source: _read_feature_collection(path) for source, path in MAP_SOURCE_PATHS.items()}
        legacy_airspace = loaded["airspace"]["features"]
        kept_airspace = []
        migrated = False
        for feature in legacy_airspace:
            properties = feature.get("properties") or {}
            geometry = feature.get("geometry") or {}
            category = str(properties.get("icon") or properties.get("type") or properties.get("id") or "").strip().upper()
            if geometry.get("type") == "Point" and category == "AUDIT":
                loaded["audit_points"]["features"].append(feature)
                migrated = True
            elif geometry.get("type") == "Point" and category in {"WAYPOINT", "WPT"}:
                target = _map_source_for_waypoint(feature)
                loaded[target]["features"].append(feature)
                migrated = True
            else:
                kept_airspace.append(feature)

        loaded["airspace"]["features"] = kept_airspace
        _ensure_map_feature_ids(loaded)
        with MAP_DATA_LOCK:
            MAP_GEOJSON = loaded
            AIRSPACE_GEOJSON = MAP_GEOJSON["airspace"]
            MAP_DATA_REVISION += 1
            revision = MAP_DATA_REVISION

        if migrated:
            with MAP_DATA_LOCK:
                for source in MAP_SOURCE_PATHS:
                    _write_map_source(source)
            print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.YELLOW}Migrated legacy waypoint/audit features; waypoints without IFR/VFR metadata remain unclassified.{ANSI.RESET}")
        counts = {source: len(collection["features"]) for source, collection in loaded.items()}
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.GREEN}Map GeoJSON sources loaded (revision {revision}): {counts}.{ANSI.RESET}")
    except Exception as exc:
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading map GeoJSON sources: {exc}{ANSI.RESET}")


def save_map_source(source):
    if source not in MAP_SOURCE_PATHS:
        raise ValueError(f"Unknown map data source: {source}")
    with MAP_DATA_LOCK:
        _write_map_source(source)
        global MAP_DATA_REVISION
        MAP_DATA_REVISION += 1


def save_airspace():
    try:
        save_map_source("airspace")
    except Exception as exc:
        print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}Error saving 'AERODROME.geojson': {exc}{ANSI.RESET}")


def get_map_data_snapshot(include_ifr=True):
    with MAP_DATA_LOCK:
        sources = {
            key: value for key, value in MAP_GEOJSON.items()
            if include_ifr or key != "ifr_waypoints"
        }
        return {
            "revision": MAP_DATA_REVISION,
            "sources": copy.deepcopy(sources),
        }


def load_airspace():
    """Compatibility wrapper; reload every static spatial source together."""
    load_map_data()

# --- State Engines & Queues ---
aircraft_state = {}
historical_state = {} 
comm_d_buffer = {}  
fms_intent_cache = {} 
state_lock = threading.Lock()
cpr_position_cache = {}
cpr_position_lock = threading.Lock()
pipeline = PipeDecoder()
log_queue = queue.Queue()
LOG_QUEUE_WARN_THRESHOLD = 50000
LOG_QUEUE_WARN_INTERVAL = 5.0
TELEMETRY_EXCLUDED_FIELDS = {
    "sys_mode", "ias_mach", "track_info", "latlon", "meteo",
    "latest_sys_log", "latest_intent", "latest_db_log",
    "last_seen", "last_msg_time", "ident_time",
    "first_seen_time", "age", "first_seen", "display_heading", "display_heading_source",
    # BDS 4,8 VHF fields: kept live (WebSocket/state) and selectable, but not persisted to TELEMETRY.db
    # (no standardised Mode S register carries tuned VHF COM frequency; snapping logic can make noise look valid)
    "vhf1_freq_mhz", "vhf2_freq_mhz", "vhf3_freq_mhz",
    "vhf1_audio", "vhf2_audio", "vhf3_audio", "vhf_guard_audio",
}
TELEMETRY_FIELDS = {
    field["key"] for field in FIELD_REGISTRY
    if field.get("type") != "virtual" and field["key"] not in TELEMETRY_EXCLUDED_FIELDS
}
telemetry_last_logged = {}
log_queue_warn_state = {"depth": 0, "telemetry_drop": 0}
telemetry_drop_count = 0
log_queue_warn_lock = threading.Lock()
WAYPOINT_SCORING_JITTER_EPSILON_NM = 0.03
WAYPOINT_SCORING_EVENT_DEDUPE_S = 3.0
WAYPOINT_SCORING_DECAY_SYNC_S = 300.0
waypoint_scoring_state = {}
waypoint_scoring_dirty = set()
waypoint_scoring_zone_occupants = {}
waypoint_scoring_recent_awards = {}
waypoint_scoring_version = 0
waypoint_scoring_last_decay_sync = 0.0
waypoint_scoring_lock = threading.Lock()
waypoint_scoring_metrics_lock = threading.Lock()
waypoint_scoring_metrics = {
    "loop_duration_ms": 0.0,
    "crossings_last_cycle": 0,
    "crossings_total": 0,
    "queued_events_total": 0,
    "rate_limited_events_total": 0,
    "ws_payload_bytes_last": 0,
    "ws_payload_bytes_peak": 0,
}

# --- Dual Receiver State ---
rx_status_lock = threading.Lock()
receiver_status = {
    "A": {
        "connected": False,
        "last_frame_time": 0,
        "port": RECEIVER_A_CONFIG.get("port", ""),
        "module_name": RECEIVER_A_CONFIG.get("receiver_id", ""),
        "module_id": "",
    },
    "B": {
        "connected": False,
        "last_frame_time": 0,
        "port": RECEIVER_B_CONFIG.get("port", ""),
        "module_name": RECEIVER_B_CONFIG.get("receiver_id", ""),
        "module_id": "",
    },
}
receiver_stop_events = {
    "A": threading.Event(),
    "B": threading.Event(),
}
rx_console_lock = threading.Lock()

RECONNECT_DELAY_S = 2.0  # seconds between serial reconnect attempts after a drop
MIN_AT_TIMEOUT_S = 0.1
# Allow active Beast reader loop to observe stop_event and release serial port
# before we open the same UART for an AT console transaction. 350ms proved
# sufficient against the 100ms serial timeout + loop scheduling jitter.
SERIAL_PORT_RELEASE_DELAY_S = 0.35

# --- Dedup Layer (DUAL mode only) ---
dedup_cache = {}
dedup_lock = threading.Lock()
DEDUP_WINDOW_S = 0.30  # 300ms: sufficient to cover both receivers decoding the same burst

def dedup_check_and_record(payload_hex):
    """Return True if payload should be processed; False if duplicate within the dedup window.
    
    Only called in DUAL mode. In single-receiver mode this is bypassed entirely.
    The key is the full raw payload hex string — identical ADS-B transmissions from two
    antennas carry bit-for-bit identical payloads, so content-hashing is sufficient.
    Purges stale entries on each call; cache is bounded by DEDUP_WINDOW_S * frame_rate
    which at typical ADS-B rates (~1000 msg/s combined) remains well under 1000 entries.
    """
    now = time.time()
    cutoff = now - DEDUP_WINDOW_S
    with dedup_lock:
        expired = [k for k, t in dedup_cache.items() if t < cutoff]
        for k in expired:
            del dedup_cache[k]
        if payload_hex in dedup_cache:
            return False
        dedup_cache[payload_hex] = now
    return True


def _extract_ascii_lines(raw_text):
    keep_whitespace = {"\r", "\n", "\t"}
    clean = "".join(
        ch for ch in raw_text
        if ch in keep_whitespace or (" " <= ch <= "~")
    )
    return "\n".join(line.strip() for line in clean.replace("\r", "\n").split("\n") if line.strip())


def is_allowed_console_at_command(command):
    # ADSBee AT syntax uses query form ("?") for read-only operations. This
    # console intentionally blocks assignment/write forms (e.g., "=...") so the
    # UI cannot mutate persistent receiver configuration.
    cmd = command.strip().upper()
    if not cmd.startswith("AT"):
        return False
    if "=" in cmd:
        return False
    if cmd in {"AT", "AT+HELP"}:
        return True
    if cmd.startswith("AT+") and cmd.endswith("?") and re.fullmatch(r"AT\+[A-Z0-9_]+\?", cmd):
        return True
    return False


def send_at_query(ser, command, timeout_s=0.45):
    try:
        ser.reset_input_buffer()
    except Exception:
        pass

    try:
        ser.write((command.strip() + "\r\n").encode("ascii", errors="ignore"))
        ser.flush()
    except Exception:
        return ""

    deadline = time.time() + max(MIN_AT_TIMEOUT_S, timeout_s)
    chunks = []
    while time.time() < deadline:
        try:
            waiting = getattr(ser, "in_waiting", 0)
            if waiting:
                data = ser.read(waiting)
                if data:
                    chunks.append(data)
                    continue
            else:
                b = ser.read(1)
                if b:
                    chunks.append(b)
                    continue
        except Exception:
            break
        time.sleep(0.02)

    if not chunks:
        return ""
    return _extract_ascii_lines(b"".join(chunks).decode("utf-8", errors="ignore"))


def probe_receiver_identity(ser):
    module_name = ""
    module_id = ""

    host_reply = send_at_query(ser, "AT+HOSTNAME?", timeout_s=0.45)
    for line in host_reply.splitlines():
        if line.upper().startswith("HOSTNAME="):
            _, _, value = line.partition("=")
            parsed = value.strip()
            if parsed:
                module_name = parsed
            break

    dev_reply = send_at_query(ser, "AT+DEVICE_INFO?", timeout_s=0.65)
    for line in dev_reply.splitlines():
        if line.upper().startswith("PART CODE:"):
            _, _, value = line.partition(":")
            parsed = value.strip()
            if parsed:
                module_id = parsed
            break

    if not module_name and module_id:
        module_name = module_id
    return module_name, module_id


def run_rx_console_command(label, command, timeout_s=1.2):
    cfg = RECEIVER_A_CONFIG if label == "A" else RECEIVER_B_CONFIG
    port = cfg.get("port", "").strip()
    baud = int(cfg.get("baud", 115200))
    if not port:
        return {"ok": False, "error": f"Receiver {label} has no configured port"}

    should_resume_stream = (RX_MODE == "DUAL" or RX_MODE == label)
    stop_event = receiver_stop_events[label]

    with rx_console_lock:
        stop_event.set()
        time.sleep(SERIAL_PORT_RELEASE_DELAY_S)
        with rx_status_lock:
            receiver_status[label]["connected"] = False

        response_text = ""
        open_deadline = time.time() + max(0.5, timeout_s)
        last_exc = None
        while time.time() < open_deadline:
            try:
                with serial.Serial(port, baud, timeout=0.1, write_timeout=0.5) as ser:
                    response_text = send_at_query(ser, command, timeout_s=timeout_s)
                    last_exc = None
                    break
            except Exception as exc:
                last_exc = exc
                time.sleep(0.08)
        if last_exc is not None and not response_text:
            response_text = f"ERROR: {last_exc}"

        if should_resume_stream:
            restart_receiver(label)

    return {
        "ok": True,
        "label": label,
        "command": command,
        "response": response_text or "(no response)",
        "stream_resumed": bool(should_resume_stream),
        "note": (
            "Serial stream is temporarily paused while AT command executes."
            if should_resume_stream else
            "Receiver stream is not active in the current RX mode."
        ),
    }


def emit_throttled_warning(key, message):
    now = time.time()
    should_emit = False
    with log_queue_warn_lock:
        last_emit = log_queue_warn_state.get(key, 0)
        if now - last_emit >= LOG_QUEUE_WARN_INTERVAL:
            log_queue_warn_state[key] = now
            should_emit = True
    if should_emit:
        print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.YELLOW}WARNING: {message}{ANSI.RESET}")


def serialize_telemetry_value(value):
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def queue_db_write(item, allow_drop=False):
    global telemetry_drop_count
    try:
        depth = log_queue.qsize()
    except NotImplementedError:
        depth = 0

    if depth > LOG_QUEUE_WARN_THRESHOLD:
        emit_throttled_warning("depth", f"DB write queue depth {depth} exceeds {LOG_QUEUE_WARN_THRESHOLD}. Archivist lagging.")
        if allow_drop:
            with log_queue_warn_lock:
                telemetry_drop_count += 1
                dropped = telemetry_drop_count
            emit_throttled_warning("telemetry_drop", f"Dropping telemetry deltas while queue remains above {LOG_QUEUE_WARN_THRESHOLD}. Total dropped: {dropped}.")
            return False

    log_queue.put_nowait(item)
    return True


def queue_telemetry_delta(ts, icao, field, value):
    if field.startswith("_") or field not in TELEMETRY_FIELDS:
        return False
    return queue_db_write(("TELEMETRY", ts, icao, field, serialize_telemetry_value(value)), allow_drop=True)

def queue_waypoint_scoring_event(event_row):
    queued = queue_db_write(("WAYPOINT_SCORING", *event_row), allow_drop=False)
    if queued:
        with waypoint_scoring_metrics_lock:
            waypoint_scoring_metrics["queued_events_total"] = waypoint_scoring_metrics.get("queued_events_total", 0) + 1
    return queued

# --- DB Engine & Live Metrics ---
DB_PATH = os.path.join(BASE_DIR, "TELEMETRY.db")
db_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
db_cursor = db_conn.cursor()
db_lock = threading.Lock()
ledger_count = 0 

with db_lock:
    db_cursor.execute("PRAGMA journal_mode=WAL;")
    db_cursor.execute("PRAGMA synchronous=NORMAL;")
    db_cursor.execute('''CREATE TABLE IF NOT EXISTS aircraft_registry
                         (icao TEXT PRIMARY KEY, latest_callsign TEXT, airline TEXT, last_lat TEXT, last_lon TEXT, total_spots INTEGER)''')
    
    db_cursor.execute('''CREATE TABLE IF NOT EXISTS flight_ledger
                         (timestamp TEXT, event TEXT, icao TEXT, callsign TEXT, airline_or_data TEXT, lat TEXT, lon TEXT)''')

    db_cursor.execute('''CREATE TABLE IF NOT EXISTS telemetry
                         (ts REAL, icao TEXT, field TEXT, value TEXT, PRIMARY KEY (icao, field, ts))''')
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_tel_field_val ON telemetry(field, value)")
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_tel_ts ON telemetry(ts)")
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_tel_icao ON telemetry(icao)")
    db_cursor.execute('''CREATE TABLE IF NOT EXISTS WAYPOINT_SCORING
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          TIME TEXT,
                          WAYPOINT_NAME TEXT,
                          OUTER_OR_INNER TEXT,
                          WAYPOINT_TOTAL_POINTS REAL,
                          SCORING_ICAO TEXT,
                          SCORING_CALLSIGN TEXT,
                          ALT TEXT,
                          HEADING TEXT,
                          TAS TEXT)''')
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_waypoint_scoring_time ON WAYPOINT_SCORING(TIME)")
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_waypoint_scoring_waypoint ON WAYPOINT_SCORING(WAYPOINT_NAME)")
    db_cursor.execute("CREATE INDEX IF NOT EXISTS idx_waypoint_scoring_icao ON WAYPOINT_SCORING(SCORING_ICAO)")
    
    try:
        db_cursor.execute("SELECT COUNT(*) FROM flight_ledger")
        ledger_count = db_cursor.fetchone()[0]
    except Exception:
        pass
    db_conn.commit()

# ==========================================
# --- AUDIT DATABASE (separate AUDIT.db) ---
# ==========================================
AUDIT_DB_PATH = os.path.join(BASE_DIR, "AUDIT.db")
audit_db_conn = sqlite3.connect(AUDIT_DB_PATH, check_same_thread=False)
audit_db_lock = threading.Lock()

with audit_db_lock:
    _c = audit_db_conn.cursor()
    _c.execute("PRAGMA journal_mode=WAL;")
    _c.execute("PRAGMA synchronous=NORMAL;")
    _c.execute('''CREATE TABLE IF NOT EXISTS audit_config
                               (point_name TEXT PRIMARY KEY,
                                outer_radius_nm REAL DEFAULT 0.3,
                                inner_radius_nm REAL DEFAULT 0.1,
                                colour_r INTEGER DEFAULT 255,
                                colour_g INTEGER DEFAULT 165,
                                colour_b INTEGER DEFAULT 0)''')
    if audit_db_conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        _c.execute("UPDATE audit_config SET outer_radius_nm = 0.3, inner_radius_nm = 0.1")
        audit_db_conn.execute("PRAGMA user_version = 1")
        audit_db_conn.commit()
    # Audit crossing log — snapshot of aircraft data when crossing a boundary
    _c.execute('''CREATE TABLE IF NOT EXISTS audit_crossings
                               (id INTEGER PRIMARY KEY AUTOINCREMENT,
                                timestamp TEXT,
                                point_name TEXT,
                                perimeter TEXT,
                                icao TEXT,
                                callsign TEXT,
                                airline TEXT,
                                squawk TEXT,
                                lat REAL,
                                lon REAL,
                                alt TEXT,
                                speed TEXT,
                                heading TEXT,
                                track TEXT,
                                vert_rate TEXT,
                                ias TEXT,
                                mach TEXT,
                                tas TEXT,
                                baro TEXT,
                                tcas_ra TEXT,
                                roll TEXT,
                                wind TEXT,
                                sat TEXT)''')
    _c.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_crossings(timestamp)")
    _c.execute("CREATE INDEX IF NOT EXISTS idx_audit_icao ON audit_crossings(icao)")
    _c.execute("CREATE INDEX IF NOT EXISTS idx_audit_point ON audit_crossings(point_name)")
    audit_db_conn.commit()

# ==========================================
# --- TRAIL DATABASE (separate trails.db) ---
# ==========================================
load_trail_config()
trail_db_conn = None
export3d_store = None
auto_export_pending_from_ms = None
trail_pending_records = []
trail_record_buffer_lock = threading.Lock()
trail_db_lock = threading.Lock()
trail_runtime_state = {}
trail_runtime_state_lock = threading.Lock()


def get_trail_db_path():
    cfg = get_trail_config_snapshot()
    db_path = cfg["persistence"]["db_path"]
    return db_path if os.path.isabs(db_path) else os.path.join(BASE_DIR, db_path)


def init_trail_store():
    global trail_db_conn, export3d_store
    trail_db_path = get_trail_db_path()
    trail_db_dir = os.path.dirname(trail_db_path)
    if trail_db_dir:
        os.makedirs(trail_db_dir, exist_ok=True)
    trail_db_conn = sqlite3.connect(trail_db_path, check_same_thread=False)
    with trail_db_lock:
        c = trail_db_conn.cursor()
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA synchronous=NORMAL;")
        c.execute('''CREATE TABLE IF NOT EXISTS trail_points
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      icao TEXT NOT NULL,
                      ts_ms INTEGER NOT NULL,
                      lat REAL,
                      lon REAL,
                      altitude TEXT,
                      on_ground INTEGER,
                      callsign TEXT,
                      source_label TEXT,
                      receiver_id TEXT,
                      marker_type TEXT,
                      event_key TEXT UNIQUE)''')
        existing_columns = [row[1] for row in c.execute("PRAGMA table_info(trail_points)").fetchall()]
        if "event_key" not in existing_columns:
            c.execute("ALTER TABLE trail_points ADD COLUMN event_key TEXT")
            existing_columns.append("event_key")
        for column in TRAIL_TELEMETRY_COLUMNS:
            if column not in existing_columns:
                column_type = "TEXT" if column in ("tcas_ra", "squawk") else "REAL"
                c.execute(f"ALTER TABLE trail_points ADD COLUMN {column} {column_type}")
        if "event_key" in existing_columns:
            c.execute(
                "UPDATE trail_points SET event_key = "
                "(icao || ':' || ts_ms || ':' || COALESCE(marker_type, 'point') || ':' || "
                "CASE WHEN lat IS NULL THEN '' ELSE printf('%.6f', lat) END || ':' || "
                "CASE WHEN lon IS NULL THEN '' ELSE printf('%.6f', lon) END) "
                "WHERE event_key IS NULL"
            )
        c.execute("CREATE INDEX IF NOT EXISTS idx_trail_points_ts ON trail_points(ts_ms)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_trail_points_icao_ts ON trail_points(icao, ts_ms)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_trail_points_marker ON trail_points(marker_type)")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_trail_points_event_key ON trail_points(event_key)")
        trail_db_conn.commit()
    export3d_store = Export3DStore(trail_db_path, BASE_DIR)


def persist_trail_records(records):
    if not records:
        return
    with trail_db_lock:
        try:
            trail_db_conn.executemany(
                "INSERT OR IGNORE INTO trail_points (icao, ts_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type, event_key, "
                + ", ".join(TRAIL_TELEMETRY_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in range(11 + len(TRAIL_TELEMETRY_COLUMNS))) + ")",
                [tuple(row) + (None,) * (11 + len(TRAIL_TELEMETRY_COLUMNS) - len(row)) for row in records],
            )
            trail_db_conn.commit()
        except Exception:
            trail_db_conn.rollback()
            raise


def prune_trail_records(now_ms=None):
    cfg = get_trail_config_snapshot()
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    retention_ms = int(cfg["persistence"]["retention_hours"] * 3600 * 1000)
    if RUNTIME_CONFIG["3DGEO_AUTO_EXPORT_ENABLE"]:
        retention_ms = max(retention_ms, 26 * 3600 * 1000)
    cutoff_ms = now_ms - retention_ms
    if RUNTIME_CONFIG["3DGEO_AUTO_EXPORT_ENABLE"] and auto_export_pending_from_ms is not None:
        cutoff_ms = min(cutoff_ms, auto_export_pending_from_ms)
    with trail_db_lock:
        trail_db_conn.execute("DELETE FROM trail_points WHERE ts_ms < ?", (cutoff_ms,))
        trail_db_conn.commit()
    with trail_runtime_state_lock:
        for icao, state in list(trail_runtime_state.items()):
            last_point_ts_ms = state.get("last_point_ts_ms")
            if last_point_ts_ms is not None and last_point_ts_ms < cutoff_ms:
                del trail_runtime_state[icao]


def resolve_trail_source_metadata():
    if RX_MODE == "B":
        return "B", str(RECEIVER_B_CONFIG.get("receiver_id") or RECEIVER_B_CONFIG.get("port") or "B")
    if RX_MODE == "DUAL":
        receiver_ids = [
            str(RECEIVER_A_CONFIG.get("receiver_id") or RECEIVER_A_CONFIG.get("port") or "A"),
            str(RECEIVER_B_CONFIG.get("receiver_id") or RECEIVER_B_CONFIG.get("port") or "B"),
        ]
        return "DUAL", ",".join(receiver_ids)
    return "A", str(RECEIVER_A_CONFIG.get("receiver_id") or RECEIVER_A_CONFIG.get("port") or "A")


def compute_trail_gap_threshold_ms(recorder_state, trail_cfg):
    adaptive = trail_cfg["adaptive_gap"]
    fallback_ms = int(trail_cfg["stale_position_threshold_seconds"] * 1000)
    if not adaptive.get("enabled"):
        return fallback_ms
    intervals = recorder_state.get("intervals", [])
    if not intervals:
        return fallback_ms
    ordered = sorted(intervals)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 0:
        median_seconds = (ordered[mid - 1] + ordered[mid]) / 2.0
    else:
        median_seconds = ordered[mid]
    threshold_seconds = max(adaptive["min_seconds"], min(adaptive["max_seconds"], median_seconds * adaptive["multiplier"]))
    return int(threshold_seconds * 1000)


def classify_trail_jump(previous_point, lat, lon, delta_ms, on_ground, trail_cfg):
    if not previous_point or delta_ms <= 0:
        return None
    try:
        distance_nm = haversine_nm(previous_point["lat"], previous_point["lon"], lat, lon)
    except Exception:
        return "jump_break"
    plausibility = trail_cfg["plausibility"]
    if distance_nm > plausibility["max_jump_nm"]:
        return "jump_break"
    elapsed_hours = delta_ms / 3600000.0
    if elapsed_hours <= 0:
        return "jump_break"
    implied_speed_kt = distance_nm / elapsed_hours
    max_speed = plausibility["max_ground_speed_kt"] if on_ground else plausibility["max_airborne_speed_kt"]
    if implied_speed_kt > max_speed:
        return "jump_break"
    return None


def _trail_callsign_or_none(value):
    if value in (None, "", "----"):
        return None
    return str(value)


def make_trail_event_key(icao, ts_ms, lat, lon, marker_type, observation=None):
    lat_key = "" if lat is None else f"{float(lat):.6f}"
    lon_key = "" if lon is None else f"{float(lon):.6f}"
    key = f"{str(icao).upper()}:{int(ts_ms)}:{marker_type or 'point'}:{lat_key}:{lon_key}"
    if observation is not None:
        key += ":" + hashlib.sha256(json.dumps(observation, sort_keys=True).encode("utf-8")).hexdigest()
    return key


def _load_last_trail_point_from_store(icao):
    with trail_db_lock:
        conn = trail_db_conn
        if conn is None:
            return None
        row = conn.execute(
            "SELECT ts_ms, lat, lon, altitude, on_ground, tcas_ra, squawk FROM trail_points "
            "WHERE icao = ? AND marker_type IS NULL AND lat IS NOT NULL AND lon IS NOT NULL "
            "ORDER BY ts_ms DESC, id DESC LIMIT 1",
            (str(icao).upper(),),
        ).fetchone()
    if not row:
        return None
    return {
        "last_point": {"lat": float(row[1]), "lon": float(row[2]),
                       "altitude": "GROUND" if row[3] == "GROUND" else _trail_number(row[3]),
                       "on_ground": row[4], "tcas_ra": row[5], "squawk": row[6]},
        "last_point_ts_ms": int(row[0]),
        "last_observation_ts_ms": int(row[0]),
    }


def _trail_on_ground_flag(data):
    air_ground = str(data.get("air_ground", "----")).upper()
    altitude = data.get("alt")
    if air_ground == "GROUND" or altitude == "GROUND":
        return 1
    if air_ground == "AIR":
        return 0
    return None


def snapshot_trail_aircraft_state():
    snapshot = {}
    with state_lock:
        for icao, data in aircraft_state.items():
            snapshot[icao] = {
                "icao": icao,
                "lat": data.get("lat"),
                "lon": data.get("lon"),
                "alt": data.get("alt"),
                "air_ground": data.get("air_ground"),
                "callsign": data.get("callsign"),
                "last_seen": data.get("last_seen", 0),
                "_lat_update_time": data.get("_lat_update_time", 0),
            }
            for field in TRAIL_TELEMETRY_FIELDS:
                snapshot[icao][field] = data.get(field)
                snapshot[icao][f"_{field}_update_time"] = data.get(f"_{field}_update_time", 0)
    return snapshot


def _trail_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _trail_telemetry(data, now_ms):
    values = []
    now = now_ms / 1000.0
    for field in TRAIL_TELEMETRY_FIELDS:
        timestamp = _trail_number(data.get(f"_{field}_update_time"))
        limit = TRACK_FRESHNESS_S if field == "track" else HEADING_FRESHNESS_S
        fresh = timestamp is not None and timestamp > 0 and 0 <= now - timestamp <= limit
        value = data.get(field) if fresh else None
        values.append(_trail_callsign_or_none(value) if field in ("tcas_ra", "squawk") else _trail_number(value))
    position_time = _trail_number(data.get("_lat_update_time"))
    values.append(max(0.0, now - position_time) if position_time is not None else None)
    return tuple(values)


def build_trail_records(snapshot, now_ms, trail_cfg):
    records = []
    stale_threshold_ms = int(trail_cfg["stale_position_threshold_seconds"] * 1000)
    source_label, receiver_id = resolve_trail_source_metadata()
    max_interval_count = trail_cfg["adaptive_gap"]["history_size"]

    for icao, data in snapshot.items():
        try:
            lat = float(data.get("lat"))
            lon = float(data.get("lon"))
        except Exception:
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue

        lat_update_time = int(float(data.get("_lat_update_time", 0) or 0) * 1000)
        if lat_update_time <= 0 or (now_ms - lat_update_time) > stale_threshold_ms:
            continue

        altitude = data.get("alt")
        altitude_value = "GROUND" if altitude == "GROUND" else _trail_number(altitude)
        altitude = None if altitude_value is None else str(altitude)
        on_ground = _trail_on_ground_flag(data)
        telemetry = _trail_telemetry(data, now_ms)
        point_state = {"lat": lat, "lon": lon, "altitude": altitude_value, "on_ground": on_ground,
                       "tcas_ra": telemetry[10], "squawk": telemetry[11]}
        callsign = _trail_callsign_or_none(data.get("callsign"))
        needs_bootstrap_lookup = False
        with trail_runtime_state_lock:
            recorder_state = trail_runtime_state.setdefault(icao, {
                "last_point": None,
                "last_point_ts_ms": None,
                "last_observation_ts_ms": None,
                "intervals": [],
                "last_activity_ms": now_ms,
                "bootstrap_attempted": False,
            })
            if not recorder_state.get("bootstrap_attempted"):
                recorder_state["bootstrap_attempted"] = True
                needs_bootstrap_lookup = recorder_state.get("last_point_ts_ms") is None

        bootstrap_state = None
        if needs_bootstrap_lookup:
            bootstrap_state = _load_last_trail_point_from_store(icao)

        with trail_runtime_state_lock:
            recorder_state = trail_runtime_state.setdefault(icao, {
                "last_point": None,
                "last_point_ts_ms": None,
                "last_observation_ts_ms": None,
                "intervals": [],
                "last_activity_ms": now_ms,
                "bootstrap_attempted": True,
            })
            if bootstrap_state and recorder_state.get("last_point_ts_ms") is None:
                recorder_state["last_point"] = dict(bootstrap_state["last_point"])
                recorder_state["last_point_ts_ms"] = int(bootstrap_state["last_point_ts_ms"])
                recorder_state["last_observation_ts_ms"] = int(bootstrap_state["last_observation_ts_ms"])
            previous_point = recorder_state.get("last_point")
            is_duplicate_point = bool(previous_point and all(previous_point.get(key) == value for key, value in point_state.items()))

            delta_ms = 0
            marker_type = None
            if recorder_state.get("last_point_ts_ms") is not None:
                base_observation_ms = recorder_state.get("last_observation_ts_ms") or recorder_state["last_point_ts_ms"]
                delta_ms = now_ms - base_observation_ms
                gap_threshold_ms = compute_trail_gap_threshold_ms(recorder_state, trail_cfg)
                if delta_ms > gap_threshold_ms:
                    marker_type = "gap_break"
                else:
                    marker_type = classify_trail_jump(previous_point, lat, lon, delta_ms, on_ground == 1, trail_cfg)
                recorder_state["intervals"].append(max(delta_ms / 1000.0, 0.0))
                if len(recorder_state["intervals"]) > max_interval_count:
                    recorder_state["intervals"] = recorder_state["intervals"][-max_interval_count:]

            if marker_type:
                records.append((icao, now_ms, None, None, None, None, callsign, source_label, receiver_id, marker_type, make_trail_event_key(icao, now_ms, None, None, marker_type)) + (None,) * len(TRAIL_TELEMETRY_COLUMNS))
            if is_duplicate_point:
                recorder_state["last_observation_ts_ms"] = now_ms
                recorder_state["last_activity_ms"] = now_ms
                continue
            records.append((icao, now_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, None, make_trail_event_key(icao, now_ms, lat, lon, None, point_state)) + telemetry)

            recorder_state["last_point"] = point_state
            recorder_state["last_point_ts_ms"] = now_ms
            recorder_state["last_observation_ts_ms"] = now_ms
            recorder_state["last_activity_ms"] = now_ms

    return records


def _trail_row_marker_rank(marker_type):
    return 0 if marker_type else 1


def _trail_sort_rows(rows):
    def _sort_key(row):
        row_id, icao, ts_ms, _lat, _lon, _altitude, _on_ground, _callsign, _source_label, _receiver_id, marker_type = row[:11]
        row_id_sort = int(row_id) if isinstance(row_id, int) else -1
        return (str(icao), int(ts_ms), _trail_row_marker_rank(marker_type), row_id_sort)
    return sorted(rows, key=_sort_key)


def apply_trail_break_backstop(rows, trail_cfg=None):
    if not rows:
        return []
    return list(iter_trail_break_backstop(_trail_sort_rows(rows), trail_cfg))


def iter_trail_break_backstop(ordered_rows, trail_cfg=None):
    cfg = _normalize_trail_config(trail_cfg) if trail_cfg is not None else get_trail_config_snapshot()
    max_interval_count = cfg["adaptive_gap"]["history_size"]
    current_icao = None
    query_state = {
        "last_point": None,
        "last_point_ts_ms": None,
        "last_observation_ts_ms": None,
        "intervals": [],
    }

    def _reset_state():
        query_state["last_point"] = None
        query_state["last_point_ts_ms"] = None
        query_state["last_observation_ts_ms"] = None

    for row in ordered_rows:
        _row_id, icao, ts_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type = row[:11]
        ts_value = int(ts_ms)
        if current_icao is not None and icao != current_icao:
            query_state["intervals"] = []
            _reset_state()
        current_icao = icao

        if marker_type:
            yield row
            _reset_state()
            continue

        if lat is None or lon is None:
            yield row
            continue

        lat_value = float(lat)
        lon_value = float(lon)
        break_type = None
        if query_state.get("last_point_ts_ms") is not None:
            base_observation_ms = query_state.get("last_observation_ts_ms") or query_state["last_point_ts_ms"]
            delta_ms = max(ts_value - int(base_observation_ms), 0)
            gap_threshold_ms = compute_trail_gap_threshold_ms(query_state, cfg)
            if delta_ms > gap_threshold_ms:
                break_type = "gap_break"
            else:
                break_type = classify_trail_jump(query_state.get("last_point"), lat_value, lon_value, delta_ms, on_ground == 1, cfg)
            query_state["intervals"].append(max(delta_ms / 1000.0, 0.0))
            if len(query_state["intervals"]) > max_interval_count:
                query_state["intervals"] = query_state["intervals"][-max_interval_count:]

        if break_type:
            yield (None, icao, ts_value, None, None, None, None, callsign, source_label, receiver_id, break_type)
            _reset_state()

        yield row
        query_state["last_point"] = {"lat": lat_value, "lon": lon_value}
        query_state["last_point_ts_ms"] = ts_value
        query_state["last_observation_ts_ms"] = ts_value

def iter_trail_rows(from_ms, to_ms, icao=None, apply_backstop=True):
    sql = (
        "SELECT id, icao, ts_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type, "
        + ", ".join(TRAIL_TELEMETRY_COLUMNS) + " "
        "FROM trail_points WHERE ts_ms >= ? AND ts_ms <= ?"
    )
    params = [int(from_ms), int(to_ms)]
    if icao:
        sql += " AND icao = ?"
        params.append(str(icao).upper())
    sql += " ORDER BY icao ASC, ts_ms ASC, CASE WHEN marker_type IS NULL THEN 1 ELSE 0 END ASC, id ASC"
    with trail_db_lock:
        cursor = trail_db_conn.execute(sql, params)
    def batches():
        try:
            while True:
                with trail_db_lock:
                    batch = cursor.fetchmany(1000)
                if not batch:
                    break
                yield from batch
        finally:
            with trail_db_lock:
                cursor.close()

    if not apply_backstop:
        yield from batches()
    else:
        yield from iter_trail_break_backstop(batches())


def query_trail_rows(from_ms, to_ms, icao=None, apply_backstop=True):
    return list(iter_trail_rows(from_ms, to_ms, icao, apply_backstop))


def _ms_to_rfc3339(ms):
    return datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc).isoformat(timespec='milliseconds').replace("+00:00", "Z")


def build_geojson_from_trail_rows(rows, apply_backstop=False):
    if apply_backstop:
        rows = apply_trail_break_backstop(rows)
    features = []
    current_icao = None
    segment_points = []
    segment_meta = {}
    pending_break_reason = None

    def flush_segment(end_break_reason=None):
        nonlocal segment_points, segment_meta
        if len(segment_points) >= 2:
            start_time = segment_points[0]["ts_ms"]
            end_time = segment_points[-1]["ts_ms"]
            features.append({
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[pt["lon"], pt["lat"]] for pt in segment_points],
                },
                "properties": {
                    "icao": segment_meta.get("icao"),
                    "callsign": segment_meta.get("callsign"),
                    "source_label": segment_meta.get("source_label"),
                    "receiver_id": segment_meta.get("receiver_id"),
                    "start_time_ms": start_time,
                    "end_time_ms": end_time,
                    "start_time": _ms_to_rfc3339(start_time),
                    "end_time": _ms_to_rfc3339(end_time),
                    "point_count": len(segment_points),
                    "point_times_ms": [pt["ts_ms"] for pt in segment_points],
                    "point_altitudes": [pt["altitude"] for pt in segment_points],
                    "point_on_ground": [pt["on_ground"] for pt in segment_points],
                    "break_reason": segment_meta.get("break_reason"),
                    "end_break_reason": end_break_reason,
                },
            })
        segment_points = []
        segment_meta = {}

    for _row_id, icao, ts_ms, lat, lon, altitude, on_ground, callsign, source_label, receiver_id, marker_type in (row[:11] for row in rows):
        if current_icao is not None and icao != current_icao:
            flush_segment()
            pending_break_reason = None
        current_icao = icao
        if marker_type:
            flush_segment(marker_type)
            pending_break_reason = marker_type
            continue
        if lat is None or lon is None:
            continue
        if not segment_points:
            segment_meta = {
                "icao": icao,
                "callsign": callsign,
                "source_label": source_label,
                "receiver_id": receiver_id,
                "break_reason": pending_break_reason,
            }
            pending_break_reason = None
        segment_points.append({
            "ts_ms": int(ts_ms),
            "lat": float(lat),
            "lon": float(lon),
            "altitude": altitude,
            "on_ground": on_ground,
        })

    flush_segment()
    return {
        "type": "FeatureCollection",
        "features": features,
    }


def build_geojson3d_from_trail_rows(rows, apply_backstop=False):
    if apply_backstop:
        rows = apply_trail_break_backstop(rows)
    return build_geojson3d(rows)


def stream_geojson3d_from_trail_rows(rows, apply_backstop=False):
    if apply_backstop:
        rows = iter_trail_break_backstop(rows)
    return stream_geojson3d(rows)


def export_trails_3d(from_ms, to_ms, icao=None, is_auto=False):
    def query_flushed_rows(start, end, **kwargs):
        with trail_record_buffer_lock:
            if trail_pending_records:
                persist_trail_records(trail_pending_records)
                trail_pending_records.clear()
        return iter_trail_rows(start, end, **kwargs)

    return export3d_store.export(
        from_ms, to_ms, query_flushed_rows, stream_geojson3d_from_trail_rows,
        is_auto=is_auto, icao=icao,
    )


def run_auto_export_loop():
    global auto_export_pending_from_ms
    daily_time = RUNTIME_CONFIG["3DGEO_AUTO_EXPORT_DAILY_TIME"]
    next_run = next_scheduled_run(datetime.datetime.now(datetime.timezone.utc), daily_time)
    auto_export_pending_from_ms = int(previous_scheduled_run(next_run, daily_time).timestamp() * 1000)

    def export_window(start, end):
        global auto_export_pending_from_ms
        try:
            return export_trails_3d(start, end, is_auto=True)
        finally:
            auto_export_pending_from_ms = end

    run_daily_exports(export_window, daily_time)


def run_trail_recorder_loop():
    pending_records = trail_pending_records
    last_flush_at = time.time()
    last_prune_at = 0.0
    while True:
        cycle_started = time.time()
        trail_cfg = get_trail_config_snapshot()
        try:
            with trail_record_buffer_lock:
                cycle_started = time.time()
                now_ms = int(cycle_started * 1000)
                pending_records.extend(build_trail_records(snapshot_trail_aircraft_state(), now_ms, trail_cfg))
                if pending_records and (
                    (cycle_started - last_flush_at) >= trail_cfg["persistence"]["flush_interval_seconds"]
                    or len(pending_records) >= trail_cfg["persistence"]["batch_size"]
                ):
                    persist_trail_records(pending_records)
                    pending_records.clear()
                    last_flush_at = cycle_started

                if (cycle_started - last_prune_at) >= trail_cfg["persistence"]["prune_interval_seconds"]:
                    if pending_records:
                        persist_trail_records(pending_records)
                        pending_records.clear()
                        last_flush_at = cycle_started
                    prune_trail_records(now_ms)
                    last_prune_at = cycle_started
        except Exception as exc:
            max_buffer = max(1, int(trail_cfg["persistence"]["batch_size"])) * 4
            with trail_record_buffer_lock:
                if len(pending_records) > max_buffer:
                    del pending_records[:-max_buffer]
            print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}[TRAIL] Recorder error: {exc}{ANSI.RESET}")

        sleep_for = max(0.05, trail_cfg["persistence"]["sample_interval_seconds"] - (time.time() - cycle_started))
        time.sleep(sleep_for)

# In-memory audit config cache — loaded from AUDIT.db, updated via API
audit_config_cache = {}
audit_config_lock = threading.Lock()

def load_audit_config():
    global audit_config_cache
    with audit_db_lock:
        c = audit_db_conn.cursor()
        c.execute("SELECT point_name, outer_radius_nm, inner_radius_nm, colour_r, colour_g, colour_b FROM audit_config")
        rows = c.fetchall()
    cache = {}
    for row in rows:
        cache[row[0]] = {
            "outer_radius_nm": row[1],
            "inner_radius_nm": row[2],
            "colour_r": row[3],
            "colour_g": row[4],
            "colour_b": row[5],
        }
    with audit_config_lock:
        audit_config_cache = cache

def save_audit_point_config(point_name, outer_nm, inner_nm, r, g, b):
    with audit_db_lock:
        c = audit_db_conn.cursor()
        c.execute(
            "INSERT INTO audit_config (point_name, outer_radius_nm, inner_radius_nm, colour_r, colour_g, colour_b) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(point_name) DO UPDATE SET "
            "outer_radius_nm=excluded.outer_radius_nm, inner_radius_nm=excluded.inner_radius_nm, "
            "colour_r=excluded.colour_r, colour_g=excluded.colour_g, colour_b=excluded.colour_b",
            (point_name, outer_nm, inner_nm, r, g, b)
        )
        audit_db_conn.commit()
    with audit_config_lock:
        audit_config_cache[point_name] = {
            "outer_radius_nm": outer_nm,
            "inner_radius_nm": inner_nm,
            "colour_r": r,
            "colour_g": g,
            "colour_b": b,
        }

def log_audit_crossing(point_name, perimeter, aircraft_data):
    ts = get_iso_time()
    with audit_db_lock:
        c = audit_db_conn.cursor()
        c.execute(
            "INSERT INTO audit_crossings (timestamp, point_name, perimeter, icao, callsign, airline, squawk, "
            "lat, lon, alt, speed, heading, track, vert_rate, ias, mach, tas, baro, tcas_ra, roll, wind, sat) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, point_name, perimeter,
             str(aircraft_data.get("icao", "----")),
             str(aircraft_data.get("callsign", "----")),
             str(aircraft_data.get("airline", "----")),
             str(aircraft_data.get("squawk", "----")),
             aircraft_data.get("lat") if aircraft_data.get("lat") != "----" else None,
             aircraft_data.get("lon") if aircraft_data.get("lon") != "----" else None,
             str(aircraft_data.get("alt", "----")),
             str(aircraft_data.get("speed", "----")),
             str(aircraft_data.get("heading", "----")),
             str(aircraft_data.get("track", "----")),
             str(aircraft_data.get("vert_rate", "----")),
             str(aircraft_data.get("ias", "----")),
             str(aircraft_data.get("mach", "----")),
             str(aircraft_data.get("tas", "----")),
             str(aircraft_data.get("baro", "----")),
             str(aircraft_data.get("tcas_ra", "----")),
             str(aircraft_data.get("roll", "----")),
             str(aircraft_data.get("wind", "----")),
             str(aircraft_data.get("sat", "----")))
        )
        audit_db_conn.commit()

# Track which aircraft are currently inside each audit zone to detect crossings
# Key: (point_name, perimeter) -> set of ICAOs
audit_zone_occupants = {}
audit_zone_lock = threading.Lock()
# Active audit alerts sent to frontend: list of {point_name, perimeter, icao, callsign}
audit_active_alerts = []
audit_alerts_lock = threading.Lock()
sound_events = []
sound_events_lock = threading.Lock()
sound_event_sequence = 0
sound_event_session_id = uuid.uuid4().hex


def trigger_sound(sound_id):
    sound_id = normalise_sound_id(sound_id)
    if sound_id is None:
        return False
    if resolve_numbered_sound_file(sound_id) is None:
        return False

    global sound_event_sequence
    now = time.time()
    with sound_events_lock:
        sound_events[:] = [event for event in sound_events if (now - event["ts_epoch"]) <= SOUND_EVENT_RETENTION_S]
        sound_event_sequence += 1
        sound_events.append({
            "event_id": f"{sound_event_session_id}:{sound_event_sequence}",
            "sound_id": sound_id,
            "url": f"/sounds/{sound_id}",
            "ts_epoch": now,
        })
    print(f"[SOUND] Triggered {sound_id}")
    return True


def get_recent_sound_events():
    now = time.time()
    with sound_events_lock:
        sound_events[:] = [event for event in sound_events if (now - event["ts_epoch"]) <= SOUND_EVENT_RETENTION_S]
        return [
            {
                "event_id": event["event_id"],
                "sound_id": event["sound_id"],
                "url": event["url"],
            }
            for event in sound_events
        ]


def set_aircraft_hazard_source(icao, source_key, hazard_value):
    normalized_value = str(hazard_value or "").strip()
    if not is_active_hazard(normalized_value):
        normalized_value = "----"

    pending_sound_ids = []
    with state_lock:
        aircraft = aircraft_state.get(icao)
        if aircraft is None:
            return
        previous_state = {
            "tcas_ra": aircraft.get("tcas_ra"),
            "hazard": aircraft.get("hazard"),
            "squawk": aircraft.get("squawk"),
        }
        aircraft[source_key] = normalized_value
        merged_hazard = merge_hazard_values(aircraft.get("_hazard_bds44"), aircraft.get("_hazard_bds45"))
        if aircraft.get("hazard") != merged_hazard:
            aircraft["hazard"] = merged_hazard
            queue_telemetry_delta(time.time(), icao, "hazard", merged_hazard)
            current_state = {
                "tcas_ra": aircraft.get("tcas_ra"),
                "hazard": aircraft.get("hazard"),
                "squawk": aircraft.get("squawk"),
            }
            pending_sound_ids = collect_aircraft_transition_sound_ids(previous_state, current_state)

    for sound_id in pending_sound_ids:
        trigger_sound(sound_id)

def haversine_nm(lat1, lon1, lat2, lon2):
    """Great-circle distance in nautical miles between two points."""
    R_NM = 3440.065  # Earth radius in NM
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R_NM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def get_audit_points():
    """Return list of audit-type GeoJSON points with their config."""
    points = []
    with audit_config_lock:
        cfg_snapshot = dict(audit_config_cache)
    with MAP_DATA_LOCK:
        audit_features = copy.deepcopy(MAP_GEOJSON["audit_points"]["features"])
    for feature in audit_features:
        props = feature.get("properties", {})
        geom = feature.get("geometry", {})
        if geom.get("type") != "Point":
            continue
        if props.get("masked"):
            continue
        name = props.get("name") or props.get("id") or "UNNAMED"
        lon, lat = geom["coordinates"][0], geom["coordinates"][1]
        cfg = cfg_snapshot.get(name, {"outer_radius_nm": 0.3, "inner_radius_nm": 0.1, "colour_r": 255, "colour_g": 165, "colour_b": 0})
        points.append({"name": name, "lat": lat, "lon": lon, **cfg})
    return points


def _waypoint_scoring_key(source, properties, coordinates):
    if properties.get("scoring_key"):
        return str(properties["scoring_key"])
    fix_id = properties.get("fix_id") or properties.get("canonical_id")
    if fix_id:
        return f"fix:{str(fix_id).strip().upper()}"
    name = str(properties.get("name") or properties.get("id") or "UNNAMED").strip().upper()
    coord_token = ",".join(f"{float(value):.6f}" for value in coordinates[:2])
    digest = hashlib.sha1(f"{name}|{coord_token}".encode("utf-8")).hexdigest()[:12]
    return f"{source}:{name}:{digest}"


def get_scored_waypoints():
    points = []
    with MAP_DATA_LOCK:
        sources = copy.deepcopy(MAP_GEOJSON)
    for source in ("ifr_waypoints", "vfr_waypoints", "unclassified_waypoints"):
        for feature in sources[source].get("features", []):
            props = feature.get("properties", {})
            geom = feature.get("geometry", {})
            if geom.get("type") != "Point" or props.get("masked"):
                continue
            if source == "unclassified_waypoints" and str(
                props.get("icon") or props.get("type") or props.get("id") or ""
            ).strip().upper() not in {"WAYPOINT", "WPT"}:
                continue
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                continue
            name = str(props.get("name") or props.get("id") or "UNNAMED")
            points.append({
                "key": _waypoint_scoring_key(source, props, coords),
                "name": name,
                "source": source,
                "lon": lon,
                "lat": lat,
            })
    return points

def _waypoint_colour_state(rgb):
    return f"rgb({int(rgb[0])},{int(rgb[1])},{int(rgb[2])})"

def _resolve_waypoint_band(points):
    chosen = WAYPOINT_SCORING_TABLE[0] if WAYPOINT_SCORING_TABLE else {"SCORE": 0, "COLOUR_STATE": [226, 232, 240]}
    for entry in WAYPOINT_SCORING_TABLE:
        if points >= float(entry["SCORE"]):
            chosen = entry
        else:
            break
    rgb = [int(chosen["COLOUR_STATE"][0]), int(chosen["COLOUR_STATE"][1]), int(chosen["COLOUR_STATE"][2])]
    return int(chosen["SCORE"]), rgb, _waypoint_colour_state(rgb)

def _touch_waypoint_state_locked(name, now_ts):
    global waypoint_scoring_version
    state = waypoint_scoring_state.get(name)
    if state is None:
        _, colour_rgb, colour_state = _resolve_waypoint_band(0.0)
        state = {
            "points": 0.0,
            "last_decay_ts": now_ts,
            "colour_rgb": colour_rgb,
            "colour_state": colour_state,
            "band_score": 0,
            "version": 0,
            "updated_at": get_iso_time(),
        }
        waypoint_scoring_state[name] = state
        waypoint_scoring_dirty.add(name)
    else:
        elapsed = max(0.0, now_ts - float(state.get("last_decay_ts", now_ts)))
        decay_rate = float(WAYPOINT_SCORING_CONFIG.get("POINTS_DECAY_PER_HOUR", DEFAULT_WAYPOINT_SCORING_CONFIG["POINTS_DECAY_PER_HOUR"]))
        if elapsed > 0 and decay_rate > 0:
            old_points = float(state.get("points", 0.0))
            decayed = max(0.0, old_points - ((elapsed / 3600.0) * decay_rate))
            state["last_decay_ts"] = now_ts
            if abs(decayed - old_points) >= 1e-6:
                state["points"] = decayed
                band_score, colour_rgb, colour_state = _resolve_waypoint_band(decayed)
                if (
                    state.get("colour_state") != colour_state
                    or state.get("band_score") != band_score
                ):
                    state["band_score"] = band_score
                    state["colour_rgb"] = colour_rgb
                    state["colour_state"] = colour_state
                    waypoint_scoring_version += 1
                    state["version"] = waypoint_scoring_version
                    state["updated_at"] = get_iso_time()
                    waypoint_scoring_dirty.add(name)
            else:
                state["last_decay_ts"] = now_ts
        else:
            state["last_decay_ts"] = now_ts
    return state

def sync_waypoint_decay(now_ts=None):
    global waypoint_scoring_last_decay_sync
    if now_ts is None:
        now_ts = time.time()
    with waypoint_scoring_lock:
        if now_ts - waypoint_scoring_last_decay_sync < WAYPOINT_SCORING_DECAY_SYNC_S:
            return
        waypoint_scoring_last_decay_sync = now_ts
        names = list(waypoint_scoring_state.keys())
        for name in names:
            _touch_waypoint_state_locked(name, now_ts)

def get_waypoint_scoring_updates_since(last_version):
    with waypoint_scoring_lock:
        max_version = waypoint_scoring_version
        updates = []
        for name, state in waypoint_scoring_state.items():
            if int(state.get("version", 0)) > int(last_version):
                updates.append({
                    "key": name,
                    "name": state.get("name", name),
                    "points": round(float(state.get("points", 0.0)), 3),
                    "colour_state": state.get("colour_state", "rgb(226,232,240)"),
                    "colour_rgb": [int(c) for c in state.get("colour_rgb", [226, 232, 240])],
                    "version": int(state.get("version", 0)),
                    "updated_at": state.get("updated_at"),
                })
        updates.sort(key=lambda item: item["version"])
    return updates, max_version

def snapshot_waypoint_scoring_metrics():
    with waypoint_scoring_metrics_lock:
        return dict(waypoint_scoring_metrics)

def _record_waypoint_scoring_award(waypoint, perimeter, aircraft_data, now_ts):
    global waypoint_scoring_version
    waypoint_key = waypoint["key"]
    waypoint_name = waypoint["name"]
    with waypoint_scoring_lock:
        state = _touch_waypoint_state_locked(waypoint_key, now_ts)
        state["name"] = waypoint_name
        dedupe_key = (str(waypoint_key), str(perimeter), str(aircraft_data.get("icao", "----")))
        recent_at = float(waypoint_scoring_recent_awards.get(dedupe_key, 0.0))
        if now_ts - recent_at < WAYPOINT_SCORING_EVENT_DEDUPE_S:
            with waypoint_scoring_metrics_lock:
                waypoint_scoring_metrics["rate_limited_events_total"] = waypoint_scoring_metrics.get("rate_limited_events_total", 0) + 1
            return False
        waypoint_scoring_recent_awards[dedupe_key] = now_ts
        cutoff = now_ts - max(30.0, WAYPOINT_SCORING_EVENT_DEDUPE_S * 10.0)
        for key in list(waypoint_scoring_recent_awards.keys()):
            if waypoint_scoring_recent_awards[key] < cutoff:
                del waypoint_scoring_recent_awards[key]

        state = waypoint_scoring_state[waypoint_key]
        award = float(WAYPOINT_SCORING_CONFIG.get(
            "RAD_IN_CROSS_AWARD" if perimeter == "INNER" else "RAD_OUT_CROSS_AWARD",
            DEFAULT_WAYPOINT_SCORING_CONFIG["RAD_IN_CROSS_AWARD" if perimeter == "INNER" else "RAD_OUT_CROSS_AWARD"]
        ))
        pre_points = float(state.get("points", 0.0))
        post_points = max(0.0, pre_points + award)
        state["points"] = post_points
        band_score, colour_rgb, colour_state = _resolve_waypoint_band(post_points)
        waypoint_scoring_version += 1
        state["version"] = waypoint_scoring_version
        state["updated_at"] = get_iso_time()
        state["band_score"] = band_score
        state["colour_rgb"] = colour_rgb
        state["colour_state"] = colour_state
        waypoint_scoring_dirty.add(waypoint_key)

    callsign = aircraft_data.get("callsign")
    if callsign in (None, "", "----"):
        callsign = None
    queue_waypoint_scoring_event((
        get_iso_time(),
        waypoint_name,
        perimeter,
        round(post_points, 3),
        str(aircraft_data.get("icao", "----")),
        callsign,
        str(aircraft_data.get("alt", "----")),
        str(aircraft_data.get("heading", "----")),
        str(aircraft_data.get("tas", "----")),
        waypoint_key,
    ))
    return True

def run_waypoint_scoring_monitor():
    global waypoint_scoring_last_decay_sync
    while True:
        time.sleep(1)
        cycle_start = time.perf_counter()
        crossings_this_cycle = 0
        try:
            with waypoint_scoring_config_lock:
                outer_radius = float(WAYPOINT_SCORING_CONFIG.get("SCORING_RAD_OUTER", DEFAULT_WAYPOINT_SCORING_CONFIG["SCORING_RAD_OUTER"]))
                inner_radius = float(WAYPOINT_SCORING_CONFIG.get("SCORING_RAD_INNER", DEFAULT_WAYPOINT_SCORING_CONFIG["SCORING_RAD_INNER"]))
            inner_radius = min(inner_radius, outer_radius)
            entry_outer = max(0.0, outer_radius - WAYPOINT_SCORING_JITTER_EPSILON_NM)
            exit_outer = outer_radius + WAYPOINT_SCORING_JITTER_EPSILON_NM
            entry_inner = max(0.0, inner_radius - WAYPOINT_SCORING_JITTER_EPSILON_NM)
            exit_inner = inner_radius + WAYPOINT_SCORING_JITTER_EPSILON_NM

            waypoints = get_scored_waypoints()
            if not waypoints:
                continue

            with state_lock:
                ac_snapshot = {
                    icao: {
                        "icao": icao,
                        "lat": data.get("lat"),
                        "lon": data.get("lon"),
                        "callsign": data.get("callsign", "----"),
                        "alt": data.get("alt", "----"),
                        "heading": data.get("heading", "----"),
                        "tas": data.get("tas", "----"),
                    }
                    for icao, data in aircraft_state.items()
                }

            now_ts = time.time()
            with waypoint_scoring_lock:
                for waypoint in waypoints:
                    state = _touch_waypoint_state_locked(waypoint["key"], now_ts)
                    state["name"] = waypoint["name"]
            sync_waypoint_decay(now_ts)

            for waypoint in waypoints:
                wp_name = waypoint["key"]
                with waypoint_scoring_lock:
                    prev_outer = set(waypoint_scoring_zone_occupants.get((wp_name, "OUTER"), set()))
                    prev_inner = set(waypoint_scoring_zone_occupants.get((wp_name, "INNER"), set()))

                current_outer = set()
                current_inner = set()
                wp_lat = float(waypoint["lat"])
                wp_lon = float(waypoint["lon"])
                for icao, data in ac_snapshot.items():
                    ac_lat = data.get("lat")
                    ac_lon = data.get("lon")
                    if ac_lat in (None, "----") or ac_lon in (None, "----"):
                        continue
                    try:
                        dist = haversine_nm(wp_lat, wp_lon, float(ac_lat), float(ac_lon))
                    except (TypeError, ValueError):
                        continue

                    was_outer = icao in prev_outer
                    was_inner = icao in prev_inner
                    in_outer = (dist <= exit_outer) if was_outer else (dist <= entry_outer)
                    in_inner = (dist <= exit_inner) if was_inner else (dist <= entry_inner)
                    if in_outer:
                        current_outer.add(icao)
                    if in_inner:
                        current_inner.add(icao)

                new_outer_entries = current_outer - prev_outer
                new_inner_entries = current_inner - prev_inner

                with waypoint_scoring_lock:
                    waypoint_scoring_zone_occupants[(wp_name, "OUTER")] = current_outer
                    waypoint_scoring_zone_occupants[(wp_name, "INNER")] = current_inner

                for icao in new_outer_entries:
                    if _record_waypoint_scoring_award(waypoint, "OUTER", ac_snapshot.get(icao, {}), now_ts):
                        crossings_this_cycle += 1
                for icao in new_inner_entries:
                    if _record_waypoint_scoring_award(waypoint, "INNER", ac_snapshot.get(icao, {}), now_ts):
                        crossings_this_cycle += 1
        except Exception as exc:
            print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}[WPT SCORE] Monitor error: {exc}{ANSI.RESET}")
        finally:
            duration_ms = round((time.perf_counter() - cycle_start) * 1000.0, 2)
            with waypoint_scoring_metrics_lock:
                waypoint_scoring_metrics["loop_duration_ms"] = duration_ms
                waypoint_scoring_metrics["crossings_last_cycle"] = crossings_this_cycle
                waypoint_scoring_metrics["crossings_total"] = waypoint_scoring_metrics.get("crossings_total", 0) + crossings_this_cycle

def run_audit_monitor():
    """Background thread that checks aircraft positions against audit circles."""
    while True:
        time.sleep(1)
        try:
            audit_points = get_audit_points()
            if not audit_points:
                with audit_zone_lock:
                    audit_zone_occupants.clear()
                with audit_alerts_lock:
                    audit_active_alerts.clear()
                continue

            with state_lock:
                ac_snapshot = {icao: data.copy() for icao, data in aircraft_state.items()}

            pending_crossings = []
            with audit_zone_lock:
                previous_zone_occupants = {key: set(value) for key, value in audit_zone_occupants.items()}
                new_alerts, updated_zone_occupants, crossings = evaluate_audit_alert_entries(
                    audit_points,
                    ac_snapshot,
                    previous_zone_occupants,
                )
                audit_zone_occupants.clear()
                audit_zone_occupants.update(updated_zone_occupants)
                pending_crossings = [
                    {
                        "icao": crossing["icao"],
                        "perimeter": crossing["perimeter"],
                        "point_name": crossing["point_name"],
                        "aircraft_data": ac_snapshot.get(crossing["icao"], {}).copy(),
                    }
                    for crossing in crossings
                ]

            for crossing in pending_crossings:
                icao = crossing["icao"]
                perimeter_key = crossing["perimeter"]
                point_name = crossing["point_name"]
                ac_data = crossing["aircraft_data"]
                log_audit_crossing(point_name, perimeter_key, ac_data)
                iso = get_iso_time()
                cs = ac_data.get("callsign", "----")
                print(f"{ANSI.DIM}[{iso}]{ANSI.RESET} {ANSI.MAGENTA}[AUDIT] {icao} ({cs}) entered {perimeter_key} zone of {point_name}{ANSI.RESET}")
                if perimeter_key == "OUTER":
                    trigger_sound("01")
                elif perimeter_key == "INNER":
                    trigger_sound("02")

            with audit_alerts_lock:
                audit_active_alerts.clear()
                audit_active_alerts.extend(new_alerts)

        except Exception as e:
            print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}[AUDIT] Monitor error: {e}{ANSI.RESET}")


def load_historical_state():
    global historical_state
    iso_time = get_iso_time()
    try:
        with db_lock:
            db_cursor.execute("SELECT icao, total_spots, latest_callsign, airline, last_lat, last_lon FROM aircraft_registry")
            rows = db_cursor.fetchall()
            for row in rows:
                historical_state[row[0]] = {
                    "total_spots": row[1], 
                    "latest_callsign": row[2], 
                    "airline": row[3],
                    "last_lat": row[4] if len(row) > 4 else "----",
                    "last_lon": row[5] if len(row) > 5 else "----"
                }
    except Exception as e:
        print(f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}Error loading historical registry: {e}{ANSI.RESET}")


def archivist_loop():
    global ledger_count
    while True:
        time.sleep(5)
        ledger_batch, reg_updates, reg_inserts, telemetry_pending, waypoint_scoring_pending = [], [], [], [], []
        
        while not log_queue.empty():
            try:
                item = log_queue.get_nowait()
                if item[0] == "LEDGER": 
                    if len(item) == 8:
                        ledger_batch.append(item[1:]) 
                    else:
                        ledger_batch.append((item[1], item[2], item[3], item[4], item[5], "----", "----"))
                elif item[0] == "REGISTRY_UPDATE": 
                    reg_updates.append((item[2], item[3], item[4], item[5], item[6], item[1])) 
                elif item[0] == "REGISTRY_INSERT": 
                    reg_inserts.append((item[1], item[2], item[3], item[4], item[5], item[6])) 
                elif item[0] == "TELEMETRY":
                    telemetry_pending.append(item[1:])
                elif item[0] == "WAYPOINT_SCORING":
                    waypoint_scoring_pending.append(item[1:])
            except queue.Empty: break
                
        if ledger_batch or reg_updates or reg_inserts or telemetry_pending or waypoint_scoring_pending:
            try:
                telemetry_batch = []
                telemetry_updates = {}
                for ts, icao, field, value in telemetry_pending:
                    cache_key = (icao, field)
                    current_value = telemetry_updates.get(cache_key, telemetry_last_logged.get(cache_key))
                    if current_value != value:
                        telemetry_batch.append((ts, icao, field, value))
                        telemetry_updates[cache_key] = value

                with db_lock:
                    if ledger_batch: 
                        db_cursor.executemany("INSERT INTO flight_ledger (timestamp, event, icao, callsign, airline_or_data, lat, lon) VALUES (?, ?, ?, ?, ?, ?, ?)", ledger_batch)
                        ledger_count += len(ledger_batch)
                    if reg_inserts: db_cursor.executemany("INSERT INTO aircraft_registry (icao, latest_callsign, airline, last_lat, last_lon, total_spots) VALUES (?, ?, ?, ?, ?, ?)", reg_inserts)
                    if reg_updates: db_cursor.executemany("UPDATE aircraft_registry SET latest_callsign=?, airline=?, last_lat=?, last_lon=?, total_spots=? WHERE icao=?", reg_updates)
                    if telemetry_batch: db_cursor.executemany("INSERT INTO telemetry (ts, icao, field, value) VALUES (?, ?, ?, ?)", telemetry_batch)
                    if waypoint_scoring_pending:
                        db_cursor.execute("PRAGMA table_info(WAYPOINT_SCORING)")
                        waypoint_scoring_columns = {row[1] for row in db_cursor.fetchall()}
                        if "WAYPOINT_KEY" not in waypoint_scoring_columns:
                            db_cursor.execute("ALTER TABLE WAYPOINT_SCORING ADD COLUMN WAYPOINT_KEY TEXT")
                        db_cursor.executemany(
                            "INSERT INTO WAYPOINT_SCORING (TIME, WAYPOINT_NAME, OUTER_OR_INNER, WAYPOINT_TOTAL_POINTS, SCORING_ICAO, SCORING_CALLSIGN, ALT, HEADING, TAS, WAYPOINT_KEY) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            waypoint_scoring_pending
                        )
                    db_conn.commit()
                    telemetry_last_logged.update(telemetry_updates)
            except Exception as e:
                print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}Archivist DB write failed: {e}{ANSI.RESET}")


def handle_entry_gate(icao):
    now = time.time()
    if icao in aircraft_state and (now - aircraft_state[icao].get("last_seen", 0) < 60): return

    plain_log = ""
    iso_time = get_iso_time()
    ui_time = get_ui_time()
    
    if icao in historical_state:
        historical_state[icao]["total_spots"] += 1
        count = historical_state[icao]["total_spots"]
        cached_callsign = historical_state[icao]["latest_callsign"]
        cached_airline = historical_state[icao]["airline"]
        cached_lat = historical_state[icao].get("last_lat", "----")
        cached_lon = historical_state[icao].get("last_lon", "----")
        
        pos_str = f"[LAST POS: {cached_lat}, {cached_lon}]" if cached_lat != "----" else "[POS: ----]"
        
        event_pad = "[SIGHT]".ljust(13)
        count_pad = f"#{count}".ljust(6)
        cs_pad = cached_callsign.ljust(8)
        
        plain_log = f"{event_pad} {count_pad} {icao}  {cs_pad}  {cached_airline} {pos_str}"
        console_log = f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.CYAN}{event_pad}{ANSI.RESET} {ANSI.DIM}{count_pad}{ANSI.RESET} {ANSI.YELLOW}{icao}{ANSI.RESET}  {ANSI.CYAN}{cs_pad}{ANSI.RESET}  {ANSI.CYAN}{cached_airline}{ANSI.RESET} {ANSI.DIM}{pos_str}{ANSI.RESET}"
        print(console_log)
        
        queue_db_write(("LEDGER", iso_time, "SIGHT", icao, cached_callsign, cached_airline, cached_lat, cached_lon))
        queue_db_write(("REGISTRY_UPDATE", icao, cached_callsign, cached_airline, cached_lat, cached_lon, count))
    else:
        historical_state[icao] = {"total_spots": 1, "latest_callsign": "----", "airline": "----", "last_lat": "----", "last_lon": "----"}
        event_pad = "[AQUISITION]".ljust(13)
        count_pad = "#1".ljust(6)
        cs_pad = "----".ljust(8)
        pos_str = "[POS: ----]"
        
        plain_log = f"{event_pad} {count_pad} {icao}  {cs_pad}  ---- {pos_str}"
        console_log = f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.GREEN}{event_pad}{ANSI.RESET} {ANSI.DIM}{count_pad}{ANSI.RESET} {ANSI.YELLOW}{icao}{ANSI.RESET}  {ANSI.CYAN}{cs_pad}{ANSI.RESET}  {ANSI.DIM}---- {pos_str}{ANSI.RESET}"
        print(console_log)
        
        queue_db_write(("LEDGER", iso_time, "AQUISITION", icao, "----", "----", "----", "----"))
        queue_db_write(("REGISTRY_INSERT", icao, "----", "----", "----", "----", 1))
            
    formatted_log = f"> <span class=\"ts-badge\">[{ui_time}]</span> <span style=\"color:#39ff14;\">{plain_log}</span>"
    update_aircraft(icao, "latest_sys_log", {"hash": f"gate_{icao}_{now}", "text": formatted_log})


def run_reaper_loop():
    while True:
        time.sleep(5)
        now = time.time()
        to_log_comm_d = []
        
        with state_lock:
            to_delete = []
            for icao, data in aircraft_state.items():
                if now - data["last_seen"] > 60:
                    if not data.get("farewell_sent"):
                        ui_time = get_ui_time()
                        iso_time = get_iso_time() 
                        
                        true_exit_iso = datetime.datetime.fromtimestamp(data["last_seen"]).isoformat(timespec='milliseconds')
                        
                        event_pad = "[FAREWELL]".ljust(13)
                        count_pad = "      " 
                        cs_val = data.get('callsign', '----')
                        al_val = data.get('airline', '----')
                        lat_val = data.get('lat', '----')
                        lon_val = data.get('lon', '----')
                        cs_pad = cs_val.ljust(8)
                        
                        pos_str = f"[EXIT POS: {lat_val}, {lon_val}]" if lat_val != "----" else "[EXIT POS: ----]"
                        
                        plain_log = f"{event_pad} {count_pad} {icao}  {cs_pad}  {al_val} {pos_str}"
                        console_log = f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.RED}{event_pad}{ANSI.RESET} {ANSI.DIM}{count_pad}{ANSI.RESET} {ANSI.YELLOW}{icao}{ANSI.RESET}  {ANSI.CYAN}{cs_pad}{ANSI.RESET}  {ANSI.CYAN}{al_val}{ANSI.RESET} {ANSI.DIM}{pos_str}{ANSI.RESET}"
                        print(console_log)
                        
                        queue_db_write(("LEDGER", true_exit_iso, "FAREWELL", icao, cs_val, al_val, lat_val, lon_val))
                        
                        formatted_log = f"> <span class=\"ts-badge\">[{ui_time}]</span> <span style=\"color:#f87171;\">{plain_log}</span>"
                        data["latest_sys_log"] = {"hash": f"sys_exit_{icao}_{now}", "text": formatted_log}
                        data["farewell_sent"] = True
                        data["last_seen"] = now - 56 
                    else:
                        to_delete.append(icao)
            
            for icao in to_delete:
                final_callsign = aircraft_state[icao].get("callsign", "----")
                final_airline = aircraft_state[icao].get("airline", "----")
                final_lat = aircraft_state[icao].get("lat", "----")
                final_lon = aircraft_state[icao].get("lon", "----")
                
                if icao in historical_state:
                    if final_callsign != "----":
                        historical_state[icao]["latest_callsign"] = final_callsign
                        historical_state[icao]["airline"] = final_airline
                    if final_lat != "----":
                        historical_state[icao]["last_lat"] = final_lat
                        historical_state[icao]["last_lon"] = final_lon
                        
                    queue_db_write(("REGISTRY_UPDATE", icao, 
                                    historical_state[icao]["latest_callsign"], 
                                    historical_state[icao]["airline"], 
                                    historical_state[icao]["last_lat"], 
                                    historical_state[icao]["last_lon"], 
                                    historical_state[icao]["total_spots"]))
                                   
                del aircraft_state[icao]
                if icao in fms_intent_cache: del fms_intent_cache[icao]
                
            for d_icao, d_data in list(comm_d_buffer.items()):
                if now - d_data["timestamp"] > 2.0:
                    to_log_comm_d.append((d_icao, d_data["segments"]))
                    del comm_d_buffer[d_icao]

        for d_icao, segments in to_log_comm_d:
            sorted_seqs = sorted(segments.keys())
            stitched = "".join([segments[seq] for seq in sorted_seqs])
            try:
                with open("comm_d_intercepts.log", "a") as logfile:
                    logfile.write(f"[{get_iso_time()}] ICAO: {d_icao} | Segments: {len(sorted_seqs)} | Raw: {stitched}\n")
            except Exception: pass

def calculate_wind(gs, track, tas, heading):
    try:
        rad_track = math.radians(float(track))
        rad_heading = math.radians(float(heading))
        gx = float(gs) * math.sin(rad_track)
        gy = float(gs) * math.cos(rad_track)
        ax = float(tas) * math.sin(rad_heading)
        ay = float(tas) * math.cos(rad_heading)
        wx = gx - ax
        wy = gy - ay
        wind_speed = math.sqrt(wx**2 + wy**2)
        wind_dir = (math.degrees(math.atan2(-wx, -wy))) % 360
        return f"{int(wind_speed)}kt@{int(wind_dir)}°"
    except Exception:
        return "----"

def refresh_motion_derivatives(icao):
    with state_lock:
        snapshot = aircraft_state.get(icao, {}).copy()

    required = [snapshot.get("speed"), snapshot.get("track"), snapshot.get("tas"), snapshot.get("heading")]
    if all(value not in [None, "----"] for value in required):
        update_aircraft(icao, "wind", calculate_wind(snapshot["speed"], snapshot["track"], snapshot["tas"], snapshot["heading"]))

def update_aircraft(icao, key, value):
    with state_lock:
        now = time.time()
        
        if icao not in aircraft_state:
            aircraft_state[icao] = {
                "icao": icao, "callsign": "----", "airline": "----", "alt": "----", "speed": "----", 
                "tas": "----", "ias": "----", "mach": "----", "vert_rate": "----",
                "heading": "----", "track": "----", "track_rate": "----", "roll": "----",
                "target_alt": "----", "baro": "----", "squawk": "----", "tcas_ra": "CLEAN",
                "air_ground": "----",
                "ident_time": 0, "wind": "----", "sat": "----", "discretes": "HAND", "hazard": "----",       
                "gnss_qual": "----",
                "capability_summary": "----", "supported_bds": [], "last_bds_hit": "----",
                "lat": "----", "lon": "----",
                # Extended integrity / accuracy (BDS 6,2 / TC29)
                "selected_heading": "----", "nac_p": "----", "sil": "----", "nic_baro": "----",
                "selected_alt_source": "----",
                "autopilot_mode": "----", "vnav_mode": "----", "alt_hold_mode": "----",
                "approach_mode": "----", "lnav_mode": "----", "tcas_operational": "----",
                # Extended altitude (BDS 4,5)
                "radio_height": "----",
                # Extended meteorology (BDS 4,4)
                "humidity": "----", "meteo_source": "----",
                # Extended kinematics — inertial VR reported separately from baro VR (BDS 6,0)
                "inertial_vr": "----",
                # Deep fields (expert opt-in)
                "vert_rate_baro": "----", "vert_rate_inertial": "----",
                "alt_mcp": "----", "alt_fms": "----",
                "wind_speed": "----", "wind_direction": "----",
                "static_pressure": "----", "turbulence_level": "----",
                "wind_shear_level": "----", "microburst_level": "----", "icing_level": "----", "wake_vortex_level": "----",
                "threat_icao": "----", "threat_range_nm": "----", "threat_bearing_deg": "----",
                "intent_next_wp": "----", "intent_wp_lat": "----", "intent_wp_lon": "----", "intent_wp_cross_alt": "----",
                "intent_bearing": "----", "intent_time_to_go": "----", "intent_dist_to_go": "----",
                "vhf1_freq_mhz": "----", "vhf2_freq_mhz": "----", "vhf3_freq_mhz": "----",
                "vhf1_audio": "----", "vhf2_audio": "----", "vhf3_audio": "----", "vhf_guard_audio": "----",
                "air_vector_heading": "----", "air_vector_ias": "----", "air_vector_mach": "----", "air_vector_tas": "----", "air_vector_vr": "----",
                "qsp_mcp_alt_change": "----", "qsp_next_wp_change": "----", "qsp_fms_vmode_change": "----",
                "qsp_vhf_change": "----", "qsp_meteo_change": "----", "qsp_fms_alt_change": "----", "qsp_baro_change": "----",
                "msg_count": 0, "data_age_heading": "----", "data_age_position": "----",
                "rssi_dbfs": "----",
                # Display heading arbitration internals
                "_display_heading": None, "_display_heading_time": 0, "_display_heading_source": "none",
                "_track_update_time": 0, "_heading_update_time": 0, "_selected_heading_update_time": 0,
                "_hazard_bds44": "----", "_hazard_bds45": "----",
                "_lat_update_time": 0,
                # System timing
                "first_seen": datetime.datetime.now().strftime('%H:%M:%S'),
                "latest_intent": {}, "latest_db_log": {}, "latest_sys_log": {}, "last_msg_time": 0, 
                "last_seen": now, "first_seen_time": now
            }

        previous_state = None
        current_state = None
        if key in {"tcas_ra", "hazard", "squawk"}:
            previous_state = {
                "tcas_ra": aircraft_state[icao].get("tcas_ra"),
                "hazard": aircraft_state[icao].get("hazard"),
                "squawk": aircraft_state[icao].get("squawk"),
            }

        previous_value = aircraft_state[icao].get(key)
        previous_airline = aircraft_state[icao].get("airline")
        
        if key == "lat":
            old_lat = previous_value
            if old_lat == "----" and value != "----":
                ui_time = get_ui_time()
                iso_time = get_iso_time()
                event_label = "[POS LOCK]".ljust(13)
                cs_log = aircraft_state[icao].get("callsign", "----")
                log_text = f"> <span class=\"ts-badge\">[{ui_time}]</span> POS LOCK: <span class=\"icao-badge\">{icao}</span> acquired spatial coordinates."
                console_log = f"{ANSI.DIM}[{iso_time}]{ANSI.RESET} {ANSI.MAGENTA}{event_label}{ANSI.RESET} {' '*6} {ANSI.YELLOW}{icao}{ANSI.RESET}  {ANSI.CYAN}{cs_log.ljust(8)}{ANSI.RESET}  {ANSI.MAGENTA}Coordinates Acquired{ANSI.RESET}"
                print(console_log)
                aircraft_state[icao]["latest_sys_log"] = {"hash": f"cpr_{icao}_{now}", "text": log_text}

        if key == "callsign" and value != "----":
            aircraft_state[icao]["airline"] = resolve_airline(value)

        aircraft_state[icao][key] = value
        aircraft_state[icao]["last_seen"] = now
        
        # Track update timestamps for heading arbitration
        if key in TRAIL_TELEMETRY_FIELDS or key == "selected_heading":
            aircraft_state[icao][f"_{key}_update_time"] = now
        if key == "lat":
            aircraft_state[icao]["_lat_update_time"] = now

        if previous_value != value:
            queue_telemetry_delta(now, icao, key, value)
        if key == "callsign":
            current_airline = aircraft_state[icao].get("airline")
            if previous_airline != current_airline:
                queue_telemetry_delta(now, icao, "airline", current_airline)
        
        # Increment message counter
        if key == "last_seen":
            aircraft_state[icao]["msg_count"] = aircraft_state[icao].get("msg_count", 0) + 1
        
        # Compute data ages for instrumentation
        hdg_t = aircraft_state[icao].get("_heading_update_time", 0)
        trk_t = aircraft_state[icao].get("_track_update_time", 0)
        best_hdg_t = max(hdg_t, trk_t)
        if best_hdg_t > 0:
            aircraft_state[icao]["data_age_heading"] = round(now - best_hdg_t, 1)
        lat_t = aircraft_state[icao].get("_lat_update_time", 0)
        if lat_t > 0:
            aircraft_state[icao]["data_age_position"] = round(now - lat_t, 1)
        
        p = aircraft_state[icao]
        if key == "last_seen":
            p["last_msg_time"] = now

        if previous_state is not None:
            current_state = {
                "tcas_ra": aircraft_state[icao].get("tcas_ra"),
                "hazard": aircraft_state[icao].get("hazard"),
                "squawk": aircraft_state[icao].get("squawk"),
            }

    if previous_state is not None and current_state is not None and previous_state != current_state:
        for sound_id in collect_aircraft_transition_sound_ids(previous_state, current_state):
            trigger_sound(sound_id)


def process_frame(frame):
    if len(frame) < 8: return 
    frame_type = frame[0]
    rssi_byte = frame[7] if len(frame) > 7 else 0
    payload = binascii.hexlify(frame[8:]).decode('ascii').upper()
    
    if frame_type == 0x33:
        try:
            decoded = pipeline.decode(payload, timestamp=time.time())
            if decoded and "icao" in decoded:
                icao = decoded["icao"].upper()
                handle_entry_gate(icao)
                update_aircraft(icao, "last_seen", time.time())
                if 0 < rssi_byte <= 255:
                    try:
                        update_aircraft(icao, "rssi_dbfs", round(20.0 * math.log10(rssi_byte / 255.0), 1))
                    except Exception:
                        pass

                with state_lock:
                    known_state = aircraft_state.get(icao, {}).copy()
                
                callsign = decoded.get("callsign") or decoded.get("cs")
                if callsign is not None: update_aircraft(icao, "callsign", str(callsign).strip())
                alt = next((decoded[key] for key in ("altitude", "alt") if decoded.get(key) is not None), None)
                if alt is not None: update_aircraft(icao, "alt", alt)
                if alt == "GROUND":
                    update_aircraft(icao, "air_ground", "GROUND")
                elif decoded.get("on_ground") is True or decoded.get("onground") is True:
                    update_aircraft(icao, "air_ground", "GROUND")
                elif decoded.get("on_ground") is False or decoded.get("onground") is False:
                    update_aircraft(icao, "air_ground", "AIR")
                if decoded.get("squawk") is not None: update_aircraft(icao, "squawk", decoded["squawk"])
                speed = next((decoded[key] for key in ("groundspeed", "gs") if decoded.get(key) is not None), None)
                if speed is not None: update_aircraft(icao, "speed", speed)
                tas = next((decoded[key] for key in ("true_airspeed", "tas") if decoded.get(key) is not None), None)
                if tas is not None: update_aircraft(icao, "tas", tas)
                track = next((decoded[key] for key in ("track", "true_track", "trk") if decoded.get(key) is not None), None)
                if track is not None: update_aircraft(icao, "track", round(float(track), 2))
                heading = next((decoded[key] for key in ("magnetic_heading", "heading", "hdg") if decoded.get(key) is not None), None)
                if heading is not None: update_aircraft(icao, "heading", round(float(heading), 2))
                if decoded.get("roll") is not None: update_aircraft(icao, "roll", round(float(decoded["roll"]), 2))
                
                if decoded.get("selected_altitude_mcp") is not None: 
                    update_aircraft(icao, "target_alt", f"MCP:{decoded.get('selected_altitude_mcp')}ft")
                
                baro = decoded.get("baro_pressure_setting") or decoded.get("baro") or decoded.get("qnh")
                if baro is not None: update_aircraft(icao, "baro", f"{baro} hPa")
                if decoded.get("tcas_ra") is not None: update_aircraft(icao, "tcas_ra", "RA ALERT" if decoded["tcas_ra"] else "CLEAN")

                try: df_int = int(payload[:2], 16) >> 3
                except Exception: df_int = 0

                mb_hex = payload[8:22]
                try: mb_bin = bin(int(mb_hex, 16))[2:].zfill(56)
                except Exception: mb_bin = "0" * 56
                
                tc = 0
                if df_int == 17 or df_int == 18:
                    try: tc = int(mb_bin[0:5], 2)
                    except Exception: pass

                try:
                    if 1 <= tc <= 4:
                        tactical_cs = decode_baudot_string(mb_bin)
                        if tactical_cs: update_aircraft(icao, "callsign", tactical_cs)
                        
                    elif 5 <= tc <= 8:
                        update_aircraft(icao, "air_ground", "GROUND")

                    elif 9 <= tc <= 18 or 20 <= tc <= 22:
                        update_aircraft(icao, "air_ground", "AIR")
                        try:
                            is_odd = mb_bin[21] == "1"
                            pos = decode_global_cpr_position(icao, mb_bin, is_odd)
                            if pos:
                                update_aircraft(icao, "lat", pos[0])
                                update_aircraft(icao, "lon", pos[1])
                        except Exception: pass

                    elif tc == 29:
                        try:
                            tc29_data = decode_bds62_payload(int(mb_hex, 16))

                            if tc29_data.get("selected_altitude") is not None:
                                source = tc29_data.get("selected_altitude_source", "N/A")
                                update_aircraft(icao, "target_alt", f"{source}:{int(tc29_data['selected_altitude'])}ft")
                                update_aircraft(icao, "selected_alt_source", source)
                            if tc29_data.get("baro_pressure_setting") is not None:
                                update_aircraft(icao, "baro", f"{round(float(tc29_data['baro_pressure_setting']), 1)} hPa")

                            mode_summary = summarise_target_state_modes(tc29_data)
                            if mode_summary != "----":
                                update_aircraft(icao, "discretes", mode_summary)

                            quality_summary = summarise_target_state_quality(tc29_data)
                            if quality_summary != "----":
                                update_aircraft(icao, "gnss_qual", quality_summary)

                            # Expose integrity fields individually as opt-in columns
                            if tc29_data.get("selected_heading") is not None:
                                update_aircraft(icao, "selected_heading", round(float(tc29_data["selected_heading"]), 1))
                            if tc29_data.get("nac_p") is not None:
                                update_aircraft(icao, "nac_p", int(tc29_data["nac_p"]))
                            if tc29_data.get("sil") is not None:
                                update_aircraft(icao, "sil", int(tc29_data["sil"]))
                            if tc29_data.get("nic_baro") is not None:
                                update_aircraft(icao, "nic_baro", int(tc29_data["nic_baro"]))
                            if tc29_data.get("autopilot") is not None:
                                update_aircraft(icao, "autopilot_mode", "ON" if tc29_data["autopilot"] else "OFF")
                            if tc29_data.get("vnav_mode") is not None:
                                update_aircraft(icao, "vnav_mode", "ON" if tc29_data["vnav_mode"] else "OFF")
                            if tc29_data.get("altitude_hold_mode") is not None:
                                update_aircraft(icao, "alt_hold_mode", "ON" if tc29_data["altitude_hold_mode"] else "OFF")
                            if tc29_data.get("approach_mode") is not None:
                                update_aircraft(icao, "approach_mode", "ON" if tc29_data["approach_mode"] else "OFF")
                            if tc29_data.get("lnav_mode") is not None:
                                update_aircraft(icao, "lnav_mode", "ON" if tc29_data["lnav_mode"] else "OFF")
                            if tc29_data.get("tcas_operational") is not None:
                                update_aircraft(icao, "tcas_operational", "ON" if tc29_data["tcas_operational"] else "OFF")

                            target_hash, target_log = build_target_state_log(icao, tc29_data)
                            if target_hash and target_log:
                                update_aircraft(icao, "latest_sys_log", {"hash": target_hash, "text": target_log})
                        except Exception:
                            pass
                        
                except Exception: pass

                bds_type, bds_data = infer_comm_b_type(payload, known_state)

                if bds_type != "UNKNOWN":
                    update_aircraft(icao, "last_bds_hit", bds_type)

                if bds_type == "BDS17":
                    try:
                        with state_lock:
                            previous_caps = list(aircraft_state.get(icao, {}).get("supported_bds", []))

                        supported_bds = bds_data.get("supported_bds", [])
                        capability_summary = summarise_capabilities(supported_bds)
                        update_aircraft(icao, "supported_bds", supported_bds)
                        update_aircraft(icao, "capability_summary", capability_summary)

                        if previous_caps != supported_bds:
                            ui_time = get_ui_time()
                            caps_text = ", ".join(supported_bds) if supported_bds else "none"
                            formatted_log = (
                                f"> <span class=\"ts-badge\">[{ui_time}]</span> "
                                f"GICB CAPS: <span class=\"icao-badge\">{icao}</span> supports "
                                f"<span class=\"bds-badge\">{caps_text}</span>"
                            )
                            update_aircraft(icao, "latest_sys_log", {"hash": f"cap_{icao}_{mb_hex}", "text": formatted_log})
                    except Exception:
                        pass

                elif bds_type == "BDS40":
                    try:
                        target_str = []
                        if bds_data.get("selected_altitude_mcp") is not None:
                            target_str.append(f"MCP:{int(bds_data['selected_altitude_mcp'])}")
                            update_aircraft(icao, "alt_mcp", int(bds_data["selected_altitude_mcp"]))
                        if bds_data.get("selected_altitude_fms") is not None:
                            target_str.append(f"FMS:{int(bds_data['selected_altitude_fms'])}")
                            update_aircraft(icao, "alt_fms", int(bds_data["selected_altitude_fms"]))
                        if target_str: update_aircraft(icao, "target_alt", " ".join(target_str))
                        if bds_data.get("baro_pressure_setting") is not None:
                            update_aircraft(icao, "baro", f"{round(float(bds_data['baro_pressure_setting']), 1)} hPa")
                        if bds_data.get("mcp_fcu_mode_active"):
                            update_aircraft(icao, "autopilot_mode", "MCP/FCU")
                            if bds_data.get("vnav_mode") is not None:
                                update_aircraft(icao, "vnav_mode", "ON" if bds_data["vnav_mode"] else "OFF")
                            if bds_data.get("altitude_hold_mode") is not None:
                                update_aircraft(icao, "alt_hold_mode", "ON" if bds_data["altitude_hold_mode"] else "OFF")
                            if bds_data.get("approach_mode") is not None:
                                update_aircraft(icao, "approach_mode", "ON" if bds_data["approach_mode"] else "OFF")
                        if bds_data.get("target_altitude_source") is not None:
                            update_aircraft(icao, "selected_alt_source", bds_data["target_altitude_source"])
                    except Exception: pass

                elif bds_type == "BDS50":
                    try:
                        if bds_data.get("roll") is not None:
                            update_aircraft(icao, "roll", round(float(bds_data["roll"]), 2))
                        if bds_data.get("true_track") is not None:
                            update_aircraft(icao, "track", round(float(bds_data["true_track"]), 2))
                        if bds_data.get("groundspeed") is not None:
                            update_aircraft(icao, "speed", int(bds_data["groundspeed"]))
                        if bds_data.get("track_rate") is not None:
                            update_aircraft(icao, "track_rate", round(float(bds_data["track_rate"]), 2))
                        if bds_data.get("true_airspeed") is not None:
                            update_aircraft(icao, "tas", int(bds_data["true_airspeed"]))
                        refresh_motion_derivatives(icao)
                    except Exception:
                        pass

                elif bds_type == "BDS60":
                    try:
                        if bds_data.get("magnetic_heading") is not None:
                            update_aircraft(icao, "heading", round(float(bds_data["magnetic_heading"]), 2))
                        if bds_data.get("indicated_airspeed") is not None:
                            update_aircraft(icao, "ias", int(bds_data["indicated_airspeed"]))
                        if bds_data.get("mach") is not None:
                            update_aircraft(icao, "mach", round(float(bds_data["mach"]), 3))

                        if bds_data.get("baro_vertical_rate") is not None:
                            update_aircraft(icao, "vert_rate", int(bds_data["baro_vertical_rate"]))
                            update_aircraft(icao, "vert_rate_baro", int(bds_data["baro_vertical_rate"]))
                        elif bds_data.get("inertial_vertical_rate") is not None:
                            update_aircraft(icao, "vert_rate", int(bds_data["inertial_vertical_rate"]))
                        # Always expose inertial VR if present (opt-in column, separate from baro VR)
                        if bds_data.get("inertial_vertical_rate") is not None:
                            update_aircraft(icao, "inertial_vr", int(bds_data["inertial_vertical_rate"]))
                            update_aircraft(icao, "vert_rate_inertial", int(bds_data["inertial_vertical_rate"]))

                        refresh_motion_derivatives(icao)
                    except Exception:
                        pass

                elif bds_type == "BDS30":
                    try:
                        ra_summary = summarise_tcas_ra(bds_data)
                        update_aircraft(icao, "tcas_ra", ra_summary)
                        if bds_data.get("threat_icao"):
                            update_aircraft(icao, "threat_icao", bds_data.get("threat_icao"))
                        if bds_data.get("threat_range_nm") is not None:
                            update_aircraft(icao, "threat_range_nm", round(float(bds_data["threat_range_nm"]), 1))
                        if bds_data.get("threat_bearing_deg") is not None:
                            update_aircraft(icao, "threat_bearing_deg", int(bds_data["threat_bearing_deg"]))

                        ra_hash, ra_log = build_tcas_ra_log(icao, bds_data)
                        if ra_hash and ra_log:
                            update_aircraft(icao, "latest_sys_log", {"hash": ra_hash, "text": ra_log})
                    except Exception:
                        pass

                elif bds_type == "BDS44":
                    try:
                        if bds_data.get("figure_of_merit") is not None:
                            update_aircraft(icao, "meteo_source", bds44_fom_label(int(bds_data["figure_of_merit"])))
                        if bds_data.get("wind_speed") is not None and bds_data.get("wind_direction") is not None:
                            wind_str = f"{int(bds_data['wind_speed'])}kt@{int(round(float(bds_data['wind_direction']))) % 360}°"
                            update_aircraft(icao, "wind", wind_str)
                            update_aircraft(icao, "wind_speed", int(bds_data["wind_speed"]))
                            update_aircraft(icao, "wind_direction", int(round(float(bds_data["wind_direction"]))) % 360)
                        if bds_data.get("static_air_temperature") is not None:
                            update_aircraft(icao, "sat", format_temperature(bds_data["static_air_temperature"]))
                        if bds_data.get("static_pressure") is not None:
                            update_aircraft(icao, "baro", f"{int(bds_data['static_pressure'])} hPa")
                            update_aircraft(icao, "static_pressure", int(bds_data["static_pressure"]))
                        if bds_data.get("humidity") is not None:
                            update_aircraft(icao, "humidity", round(float(bds_data["humidity"]), 1))

                        if bds_data.get("turbulence") is not None:
                            turb_label = turbulence_label(bds_data.get("turbulence"))
                            set_aircraft_hazard_source(icao, "_hazard_bds44", turb_label if turb_label != "TURB NIL" else "----")
                            update_aircraft(icao, "turbulence_level", int(bds_data["turbulence"]))
                    except Exception:
                        pass

                elif bds_type == "BDS45":
                    try:
                        if bds_data.get("static_air_temperature") is not None:
                            update_aircraft(icao, "sat", format_temperature(bds_data["static_air_temperature"]))
                        if bds_data.get("static_pressure") is not None:
                            update_aircraft(icao, "baro", f"{int(bds_data['static_pressure'])} hPa")
                        if bds_data.get("radio_height") is not None:
                            update_aircraft(icao, "radio_height", int(bds_data["radio_height"]))

                        if any(
                            bds_data.get(field_name) is not None
                            for field_name in ("turbulence", "wind_shear", "microburst", "icing", "wake_vortex")
                        ):
                            set_aircraft_hazard_source(icao, "_hazard_bds45", build_hazard_summary(bds_data))
                        if bds_data.get("wind_shear") is not None:
                            update_aircraft(icao, "wind_shear_level", int(bds_data["wind_shear"]))
                        if bds_data.get("microburst") is not None:
                            update_aircraft(icao, "microburst_level", int(bds_data["microburst"]))
                        if bds_data.get("icing") is not None:
                            update_aircraft(icao, "icing_level", int(bds_data["icing"]))
                        if bds_data.get("wake_vortex") is not None:
                            update_aircraft(icao, "wake_vortex_level", int(bds_data["wake_vortex"]))
                    except Exception:
                        pass

                elif bds_type == "BDS41":
                    try:
                        if bds_data.get("next_waypoint"):
                            update_aircraft(icao, "intent_next_wp", bds_data["next_waypoint"])
                        if icao not in fms_intent_cache:
                            fms_intent_cache[icao] = {}
                        if fms_intent_cache[icao].get(bds_type) != mb_hex:
                            fms_intent_cache[icao][bds_type] = mb_hex
                            update_aircraft(icao, "latest_intent", {
                                "time": get_ui_time(),
                                "icao": icao,
                                "bds": bds_type,
                                "hex": mb_hex,
                                "next_waypoint": bds_data.get("next_waypoint", "----")
                            })
                    except Exception:
                        pass

                elif bds_type == "BDS42":
                    try:
                        if bds_data.get("next_waypoint_lat") is not None:
                            update_aircraft(icao, "intent_wp_lat", round(float(bds_data["next_waypoint_lat"]), 5))
                        if bds_data.get("next_waypoint_lon") is not None:
                            update_aircraft(icao, "intent_wp_lon", round(float(bds_data["next_waypoint_lon"]), 5))
                        if bds_data.get("next_waypoint_crossing_alt") is not None:
                            update_aircraft(icao, "intent_wp_cross_alt", int(bds_data["next_waypoint_crossing_alt"]))
                        if icao not in fms_intent_cache:
                            fms_intent_cache[icao] = {}
                        if fms_intent_cache[icao].get(bds_type) != mb_hex:
                            fms_intent_cache[icao][bds_type] = mb_hex
                            update_aircraft(icao, "latest_intent", {
                                "time": get_ui_time(),
                                "icao": icao,
                                "bds": bds_type,
                                "hex": mb_hex,
                                "lat": round(float(bds_data["next_waypoint_lat"]), 5) if bds_data.get("next_waypoint_lat") is not None else "----",
                                "lon": round(float(bds_data["next_waypoint_lon"]), 5) if bds_data.get("next_waypoint_lon") is not None else "----",
                                "crossing_alt_ft": int(bds_data["next_waypoint_crossing_alt"]) if bds_data.get("next_waypoint_crossing_alt") is not None else "----",
                            })
                    except Exception:
                        pass

                elif bds_type == "BDS43":
                    try:
                        if bds_data.get("next_waypoint_bearing") is not None:
                            update_aircraft(icao, "intent_bearing", round(float(bds_data["next_waypoint_bearing"]), 2))
                        if bds_data.get("next_waypoint_time_to_go_min") is not None:
                            update_aircraft(icao, "intent_time_to_go", round(float(bds_data["next_waypoint_time_to_go_min"]), 1))
                        if bds_data.get("next_waypoint_distance_to_go_nm") is not None:
                            update_aircraft(icao, "intent_dist_to_go", round(float(bds_data["next_waypoint_distance_to_go_nm"]), 1))
                        if icao not in fms_intent_cache:
                            fms_intent_cache[icao] = {}
                        if fms_intent_cache[icao].get(bds_type) != mb_hex:
                            fms_intent_cache[icao][bds_type] = mb_hex
                            update_aircraft(icao, "latest_intent", {
                                "time": get_ui_time(),
                                "icao": icao,
                                "bds": bds_type,
                                "hex": mb_hex,
                                "bearing": round(float(bds_data["next_waypoint_bearing"]), 2) if bds_data.get("next_waypoint_bearing") is not None else "----",
                                "time_to_go_min": round(float(bds_data["next_waypoint_time_to_go_min"]), 1) if bds_data.get("next_waypoint_time_to_go_min") is not None else "----",
                                "distance_to_go_nm": round(float(bds_data["next_waypoint_distance_to_go_nm"]), 1) if bds_data.get("next_waypoint_distance_to_go_nm") is not None else "----",
                            })
                    except Exception:
                        pass

                elif bds_type == "BDS48":
                    try:
                        if bds_data.get("vhf1_mhz") is not None:
                            update_aircraft(icao, "vhf1_freq_mhz", round(float(bds_data["vhf1_mhz"]), 3))
                        if bds_data.get("vhf2_mhz") is not None:
                            update_aircraft(icao, "vhf2_freq_mhz", round(float(bds_data["vhf2_mhz"]), 3))
                        if bds_data.get("vhf3_mhz") is not None:
                            update_aircraft(icao, "vhf3_freq_mhz", round(float(bds_data["vhf3_mhz"]), 3))
                        if bds_data.get("vhf1_audio"):
                            update_aircraft(icao, "vhf1_audio", bds_data["vhf1_audio"])
                        if bds_data.get("vhf2_audio"):
                            update_aircraft(icao, "vhf2_audio", bds_data["vhf2_audio"])
                        if bds_data.get("vhf3_audio"):
                            update_aircraft(icao, "vhf3_audio", bds_data["vhf3_audio"])
                        if bds_data.get("vhf_guard_audio"):
                            update_aircraft(icao, "vhf_guard_audio", bds_data["vhf_guard_audio"])
                    except Exception:
                        pass

                elif bds_type == "BDS53":
                    try:
                        if bds_data.get("air_vector_heading") is not None:
                            update_aircraft(icao, "air_vector_heading", round(float(bds_data["air_vector_heading"]), 2))
                        if bds_data.get("air_vector_ias") is not None:
                            update_aircraft(icao, "air_vector_ias", int(bds_data["air_vector_ias"]))
                        if bds_data.get("air_vector_mach") is not None:
                            update_aircraft(icao, "air_vector_mach", round(float(bds_data["air_vector_mach"]), 3))
                        if bds_data.get("air_vector_tas") is not None:
                            update_aircraft(icao, "air_vector_tas", round(float(bds_data["air_vector_tas"]), 1))
                        if bds_data.get("air_vector_vertical_rate") is not None:
                            update_aircraft(icao, "air_vector_vr", int(bds_data["air_vector_vertical_rate"]))
                    except Exception:
                        pass

                elif bds_type == "BDS5F":
                    try:
                        update_aircraft(icao, "qsp_mcp_alt_change", int(bds_data.get("qsp_mcp_alt_change", 0)))
                        update_aircraft(icao, "qsp_next_wp_change", int(bds_data.get("qsp_next_waypoint_change", 0)))
                        update_aircraft(icao, "qsp_fms_vmode_change", int(bds_data.get("qsp_fms_vertical_mode_change", 0)))
                        update_aircraft(icao, "qsp_vhf_change", int(bds_data.get("qsp_vhf_channel_change", 0)))
                        update_aircraft(icao, "qsp_meteo_change", int(bds_data.get("qsp_meteo_hazard_change", 0)))
                        update_aircraft(icao, "qsp_fms_alt_change", int(bds_data.get("qsp_fms_alt_change", 0)))
                        update_aircraft(icao, "qsp_baro_change", int(bds_data.get("qsp_baro_change", 0)))
                    except Exception: pass

        except Exception: pass

def record_adsb_frame_status(label, frame):
    if len(frame) >= 22 and frame[0] == 0x33 and frame[8] >> 3 in (17, 18):
        with rx_status_lock:
            receiver_status[label]["last_adsb_frame_time"] = time.time()


def beast_reader_thread(label):
    """Beast-raw serial reader for a single receiver (label = 'A' or 'B').

    In single-receiver modes (A-RX or B-RX) this is the only active reader and
    calls process_frame() directly — identical to the previous serial_reader_thread().
    In DUAL mode both readers run simultaneously; frames pass through
    dedup_check_and_record() before processing to suppress cross-receiver duplicates.
    The thread checks receiver_stop_events[label] each iteration and exits cleanly
    when signalled, allowing restart_receiver() to swap in a fresh thread.
    """
    cfg = RECEIVER_A_CONFIG if label == "A" else RECEIVER_B_CONFIG
    stop_event = receiver_stop_events[label]

    while not stop_event.is_set():
        port = cfg.get("port", "COM5")
        baud = int(cfg.get("baud", 115200))
        with rx_status_lock:
            receiver_status[label]["port"] = port
        try:
            ser = serial.Serial(port, baud, timeout=0.1)
            module_name = ""
            module_id = ""
            try:
                module_name, module_id = probe_receiver_identity(ser)
            except Exception:
                pass
            with rx_status_lock:
                receiver_status[label]["connected"] = True
                receiver_status[label]["last_adsb_frame_time"] = 0
                if module_name:
                    receiver_status[label]["module_name"] = module_name
                if module_id:
                    receiver_status[label]["module_id"] = module_id
            print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.GREEN}[RX-{label}] Connected: {port} @ {baud} baud{ANSI.RESET}")
            in_frame = False
            frame_data = bytearray()
            escape_next = False
            while not stop_event.is_set():
                # Read all buffered bytes at once; if the buffer is empty, issue
                # a short blocking read for 1 byte.  Keeping an active read
                # pending at all times prevents the Linux USB autosuspend timer
                # from suspending the ttyACM device — the root cause of the
                # ADSBee data LED going nearly dark on Pi 5 when the previous
                # code did time.sleep() with no I/O in flight.
                # A second benefit: reading available bytes in bulk avoids the
                # repeated 1-byte blocking reads that added latency on Pi 5's
                # higher-overhead USB controller.
                active_mode = RX_MODE
                # ser has timeout=0.1, so the blocking read below stalls
                # at most 100 ms before the stop_event check fires again.
                n = ser.in_waiting
                data = ser.read(n if n > 0 else 1)
                if not data:
                    continue
                for b in data:
                    if escape_next:
                        escape_next = False
                        if b == 0x1A:
                            # Escaped 0x1A — literal data byte
                            if in_frame: frame_data.append(0x1A)
                        elif b in (0x32, 0x33, 0xEC):
                            # Frame-type marker: finalise previous frame, start new one
                            if in_frame and len(frame_data) >= 8:
                                raw_hex = binascii.hexlify(frame_data[8:]).decode('ascii').upper()
                                record_adsb_frame_status(label, frame_data)
                                # DUAL mode: deduplicate before processing
                                if active_mode == "DUAL":
                                    if dedup_check_and_record(raw_hex):
                                        with rx_status_lock:
                                            receiver_status[label]["last_frame_time"] = time.time()
                                        process_frame(frame_data)
                                else:
                                    # Single mode: pass through directly, no overhead
                                    with rx_status_lock:
                                        receiver_status[label]["last_frame_time"] = time.time()
                                    process_frame(frame_data)
                            in_frame = True
                            frame_data = bytearray()
                            frame_data.append(b)
                        # Unknown escape sequence — drop silently (matches original behaviour)
                    elif b == 0x1A:
                        escape_next = True
                    else:
                        if in_frame: frame_data.append(b)
            ser.close()
        except Exception as e:
            with rx_status_lock:
                receiver_status[label]["connected"] = False
            if not stop_event.is_set():
                print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}[RX-{label}] Serial drop ({port}): {e} — retrying in {RECONNECT_DELAY_S}s{ANSI.RESET}")
                stop_event.wait(RECONNECT_DELAY_S)

    with rx_status_lock:
        receiver_status[label]["connected"] = False
    print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.DIM}[RX-{label}] Reader stopped.{ANSI.RESET}")


def restart_receiver(label):
    """Signal the existing reader for label to stop, then start a fresh one."""
    receiver_stop_events[label].set()
    time.sleep(0.5)
    receiver_stop_events[label] = threading.Event()
    threading.Thread(target=beast_reader_thread, args=(label,), daemon=True).start()
    print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.CYAN}[RX-{label}] Restarted.{ANSI.RESET}")


def compute_display_heading(data, now):
    """Canonical heading arbitration: pick the best available heading source.
    
    Priority (highest first):
      1. track (true track from BDS 5,0 / DF17 velocity) — freshness < TRACK_FRESHNESS_S
      2. heading (magnetic heading from BDS 6,0) — freshness < HEADING_FRESHNESS_S
      3. selected_heading (autopilot target from BDS 6,2/TC29) — freshness < SEL_HDG_FRESHNESS_S
      4. hold-last-good: retain previous display_heading
    
    Hysteresis: reject jump > 45° in < HYSTERESIS_WINDOW_S unless supported by track_rate.
    """
    # --- Tuning constants ---
    SEL_HDG_FRESHNESS_S = 30.0
    HYSTERESIS_WINDOW_S = 2.0
    MAX_NORMAL_TURN_RATE = 6.0  # degrees/second (standard rate turn ~3°/s, allow 2x)
    HEADING_JITTER_MARGIN = 5.0  # degrees tolerance on top of rate-based limit

    prev_hdg = data.get("_display_heading")
    prev_time = data.get("_display_heading_time", 0)
    prev_source = data.get("_display_heading_source", "none")
    
    candidates = []
    
    # Candidate 1: true track (most common, derived from velocity vector)
    track_val = data.get("track")
    track_time = data.get("_track_update_time", 0)
    if track_val not in [None, "----"] and (now - track_time) < TRACK_FRESHNESS_S:
        candidates.append(("track", float(track_val), track_time))
    
    # Candidate 2: magnetic heading
    hdg_val = data.get("heading")
    hdg_time = data.get("_heading_update_time", 0)
    if hdg_val not in [None, "----"] and (now - hdg_time) < HEADING_FRESHNESS_S:
        candidates.append(("heading", float(hdg_val), hdg_time))
    
    # Candidate 3: selected heading (autopilot setpoint, lowest priority)
    sel_val = data.get("selected_heading")
    sel_time = data.get("_selected_heading_update_time", 0)
    if sel_val not in [None, "----"] and (now - sel_time) < SEL_HDG_FRESHNESS_S:
        candidates.append(("selected_heading", float(sel_val), sel_time))
    
    if not candidates:
        # Hold-last-good fallback
        return prev_hdg if prev_hdg is not None else "----"
    
    # Pick best candidate by priority order
    best_source, best_val, best_time = candidates[0]
    
    # Hysteresis check: reject large jumps unless track_rate supports it
    if prev_hdg is not None and prev_hdg != "----":
        dt = now - prev_time
        if dt > 0 and dt < HYSTERESIS_WINDOW_S:
            delta = abs((best_val - prev_hdg + 180) % 360 - 180)
            max_rate = MAX_NORMAL_TURN_RATE
            track_rate = data.get("track_rate")
            if track_rate not in [None, "----"]:
                max_rate = max(max_rate, abs(float(track_rate)) * 1.5)
            max_delta = max_rate * dt + HEADING_JITTER_MARGIN
            if delta > max_delta and delta > 45.0:
                # Reject this update, hold previous
                return prev_hdg
    
    # Accept new heading
    data["_display_heading"] = best_val
    data["_display_heading_time"] = now
    data["_display_heading_source"] = best_source
    return round(best_val, 2)


def is_valid_ui_request_id(request_id):
    return isinstance(request_id, str) and bool(UI_REQUEST_ID_RE.match(request_id))


def _ui_controller_report_locked():
    if not UI_MAP_REPORTS:
        return None
    return min(UI_MAP_REPORTS.values(), key=lambda report: report["seq"])


def _bump_ui_revision_locked():
    report = _ui_controller_report_locked()
    signature = None
    if report is not None:
        signature = (report["seq"], tuple(report["state"][k] for k in UI_STATE_KEYS), report["request_id"])
    if signature != UI_STATE["signature"]:
        UI_STATE["signature"] = signature
        UI_STATE["revision"] += 1


def record_ui_state(client_key, state, request_id=None, now=None):
    """Store a live-map toggle state report. Returns False for malformed reports."""
    if not isinstance(state, dict) or not all(isinstance(state.get(k), bool) for k in ("mapEnabled", "ifrEnabled", "vfrEnabled")):
        return False
    normalized_state = {
        "nightMode": False,
        "osdVisible": True,
        "activeSpan": None,
        "exportState": "idle",
        "exportProgress": None,
        **state,
    }
    if not all(isinstance(normalized_state.get(k), bool) for k in UI_STATE_BOOL_KEYS):
        return False
    if normalized_state.get("activeSpan") not in UI_SPAN_KEYS:
        return False
    if normalized_state.get("exportState") not in UI_EXPORT_STATES:
        return False
    progress = normalized_state.get("exportProgress")
    if progress is not None and (
        isinstance(progress, bool) or not isinstance(progress, (int, float))
        or not math.isfinite(progress) or not 0 <= progress <= 100
    ):
        return False
    if request_id is not None and not is_valid_ui_request_id(request_id):
        request_id = None
    now = time.time() if now is None else now
    with UI_STATE_LOCK:
        report = UI_MAP_REPORTS.get(client_key)
        if report is None:
            UI_STATE["seq"] += 1
            report = UI_MAP_REPORTS[client_key] = {"seq": UI_STATE["seq"]}
        report["state"] = {k: normalized_state.get(k) for k in UI_STATE_KEYS}
        report["request_id"] = request_id
        report["updated_at"] = now
        _bump_ui_revision_locked()
    return True


def forget_ui_state(client_key):
    with UI_STATE_LOCK:
        if UI_MAP_REPORTS.pop(client_key, None) is not None:
            _bump_ui_revision_locked()


def get_ui_state_snapshot(now=None):
    now = time.time() if now is None else now
    with UI_STATE_LOCK:
        report = _ui_controller_report_locked()
        snapshot = {
            "connectionState": "no_map",
            "mapEnabled": None,
            "ifrEnabled": None,
            "vfrEnabled": None,
            "activeSpan": None,
            "nightMode": False,
            "osdVisible": True,
            "exportState": "idle",
            "exportProgress": None,
            "lastRequestId": None,
            "stateAgeMs": None,
            "revision": UI_STATE["revision"],
            "mapClients": len(UI_MAP_REPORTS),
            "staleAfterMs": int(UI_STATE_STALE_SEC * 1000),
        }
        if report is not None:
            age = max(0.0, now - report["updated_at"])
            snapshot.update(report["state"])
            snapshot["lastRequestId"] = report["request_id"]
            snapshot["stateAgeMs"] = int(age * 1000)
            snapshot["connectionState"] = "stale" if age > UI_STATE_STALE_SEC else "connected"
    return snapshot


def get_night_config_snapshot():
    def clamp_brightness(key):
        try:
            value = float(RUNTIME_CONFIG.get(key, 0.4))
        except (TypeError, ValueError):
            value = 0.4
        return max(0.0, min(1.0, value)) if math.isfinite(value) else 0.4

    return {
        key: clamp_brightness(key)
        for key in ("brightness_map", "brightness_elements", "brightness_trails")
    }


async def broadcast_ui_command(command, request_id=None):
    message = {"type": "ui_command", "command": command}
    if request_id is not None:
        message["request_id"] = request_id
    payload = json.dumps(message)
    await asyncio.gather(
        *(client.send(payload) for client in tuple(WS_CLIENTS)),
        return_exceptions=True,
    )


async def broadcast_state(websocket):
    global ledger_count
    
    async def send_updates():
        last_waypoint_scoring_version = 0
        try:
            while True:
                emit_time = time.time()
                sync_waypoint_decay(emit_time)
                with state_lock:
                    now = time.time()
                    payload = []
                    for icao, data in aircraft_state.items():
                        plane = data.copy()
                        age = now - data["last_seen"]
                        if data.get("farewell_sent"):
                            plane["age"] = "<span class='empty-datum'>----</span><span style='display:none;'>"
                        else:
                            plane["age"] = int(age)
                            
                        coast_threshold = 5.0
                        plane["is_coasting"] = age > coast_threshold
                        plane["data_tag_inactive"] = age >= 10.0
                        plane["is_identing"] = (now - data["ident_time"]) < 18
                        
                        # Canonical display heading arbitration
                        plane["display_heading"] = compute_display_heading(data, now)
                        plane["display_heading_source"] = data.get("_display_heading_source", "none")
                        
                        # Latency instrumentation
                        plane["_latency"] = {
                            "state_age": round(age, 2),
                            "emit_time": round(emit_time, 3),
                            "last_update": round(data["last_seen"], 3),
                        }
                        
                        # Strip internal keys from emission
                        for k in list(plane.keys()):
                            if k.startswith("_") and k not in ["_latency"]:
                                del plane[k]
                        
                        payload.append(plane)
                
                with audit_config_lock:
                    _audit_cfg_snap = dict(audit_config_cache)
                with audit_alerts_lock:
                    _audit_alerts_snap = list(audit_active_alerts)
                _sound_events = get_recent_sound_events()
                _wpt_updates, _wpt_version = get_waypoint_scoring_updates_since(last_waypoint_scoring_version)
                last_waypoint_scoring_version = _wpt_version
                _wpt_metrics = snapshot_waypoint_scoring_metrics()
                out_data = {
                    "airframes": payload,
                    "map_data_revision": MAP_DATA_REVISION,
                    "meta": { "ledger_count": ledger_count, "waypoint_scoring_metrics": _wpt_metrics },
                    "audit_config": _audit_cfg_snap,
                    "audit_alerts": _audit_alerts_snap,
                    "sound_events": _sound_events,
                    "waypoint_scoring_updates": _wpt_updates,
                    "waypoint_scoring_version": _wpt_version,
                }
                out_json = json.dumps(out_data)
                payload_bytes = len(out_json.encode("utf-8"))
                with waypoint_scoring_metrics_lock:
                    waypoint_scoring_metrics["ws_payload_bytes_last"] = payload_bytes
                    waypoint_scoring_metrics["ws_payload_bytes_peak"] = max(
                        waypoint_scoring_metrics.get("ws_payload_bytes_peak", 0),
                        payload_bytes
                    )
                await websocket.send(out_json)
                await asyncio.sleep(1)
        except websockets.exceptions.ConnectionClosed: pass

    async def receive_updates():
        try:
            async for message in websocket:
                data = json.loads(message)
                if data.get("action") == "add_wpt":
                    wpt = data.get("waypoint")
                    if wpt:
                        declared_source = str(wpt.get("flight_rules") or wpt.get("source") or "").upper()
                        source = f"{declared_source.lower()}_waypoints" if declared_source in {"IFR", "VFR"} else "unclassified_waypoints"
                        feature = {
                            "type": "Feature",
                            "geometry": { "type": "Point", "coordinates": [wpt["LONG"], wpt["LAT"]] },
                            "properties": {
                                "name": wpt["Waypoint_Name"],
                                "icon": "WAYPOINT",
                                "flight_rules": declared_source if declared_source in {"IFR", "VFR"} else "UNCLASSIFIED",
                                "color": "rgba(56, 189, 248, 0.9)",
                            }
                        }
                        with MAP_DATA_LOCK:
                            _ensure_map_feature_ids({source: MAP_GEOJSON[source]})
                            MAP_GEOJSON[source]["features"].append(feature)
                            _ensure_map_feature_ids({source: {"features": [feature]}})
                            save_map_source(source)
                        
                elif data.get("action") == "mask_feature":
                    source = data.get("source", "airspace")
                    if source not in MAP_GEOJSON:
                        continue
                    feature_id = data.get("feature_id")
                    idx = data.get("index")
                    masked = bool(data.get("masked", True))
                    with MAP_DATA_LOCK:
                        features = MAP_GEOJSON[source]["features"]
                        feature = next((item for item in features if item.get("properties", {}).get("feature_id") == feature_id), None) if feature_id else None
                        if feature is None and idx is not None and 0 <= idx < len(features):
                            feature = features[idx]
                        if feature is not None:
                            feature.setdefault("properties", {})["masked"] = masked
                            save_map_source(source)

                elif data.get("action") == "ui_state":
                    record_ui_state(websocket, data.get("state"), data.get("request_id"))

                elif data.get("action") in {"reload_airspace", "reload_map_data"}:
                    load_map_data()

                elif data.get("action") == "delete_feature":
                    source = data.get("source", "airspace")
                    if source not in MAP_GEOJSON:
                        continue
                    feature_id = data.get("feature_id")
                    idx = data.get("index")
                    with MAP_DATA_LOCK:
                        features = MAP_GEOJSON[source]["features"]
                        feature_index = next((i for i, item in enumerate(features) if item.get("properties", {}).get("feature_id") == feature_id), None) if feature_id else None
                        if feature_index is None and idx is not None and 0 <= idx < len(features):
                            feature_index = idx
                        if feature_index is not None:
                            del features[feature_index]
                            save_map_source(source)
        except Exception: pass

    WS_CLIENTS.add(websocket)
    try:
        await asyncio.gather(send_updates(), receive_updates())
    finally:
        WS_CLIENTS.discard(websocket)
        forget_ui_state(websocket)


async def main():
    global WS_LOOP
    if RX_MODE == "DUAL":
        rx_desc = f"DUAL ({RECEIVER_A_CONFIG.get('port','?')} + {RECEIVER_B_CONFIG.get('port','?')})"
    elif RX_MODE == "B":
        rx_desc = f"B-RX ({RECEIVER_B_CONFIG.get('port','?')} @ {RECEIVER_B_CONFIG.get('baud',115200)} baud)"
    else:
        rx_desc = f"A-RX ({RECEIVER_A_CONFIG.get('port','?')} @ {RECEIVER_A_CONFIG.get('baud',115200)} baud)"
    print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.CYAN}Serial source armed — mode: {rx_desc}{ANSI.RESET}")
    print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.GREEN}Tactical Matrix Core {APP_VERSION} online on ws://{WS_HOST}:{WS_PORT}{ANSI.RESET}")
    print(f"{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.CYAN}DARTS API online on http://localhost:{HTTP_PORT} (fields + grid config){ANSI.RESET}")
    async with websockets.serve(broadcast_state, WS_HOST, WS_PORT):
        WS_LOOP = asyncio.get_running_loop()
        try:
            await asyncio.Future()
        finally:
            WS_LOOP = None

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # On Windows, Python 3.8+ defaults to ProactorEventLoop which can cause
    # issues with some socket/websockets patterns. Force the Selector loop for
    # compatibility with the websockets library.
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    load_altitude_colours()
    load_waypoint_scoring_lut()
    load_trail_config()
    load_airline_db()
    load_historical_state()
    load_airspace()
    load_audit_config()
    init_trail_store()
    prune_trail_records()
    # Start receiver threads according to configured mode
    if RX_MODE in ("A", "DUAL"):
        threading.Thread(target=beast_reader_thread, args=("A",), daemon=True).start()
    if RX_MODE in ("B", "DUAL"):
        threading.Thread(target=beast_reader_thread, args=("B",), daemon=True).start()
    threading.Thread(target=run_reaper_loop, daemon=True).start()
    threading.Thread(target=archivist_loop, daemon=True).start()
    threading.Thread(target=run_trail_recorder_loop, daemon=True).start()
    if RUNTIME_CONFIG["3DGEO_AUTO_EXPORT_ENABLE"]:
        threading.Thread(target=run_auto_export_loop, daemon=True).start()
    threading.Thread(target=run_http_server, daemon=True).start()
    threading.Thread(target=run_audit_monitor, daemon=True).start()
    threading.Thread(target=run_waypoint_scoring_monitor, daemon=True).start()
    try: asyncio.run(main())
    except KeyboardInterrupt: print(f"\n{ANSI.DIM}[{get_iso_time()}]{ANSI.RESET} {ANSI.RED}Shutting down Tactical Matrix...{ANSI.RESET}")
    finally:
        VDL2_DECODER.stop()
        HOSTING_MANAGER.stop()