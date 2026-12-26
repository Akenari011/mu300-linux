#!/usr/bin/env python3
"""Host bridge daemon for Xiaomi MIX Flip 2 (bixi) OpenWrt container.

Listens on a Unix domain socket (default: /run/bixi-owrt/bridge.sock) and serves
newline-delimited JSON requests for an explicit, allowlisted set of actions:

Read actions:
  - {"action": "ping"}
  - {"action": "qmi_status", "slot": 0|1}
  - {"action": "dmail_info"}
  - {"action": "hotspot_status"}
  - {"action": "sim_slots"}
  - {"action": "sms_list", "slot": 0|1, "page": 1}
  - {"action": "sms_show", "slot": 0|1, "id": <int>}
  - {"action": "sms_sync", "slot": 0|1}
  - {"action": "lock_get", "slot": 0|1}
  - {"action": "accel_get"} / {"action": "hotspot_qr"} / {"action": "hotspot_idle_get"}
  - {"action": "plmn_scan", "slot": 0|1, "rat": "auto|nr|lte"}

Allowlisted control actions (disabled when BIXI_ALLOW_CONTROL=0):
  - {"action": "sms_send", "slot": 0|1, "num": "<digits>", "text": "<msg>"}
  - {"action": "sms_delete", "slot": 0|1, "id": <int>|"all"}
  - {"action": "hotspot_set", "on": true|false}
  - {"action": "data_set", "on": true|false}
  - {"action": "data_sim_set", "slot": 0|1}
  - {"action": "lock_set", "slot": 0|1, "kind": "<kind>", "val": "<val>"}
  - {"action": "hotspot_kick", "mac": "aa:bb:cc:dd:ee:ff"}
  - {"action": "ttl_set", "value": "off"|1..255}
  - {"action": "netperf_set", "algorithm": "default|cubic|bbr"}
  - {"action": "cpu_apply", "payload": {...}} / {"action": "cpu_forget"}
  - {"action": "cpu_cores_apply", "payload": {...}}
  - {"action": "usb_role_set", "role": "host|device"}
  - {"action": "radio_set", "on": true|false}
  - {"action": "accel_set", "enabled": bool, "flow_offload": bool, ...}
  - {"action": "lock_set", "kind": "lte|nr|auto_apply"} / {"action": "plmn_set"}
  - {"action": "hotspot_idle_set", "minutes": 0|5..120}
  - eUICC direct and euicc_job_* lifecycle actions (QRTR lpac backend)

Read-only additions: hotspot_clients, ttl_get, netperf_get, cpu_get, cpu_cores_get.
Persisted host settings are replayed from /var/lib/bixi-owrt/*.json at startup.

Pure Python 3 standard library. Strict argument allowlists, no shell execution.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import fcntl
import hashlib
import hmac
import json
import os
import queue
import re
import signal
import errno
import shutil
import socket
import socketserver
import struct
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_SOCKET = os.environ.get("BIXI_OWRT_BRIDGE_SOCK", "/run/bixi-owrt/bridge.sock")
QMI_MENU_BIN = os.environ.get("BIXI_QMI_MENU", "/usr/bin/bixi-qmi-menu")
HOTSPOT_DIR = Path(os.environ.get("BIXI_HOTSPOT_DIR", "/run/bixi-hotspot"))
HOTSPOT_CTL = os.environ.get("BIXI_HOTSPOT_CTL", "/usr/lib/bixi/bixi-hotspot-ctl")
HOTSPOT_SAVED = Path(os.environ.get("BIXI_HOTSPOT_SAVED", "/var/lib/bixi-owrt/hotspot-saved.json"))
HOTSPOT_SAVED_LEGACY = Path(os.environ.get("BIXI_HOTSPOT_SAVED_LEGACY", "/run/bixi-owrt/hotspot-saved.json"))
WIRELESS_REGDOM_FILE = Path(os.environ.get("BIXI_WIRELESS_REGDOM_PATH", "/etc/conf.d/wireless-regdom"))
OWRT_DEFAULT_FILE = Path(os.environ.get("BIXI_OWRT_DEFAULT_FILE", "/etc/default/bixi-openwrt"))
SYSTEMCTL_BIN = os.environ.get("BIXI_SYSTEMCTL_BIN", "/usr/bin/systemctl")
OWRT_GUARD_TABLE = "bixi_owrt_guard"
_AP_IFACE_RE = re.compile(r"^(?:wlan|ap|uap)[0-9A-Za-z_-]{0,11}$")
ALLOWED_PEER_UIDS: frozenset[int] | None = None
HOSTAPD_CLI_BIN = os.environ.get("BIXI_HOSTAPD_CLI", "/usr/bin/hostapd_cli")
IW_BIN = os.environ.get("BIXI_IW_BIN", "/usr/sbin/iw")
DMAILCTL_BIN = os.environ.get("BIXI_DMAILCTL", "/usr/bin/dmailctl")
BUSCTL_BIN = os.environ.get("BIXI_BUSCTL", "/usr/bin/busctl")
DMAIL_DB = Path(os.environ.get("BIXI_DMAIL_DB", "/var/lib/dmail/messages.db"))
DMAIL_APN_FILE = Path(os.environ.get("BIXI_DMAIL_APN_FILE", "/etc/dmail/apn.toml"))
APN_STATE_FILE = Path(os.environ.get("BIXI_APN_STATE_FILE", "/var/lib/bixi-owrt/apn.json"))
IDENT_SIDECAR = Path(os.environ.get("BIXI_IDENT_FILE", "/run/bixi-owrt/ident.json"))
SYS_NET_DIR = Path(os.environ.get("BIXI_SYS_NET_DIR", "/sys/class/net"))
ALLOW_CONTROL = os.environ.get("BIXI_ALLOW_CONTROL", "1") != "0"
CACHE_TTL_SEC = float(os.environ.get("BIXI_OWRT_CACHE_TTL", "1.0"))
DMAIL_CACHE_TTL_SEC = float(os.environ.get("BIXI_DMAIL_CACHE_TTL", "3.0"))
IDENT_CACHE_TTL_SEC = float(os.environ.get("BIXI_IDENT_CACHE_TTL", "60.0"))
QMI_TIMEOUT_SEC = float(os.environ.get("BIXI_QMI_TIMEOUT", "8.0"))
CMD_TIMEOUT_SEC = float(os.environ.get("BIXI_CMD_TIMEOUT", "15.0"))
MAX_REQUEST_BYTES = 16384
SMS_PAGE_SIZE = 10

SLOT_DEVICES = {0: "rmnet_data0", 1: "rmnet_data1"}
DMAIL_BUS_NAME = "org.dmail"
DMAIL_BUS_PATH = "/org/dmail"
SAFE_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LC_ALL": "C",
}

_cache_lock = threading.Lock()
_qmi_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_dmail_cache: tuple[float, dict[str, Any]] | None = None
_ident_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_imei_cache: tuple[float, list[str | None]] | None = None
_last_reg_state: dict[int, str] = {0: "unknown", 1: "unknown"}
_band_caps_cache: dict[int, tuple[float, dict[str, str]]] = {}
PROC_DIR = Path(os.environ.get("BIXI_PROC_DIR", "/proc"))
PROC_INTERRUPTS = Path(os.environ.get("BIXI_PROC_INTERRUPTS", "/proc/interrupts"))
PROC_IRQ_DIR = Path(os.environ.get("BIXI_PROC_IRQ_DIR", "/proc/irq"))
POWER_SUPPLY_DIR = Path(os.environ.get("BIXI_POWER_SUPPLY_DIR", "/sys/class/power_supply"))


def _opt_int(val: str | None) -> int | None:
    if val is None:
        return None
    s = val.strip()
    if not s or s == "-":
        return None
    try:
        return int(s, 0)
    except ValueError:
        return None


def _opt_float(val: str | None) -> float | None:
    if val is None:
        return None
    s = val.strip()
    if not s or s == "-":
        return None
    m = re.match(r"^(-?[0-9]+(?:\.[0-9]+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_band_num(band_str: str | None) -> int | None:
    if not band_str:
        return None
    m = re.search(r"(?:NR\s*n|LTE\s*B|WCDMA\s*B|\bn|\bB)(\d+)", band_str)
    return int(m.group(1)) if m else None


def _parse_bw_mhz(bw_str: str | None) -> int | float | None:
    if not bw_str:
        return None
    s = bw_str.strip()
    if not s or s in ("-", "Unknown"):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*MHz", s)
    if not m:
        return None
    v = float(m.group(1))
    return int(v) if v.is_integer() else v


def _parse_rate_mbps(rate_str: str | None) -> float | None:
    if not rate_str:
        return None
    s = rate_str.strip()
    if not s or s.upper() in ("N/A", "-"):
        return None
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(Tbps|Gbps|Mbps|kbps|bps)$", s, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "tbps":
        return round(val * 1_000_000.0, 2)
    if unit == "gbps":
        return round(val * 1_000.0, 2)
    if unit == "mbps":
        return round(val, 2)
    if unit == "kbps":
        return round(val / 1_000.0, 3)
    return round(val / 1_000_000.0, 6)


def _parse_hex_or_int(val: str | None) -> int | None:
    return _opt_int(val)


def _format_hex_no_prefix(val: int | None) -> str | None:
    if val is None:
        return None
    return f"{val:x}"


def _clean_str(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip()
    return None if (not s or s in ("-", "N/A")) else s


def _run_cmd(cmd: list[str], timeout: float = CMD_TIMEOUT_SEC) -> tuple[int, str, str]:
    if not cmd or not os.path.isfile(cmd[0]) or not os.access(cmd[0], os.X_OK):
        return (127, "", f"{cmd[0] if cmd else 'command'} not found or not executable")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=SAFE_ENV,
        )
        return (proc.returncode, proc.stdout, proc.stderr)
    except subprocess.TimeoutExpired:
        return (124, "", f"{os.path.basename(cmd[0])} timed out")
    except OSError as exc:
        return (126, "", str(exc))


def _find_bin(configured: str, fallbacks: tuple[str, ...] = ()) -> str | None:
    for candidate in (configured, *fallbacks):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _last_line(text: str, default: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:240] if lines else default


def _valid_imei(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if re.fullmatch(r"[0-9]{15}", s) and s != "0" * 15 else None


def _valid_digits(val: Any, min_len: int, max_len: int) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if re.fullmatch(rf"[0-9]{{{min_len},{max_len}}}", s) else None


def _valid_msisdn(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if re.fullmatch(r"\+?[0-9]{3,20}", s) else None


def _parse_slot(raw: Any) -> int | None:
    if raw in (0, "0") and not isinstance(raw, bool):
        return 0
    if raw in (1, "1") and not isinstance(raw, bool):
        return 1
    return None


def _parse_bool(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw in (1, "1", "true", "on", "up"):
        return True
    if raw in (0, "0", "false", "off", "down"):
        return False
    return None


def _format_iso_ts(epoch: int) -> str:
    try:
        dt = _dt.datetime.fromtimestamp(int(epoch), tz=_dt.timezone.utc).astimezone()
        s = dt.strftime("%Y-%m-%d %H:%M:%S%z")
        if len(s) == 24 and (s[-5] in ("+", "-")):
            return f"{s[:-2]}:{s[-2:]}"
        return s[:25]
    except (ValueError, OSError, OverflowError):
        return "1970-01-01 00:00:00+00:00"


def _invalidate_status_caches(slot: int | None = None) -> None:
    global _dmail_cache
    with _cache_lock:
        if slot is None:
            _qmi_cache.clear()
        else:
            _qmi_cache.pop(slot, None)
        _dmail_cache = None


# ------------------------------------------------------------ QMI raw decoders

def parse_qmi_raw_tlvs(text: str) -> tuple[bool, dict[int, bytes]]:
    """Parse stdout of `bixi-qmi-menu raw <svc> <msg> [tlv...]`."""
    ok = False
    tlvs: dict[int, bytes] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Result:"):
            ok = "OK (0x0000)" in stripped
            continue
        m = re.match(r"^TLV\s+0x([0-9a-fA-F]{2})\s+len=\s*\d+:\s*(.*?)\s+\|", stripped)
        if m:
            tag = int(m.group(1), 16)
            hex_part = m.group(2).strip()
            if not hex_part or hex_part == "(empty)":
                tlvs[tag] = b""
            else:
                try:
                    tlvs[tag] = bytes.fromhex(re.sub(r"\s+", "", hex_part))
                except ValueError:
                    pass
    return ok, tlvs


def decode_bcd_iccid(raw: bytes) -> str | None:
    """Decode EF_ICCID (0x2FE2) swapped-nibble BCD bytes."""
    digits: list[str] = []
    for b in raw:
        lo = b & 0x0F
        hi = (b >> 4) & 0x0F
        if lo == 0x0F:
            break
        if lo > 9:
            return None
        digits.append(str(lo))
        if hi == 0x0F:
            break
        if hi > 9:
            return None
        digits.append(str(hi))
    return _valid_digits("".join(digits), 18, 22)


def decode_ef_imsi(raw: bytes) -> str | None:
    """Decode EF_IMSI (0x6F07) bytes: len, parity+d1, then swapped-nibble BCD."""
    if len(raw) < 2:
        return None
    body_len = raw[0]
    if body_len < 1 or 1 + body_len > len(raw):
        return None
    body = raw[1 : 1 + body_len]
    digits: list[str] = []
    d1 = (body[0] >> 4) & 0x0F
    if d1 <= 9:
        digits.append(str(d1))
    for b in body[1:]:
        lo = b & 0x0F
        hi = (b >> 4) & 0x0F
        if lo == 0x0F:
            break
        if lo > 9:
            return None
        digits.append(str(lo))
        if hi == 0x0F:
            break
        if hi > 9:
            return None
        digits.append(str(hi))
    return _valid_digits("".join(digits), 14, 16)


def _uim_read_transparent(session_type: int, file_spec_hex: str) -> bytes | None:
    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return None
    # UIM (0x0b) READ_TRANSPARENT (0x0020)
    # TLV 0x01: session_type u8 + aid_len u8 (0)
    # TLV 0x02: file_id u16 LE + path_len u8 + path bytes
    # TLV 0x03: offset u16 LE (0) + length u16 LE (0 = full file)
    rc, out, _ = _run_cmd(
        [
            qmi_bin,
            "raw",
            "0x0b",
            "0x0020",
            f"0x01:{session_type:02x}00",
            f"0x02:{file_spec_hex}",
            "0x03:00000000",
            "--timeout-ms",
            "3000",
        ],
        timeout=5.0,
    )
    if rc != 0:
        return None
    ok, tlvs = parse_qmi_raw_tlvs(out)
    if not ok or 0x11 not in tlvs:
        return None
    payload = tlvs[0x11]
    if len(payload) < 2:
        return None
    content_len = int.from_bytes(payload[0:2], "little")
    if 2 + content_len > len(payload):
        return None
    return payload[2 : 2 + content_len]


def _read_ident_sidecar() -> dict[str, Any]:
    try:
        if IDENT_SIDECAR.is_file():
            raw = json.loads(IDENT_SIDECAR.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def read_imeis() -> list[str | None]:
    """Read IMEI1/IMEI2 (best effort) via DMS GET_IDS (0x0025) and optional sidecar."""
    global _imei_cache
    now = time.monotonic()
    with _cache_lock:
        if _imei_cache and (now - _imei_cache[0]) < IDENT_CACHE_TTL_SEC:
            return list(_imei_cache[1])

    imeis: list[str | None] = [None, None]
    sidecar = _read_ident_sidecar()
    sc_imeis = sidecar.get("imeis")
    if isinstance(sc_imeis, list):
        for idx in (0, 1):
            if idx < len(sc_imeis):
                imeis[idx] = _valid_imei(sc_imeis[idx])
    if imeis[0] is None:
        imeis[0] = _valid_imei(sidecar.get("imei0"))
    if imeis[1] is None:
        imeis[1] = _valid_imei(sidecar.get("imei1"))

    qmi_bin = _find_bin(QMI_MENU_BIN)
    if qmi_bin and imeis[0] is None:
        rc, out, _ = _run_cmd(
            [qmi_bin, "raw", "0x02", "0x0025", "--timeout-ms", "3000"],
            timeout=5.0,
        )
        if rc == 0:
            ok, tlvs = parse_qmi_raw_tlvs(out)
            if ok and 0x11 in tlvs:
                raw_imei = tlvs[0x11].rstrip(b"\x00").decode("ascii", errors="ignore")
                imeis[0] = _valid_imei(raw_imei)

    with _cache_lock:
        _imei_cache = (time.monotonic(), list(imeis))
    return imeis


def read_sim_ident(slot: int, dmail_info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read cached SIM identity (IMEI/IMSI/ICCID/MSISDN) for slot 0 or 1."""
    now = time.monotonic()
    with _cache_lock:
        cached = _ident_cache.get(slot)
        if cached and (now - cached[0]) < IDENT_CACHE_TTL_SEC:
            result = dict(cached[1])
            if not result.get("msisdn") and dmail_info:
                dm_num = _valid_msisdn(dmail_info.get("number")) if dmail_info.get("active_slot") == slot else None
                if dm_num:
                    result["msisdn"] = dm_num
                    result["msisdn_source"] = "dmail"
            return result

    imeis = read_imeis()
    ident: dict[str, Any] = {
        "imei": imeis[slot],
        "imsi": None,
        "iccid": None,
        "msisdn": None,
        "msisdn_source": None,
    }

    # Optional host-supplied sidecar per slot
    sidecar = _read_ident_sidecar()
    sc_slot = sidecar.get(f"sim{slot}")
    if isinstance(sc_slot, dict):
        ident["imsi"] = _valid_digits(sc_slot.get("imsi"), 14, 16) or ident["imsi"]
        ident["iccid"] = _valid_digits(sc_slot.get("iccid"), 18, 22) or ident["iccid"]
        ident["msisdn"] = _valid_msisdn(sc_slot.get("msisdn")) or ident["msisdn"]
        if ident["msisdn"]:
            ident["msisdn_source"] = "sidecar"

    # UIM session: 0 = primary GW (SIM1), 2 = secondary GW (SIM2)
    session = 0x00 if slot == 0 else 0x02
    if ident["iccid"] is None:
        # EF_ICCID 0x2FE2 under MF 0x3F00
        raw_iccid = _uim_read_transparent(session, "e22f02003f")
        if raw_iccid:
            ident["iccid"] = decode_bcd_iccid(raw_iccid)
    if ident["imsi"] is None:
        # EF_IMSI 0x6F07 under ADF_USIM (3F00 7FFF)
        raw_imsi = _uim_read_transparent(session, "076f04003fff7f")
        if raw_imsi:
            ident["imsi"] = decode_ef_imsi(raw_imsi)

    # MSISDN: prefer dmail for the active slot, fall back to DMS GET_MSISDN (0x0024) for slot 0
    if ident["msisdn"] is None and dmail_info and dmail_info.get("active_slot") == slot:
        dm_num = _valid_msisdn(dmail_info.get("number"))
        if dm_num:
            ident["msisdn"] = dm_num
            ident["msisdn_source"] = "dmail"
    if ident["msisdn"] is None and slot == 0:
        qmi_bin = _find_bin(QMI_MENU_BIN)
        if qmi_bin:
            rc, out, _ = _run_cmd(
                [qmi_bin, "raw", "0x02", "0x0024", "--timeout-ms", "3000"],
                timeout=5.0,
            )
            if rc == 0:
                ok, tlvs = parse_qmi_raw_tlvs(out)
                if ok and 0x01 in tlvs:
                    raw_num = tlvs[0x01].rstrip(b"\x00").decode("ascii", errors="ignore")
                    msisdn = _valid_msisdn(raw_num)
                    if msisdn:
                        ident["msisdn"] = msisdn
                        ident["msisdn_source"] = "dms"

    with _cache_lock:
        _ident_cache[slot] = (time.monotonic(), dict(ident))
    return ident


# ---------------------------------------------------------------- dmail bridge

def parse_dmailctl_status(text: str) -> dict[str, Any]:
    """Parse stdout of `dmailctl status`."""
    info: dict[str, Any] = {
        "modem": None,
        "imei_valid": [None, None],
        "sessions": {},
        "operator": None,
        "plmn": None,
        "roaming": None,
        "signal": None,
        "sims": {},
    }
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(r"^modem:\s*(.+)$", line)
        if m:
            info["modem"] = m.group(1).strip()
            continue
        m = re.match(r"^imei\s+([12]):\s*(valid|missing)$", line)
        if m:
            info["imei_valid"][int(m.group(1)) - 1] = m.group(2) == "valid"
            continue
        m = re.match(r"^sessions:\s*primary\s+(.+?),\s*secondary\s+(.+)$", line)
        if m:
            info["sessions"] = {"primary": m.group(1).strip(), "secondary": m.group(2).strip()}
            continue
        m = re.match(r"^operator:\s*(.+?)\s*\((\d+)-(\d+)\)$", line)
        if m:
            info["operator"] = _clean_str(m.group(1))
            info["plmn"] = f"{m.group(2)}{m.group(3)}"
            continue
        m = re.match(r"^roaming:\s*(yes|no)$", line)
        if m:
            info["roaming"] = m.group(1) == "yes"
            continue
        m = re.match(r"^signal:\s*(\d+)%$", line)
        if m:
            info["signal"] = int(m.group(1))
            continue
        m = re.match(r"^sim\s+([12])\s+\((primary|secondary)\):\s*(.+)$", line)
        if m:
            slot_idx = int(m.group(1)) - 1
            rest = m.group(3).strip()
            entry = info["sims"].setdefault(slot_idx, {"slot": slot_idx, "sim": slot_idx + 1, "role": m.group(2)})
            op_m = re.search(r"operator\s+([^,]+?)\s*\((\d+)-(\d+)\)", rest)
            if op_m:
                entry["operator"] = _clean_str(op_m.group(1))
                entry["plmn"] = f"{op_m.group(2)}{op_m.group(3)}"
            sig_m = re.search(r"signal\s+(\d+)%", rest)
            if sig_m:
                entry["signal"] = int(sig_m.group(1))
            parts = [p.strip() for p in rest.split(",")]
            if parts:
                entry["state"] = parts[0]
            if len(parts) > 1:
                entry["technology"] = parts[1]
            continue
        m = re.match(r"^sim\s+([12]):\s*(.+)$", line)
        if m:
            slot_idx = int(m.group(1)) - 1
            entry = info["sims"].setdefault(slot_idx, {"slot": slot_idx, "sim": slot_idx + 1})
            entry["card"] = m.group(2).strip()
    return info


def _busctl_get_prop(interface: str, prop: str) -> Any:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return None
    rc, out, _ = _run_cmd(
        [busctl, "--json=short", "get-property", DMAIL_BUS_NAME, DMAIL_BUS_PATH, interface, prop],
        timeout=4.0,
    )
    if rc != 0 or not out.strip():
        return None
    try:
        obj = json.loads(out)
        return obj.get("data") if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def parse_busctl_sim_states(raw: Any) -> list[dict[str, Any]]:
    """Normalize org.dmail.Modem1.SimStates (`a(yssysbb)`) JSON data."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 7:
            continue
        try:
            sim_num = int(item[0])
        except (TypeError, ValueError):
            continue
        if sim_num not in (1, 2):
            continue
        out.append({
            "slot": sim_num - 1,
            "sim": sim_num,
            "state": _clean_str(str(item[1])) or "unknown",
            "technology": _clean_str(str(item[2])) or "none",
            "signal": int(item[3]) if isinstance(item[3], (int, float)) else 0,
            "operator": _clean_str(str(item[4])),
            "roaming": bool(item[5]),
            "attached": bool(item[6]),
        })
    return out


def read_dmail_info(force: bool = False) -> dict[str, Any]:
    """Query org.dmail D-Bus properties and (as supplement) dmailctl status."""
    global _dmail_cache
    now = time.monotonic()
    if not force:
        with _cache_lock:
            if _dmail_cache and (now - _dmail_cache[0]) < DMAIL_CACHE_TTL_SEC:
                return _dmail_cache[1]

    data: dict[str, Any] = {
        "ok": True,
        "available": False,
        "active_slot": None,
        "active_sim": None,
        "state": None,
        "technology": None,
        "operator": None,
        "plmn": None,
        "number": None,
        "attached": None,
        "ims": None,
        "pin_retries": None,
        "radio_powered": None,
        "data_enabled": None,
        "data_state": None,
        "data_interface": None,
        "data_apn": None,
        "data_address": None,
        "data_dns": [],
        "data_since": None,
        "sim_states": [],
        "imei_valid": [None, None],
        "imeis": read_imeis(),
    }

    sim_slot_raw = _busctl_get_prop("org.dmail.Modem1", "SimSlot")
    if sim_slot_raw is not None:
        data["available"] = True
        try:
            sim_num = int(sim_slot_raw)
            if sim_num in (1, 2):
                data["active_sim"] = sim_num
                data["active_slot"] = sim_num - 1
        except (TypeError, ValueError):
            pass
        data["state"] = _clean_str(_busctl_get_prop("org.dmail.Modem1", "State"))
        data["technology"] = _clean_str(_busctl_get_prop("org.dmail.Modem1", "Technology"))
        data["operator"] = _clean_str(_busctl_get_prop("org.dmail.Modem1", "Operator"))
        data["number"] = _valid_msisdn(_busctl_get_prop("org.dmail.Modem1", "Number") or "")
        att = _busctl_get_prop("org.dmail.Modem1", "Attached")
        if isinstance(att, bool):
            data["attached"] = att
        data["ims"] = _clean_str(_busctl_get_prop("org.dmail.Modem1", "Ims"))
        pr = _busctl_get_prop("org.dmail.Modem1", "PinRetries")
        if isinstance(pr, int) and not isinstance(pr, bool) and 0 <= pr <= 32:
            data["pin_retries"] = pr
        rp = _busctl_get_prop("org.dmail.Modem1", "RadioPowered")
        if isinstance(rp, bool):
            data["radio_powered"] = rp
        data["sim_states"] = parse_busctl_sim_states(_busctl_get_prop("org.dmail.Modem1", "SimStates"))
        de = _busctl_get_prop("org.dmail.Data1", "Enabled")
        if isinstance(de, bool):
            data["data_enabled"] = de
        data["data_state"] = _clean_str(_busctl_get_prop("org.dmail.Data1", "State"))
        data["data_interface"] = _clean_str(_busctl_get_prop("org.dmail.Data1", "Interface"))
        data["data_apn"] = _clean_str(_busctl_get_prop("org.dmail.Data1", "Apn"))
        data["data_address"] = _clean_str(_busctl_get_prop("org.dmail.Data1", "Address"))
        dns_raw = _busctl_get_prop("org.dmail.Data1", "Dns")
        if isinstance(dns_raw, list):
            data["data_dns"] = [str(x).strip() for x in dns_raw if isinstance(x, str) and x.strip()]
        since_raw = _busctl_get_prop("org.dmail.Data1", "Since")
        if isinstance(since_raw, (int, float)) and int(since_raw) > 0:
            data["data_since"] = int(since_raw)

    # Supplement PLMN/IMEI validity/per-SIM operator via dmailctl status if available.
    dmailctl = _find_bin(DMAILCTL_BIN)
    if dmailctl:
        rc, out, _ = _run_cmd([dmailctl, "status"], timeout=6.0)
        if rc == 0 and out.strip():
            parsed = parse_dmailctl_status(out)
            data["available"] = True
            data["imei_valid"] = parsed["imei_valid"]
            if not data["operator"] and parsed.get("operator"):
                data["operator"] = parsed["operator"]
            if not data["plmn"] and parsed.get("plmn"):
                data["plmn"] = parsed["plmn"]
            # Merge per-SIM info
            by_slot = {s["slot"]: s for s in data["sim_states"]}
            for slot_idx, entry in parsed.get("sims", {}).items():
                row = by_slot.setdefault(slot_idx, {"slot": slot_idx, "sim": slot_idx + 1})
                for k in ("operator", "plmn", "state", "technology", "signal", "card"):
                    if not row.get(k) and entry.get(k) is not None:
                        row[k] = entry[k]
            data["sim_states"] = [by_slot[k] for k in sorted(by_slot)]
        if not data["number"]:
            rc_n, out_n, _ = _run_cmd([dmailctl, "number"], timeout=4.0)
            if rc_n == 0:
                data["number"] = _valid_msisdn(out_n)

    with _cache_lock:
        _dmail_cache = (time.monotonic(), data)
    return data


# --------------------------------------------------------------- QMI snapshot

def parse_qmi_snapshot(text: str, slot: int) -> dict[str, Any]:
    """Parse exact ASCII output of `bixi-qmi-menu status --sim <1|2>` format_snapshot()."""
    now = int(time.time())
    snap: dict[str, Any] = {
        "ok": True,
        "slot": slot,
        "sim": slot + 1,
        "device": SLOT_DEVICES.get(slot, f"rmnet_data{slot}"),
        "ts": now,
        "operating_mode": None,
        "operating_mode_code": None,
        "cfun": None,
        "firmware": {},
        "serving": {
            "registration": None,
            "registration_code": None,
            "cs": None,
            "ps": None,
            "roaming": None,
            "mcc": None,
            "mnc": None,
            "plmn": None,
            "operator": None,
            "technology": None,
            "radios": [],
            "nr5g_state": None,
            "lac": None,
            "cell_id": None,
            "lte_tac": None,
            "nr_tac": None,
            "nr_cell_id": None,
            "lte_cell_id": None,
            "nr5g_avail": None,
            "dcnr_restricted": None,
            "sim_reject": None,
        },
        "carriers": [],
        "ca_summary": None,
        "nr_rrc": None,
        "lte_rrc": None,
        "nr_ca_count": None,
        "nr_serving_arfcns": [],
        "nr_neighbor_arfcns": [],
        "wds": {
            "apn": None,
            "ipv4": None,
            "ipv6": None,
            "mtu": None,
            "air_max_dl_mbps": None,
            "air_max_ul_mbps": None,
            "air_cur_dl_mbps": None,
            "air_cur_ul_mbps": None,
            "ambr_dl_mbps": None,
            "ambr_ul_mbps": None,
            "qci": None,
            "five_qi": None,
        },
        "signal": {
            "strength_pct": None,
            "nr": None,
            "lte": None,
            "wcdma": None,
            "gsm": None,
        },
        "cell_location": {
            "nr": None,
            "lte": None,
            "fallback": None,
            "neighbors": [],
        },
        "phy_channel": None,
        "warnings": [],
    }

    section = ""
    rf_bands: list[dict[str, Any]] = []
    eff_carriers: list[dict[str, Any]] = []
    lte_ca_cells: list[dict[str, Any]] = []
    neighbors: list[dict[str, Any]] = []

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if not stripped:
            continue

        m_sec = re.match(r"^---\s*(.+?)\s*---$", stripped)
        if m_sec:
            section = m_sec.group(1)
            continue

        if not section:
            m = re.match(r"^Active SIM Slot\s*:\s*SIM\s*(\d+)$", stripped)
            if m:
                snap["sim"] = int(m.group(1))
                continue
            m = re.match(r"^Timestamp \(unix\):\s*(\d+)$", stripped)
            if m:
                snap["ts"] = int(m.group(1))
                continue
            m = re.match(r"^Modem Mode\s*:\s*(.+?)\s*\((\d+)\)$", stripped)
            if m:
                code = int(m.group(2))
                snap["operating_mode"] = m.group(1).strip()
                snap["operating_mode_code"] = code
                snap["cfun"] = 1 if code == 0 else 0
                continue
            continue

        if section == "Modem Firmware (DMS)":
            m = re.match(r"^(Manufacturer|Model|Revision|HW Revision|SW Version)\s*:\s*(.+)$", stripped)
            if m:
                key = m.group(1).lower().replace(" ", "_")
                snap["firmware"][key] = _clean_str(m.group(2))
            continue

        if section == "Serving Network":
            m = re.match(
                r"^Registration\s*:\s*(.+?)\s*\((\d+)\)\s+CS=(\S+)\s+PS=(\S+)\s+Roaming=(\S+)$",
                stripped,
            )
            if m:
                roam_txt = m.group(5).strip().lower()
                roaming = True if roam_txt == "yes" else False if roam_txt == "no" else None
                snap["serving"]["registration"] = m.group(1).strip()
                snap["serving"]["registration_code"] = int(m.group(2))
                snap["serving"]["cs"] = m.group(3).strip()
                snap["serving"]["ps"] = m.group(4).strip()
                snap["serving"]["roaming"] = roaming
                continue
            m = re.match(r"^PLMN\s*:\s*(\d+)-(\d+)\s*\(([^)]*)\)$", stripped)
            if m:
                mcc, mnc = m.group(1), m.group(2)
                snap["serving"]["mcc"] = mcc
                snap["serving"]["mnc"] = mnc
                snap["serving"]["plmn"] = f"{mcc}{mnc}"
                snap["serving"]["operator"] = _clean_str(m.group(3))
                continue
            m = re.match(r"^Technology\s*:\s*(\S+)\s*\(radios:\s*([^)]*)\)$", stripped)
            if m:
                snap["serving"]["technology"] = m.group(1).strip()
                radios_raw = m.group(2).strip()
                if radios_raw and radios_raw.lower() != "none":
                    snap["serving"]["radios"] = [r.strip() for r in radios_raw.split(",") if r.strip()]
                continue
            m = re.match(r"^NR5G / DCNR\s*:\s*(.+)$", stripped)
            if m:
                snap["serving"]["nr5g_state"] = m.group(1).strip()
                continue
            m = re.match(r"^Serving IDs\s*:\s*LAC=(\S+)\s+CID=(\S+)\s+LTE_TAC=(\S+)$", stripped)
            if m:
                snap["serving"]["lac"] = _opt_int(m.group(1))
                snap["serving"]["cell_id"] = _parse_hex_or_int(m.group(2))
                snap["serving"]["lte_tac"] = _opt_int(m.group(3))
                continue
            m = re.match(r"^System Info\s*:\s*nr5g_avail=(\S+)\s+dcnr_restricted=(\S+)\s+sim_reject=(.+)$", stripped)
            if m:
                snap["serving"]["nr5g_avail"] = m.group(1).strip()
                snap["serving"]["dcnr_restricted"] = m.group(2).strip()
                snap["serving"]["sim_reject"] = m.group(3).strip()
                continue
            m = re.match(r"^SysInfo LTE\s*:\s*status=(.+?)\s{2,}domain=(.+?)\s{2,}TAC=(\S+)\s{2,}CID=(\S+)$", stripped)
            if m:
                if snap["serving"]["lte_tac"] is None:
                    snap["serving"]["lte_tac"] = _opt_int(m.group(3))
                snap["serving"]["lte_cell_id"] = _parse_hex_or_int(m.group(4))
                continue
            m = re.match(r"^SysInfo NR5G\s*:\s*status=(.+?)\s{2,}domain=(.+?)\s{2,}TAC=(\S+)\s{2,}CID=(\S+)$", stripped)
            if m:
                snap["serving"]["nr_tac"] = _opt_int(m.group(3))
                snap["serving"]["nr_cell_id"] = _parse_hex_or_int(m.group(4))
                continue
            continue

        if section.startswith("Active RF Bands"):
            m = re.match(r"^Summary\s*:\s*(.+)$", stripped)
            if m:
                snap["ca_summary"] = _clean_str(m.group(1))
                continue
            m = re.match(
                r"^\[(PCC|SCC\d+)\s*\]\s+(\S+)\s+(.+?)\s+\(enum\s+(\d+)\)\s+CH=(\d+)\s+BW=(.+)$",
                stripped,
            )
            if m:
                rat = "NR" if m.group(2) == "NR5G" else m.group(2)
                bw_name = m.group(6).strip()
                rf_bands.append({
                    "role": m.group(1),
                    "rat": rat,
                    "band_name": m.group(3).strip(),
                    "band": _parse_band_num(m.group(3)),
                    "band_enum": int(m.group(4)),
                    "arfcn": int(m.group(5)),
                    "bandwidth": bw_name if bw_name != "Unknown" else None,
                    "bw_mhz": _parse_bw_mhz(bw_name),
                    "pci": None,
                    "freq_mhz": None,
                    "state": None,
                })
            continue

        if section.startswith("Effective Carriers"):
            m = re.match(
                r"^\[(PCC|SCC\d+)\s*\]\s+(\S+)\s+(\S+)\s+CH=(\d+|-)(?:\s+([0-9.]+)\s+MHz)?\s{2,}BW=(.+?)(?:\s{2,}PCI=(\d+))?$",
                stripped,
            )
            if m:
                bw_name = m.group(6).strip()
                rat = "NR" if m.group(2) == "NR5G" else m.group(2)
                eff_carriers.append({
                    "role": m.group(1),
                    "rat": rat,
                    "band_name": m.group(3),
                    "band": _parse_band_num(m.group(3)),
                    "arfcn": _opt_int(m.group(4)),
                    "freq_mhz": _opt_float(m.group(5)),
                    "bandwidth": bw_name if bw_name not in ("-", "Unknown") else None,
                    "bw_mhz": _parse_bw_mhz(bw_name),
                    "pci": _opt_int(m.group(7)),
                    "state": None,
                })
            continue

        if section.startswith("LTE Cphy CA Info"):
            m = re.match(r"^\[PCell\s*\]\s+(.+?)\s+\(enum\s+(\d+)\)\s+PCI=(\d+)\s+CH=(\d+)\s+BW=(.+)$", stripped)
            if m:
                bw_name = m.group(5).strip()
                lte_ca_cells.append({
                    "role": "PCC",
                    "rat": "LTE",
                    "band_name": m.group(1).strip(),
                    "band": _parse_band_num(m.group(1)),
                    "band_enum": int(m.group(2)),
                    "pci": int(m.group(3)),
                    "arfcn": int(m.group(4)),
                    "bandwidth": bw_name if bw_name != "Unknown" else None,
                    "bw_mhz": _parse_bw_mhz(bw_name),
                    "state": "Activated",
                })
                continue
            m = re.match(
                r"^\[SCell(\d+)\]\s+(.+?)\s+\(enum\s+(\d+)\)\s+PCI=(\d+)\s+CH=(\d+)\s+BW=(.+?)\s+State=(\S+)$",
                stripped,
            )
            if m:
                bw_name = m.group(6).strip()
                lte_ca_cells.append({
                    "role": f"SCC{m.group(1)}",
                    "rat": "LTE",
                    "band_name": m.group(2).strip(),
                    "band": _parse_band_num(m.group(2)),
                    "band_enum": int(m.group(3)),
                    "pci": int(m.group(4)),
                    "arfcn": int(m.group(5)),
                    "bandwidth": bw_name if bw_name != "Unknown" else None,
                    "bw_mhz": _parse_bw_mhz(bw_name),
                    "state": m.group(7).strip(),
                })
            continue

        if section.startswith("NR ARFCN List"):
            m = re.match(r"^NR RRC\s*:\s*(.+?)\s*\((-?\d+)\)$", stripped)
            if m:
                snap["nr_rrc"] = m.group(1).strip()
                continue
            m = re.match(r"^LTE RRC\s*:\s*(.+?)\s*\((-?\d+)\)$", stripped)
            if m:
                snap["lte_rrc"] = m.group(1).strip()
                continue
            m = re.match(r"^NR-CA\s*:\s*(\d+)\s+carriers$", stripped)
            if m:
                snap["nr_ca_count"] = int(m.group(1))
                continue
            m = re.match(r"^NR Serving\s*:\s*(.+)$", stripped)
            if m:
                snap["nr_serving_arfcns"] = [int(x) for x in re.findall(r"\d+", m.group(1))]
                continue
            m = re.match(r"^NR Neighbors\s*:\s*(.+)$", stripped)
            if m and m.group(1).strip().lower() != "none":
                snap["nr_neighbor_arfcns"] = [int(x) for x in re.findall(r"\d+", m.group(1))]
            continue

        if section.startswith("WDS Session"):
            m = re.match(r"^APN\s*:\s*(.+)$", stripped)
            if m:
                snap["wds"]["apn"] = _clean_str(m.group(1))
                continue
            m = re.match(r"^IPv4\s*:\s*([0-9.]+)(?:/(\d+))?$", stripped)
            if m:
                snap["wds"]["ipv4"] = m.group(1)
                continue
            m = re.match(r"^IPv6\s*:\s*([0-9a-fA-F:]+)/(\d+)$", stripped)
            if m:
                snap["wds"]["ipv6"] = m.group(1)
                continue
            m = re.match(r"^MTU\s*:\s*(\d+)$", stripped)
            if m:
                snap["wds"]["mtu"] = int(m.group(1))
                continue
            m = re.match(r"^Air Max\([^)]+\)\s*:\s*DL=(.+?)\s{2,}UL=(.+?)\s+\(", stripped)
            if m:
                snap["wds"]["air_max_dl_mbps"] = _parse_rate_mbps(m.group(1))
                snap["wds"]["air_max_ul_mbps"] = _parse_rate_mbps(m.group(2))
                continue
            m = re.match(r"^Air Cur\([^)]+\)\s*:\s*DL=(.+?)\s{2,}UL=(.+)$", stripped)
            if m:
                snap["wds"]["air_cur_dl_mbps"] = _parse_rate_mbps(m.group(1))
                snap["wds"]["air_cur_ul_mbps"] = _parse_rate_mbps(m.group(2))
                continue
            m = re.match(r"^LTE QoS \(0x2E\)\s*:\s*(.+?)\s{2,}MBR DL=(.+?)\s+UL=(.+?)\s{2,}GBR", stripped)
            if m:
                qci_m = re.search(r"QCI\s+(\d+)", m.group(1))
                if qci_m:
                    snap["wds"]["qci"] = int(qci_m.group(1))
                if snap["wds"]["ambr_dl_mbps"] is None:
                    snap["wds"]["ambr_dl_mbps"] = _parse_rate_mbps(m.group(2))
                if snap["wds"]["ambr_ul_mbps"] is None:
                    snap["wds"]["ambr_ul_mbps"] = _parse_rate_mbps(m.group(3))
                continue
            m = re.match(r"^Granted QoS\s*:\s*Max DL=(.+?)\s+UL=(.+?)\s{2,}GBR", stripped)
            if m:
                if snap["wds"]["ambr_dl_mbps"] is None:
                    snap["wds"]["ambr_dl_mbps"] = _parse_rate_mbps(m.group(1))
                if snap["wds"]["ambr_ul_mbps"] is None:
                    snap["wds"]["ambr_ul_mbps"] = _parse_rate_mbps(m.group(2))
                continue
            m = re.match(r"^Carrier AMBR\s*:\s*(.+?)(?:\s{2,}\(.+\))?$", stripped)
            if m:
                ambr_m = re.match(r"^([^/]+?)\s*/\s*([^/]+?)$", m.group(1).strip())
                if ambr_m:
                    dl = _parse_rate_mbps(ambr_m.group(1))
                    ul = _parse_rate_mbps(ambr_m.group(2))
                    if dl is not None:
                        snap["wds"]["ambr_dl_mbps"] = dl
                    if ul is not None:
                        snap["wds"]["ambr_ul_mbps"] = ul
                continue
            m = re.match(r"^Live 5QI / QCI\s*:\s*(.+)$", stripped)
            if m:
                q5 = re.search(r"5QI=(\d+)", m.group(1))
                qc = re.search(r"QCI=(\d+)", m.group(1))
                if q5:
                    snap["wds"]["five_qi"] = int(q5.group(1))
                if qc:
                    snap["wds"]["qci"] = int(qc.group(1))
                continue
            m = re.match(r"^NR Meas \(0xB97F\):\s*(.+)$", stripped)
            if m:
                for item in re.finditer(r"\[([SN])\]PCI=(\d+)/CH=(\d+)/(-?[0-9.]+dBm|-)/(-?[0-9.]+dB|-)", m.group(1)):
                    if item.group(1) == "N":
                        neighbors.append({
                            "rat": "nr",
                            "band": None,
                            "arfcn": int(item.group(3)),
                            "pci": int(item.group(2)),
                            "rsrp": _opt_float(item.group(4)),
                            "rsrq": _opt_float(item.group(5)),
                            "sinr": None,
                        })
            continue

        if section == "Signal":
            m = re.match(r"^Strength\s*:\s*(\d+)%$", stripped)
            if m:
                snap["signal"]["strength_pct"] = int(m.group(1))
                continue
            m = re.match(r"^NR5G\s*:\s*RSRP=(.+?)\s{2,}RSRQ=(.+?)\s{2,}SNR=(.+)$", stripped)
            if m:
                snap["signal"]["nr"] = {
                    "rsrp": _opt_float(m.group(1)),
                    "rsrq": _opt_float(m.group(2)),
                    "sinr": _opt_float(m.group(3)),
                }
                continue
            m = re.match(r"^LTE\s*:\s*RSRP=(.+?)\s{2,}RSRQ=(.+?)\s{2,}SNR=(.+?)\s{2,}RSSI=(.+)$", stripped)
            if m:
                snap["signal"]["lte"] = {
                    "rsrp": _opt_float(m.group(1)),
                    "rsrq": _opt_float(m.group(2)),
                    "sinr": _opt_float(m.group(3)),
                    "rssi": _opt_float(m.group(4)),
                }
                continue
            m = re.match(r"^WCDMA\s*:\s*RSSI=(.+?)\s{2,}RSCP=(.+?)\s{2,}ECIO=(.+)$", stripped)
            if m:
                snap["signal"]["wcdma"] = {
                    "rssi": _opt_float(m.group(1)),
                    "rscp": _opt_float(m.group(2)),
                    "ecio": _opt_float(m.group(3)),
                }
                continue
            m = re.match(r"^GSM\s*:\s*RSSI=(.+)$", stripped)
            if m:
                snap["signal"]["gsm"] = {"rssi": _opt_float(m.group(1))}
            continue

        if section == "Cell Location":
            m = re.match(
                r"^NR5G Cell\s*:\s*PLMN=(\d+)-(\d+)\s+TAC=(\d+)\s+GCI=(0x[0-9a-fA-F]+|\d+)\s+PCI=(\d+)\s+ARFCN=(\d+|-)\s+RSRP=(-?[0-9.]+)\s+dBm\s+RSRQ=(-?[0-9.]+)\s+dB\s+SNR=(-?[0-9.]+)\s+dB$",
                stripped,
            )
            if m:
                snap["cell_location"]["nr"] = {
                    "mcc": m.group(1),
                    "mnc": m.group(2),
                    "tac": int(m.group(3)),
                    "gci": _parse_hex_or_int(m.group(4)),
                    "pci": int(m.group(5)),
                    "arfcn": _opt_int(m.group(6)),
                    "rsrp": float(m.group(7)),
                    "rsrq": float(m.group(8)),
                    "sinr": float(m.group(9)),
                }
                continue
            m = re.match(r"^NR5G ARFCN\s*:\s*(\d+)$", stripped)
            if m:
                snap["cell_location"]["nr"] = {"arfcn": int(m.group(1))}
                continue
            m = re.match(
                r"^LTE Cell\s*:\s*PLMN=(\d+)-(\d+)\s+TAC=(\d+)\s+GCI=(0x[0-9a-fA-F]+|\d+)\s+EARFCN=(\d+)\s+PCI=(\d+)\s+Idle=(\S+)\s+IntraNeighbors=(\d+)$",
                stripped,
            )
            if m:
                snap["cell_location"]["lte"] = {
                    "mcc": m.group(1),
                    "mnc": m.group(2),
                    "tac": int(m.group(3)),
                    "gci": _parse_hex_or_int(m.group(4)),
                    "earfcn": int(m.group(5)),
                    "pci": int(m.group(6)),
                    "idle": m.group(7).lower() == "true",
                }
                continue
            m = re.match(
                r"^\[LTE (?:Intra|Inter)\]\s*EARFCN=(\d+)\s+PCI=(\d+)\s+RSRP=(-?[0-9.]+)\s+dBm\s+RSRQ=(-?[0-9.]+)\s+dB\s+RSSI=(-?[0-9.]+)\s+dBm$",
                stripped,
            )
            if m:
                neighbors.append({
                    "rat": "lte",
                    "band": None,
                    "arfcn": int(m.group(1)),
                    "pci": int(m.group(2)),
                    "rsrp": float(m.group(3)),
                    "rsrq": float(m.group(4)),
                    "sinr": None,
                })
                continue
            m = re.match(
                r"^Cell Fallback\s*:\s*ARFCN=(\d+|-)\s+TAC=(\d+|-)\s+CID=(0x[0-9a-fA-F]+|\d+|-)\s+PCI=(\d+|-)$",
                stripped,
            )
            if m:
                snap["cell_location"]["fallback"] = {
                    "arfcn": _opt_int(m.group(1)),
                    "tac": _opt_int(m.group(2)),
                    "cid": _parse_hex_or_int(m.group(3)),
                    "pci": _opt_int(m.group(4)),
                }
            continue

        if section.startswith("PHY Channel"):
            m = re.match(r"^Summary\s*:\s*RAT=(.+?)\s{2,}PCI=(\d+|-)\s{2,}BW=(.+?)\s{2,}extra_u16=(\d+|-)$", stripped)
            if m:
                bw_part = m.group(3).strip()
                bw_part = re.sub(r"\s*\(enum\s+\d+\)$", "", bw_part)
                snap["phy_channel"] = {
                    "rat": _clean_str(m.group(1)),
                    "pci": _opt_int(m.group(2)),
                    "bandwidth": bw_part if bw_part not in ("-", "Unknown") else None,
                    "bw_mhz": _parse_bw_mhz(bw_part),
                }
            continue

        if section == "Warnings":
            m = re.match(r"^!\s*(.+)$", stripped)
            if m:
                snap["warnings"].append(m.group(1).strip())

    carriers = eff_carriers if eff_carriers else rf_bands
    if not carriers and lte_ca_cells:
        carriers = lte_ca_cells
    elif carriers and lte_ca_cells:
        for ca in lte_ca_cells:
            matched = False
            for c in carriers:
                if c["rat"] == "LTE" and c["arfcn"] == ca["arfcn"]:
                    if c.get("pci") is None:
                        c["pci"] = ca["pci"]
                    if c.get("bw_mhz") is None:
                        c["bw_mhz"] = ca["bw_mhz"]
                        c["bandwidth"] = ca["bandwidth"]
                    if c.get("state") is None:
                        c["state"] = ca["state"]
                    matched = True
                    break
            if not matched:
                carriers.append(ca)
    snap["carriers"] = carriers
    snap["cell_location"]["neighbors"] = neighbors

    reg_code = snap["serving"]["registration_code"]
    sim_reject = (snap["serving"]["sim_reject"] or "").lower()
    if reg_code in (1, 5):
        sim_state = "ready"
    elif "absent" in sim_reject or "no sim" in sim_reject:
        sim_state = "absent"
    elif "pin" in sim_reject or "puk" in sim_reject or "lock" in sim_reject:
        sim_state = "locked"
    elif reg_code in (0, 2, 3):
        sim_state = "ready"
    else:
        sim_state = "unknown"
    snap["sim_state"] = sim_state
    _last_reg_state[slot] = sim_state

    nr_cl = snap["cell_location"]["nr"] or {}
    lte_cl = snap["cell_location"]["lte"] or {}
    fb_cl = snap["cell_location"]["fallback"] or {}
    tac_val = nr_cl.get("tac") or lte_cl.get("tac") or snap["serving"]["nr_tac"] or snap["serving"]["lte_tac"] or fb_cl.get("tac")
    cid_val = nr_cl.get("gci") or lte_cl.get("gci") or snap["serving"]["nr_cell_id"] or snap["serving"]["lte_cell_id"] or fb_cl.get("cid")
    snap["serving"]["tac_hex"] = _format_hex_no_prefix(tac_val)
    snap["serving"]["cid_hex"] = _format_hex_no_prefix(cid_val)

    return snap


def read_qmi_status(slot: int) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "invalid SIM slot"}
    now = time.monotonic()
    with _cache_lock:
        cached = _qmi_cache.get(slot)
        if cached and (now - cached[0]) < CACHE_TTL_SEC:
            return cached[1]

    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return {"ok": False, "slot": slot, "error": f"{QMI_MENU_BIN} not found or not executable"}

    rc, out, err = _run_cmd([qmi_bin, "status", "--sim", str(slot + 1)], timeout=QMI_TIMEOUT_SEC)
    if rc != 0:
        return {"ok": False, "slot": slot, "error": _last_line(err or out, f"exit {rc}")}

    result = parse_qmi_snapshot(out, slot)

    # Stage 1.5 enrichment: dmail operator/PLMN + cached SIM/equipment identity.
    dmail_info = read_dmail_info()
    slot_dmail = next((s for s in dmail_info.get("sim_states", []) if s.get("slot") == slot), None)
    if slot_dmail:
        if not result["serving"]["operator"] and slot_dmail.get("operator"):
            result["serving"]["operator"] = slot_dmail["operator"]
        if not result["serving"]["plmn"] and slot_dmail.get("plmn"):
            plmn = str(slot_dmail["plmn"])
            result["serving"]["plmn"] = plmn
            if len(plmn) >= 5:
                result["serving"]["mcc"] = plmn[:3]
                result["serving"]["mnc"] = plmn[3:]
    elif dmail_info.get("active_slot") == slot:
        if not result["serving"]["operator"] and dmail_info.get("operator"):
            result["serving"]["operator"] = dmail_info["operator"]
        if not result["serving"]["plmn"] and dmail_info.get("plmn"):
            result["serving"]["plmn"] = dmail_info["plmn"]

    ident = read_sim_ident(slot, dmail_info)
    # Derive PLMN from IMSI prefix if still missing.
    if not result["serving"]["plmn"] and ident.get("imsi"):
        imsi = ident["imsi"]
        result["serving"]["plmn"] = imsi[:5]
        result["serving"]["mcc"] = imsi[:3]
        result["serving"]["mnc"] = imsi[3:5]

    result["ident"] = ident
    result["imeis"] = read_imeis()
    # Fallback for modem model/fw when DMS section was omitted by bixi-qmi-menu.
    if not result["firmware"].get("model"):
        rc_m, out_m, _ = _run_cmd([qmi_bin, "raw", "0x02", "0x0022"], timeout=3.0)
        if rc_m == 0:
            ok_m, tlvs_m = parse_qmi_raw_tlvs(out_m)
            if ok_m and 0x01 in tlvs_m:
                result["firmware"]["model"] = _clean_str(tlvs_m[0x01].rstrip(b"\x00").decode("ascii", errors="ignore"))
    if not result["firmware"].get("revision") and not result["firmware"].get("sw_version"):
        rc_r, out_r, _ = _run_cmd([qmi_bin, "raw", "0x02", "0x0023"], timeout=3.0)
        if rc_r == 0:
            ok_r, tlvs_r = parse_qmi_raw_tlvs(out_r)
            if ok_r and 0x01 in tlvs_r:
                result["firmware"]["revision"] = _clean_str(tlvs_r[0x01].rstrip(b"\x00").decode("ascii", errors="ignore"))
    result["dmail"] = {
        "available": dmail_info.get("available", False),
        "active_slot": dmail_info.get("active_slot"),
        "data_enabled": dmail_info.get("data_enabled"),
        "data_state": dmail_info.get("data_state"),
        "data_interface": dmail_info.get("data_interface"),
        "data_apn": dmail_info.get("data_apn"),
        "data_dns": dmail_info.get("data_dns", []),
        "data_since": dmail_info.get("data_since"),
        "sim_states": dmail_info.get("sim_states", []),
    }

    with _cache_lock:
        _qmi_cache[slot] = (time.monotonic(), result)
    return result


# -------------------------------------------------------------------- Hotspot

def parse_hostapd_conf(text: str) -> dict[str, Any]:
    """Extract non-secret fields from /run/bixi-hotspot/hostapd.conf."""
    out: dict[str, Any] = {}
    chwidth = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "channel" and v.isdigit():
            out["channel"] = v
        elif k == "country_code" and re.fullmatch(r"[A-Z]{2}", v) and v != "00":
            out["country"] = v
        elif k == "ssid" and v:
            out["ssid"] = v
        elif k == "ignore_broadcast_ssid" and v in ("0", "1"):
            out["hidden"] = v == "1"
        elif k == "interface" and v:
            out["iface"] = v
        elif k == "hw_mode":
            out["hw_mode"] = v
        elif k == "op_class":
            out["op_class"] = v
        elif k in ("eht_oper_chwidth", "he_oper_chwidth", "vht_oper_chwidth") and v.isdigit():
            chwidth = int(v)
    if chwidth is not None:
        out["width"] = {0: "20/40 MHz", 1: "80 MHz", 2: "160 MHz", 3: "320 MHz"}.get(chwidth)
    return out


def _parse_hostapd_conf_secret(text: str) -> dict[str, str]:
    """Extract start parameters (including password) for local stop/restart only."""
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in ("ssid", "wpa_passphrase", "sae_password", "ignore_broadcast_ssid", "hw_mode", "op_class", "ieee80211be", "ieee80211ax", "wpa_key_mgmt"):
            out[k] = v
    return out


def parse_hostapd_cli_status(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_line in text.splitlines():
        if "=" not in raw_line:
            continue
        k, v = raw_line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "state":
            out["state"] = v
        elif k == "channel" and v.isdigit():
            out["channel"] = v
        elif k == "freq" and v.isdigit():
            out["freq"] = int(v)
        elif k in ("country_code", "reg_domain") and re.fullmatch(r"[A-Z]{2}", v) and v != "00":
            out["country"] = v
        elif k == "ssid[0]" and v:
            out["ssid"] = v
        elif k == "num_sta[0]" and v.isdigit():
            out["clients_count"] = int(v)
    return out


def _read_iw_country() -> str | None:
    iw_bin = _find_bin(IW_BIN, ("/sbin/iw", "/usr/bin/iw"))
    if not iw_bin:
        return None
    rc, out, _ = _run_cmd([iw_bin, "reg", "get"], timeout=2.0)
    if rc != 0:
        return None
    m = re.search(r"^country\s+([A-Z]{2}):", out, re.MULTILINE)
    if m and m.group(1) != "00":
        return m.group(1)
    return None


def read_hotspot_status() -> dict[str, Any]:
    status_path = HOTSPOT_DIR / "status.json"
    conf_path = HOTSPOT_DIR / "hostapd.conf"
    ctrl_dir = HOTSPOT_DIR / "hostapd"
    leases_path = HOTSPOT_DIR / "dnsmasq.leases"
    data: dict[str, Any] = {
        "ok": True,
        "active": False,
        "iface": None,
        "band": None,
        "standard": None,
        "ssid": None,
        "security": None,
        "hidden": False,
        "channel": None,
        "country": None,
        "freq": None,
        "width": None,
        "clients_count": None,
        "leases": [],
    }
    try:
        if status_path.is_file():
            raw = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("active", "iface", "band", "standard", "ssid", "security", "hidden", "channel", "country"):
                    if k in raw and raw[k] is not None:
                        data[k] = raw[k]
    except (OSError, json.JSONDecodeError) as exc:
        data["status_error"] = str(exc)

    if conf_path.is_file():
        try:
            conf = parse_hostapd_conf(conf_path.read_text(encoding="utf-8", errors="replace"))
            for k in ("channel", "country", "ssid", "hidden", "iface", "width"):
                if data.get(k) is None and conf.get(k) is not None:
                    data[k] = conf[k]
            saved_now = _load_saved_hotspot_config()
            if not saved_now.get("ssid") or (saved_now.get("security", "wpa2") != "open" and len(str(saved_now.get("password", ""))) < 8):
                cap = _capture_hotspot_config()
                if cap and cap.get("ssid"):
                    _save_hotspot_config(cap)
        except OSError as exc:
            data["conf_error"] = str(exc)

    hapd_cli = _find_bin(HOSTAPD_CLI_BIN, ("/usr/sbin/hostapd_cli", "/sbin/hostapd_cli"))
    if hapd_cli and ctrl_dir.is_dir():
        rc, out, _ = _run_cmd([hapd_cli, "-p", str(ctrl_dir), "status"], timeout=2.0)
        if rc == 0 and out:
            live = parse_hostapd_cli_status(out)
            if live.get("channel"):
                data["channel"] = live["channel"]
            if live.get("freq") is not None:
                data["freq"] = live["freq"]
            if live.get("country"):
                data["country"] = live["country"]
            if live.get("ssid") and not data.get("ssid"):
                data["ssid"] = live["ssid"]
            if live.get("clients_count") is not None:
                data["clients_count"] = live["clients_count"]
            if live.get("state") == "ENABLED":
                data["active"] = True

    if not data.get("country"):
        reg_country = _read_iw_country()
        if reg_country:
            data["country"] = reg_country

    try:
        if leases_path.is_file():
            for line in leases_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                try:
                    expires = int(parts[0])
                except ValueError:
                    expires = 0
                data["leases"].append({
                    "expires": expires,
                    "mac": parts[1].lower(),
                    "ip": parts[2],
                    "host": None if parts[3] == "*" else parts[3],
                })
    except OSError as exc:
        data["leases_error"] = str(exc)

    return data


_MAC_RE = re.compile(r"^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


def _hotspot_iface() -> str:
    st_iface = None
    try:
        status_path = HOTSPOT_DIR / "status.json"
        if status_path.is_file():
            raw = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                st_iface = raw.get("iface")
    except (OSError, json.JSONDecodeError):
        pass
    conf = {}
    try:
        conf_path = HOTSPOT_DIR / "hostapd.conf"
        if conf_path.is_file():
            conf = parse_hostapd_conf(conf_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    for cand in (st_iface, conf.get("iface")):
        if isinstance(cand, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", cand):
            return cand
    return "wlan0"


def _parse_iw_txpower(text: str) -> int | float | None:
    m = re.search(r"\btxpower\s+([0-9]+(?:\.[0-9]+)?)\s+dBm", text or "", re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    return int(val) if val.is_integer() else val


def _hotspot_txpower(iface: str | None = None) -> int | float | None:
    iw_bin = _find_bin(IW_BIN, ("/sbin/iw", "/usr/bin/iw"))
    if not iw_bin:
        return None
    dev = iface or _hotspot_iface()
    rc, out, _ = _run_cmd([iw_bin, "dev", dev, "info"], timeout=3.0)
    if rc != 0:
        return None
    return _parse_iw_txpower(out)


def _parse_valid_dbm(val: str) -> int | None:
    sm = re.search(r"(-?\d+)", val or "")
    if not sm:
        return None
    v = int(sm.group(1))
    return v if -120 <= v < 0 else None


def _parse_iw_station_dump(text: str) -> list[dict[str, Any]]:
    stations: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    sig_parts: dict[str, int | None] = {}

    def finalize_station() -> None:
        if cur is None:
            return
        ack_sig = next(
            (v for v in (sig_parts.get("avg_ack"), sig_parts.get("last_ack"), sig_parts.get("ack_compat")) if v is not None),
            None,
        )
        best_sig = next(
            (
                v
                for v in (
                    sig_parts.get("signal_avg"),
                    sig_parts.get("signal"),
                    sig_parts.get("avg_ack"),
                    sig_parts.get("last_ack"),
                    sig_parts.get("ack_compat"),
                )
                if v is not None
            ),
            None,
        )
        cur["ack_signal"] = ack_sig
        cur["signal"] = cur["signal_dbm"] = best_sig
        stations.append(cur)

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        m = re.match(r"^Station\s+((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})\s*\(", line)
        if m:
            finalize_station()
            sig_parts = {
                "signal_avg": None,
                "signal": None,
                "avg_ack": None,
                "last_ack": None,
                "ack_compat": None,
            }
            cur = {
                "mac": m.group(1).lower(),
                "ip": None,
                "hostname": None,
                "host": None,
                "signal": None,
                "signal_dbm": None,
                "ack_signal": None,
                "tx_rate": None,
                "rx_rate": None,
                "tx_rate_mbps": None,
                "rx_rate_mbps": None,
                "tx_bytes": 0,
                "rx_bytes": 0,
                "downlink_bytes": 0,
                "uplink_bytes": 0,
                "downlink_mbps": None,
                "uplink_mbps": None,
                "connected_time": 0,
                "uptime": 0,
                "inactive_time_ms": None,
            }
            continue
        if cur is None or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if key == "tx bitrate":
            mrate = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*MBit/s", val)
            v = float(mrate.group(1)) if mrate else None
            if v is not None and v.is_integer():
                v = int(v)
            cur["tx_rate"] = cur["tx_rate_mbps"] = cur["downlink_mbps"] = v
        elif key == "rx bitrate":
            mrate = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*MBit/s", val)
            v = float(mrate.group(1)) if mrate else None
            if v is not None and v.is_integer():
                v = int(v)
            cur["rx_rate"] = cur["rx_rate_mbps"] = cur["uplink_mbps"] = v
        elif key == "signal avg":
            if sig_parts["signal_avg"] is None:
                sig_parts["signal_avg"] = _parse_valid_dbm(val)
        elif key == "signal":
            if sig_parts["signal"] is None:
                sig_parts["signal"] = _parse_valid_dbm(val)
        elif key == "avg ack signal":
            if sig_parts["avg_ack"] is None:
                sig_parts["avg_ack"] = _parse_valid_dbm(val)
        elif key == "last ack signal":
            if sig_parts["last_ack"] is None:
                sig_parts["last_ack"] = _parse_valid_dbm(val)
        elif key in ("ack signal", "ack_signal"):
            if sig_parts["ack_compat"] is None:
                sig_parts["ack_compat"] = _parse_valid_dbm(val)
        elif key in ("tx bytes", "rx bytes"):
            nm = re.match(r"^(\d+)", val)
            if nm:
                cur[key.replace(" ", "_")] = int(nm.group(1))
                if key == "tx bytes":
                    cur["downlink_bytes"] = int(nm.group(1))
                else:
                    cur["uplink_bytes"] = int(nm.group(1))
        elif key == "connected time":
            tm = re.search(r"(\d+)\s*seconds?", val)
            if tm:
                cur["connected_time"] = cur["uptime"] = int(tm.group(1))
        elif key == "inactive time":
            im = re.search(r"(\d+)\s*ms", val)
            if im:
                cur["inactive_time_ms"] = int(im.group(1))
    finalize_station()
    return stations


def hotspot_clients() -> dict[str, Any]:
    """Return live Wi-Fi stations enriched with dnsmasq lease IP/hostname."""
    iface = _hotspot_iface()
    st = read_hotspot_status()
    leases: dict[str, dict[str, Any]] = {}
    for row in st.get("leases") or []:
        if isinstance(row, dict) and isinstance(row.get("mac"), str):
            leases[row["mac"].lower()] = row

    stations: list[dict[str, Any]] = []
    iw_bin = _find_bin(IW_BIN, ("/sbin/iw", "/usr/bin/iw"))
    station_error = None
    if iw_bin:
        rc, out, err = _run_cmd([iw_bin, "dev", iface, "station", "dump"], timeout=4.0)
        if rc == 0:
            stations = _parse_iw_station_dump(out)
        else:
            station_error = _last_line(err or out, "iw station dump failed")
    else:
        station_error = "iw not found"

    if iface and any(item.get("signal") is None for item in stations):
        hapd_cli = _find_bin(HOSTAPD_CLI_BIN, ("/usr/sbin/hostapd_cli", "/sbin/hostapd_cli"))
        ctrl_dir = HOTSPOT_DIR / "hostapd"
        if hapd_cli and ctrl_dir.is_dir():
            for item in stations:
                mac = item.get("mac") or ""
                if item.get("signal") is not None or not _MAC_RE.fullmatch(mac):
                    continue
                rc, out, _ = _run_cmd([hapd_cli, "-p", str(ctrl_dir), "-i", iface, "sta", mac], timeout=2.0)
                if rc != 0 or not out:
                    continue
                for line in out.splitlines():
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip().lower() == "signal":
                        sig = _parse_valid_dbm(v.strip())
                        if sig is not None:
                            item["signal"] = item["signal_dbm"] = sig
                        break

    for item in stations:
        lease = leases.get(item["mac"])
        if lease:
            item["ip"] = lease.get("ip")
            item["hostname"] = lease.get("host")
            item["host"] = lease.get("host")
    return {
        "ok": True,
        "iface": iface,
        "active": bool(st.get("active")),
        "clients": stations,
        "clients_count": len(stations),
        "count": len(stations),
        "ts": int(time.time()),
        **({"warning": station_error} if station_error and stations else {}),
    }


def hotspot_kick(raw_mac: Any) -> dict[str, Any]:
    if not isinstance(raw_mac, str) or not _MAC_RE.fullmatch(raw_mac.strip()):
        return {"ok": False, "error": "invalid MAC address"}
    mac = raw_mac.strip().lower()
    hapd_cli = _find_bin(HOSTAPD_CLI_BIN, ("/usr/sbin/hostapd_cli", "/sbin/hostapd_cli"))
    if not hapd_cli:
        return {"ok": False, "error": "hostapd_cli not found"}
    ctrl_dir = HOTSPOT_DIR / "hostapd"
    rc, out, err = _run_cmd([hapd_cli, "-p", str(ctrl_dir), "deauthenticate", mac], timeout=5.0)
    if rc != 0 or "FAIL" in out.upper():
        return {"ok": False, "error": _last_line(err or out, "deauthenticate failed")}
    return {"ok": True, "mac": mac}


def _set_hotspot_txpower(raw_val: Any, iface: str | None = None) -> tuple[bool, int | float | str | None, str | None]:
    """Set txpower to auto or 5..23 dBm; returns (ok, normalized_value, error)."""
    if raw_val is None:
        return True, None, None
    iw_bin = _find_bin(IW_BIN, ("/sbin/iw", "/usr/bin/iw"))
    if not iw_bin:
        return False, None, "iw not found"
    dev = iface or _hotspot_iface()
    if isinstance(raw_val, str) and raw_val.strip().lower() == "auto":
        rc, out, err = _run_cmd([iw_bin, "dev", dev, "set", "txpower", "auto"], timeout=4.0)
        if rc != 0:
            return False, None, _last_line(err or out, "set txpower auto failed")
        return True, "auto", None
    val: int | None = None
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        val = raw_val
    elif isinstance(raw_val, str) and re.fullmatch(r"\d{1,2}", raw_val.strip()):
        val = int(raw_val.strip())
    if val is None or val < 5 or val > 23:
        return False, None, "发射功率必须为 auto 或 5-23 dBm"
    rc, out, err = _run_cmd([iw_bin, "dev", dev, "set", "txpower", "fixed", str(val * 100)], timeout=4.0)
    if rc != 0:
        return False, None, _last_line(err or out, "set txpower failed")
    return True, val, None


def _capture_hotspot_config() -> dict[str, Any] | None:
    status_path = HOTSPOT_DIR / "status.json"
    conf_path = HOTSPOT_DIR / "hostapd.conf"
    cfg: dict[str, Any] = {}
    if status_path.is_file():
        try:
            raw = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("ssid", "band", "standard", "security", "hidden"):
                    if k in raw:
                        cfg[k] = raw[k]
        except (OSError, json.JSONDecodeError):
            pass
    if conf_path.is_file():
        try:
            sec_cfg = _parse_hostapd_conf_secret(conf_path.read_text(encoding="utf-8", errors="replace"))
            if "ssid" not in cfg and "ssid" in sec_cfg:
                cfg["ssid"] = sec_cfg["ssid"]
            if "hidden" not in cfg and "ignore_broadcast_ssid" in sec_cfg:
                cfg["hidden"] = sec_cfg["ignore_broadcast_ssid"] == "1"
            if "band" not in cfg:
                if sec_cfg.get("op_class") == "133":
                    cfg["band"] = "6ghz"
                elif sec_cfg.get("hw_mode") == "a":
                    cfg["band"] = "a"
                elif sec_cfg.get("hw_mode") == "g":
                    cfg["band"] = "bg"
            if "standard" not in cfg:
                if sec_cfg.get("ieee80211be") == "1":
                    cfg["standard"] = "7"
                elif sec_cfg.get("ieee80211ax") == "1":
                    cfg["standard"] = "6"
                else:
                    cfg["standard"] = "5"
            if "security" not in cfg:
                km = sec_cfg.get("wpa_key_mgmt", "")
                if "SAE" in km:
                    cfg["security"] = "wpa3"
                elif "WPA-PSK" in km:
                    cfg["security"] = "wpa2"
                else:
                    cfg["security"] = "open"
            if cfg.get("security") == "wpa3" and sec_cfg.get("sae_password"):
                cfg["password"] = sec_cfg["sae_password"]
            elif sec_cfg.get("wpa_passphrase"):
                cfg["password"] = sec_cfg["wpa_passphrase"]
        except OSError:
            pass
    return cfg if cfg.get("ssid") else None


def _write_wireless_regdom(country: str, path: Path | None = None) -> tuple[bool, str | None]:
    code = str(country or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code) or code == "00":
        return False, "invalid country code"
    if path is not None:
        target = Path(path)
    elif "BIXI_WIRELESS_REGDOM_PATH" in os.environ and os.environ["BIXI_WIRELESS_REGDOM_PATH"].strip():
        target = Path(os.environ["BIXI_WIRELESS_REGDOM_PATH"].strip())
    else:
        target = WIRELESS_REGDOM_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if target.is_file():
            existing = target.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in existing:
                if re.match(r"^[ \t]*WIRELESS_REGDOM=", line):
                    lines.append("#" + line)
                else:
                    lines.append(line)
        lines.append(f'WIRELESS_REGDOM="{code}"')
        body = "\n".join(lines) + "\n"
        tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True, None
    except OSError as exc:
        return False, f"failed to update {target}: {exc}"


def _save_hotspot_config(cfg: dict[str, Any]) -> None:
    try:
        HOTSPOT_SAVED.parent.mkdir(parents=True, exist_ok=True)
        tmp = HOTSPOT_SAVED.parent / f".{HOTSPOT_SAVED.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, HOTSPOT_SAVED)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


def _load_saved_hotspot_config() -> dict[str, Any]:
    if HOTSPOT_SAVED.is_file():
        try:
            raw = json.loads(HOTSPOT_SAVED.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, ValueError):
            pass
    if HOTSPOT_SAVED_LEGACY != HOTSPOT_SAVED and HOTSPOT_SAVED_LEGACY.is_file():
        try:
            raw = json.loads(HOTSPOT_SAVED_LEGACY.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _save_hotspot_config(raw)
                return raw
        except (OSError, ValueError):
            pass
    return {}


def hotspot_set(on: bool) -> dict[str, Any]:
    ctl = _find_bin(HOTSPOT_CTL)
    if not ctl:
        return {"ok": False, "error": f"{HOTSPOT_CTL} not found or not executable"}
    if not on:
        cfg = _capture_hotspot_config()
        if cfg:
            _save_hotspot_config(cfg)
        rc, out, err = _run_cmd([ctl, "stop"], timeout=CMD_TIMEOUT_SEC)
        if rc != 0:
            return {"ok": False, "error": _last_line(err or out, f"hotspot stop failed (exit {rc})")}
        _hotspot_idle_wake.set()
        _sync_owrt_lan_binding()
        return {"ok": True, "active": False, "hotspot": read_hotspot_status()}

    cfg = _load_saved_hotspot_config() or None
    if not cfg:
        cfg = _capture_hotspot_config()
        if cfg and cfg.get("ssid"):
            _save_hotspot_config(cfg)
    if not cfg or not cfg.get("ssid"):
        return {"ok": False, "error": "首次开启请先在「网络 → 无线热点」设置热点名称与密码并保存"}

    ssid = str(cfg["ssid"])
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in ssid) or len(ssid.encode("utf-8")) > 32:
        return {"ok": False, "error": "invalid saved SSID"}
    band = str(cfg.get("band", "a"))
    if band not in ("bg", "a", "6ghz"):
        band = "a"
    std = str(cfg.get("standard", "7"))
    if std not in ("5", "6", "7"):
        std = "6"
    sec = str(cfg.get("security", "wpa2"))
    if sec not in ("wpa2", "wpa3", "open"):
        return {"ok": False, "error": "invalid saved hotspot security"}
    hidden = "1" if cfg.get("hidden") else "0"
    cmd = [ctl, "start", ssid, band, std, sec, hidden]
    if sec != "open":
        pw = str(cfg.get("password", ""))
        if len(pw) < 8:
            return {"ok": False, "error": "尚未保存热点密码，请先在「网络 → 无线热点」填写密码并保存一次"}
        cmd.append(pw)
    rc, out, err = _run_cmd(cmd, timeout=20.0)
    if rc != 0:
        _hotspot_idle_wake.set()
        _sync_owrt_lan_binding()
        return {"ok": False, "error": _last_line(err or out, f"hotspot start failed (exit {rc})")}
    if cfg.get("txpower") is not None:
        _set_hotspot_txpower(cfg.get("txpower"))
    _hotspot_idle_wake.set()
    _sync_owrt_lan_binding()
    return {"ok": True, "active": True, "hotspot": read_hotspot_status()}


def hotspot_config_get() -> dict[str, Any]:
    st = read_hotspot_status()
    live = _capture_hotspot_config() or {}
    saved = _load_saved_hotspot_config()
    merged = {**saved, **live}
    pw = str(merged.get('password') or '')
    clients_info = hotspot_clients() if st.get("active") and st.get("clients_count") is None else None
    txpower = _hotspot_txpower()
    if txpower is None and merged.get("txpower") not in (None, "auto"):
        txpower = merged.get("txpower")
    return {
        'ok': True,
        'active': bool(st.get('active')),
        'ssid': st.get('ssid') or merged.get('ssid') or 'XiaomiMIXFlip2',
        'band': st.get('band') or merged.get('band') or 'a',
        'standard': str(st.get('standard') or merged.get('standard') or '7'),
        'security': st.get('security') or merged.get('security') or 'wpa2',
        'hidden': bool(st.get('hidden') if st.get('active') else merged.get('hidden', False)),
        'country': st.get('country') or merged.get('country') or '',
        'channel': st.get('channel'),
        'freq': st.get('freq'),
        'width': st.get('width'),
        'clients_count': clients_info['clients_count'] if clients_info is not None else st.get('clients_count'),
        'txpower': txpower,
        'iface': st.get('iface') or _hotspot_iface(),
        'has_password': len(pw) >= 8,
    }


def hotspot_config_set(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {'ok': False, 'error': 'invalid hotspot payload'}
    ctl = _find_bin(HOTSPOT_CTL)
    if not ctl:
        return {'ok': False, 'error': f'{HOTSPOT_CTL} not found or not executable'}
    live = _capture_hotspot_config() or {}
    saved = _load_saved_hotspot_config()
    base = {**saved, **live}

    enabled = _parse_bool(payload.get('enabled', True))
    if enabled is None:
        return {'ok': False, 'error': 'enabled must be boolean'}
    ssid = str(payload.get('ssid') if payload.get('ssid') is not None else base.get('ssid', 'XiaomiMIXFlip2')).strip()
    if not ssid or any(ord(ch) < 32 or ord(ch) == 127 for ch in ssid) or len(ssid.encode('utf-8')) > 32:
        return {'ok': False, 'error': '热点名称无效（1-32字节，不能含控制字符）'}
    band = str(payload.get('band') or base.get('band') or 'a')
    if band not in ('bg', 'a', '6ghz'):
        return {'ok': False, 'error': '频段必须为 bg / a / 6ghz'}
    std = str(payload.get('standard') or base.get('standard') or '7')
    if std not in ('5', '6', '7'):
        return {'ok': False, 'error': 'Wi-Fi 标准必须为 5 / 6 / 7'}
    sec = str(payload.get('security') or base.get('security') or 'wpa2')
    if sec not in ('wpa2', 'wpa3', 'open'):
        return {'ok': False, 'error': '加密方式必须为 wpa2 / wpa3 / open'}
    if band == '6ghz' and sec != 'wpa3':
        if sec == 'open':
            return {'ok': False, 'error': '6 GHz 频段必须使用 WPA3 加密'}
        sec = 'wpa3'
    hidden_b = _parse_bool(payload.get('hidden', base.get('hidden', False)))
    if hidden_b is None:
        hidden_b = False
    country = str(payload.get('country') or '').strip().upper()
    if country and (not re.fullmatch(r'[A-Z]{2}', country) or country == '00'):
        return {'ok': False, 'error': '国家码必须为两位大写字母（如 CN / JP / US）'}

    tx_req = payload.get('txpower') if 'txpower' in payload else base.get('txpower')
    if tx_req is not None and tx_req != '':
        if isinstance(tx_req, str) and tx_req.strip().lower() == 'auto':
            tx_req = 'auto'
        else:
            tx_int = None
            if isinstance(tx_req, int) and not isinstance(tx_req, bool):
                tx_int = tx_req
            elif isinstance(tx_req, str) and re.fullmatch(r'[0-9]{1,2}', tx_req.strip()):
                tx_int = int(tx_req.strip())
            if tx_int is None or tx_int < 5 or tx_int > 23:
                return {'ok': False, 'error': '发射功率必须为 auto 或 5-23 dBm'}
            tx_req = tx_int
    else:
        tx_req = None

    pw_raw = payload.get('password')
    if sec == 'open':
        pw = ''
    elif isinstance(pw_raw, str) and pw_raw != '':
        if len(pw_raw) < 8 or len(pw_raw) > 63 or '|' in pw_raw or any(ord(c) < 32 or ord(c) > 126 for c in pw_raw):
            return {'ok': False, 'error': '密码需为 8-63 位可见 ASCII 字符（不能含 |）'}
        pw = pw_raw
    else:
        pw = str(base.get('password') or '')
        if len(pw) < 8:
            return {'ok': False, 'error': '首次启用加密热点请输入至少 8 位密码'}

    new_cfg = {
        'ssid': ssid,
        'band': band,
        'standard': std,
        'security': sec,
        'hidden': hidden_b,
        'country': country or base.get('country') or '',
        'password': pw,
        'txpower': tx_req,
    }
    _save_hotspot_config(new_cfg)

    if country:
        ok_reg, err_reg = _write_wireless_regdom(country)
        if not ok_reg:
            return {'ok': False, 'error': err_reg or '写入国家码配置 /etc/conf.d/wireless-regdom 失败'}
        iw_bin = _find_bin(IW_BIN, ('/sbin/iw', '/usr/bin/iw'))
        if iw_bin:
            rc_reg, out_reg, err_reg = _run_cmd([iw_bin, 'reg', 'set', country], timeout=3.0)
            if rc_reg != 0:
                print(
                    f"bixi-owrt-bridge: iw reg set {country} failed (exit {rc_reg}): "
                    f"{_last_line(err_reg or out_reg, 'unknown error')}",
                    file=sys.stderr,
                )

    if not enabled:
        rc, out, err = _run_cmd([ctl, 'stop'], timeout=CMD_TIMEOUT_SEC)
        if rc != 0:
            return {'ok': False, 'error': _last_line(err or out, f'hotspot stop failed (exit {rc})')}
        _hotspot_idle_wake.set()
        _sync_owrt_lan_binding()
        return {'ok': True, 'config': hotspot_config_get()}

    cmd = [ctl, 'start', ssid, band, std, sec, '1' if hidden_b else '0']
    if sec != 'open':
        cmd.append(pw)
    rc, out, err = _run_cmd(cmd, timeout=25.0)
    if rc != 0:
        _hotspot_idle_wake.set()
        _sync_owrt_lan_binding()
        return {'ok': False, 'error': _last_line(err or out, f'hotspot start failed (exit {rc})')}
    if tx_req is not None:
        ok_tx, _norm_tx, err_tx = _set_hotspot_txpower(tx_req)
        if not ok_tx:
            _hotspot_idle_wake.set()
            _sync_owrt_lan_binding()
            return {'ok': False, 'error': err_tx or '发射功率设置失败', 'config': hotspot_config_get()}
    _hotspot_idle_wake.set()
    _sync_owrt_lan_binding()
    return {'ok': True, 'config': hotspot_config_get()}


# ---- Wi-Fi QR code and idle auto-sleep ----

HOTSPOT_IDLE_FILE = Path(os.environ.get("BIXI_HOTSPOT_IDLE_STATE", "/var/lib/bixi-owrt/hotspot-idle.json"))
_hotspot_idle_lock = threading.Lock()
_hotspot_idle_rt: dict[str, float | None] = {"active_since": None, "zero_since": None, "last_stop": None}
_hotspot_idle_wake = threading.Event()


def _wifi_qr_escape(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ch in ('\\', ';', ',', ':', '"'):
            out.append('\\')
        out.append(ch)
    return ''.join(out)


def hotspot_qr() -> dict[str, Any]:
    """Build a standard WIFI: QR payload without ever logging credentials."""
    saved = _load_saved_hotspot_config()
    live = _capture_hotspot_config() or {}
    cfg = {**saved, **live}
    ssid = str(cfg.get('ssid') or '')
    if not ssid or any(ord(c) < 32 or ord(c) == 127 for c in ssid) or len(ssid.encode('utf-8')) > 32:
        return {'ok': False, 'error': 'no valid hotspot SSID available'}
    sec_name = str(cfg.get('security') or 'wpa2').lower()
    is_open = sec_name == 'open'
    pw = str(cfg.get('password') or '')
    if not is_open and not pw:
        return {'ok': False, 'error': 'hotspot password unavailable'}
    qr_type = 'nopass' if is_open else 'WPA'
    parts = [f"WIFI:T:{qr_type}", f"S:{_wifi_qr_escape(ssid)}"]
    if not is_open:
        parts.append(f"P:{_wifi_qr_escape(pw)}")
    if cfg.get('hidden'):
        parts.append("H:true")
    qr_text = ';'.join(parts) + ';;'

    result: dict[str, Any] = {
        'ok': True,
        'ssid': ssid,
        'security': 'open' if is_open else sec_name,
        'hidden': bool(cfg.get('hidden')),
        'qr_text': qr_text,
        'qr_format': 'wifi',
        'png_base64': None,
        'mime': None,
    }
    qrencode = _find_bin('qrencode', ('/usr/bin/qrencode', '/usr/local/bin/qrencode'))
    if qrencode:
        try:
            # Feed payload via stdin so the passphrase never appears in argv or logs.
            proc = subprocess.run(
                [qrencode, '-t', 'PNG', '-o', '-', '-s', '6', '-m', '2'],
                input=qr_text.encode('utf-8'), capture_output=True, timeout=10.0,
                check=False, env=SAFE_ENV,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
                result['png_base64'] = base64.b64encode(proc.stdout).decode('ascii')
                result['mime'] = 'image/png'
            else:
                result['png_error'] = 'qrencode render failed'
        except (OSError, subprocess.TimeoutExpired):
            result['png_error'] = 'qrencode render unavailable'
    return result


def _valid_idle_minutes(raw: Any) -> int | None:
    val: int | None = None
    if isinstance(raw, int) and not isinstance(raw, bool):
        val = raw
    elif isinstance(raw, str) and re.fullmatch(r'\d{1,3}', raw.strip()):
        val = int(raw.strip())
    if val is None or (val != 0 and not 5 <= val <= 120):
        return None
    return val


def _is_external_power() -> bool:
    try:
        entries = list(POWER_SUPPLY_DIR.iterdir())
    except OSError:
        return False
    for entry in entries:
        try:
            kind = (entry / 'type').read_text(encoding='utf-8').strip().lower()
            if kind == 'battery':
                status = (entry / 'status').read_text(encoding='utf-8').strip().lower()
                if status == 'charging':
                    return True
            elif (entry / 'online').is_file() and (entry / 'online').read_text(encoding='utf-8').strip() == '1':
                return True
        except OSError:
            continue
    return False


def hotspot_idle_get() -> dict[str, Any]:
    saved = _read_json_file(HOTSPOT_IDLE_FILE) or {}
    minutes = _valid_idle_minutes(saved.get('minutes', 0))
    if minutes is None:
        minutes = 0
    with _hotspot_idle_lock:
        active_since = _hotspot_idle_rt.get('active_since')
        last_stop = _hotspot_idle_rt.get('last_stop')
    return {
        'ok': True,
        'minutes': minutes,
        'enabled': minutes > 0,
        'active_for_sec': max(0, int(time.monotonic() - active_since)) if active_since else 0,
        'last_stop_ts': int(last_stop) if last_stop else None,
        'charging': _is_external_power(),
    }


def hotspot_idle_set(minutes: Any) -> dict[str, Any]:
    val = _valid_idle_minutes(minutes)
    if val is None:
        return {'ok': False, 'error': 'minutes must be 0 or 5..120'}
    try:
        _write_json_file(HOTSPOT_IDLE_FILE, {'minutes': val})
    except OSError:
        return {'ok': False, 'error': 'failed to save hotspot idle setting'}
    if val == 0:
        with _hotspot_idle_lock:
            _hotspot_idle_rt.update(active_since=None, zero_since=None)
    _hotspot_idle_wake.set()
    return hotspot_idle_get()


def _hotspot_idle_tick(now: float | None = None) -> bool:
    saved = _read_json_file(HOTSPOT_IDLE_FILE) or {}
    minutes = _valid_idle_minutes(saved.get('minutes', 0))
    if not minutes:
        return False
    now_mono = time.monotonic() if now is None else now
    st = read_hotspot_status()
    active = bool(st.get('active'))
    with _hotspot_idle_lock:
        if not active:
            _hotspot_idle_rt.update(active_since=None, zero_since=None)
            return False
        if _hotspot_idle_rt.get('active_since') is None:
            _hotspot_idle_rt['active_since'] = now_mono
        active_for = now_mono - float(_hotspot_idle_rt['active_since'])
    if active_for < 300.0:
        return False
    if _is_external_power():
        return False

    clients_info = hotspot_clients() if st.get('clients_count') is None else None
    client_count = clients_info['clients_count'] if clients_info is not None else st.get('clients_count')
    try:
        client_count = int(client_count)
    except (TypeError, ValueError):
        return False
    stations = clients_info.get('clients', []) if clients_info is not None else []
    all_idle_timeout = False
    if client_count > 0 and stations and len(stations) == client_count:
        idle_ms = [s.get('inactive_time_ms') for s in stations if isinstance(s, dict)]
        all_idle_timeout = all(isinstance(v, (int, float)) and v >= minutes * 60000 for v in idle_ms)

    with _hotspot_idle_lock:
        if client_count == 0:
            if _hotspot_idle_rt.get('zero_since') is None:
                _hotspot_idle_rt['zero_since'] = now_mono
        else:
            _hotspot_idle_rt['zero_since'] = None
        zero_for = (now_mono - float(_hotspot_idle_rt['zero_since'])) if _hotspot_idle_rt.get('zero_since') is not None else 0.0

    # Zero-client grace after 300s, or all associated stations idle beyond timeout.
    if not (client_count == 0 or all_idle_timeout):
        return False
    ctl = _find_bin(HOTSPOT_CTL)
    if not ctl:
        return False
    rc, _, _ = _run_cmd([ctl, 'stop'], timeout=CMD_TIMEOUT_SEC)
    if rc != 0:
        return False
    with _hotspot_idle_lock:
        _hotspot_idle_rt.update(active_since=None, zero_since=None, last_stop=time.time())
    _sync_owrt_lan_binding()
    return True


def _hotspot_idle_loop() -> None:
    while True:
        try:
            _hotspot_idle_tick()
            _accel_reconcile()
        except Exception:
            # Never let a background power-saving tick kill the daemon or log secrets.
            pass
        _hotspot_idle_wake.wait(30.0)
        _hotspot_idle_wake.clear()


# ------------------------------------------------------------------------ SMS

def _open_dmail_db_ro() -> sqlite3.Connection:
    if not DMAIL_DB.is_file():
        raise FileNotFoundError(f"{DMAIL_DB} not found")
    return sqlite3.connect(f"file:{DMAIL_DB}?mode=ro", uri=True, timeout=3.0)


def _db_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _sms_status_label(outgoing: int, read_flag: int, state: str) -> str:
    if not outgoing:
        return "unread" if not read_flag else "read"
    st = (state or "sent").strip().lower()
    if st == "delivered":
        return "deliv"
    if st == "undelivered":
        return "undeliv"
    return st[:7]


def _sms_row_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    msg_id, peer, outgoing, text, ts, state, read_flag, slot = row
    out_int = 1 if outgoing else 0
    txt = text or ""
    preview = re.sub(r"[\r\n\t]+", " ", txt).strip()[:80]
    return {
        "id": int(msg_id),
        "slot": max(0, int(slot) - 1),
        "peer": str(peer or ""),
        "dir": "out" if out_int else "in",
        "status": _sms_status_label(out_int, int(read_flag or 0), str(state or "")),
        "state": str(state or ""),
        "read": bool(read_flag),
        "time": int(ts or 0),
        "time_iso": _format_iso_ts(int(ts or 0)),
        "preview": preview,
        "text": txt,
    }


def _query_sms_rows(slot: int, limit: int | None = None, offset: int = 0, incoming_only: bool = False, asc: bool = False) -> tuple[list[dict[str, Any]], int, int, int]:
    """Return (rows, total, unread, max_id) for slot 0|1."""
    conn = _open_dmail_db_ro()
    try:
        cols = _db_columns(conn, "messages")
        has_blocked = "blocked" in cols
        has_slot = "slot" in cols
        where_parts: list[str] = []
        params: list[Any] = []
        if has_blocked:
            where_parts.append("blocked = 0")
        if has_slot:
            where_parts.append("slot = ?")
            params.append(slot + 1)
        elif slot != 0:
            return ([], 0, 0, 0)
        base_where = " WHERE " + " AND ".join(where_parts) if where_parts else ""
        total = int(conn.execute(f"SELECT COUNT(*) FROM messages{base_where}", params).fetchone()[0])
        unread_where = (base_where + " AND " if base_where else " WHERE ") + "outgoing = 0 AND read = 0"
        unread = int(conn.execute(f"SELECT COUNT(*) FROM messages{unread_where}", params).fetchone()[0])
        max_id = int(conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM messages{base_where}", params).fetchone()[0])

        row_where_parts = list(where_parts)
        row_params = list(params)
        if incoming_only:
            row_where_parts.append("outgoing = 0")
        row_where = " WHERE " + " AND ".join(row_where_parts) if row_where_parts else ""
        slot_expr = "slot" if has_slot else "1"
        order = "ASC" if asc else "DESC"
        sql = f"SELECT id, peer, outgoing, text, time, state, read, {slot_expr} FROM messages{row_where} ORDER BY time {order}, id {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            row_params.extend([limit, offset])
        rows = [_sms_row_dict(r) for r in conn.execute(sql, row_params).fetchall()]
        return (rows, total, unread, max_id)
    finally:
        conn.close()


def sms_list(slot: int, page: int) -> dict[str, Any]:
    if page < 1:
        page = 1
    try:
        _, total, unread, max_id = _query_sms_rows(slot, limit=0, offset=0)
        pages = max(1, (total + SMS_PAGE_SIZE - 1) // SMS_PAGE_SIZE)
        if page > pages:
            page = pages
        offset = (page - 1) * SMS_PAGE_SIZE
        rows, _, _, _ = _query_sms_rows(slot, limit=SMS_PAGE_SIZE, offset=offset)
        # Omit full body in list view to keep responses compact.
        for r in rows:
            r.pop("text", None)
        return {
            "ok": True,
            "slot": slot,
            "page": page,
            "pages": pages,
            "per_page": SMS_PAGE_SIZE,
            "total": total,
            "unread": unread,
            "max_id": max_id,
            "msgs": rows,
        }
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"sms db error: {exc}"}


def sms_show(slot: int, msg_id: int) -> dict[str, Any]:
    try:
        conn = _open_dmail_db_ro()
        try:
            cols = _db_columns(conn, "messages")
            has_slot = "slot" in cols
            slot_expr = "slot" if has_slot else "1"
            row = conn.execute(
                f"SELECT id, peer, outgoing, text, time, state, read, {slot_expr} FROM messages WHERE id = ?",
                (msg_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return {"ok": False, "error": f"message {msg_id} not found"}
        item = _sms_row_dict(row)
        if has_slot and item["slot"] != slot:
            return {"ok": False, "error": f"message {msg_id} belongs to another SIM slot"}
        return {"ok": True, "msg": item}
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"sms db error: {exc}"}


def sms_sync(slot: int, after_id: int = 0) -> dict[str, Any]:
    """Return next page of incoming SMS strictly above after_id (id-ordered)."""
    try:
        all_rows, total, unread, _max_db_id = _query_sms_rows(slot, limit=None, offset=0, incoming_only=True, asc=False)
        pending = sorted((r for r in all_rows if int(r["id"]) > int(after_id or 0)), key=lambda r: int(r["id"]))
        rows = pending[:100]
        cursor = int(rows[-1]["id"]) if rows else int(after_id or 0)
        return {
            "ok": True,
            "slot": slot,
            "total": total,
            "unread": unread,
            "max_id": cursor,
            "has_more": len(pending) > len(rows),
            "messages": rows,
        }
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"sms db error: {exc}"}


def sms_send(slot: int, num: Any, text: Any) -> dict[str, Any]:
    if not isinstance(num, str) or not re.fullmatch(r"\+?[0-9]{1,20}", num):
        return {"ok": False, "error": "invalid phone number"}
    if not isinstance(text, str) or not text:
        return {"ok": False, "error": "empty message"}
    if len(text) > 480:
        return {"ok": False, "error": "message too long (>480 chars)"}
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}

    # dmail Messages1.Send sends on the active SimSlot; refuse silently sending on the wrong SIM.
    dmail_info = read_dmail_info(force=True)
    if dmail_info.get("active_slot") in (0, 1) and dmail_info["active_slot"] != slot:
        return {
            "ok": False,
            "error": f"dmail active SIM is SIM{dmail_info['active_slot'] + 1}; switch active SIM before sending from SIM{slot + 1}",
        }

    rc, out, err = _run_cmd(
        [busctl, "--json=short", "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Messages1", "Send", "ss", num, text],
        timeout=CMD_TIMEOUT_SEC,
    )
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"send failed (exit {rc})")}
    msg_id = None
    try:
        obj = json.loads(out)
        data = obj.get("data") if isinstance(obj, dict) else None
        if isinstance(data, list) and data:
            msg_id = int(data[0])
    except (json.JSONDecodeError, TypeError, ValueError):
        m = re.search(r"\bt\s+(\d+)", out)
        if m:
            msg_id = int(m.group(1))
    return {"ok": True, "id": msg_id, "reply": f"queued id={msg_id}" if msg_id is not None else "queued"}


def sms_delete(slot: int, raw_id: Any) -> dict[str, Any]:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}
    if raw_id == "all":
        try:
            rows, _, _, _ = _query_sms_rows(slot, limit=None, offset=0)
        except (FileNotFoundError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}
        ids = [r["id"] for r in rows]
    else:
        if not isinstance(raw_id, (int, str)) or not re.fullmatch(r"[0-9]+", str(raw_id)):
            return {"ok": False, "error": "invalid message id"}
        ids = [int(raw_id)]

    deleted = 0
    for mid in ids:
        rc, out, err = _run_cmd(
            [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Messages1", "Delete", "t", str(mid)],
            timeout=CMD_TIMEOUT_SEC,
        )
        if rc != 0:
            return {"ok": False, "error": _last_line(err or out, f"delete {mid} failed"), "deleted": deleted}
        deleted += 1
    return {"ok": True, "deleted": deleted}


# ----------------------------------------------------------- Data / SIM switch

def data_set(on: bool) -> dict[str, Any]:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}
    arg = "true" if on else "false"
    rc, out, err = _run_cmd(
        [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Data1", "SetEnabled", "b", arg],
        timeout=CMD_TIMEOUT_SEC,
    )
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"data set failed (exit {rc})")}
    _invalidate_status_caches()
    return {"ok": True, "enabled": on}


def data_sim_set(slot: int) -> dict[str, Any]:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}
    dmail_slot = slot + 1
    rc, out, err = _run_cmd(
        [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Modem1", "SetSimSlot", "y", str(dmail_slot)],
        timeout=CMD_TIMEOUT_SEC,
    )
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"SetSimSlot failed (exit {rc})")}
    _invalidate_status_caches()
    return {"ok": True, "slot": slot, "sim": dmail_slot}


# --------------------------------------------------------------- Network locks

def _parse_pref_bands(val: str) -> str:
    nums = [n for n in re.findall(r"[0-9]+", val or "")]
    return ",".join(nums)


def parse_qmi_prefs(text: str) -> dict[str, Any]:
    """Parse stdout of `bixi-qmi-menu prefs --sim <1|2>`."""
    mode_mask = None
    mode_desc = None
    nr_mode = None
    lte_bands = ""
    nr_sa_bands = ""
    nr_nsa_bands = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        m = re.match(r"^Mode Pref\s*:\s*(.+?)\s*\((0x[0-9a-fA-F]+|-)\)$", line)
        if m:
            mode_desc = m.group(1).strip()
            if m.group(2) != "-":
                mode_mask = int(m.group(2), 16)
            continue
        m = re.match(r"^NR Mode\s*:\s*(.+)$", line)
        if m:
            nr_mode = m.group(1).strip()
            continue
        m = re.match(r"^LTE Bands\s*:\s*(.+)$", line)
        if m:
            lte_bands = "" if m.group(1).strip().lower() == "none" else _parse_pref_bands(m.group(1))
            continue
        m = re.match(r"^NR5G SA Bands\s*:\s*(.+)$", line)
        if m:
            nr_sa_bands = "" if m.group(1).strip().lower() == "none" else _parse_pref_bands(m.group(1))
            continue
        m = re.match(r"^NR5G NSA Bands\s*:\s*(.+)$", line)
        if m:
            nr_nsa_bands = "" if m.group(1).strip().lower() == "none" else _parse_pref_bands(m.group(1))
            continue

    # Map QMI rat_mode bitmask (LTE=0x10, NR5G=0x40, UMTS=0x08, GSM=0x04) + nr_mode -> mu300 label
    if mode_mask == 0x0010:
        label = "4g"
    elif mode_mask == 0x0040:
        label = "sa"
    elif mode_mask is not None and (mode_mask & 0x0040):
        if nr_mode == "SA Only":
            label = "sa"
        elif nr_mode == "NSA Only":
            label = "nsa"
        else:
            label = "auto"
    else:
        label = "auto"

    endc = "1" if nr_mode in ("SA + NSA", "NSA Only") else "0"
    nr_locked = nr_sa_bands or nr_nsa_bands
    return {
        "mode": {
            "label": label,
            "work": f"{mode_mask:#06x}" if mode_mask is not None else "",
            "gran": nr_mode or "",
            "m1": "",
            "prim": "0",
            "desc": mode_desc or "",
        },
        "endc": endc,
        "lte": {"locked": lte_bands, "raw": lte_bands},
        "nr": {"locked": nr_locked, "raw": f"sa={nr_sa_bands};nsa={nr_nsa_bands}"},
        "caps": {"nr": nr_locked, "lte": lte_bands},
    }


def parse_cell_lock_status(text: str) -> list[str]:
    """Parse stdout of `bixi-qmi-menu cell-lock-status --sim <1|2>`."""
    cells: list[str] = []
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("LTE Cell Lock"):
            section = "lte"
            continue
        if line.startswith("NR Cell Lock"):
            section = "nr"
            continue
        if section == "lte":
            m = re.match(r"^EARFCN=(\d+)\s+(?:\([^)]*\)\s+)?PCI=(\d+)$", line)
            if m:
                cells.append(f"lte:{m.group(1)},{m.group(2)}")
        elif section == "nr":
            m = re.match(r"^ARFCN=(\d+)\s+PCI=(\d+)\b", line)
            if m:
                cells.append(f"nr:{m.group(1)},{m.group(2)}")
                continue
            m = re.match(r"^ARFCN=(\d+)\s+SCS=", line)
            if m:
                cells.append(f"nr:{m.group(1)},0")
    return cells


BAND_LOCKS_FILE = Path(os.environ.get("BIXI_BAND_LOCKS_STATE", "/var/lib/bixi-owrt/band-locks.json"))
BAND_CAPS_CACHE_SEC = 300.0


def _band_csv_from_list(raw: Any) -> str | None:
    if isinstance(raw, str):
        if raw.strip().lower() in ("", "none", "auto", "default"):
            return ""
        parts = re.findall(r"\d+", raw)
        try:
            nums = [int(x) for x in parts]
        except ValueError:
            return None
    elif isinstance(raw, list):
        nums = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, int):
                return None
            nums.append(item)
    else:
        return None
    if any(n < 1 or n > 1024 for n in nums):
        return None
    return ",".join(str(n) for n in sorted(set(nums)))


def _read_band_caps(slot: int) -> dict[str, str]:
    now = time.monotonic()
    with _cache_lock:
        cached = _band_caps_cache.get(slot)
        if cached and (now - cached[0]) < BAND_CAPS_CACHE_SEC:
            return dict(cached[1])
    empty = {"lte": "", "nr": ""}
    qmi_bin = _find_bin(QMI_MENU_BIN)
    caps = dict(empty)
    if qmi_bin:
        rc, out, _ = _run_cmd([qmi_bin, "band-caps", "--sim", str(slot + 1), "--json"], timeout=QMI_TIMEOUT_SEC)
        if rc == 0 and out.strip():
            obj: Any = None
            for line in reversed(out.splitlines()):
                s = line.strip()
                if s.startswith("{"):
                    try:
                        obj = json.loads(s)
                        break
                    except json.JSONDecodeError:
                        continue
            if isinstance(obj, dict) and obj.get("ok", True) is not False:
                src = obj.get("caps") if isinstance(obj.get("caps"), dict) else obj
                lte = _band_csv_from_list(src.get("lte"))
                nr = _band_csv_from_list(src.get("nr"))
                caps = {"lte": lte or "", "nr": nr or ""}
            else:
                # Graceful text fallback for transitional CLI builds.
                lte_m = re.search(r"^LTE\s+Caps?\s*:\s*(.+)$", out, re.MULTILINE | re.IGNORECASE)
                nr_m = re.search(r"^NR(?:5G)?\s+Caps?\s*:\s*(.+)$", out, re.MULTILINE | re.IGNORECASE)
                caps = {
                    "lte": _band_csv_from_list(lte_m.group(1)) or "" if lte_m else "",
                    "nr": _band_csv_from_list(nr_m.group(1)) or "" if nr_m else "",
                }
    with _cache_lock:
        _band_caps_cache[slot] = (now, dict(caps))
    return caps


def _band_lock_entries() -> dict[str, Any]:
    raw = _read_json_file(BAND_LOCKS_FILE) or {}
    slots = raw.get("slots")
    return slots if isinstance(slots, dict) else {}


def _band_lock_entry(slot: int) -> dict[str, Any]:
    entry = _band_lock_entries().get(str(slot))
    return entry if isinstance(entry, dict) else {}


def _save_band_lock_entry(slot: int, patch: dict[str, Any]) -> None:
    slots = _band_lock_entries()
    merged = dict(slots.get(str(slot))) if isinstance(slots.get(str(slot)), dict) else {}
    merged.update(patch)
    slots[str(slot)] = merged
    _write_json_file(BAND_LOCKS_FILE, {"version": 1, "slots": slots})


def lock_get(slot: int) -> dict[str, Any]:
    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return {"ok": False, "error": f"{QMI_MENU_BIN} not found or not executable"}
    rc, out, err = _run_cmd([qmi_bin, "prefs", "--sim", str(slot + 1)], timeout=QMI_TIMEOUT_SEC)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"prefs failed (exit {rc})")}
    parsed = parse_qmi_prefs(out)
    cells: list[str] = []
    rc_c, out_c, _ = _run_cmd([qmi_bin, "cell-lock-status", "--sim", str(slot + 1)], timeout=QMI_TIMEOUT_SEC)
    if rc_c == 0:
        cells = parse_cell_lock_status(out_c)
    caps = _read_band_caps(slot)
    entry = _band_lock_entry(slot)
    auto_apply = 1 if entry.get("auto_apply", True) else 0
    dm = read_dmail_info()
    return {
        "ok": True,
        "ts": int(time.time()),
        "auto_apply": auto_apply,
        "mode": parsed["mode"],
        "endc": parsed["endc"],
        "lte": parsed["lte"],
        "nr": parsed["nr"],
        "cell": cells[0] if cells else "",
        "cells": cells,
        "write_caps": dict(caps),
        "caps": dict(caps),
        "ims_managed": True,
        "ims_state": dm.get("ims") if dm.get("active_slot") in (None, slot) else None,
        "volte": None,
        "vonr": None,
    }


def _infer_nr_params(slot: int, arfcn: int) -> tuple[int, int | None]:
    """Infer (scs_khz, band) for NR cell lock from live snapshot when omitted."""
    scs = 120 if arfcn >= 2016667 else 30
    band = None
    snap = read_qmi_status(slot)
    if snap.get("ok"):
        for c in snap.get("carriers", []):
            if c.get("rat") in ("NR", "NR5G") and c.get("band"):
                band = int(c["band"])
                if c.get("arfcn") == arfcn:
                    break
    return scs, band


def lock_set(slot: int, kind: Any, val: Any) -> dict[str, Any]:
    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return {"ok": False, "error": f"{QMI_MENU_BIN} not found or not executable"}
    k = str(kind or "").strip()
    v = str(val or "").strip()
    sim_args = ["--sim", str(slot + 1)]

    if k == "mode":
        if v == "auto":
            cmd = [qmi_bin, "set-mode", "auto", "--nr", "sa+nsa", *sim_args]
        elif v == "4g":
            cmd = [qmi_bin, "set-mode", "lte-only", *sim_args]
        elif v == "sa":
            cmd = [qmi_bin, "set-mode", "nr-lte", "--nr", "sa", *sim_args]
        elif v == "nsa":
            cmd = [qmi_bin, "set-mode", "nr-lte", "--nr", "nsa", *sim_args]
        else:
            return {"ok": False, "error": f"unsupported mode value: {v}"}
    elif k == "endc":
        if v == "on":
            cmd = [qmi_bin, "set-mode", "nr-lte", "--nr", "sa+nsa", *sim_args]
        elif v == "off":
            cmd = [qmi_bin, "set-mode", "nr-lte", "--nr", "sa", *sim_args]
        else:
            return {"ok": False, "error": f"unsupported endc value: {v}"}
    elif k == "reset":
        cmd = [qmi_bin, "restore", *sim_args]
    elif k == "cell":
        if v in ("", "auto", "off", "all"):
            cmd = [qmi_bin, "unlock-cell", "all", *sim_args]
        elif v == "lte":
            cmd = [qmi_bin, "unlock-cell", "lte", *sim_args]
        elif v == "nr":
            cmd = [qmi_bin, "unlock-cell", "nr", *sim_args]
        elif re.fullmatch(r"lte:[0-9]+,[0-9]+", v):
            earfcn_s, pci_s = v[4:].split(",", 1)
            pci = int(pci_s)
            if pci > 503:
                return {"ok": False, "error": "LTE PCI must be 0..503"}
            cmd = [qmi_bin, "lock-lte", earfcn_s, pci_s, *sim_args]
        elif re.fullmatch(r"nr:[0-9]+,[0-9]+(?:,[0-9]+)?(?:,[0-9]+)?", v):
            parts = [int(p) for p in v[3:].split(",")]
            arfcn, pci = parts[0], parts[1]
            if pci > 1007:
                return {"ok": False, "error": "NR PCI must be 0..1007"}
            inferred_scs, inferred_band = _infer_nr_params(slot, arfcn)
            scs = parts[2] if len(parts) >= 3 else inferred_scs
            band = parts[3] if len(parts) >= 4 else inferred_band
            if scs not in (15, 30, 60, 120, 240):
                return {"ok": False, "error": "NR SCS must be 15/30/60/120/240"}
            if band is None:
                return {"ok": False, "error": "NR cell lock with PCI requires band (nr:arfcn,pci,scs,band)"}
            cmd = [qmi_bin, "lock-nr", str(arfcn), str(pci), "--scs", str(scs)]
            cmd.extend(["--band", str(band)])
            cmd.extend(sim_args)
        else:
            return {"ok": False, "error": f"unsupported cell lock value: {v}"}
    elif k in ("lte", "nr"):
        if not isinstance(val, str):
            return {"ok": False, "error": "band lock value must be a comma-separated band string"}
        raw = v.strip().lower()
        if raw in ("", "auto", "default"):
            band_arg = "default"
            saved_val = ""
        elif re.fullmatch(r"[0-9]{1,4}(?:,[0-9]{1,4})*", v.strip()):
            nums = [int(x) for x in v.strip().split(",")]
            if any(n < 1 or n > 1024 for n in nums):
                return {"ok": False, "error": "band number out of range"}
            band_arg = ",".join(str(n) for n in sorted(set(nums)))
            saved_val = band_arg
        else:
            return {"ok": False, "error": f"invalid band list: {v[:80]}"}
        if k == "lte":
            cmd = [qmi_bin, "set-bands", band_arg, "keep", "keep", *sim_args]
        else:
            cmd = [qmi_bin, "set-bands", "keep", band_arg, band_arg, *sim_args]
    elif k == "auto_apply":
        on = _parse_bool(val)
        if on is None:
            return {"ok": False, "error": "auto_apply must be on/off"}
        try:
            _save_band_lock_entry(slot, {"auto_apply": on})
        except OSError:
            return {"ok": False, "error": "failed to save band auto_apply setting"}
        return {"ok": True, "kind": k, "val": "on" if on else "off", "auto_apply": 1 if on else 0}
    elif k in ("volte", "vonr"):
        return {"ok": False, "error": f"lock kind '{k}' is not supported by bixi-qmi-menu yet"}
    else:
        return {"ok": False, "error": f"unknown lock kind: {k}"}

    timeout = 45.0 if k in ("lte", "nr") else CMD_TIMEOUT_SEC
    rc, out, err = _run_cmd(cmd, timeout=timeout)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"lock command failed (exit {rc})")}
    if k in ("lte", "nr"):
        try:
            _save_band_lock_entry(slot, {k: saved_val})
        except OSError:
            return {"ok": False, "error": "band lock applied but saving state failed"}
    elif k == "reset":
        try:
            _save_band_lock_entry(slot, {"lte": "", "nr": ""})
        except OSError:
            pass
    _invalidate_status_caches(slot)
    return {"ok": True, "kind": k, "val": v, "output": _last_line(out, "ok")}


def _replay_band_locks() -> None:
    for key, entry in _band_lock_entries().items():
        if key not in ("0", "1") or not isinstance(entry, dict) or not entry.get("auto_apply", True):
            continue
        slot = int(key)
        for kind in ("lte", "nr"):
            val = entry.get(kind)
            if isinstance(val, str) and val and re.fullmatch(r"[0-9]+(?:,[0-9]+)*", val):
                lock_set(slot, kind, val)


def plmn_scan(slot: int, rat: Any = "auto") -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    rat_s = str(rat or "auto").strip().lower()
    if rat_s not in ("auto", "nr", "lte"):
        return {"ok": False, "error": "rat must be auto, nr, or lte"}
    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return {"ok": False, "error": f"{QMI_MENU_BIN} not found or not executable"}
    cmd = [qmi_bin, "plmn-scan", "--rat", rat_s, "--json", "--sim", str(slot + 1)]
    rc, out, err = _run_cmd(cmd, timeout=65.0)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"plmn-scan failed (exit {rc})")}
    obj: Any = None
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                break
            except json.JSONDecodeError:
                continue
    if obj is None:
        try:
            obj = json.loads(out)
        except json.JSONDecodeError:
            obj = None
    if isinstance(obj, list):
        obj = {"ok": True, "items": obj}
    if not isinstance(obj, dict) or obj.get("ok") is False or not isinstance(obj.get("items"), list):
        detail = obj.get("error") if isinstance(obj, dict) and isinstance(obj.get("error"), str) else None
        return {"ok": False, "error": detail or "plmn_scan_invalid_reply"}
    items = [dict(x) for x in obj["items"] if isinstance(x, dict)][:256]
    return {"ok": True, "slot": slot, "rat": rat_s, "count": len(items), "items": items}


def plmn_set(slot: int, mode: Any, mcc: Any = None, mnc: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    mode_s = str(mode or "").strip().lower()
    qmi_bin = _find_bin(QMI_MENU_BIN)
    if not qmi_bin:
        return {"ok": False, "error": f"{QMI_MENU_BIN} not found or not executable"}
    if mode_s == "auto":
        cmd = [qmi_bin, "plmn-select", "auto", "--sim", str(slot + 1)]
        plmn = None
    elif mode_s == "manual":
        mcc_s, mnc_s = str(mcc or "").strip(), str(mnc or "").strip()
        if not re.fullmatch(r"[0-9]{3}", mcc_s) or not re.fullmatch(r"[0-9]{2,3}", mnc_s):
            return {"ok": False, "error": "mcc must be 3 digits and mnc 2-3 digits"}
        cmd = [qmi_bin, "plmn-select", "manual", mcc_s, mnc_s, "--sim", str(slot + 1)]
        plmn = mcc_s + mnc_s
    else:
        return {"ok": False, "error": "mode must be auto or manual"}
    rc, out, err = _run_cmd(cmd, timeout=45.0)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"plmn-select failed (exit {rc})")}
    _invalidate_status_caches(slot)
    return {"ok": True, "mode": mode_s, "plmn": plmn, "output": _last_line(out, "ok")}


# ------------------------------------------------------------------ SIM slots

def read_sim_slots() -> dict[str, Any]:
    dmail_info = read_dmail_info()
    dm_by_slot = {s["slot"]: s for s in dmail_info.get("sim_states", [])}
    slots: list[dict[str, Any]] = []
    for slot, dev in SLOT_DEVICES.items():
        net_path = SYS_NET_DIR / dev
        present = net_path.exists()
        operstate = "unknown"
        if present:
            try:
                operstate = (net_path / "operstate").read_text(encoding="utf-8").strip()
            except OSError:
                pass
        dm = dm_by_slot.get(slot, {})
        slots.append({
            "slot": slot,
            "sim": slot + 1,
            "device": dev,
            "iface_present": present,
            "operstate": operstate,
            "state": dm.get("state") or _last_reg_state.get(slot, "unknown"),
            "operator": dm.get("operator"),
            "plmn": dm.get("plmn"),
            "active": dmail_info.get("active_slot") == slot,
        })
    return {"ok": True, "active_slot": dmail_info.get("active_slot"), "slots": slots}



# ------------------------------------------------------------------ NFC (SN220)

_NFC_NETLINK_GENERIC = 16
_NFC_NLMSG_ERROR = 2
_NFC_NLMSG_DONE = 3
_NFC_NLM_F_REQUEST = 0x01
_NFC_NLM_F_ACK = 0x04
_NFC_NLM_F_DUMP = 0x300
_NFC_GENL_ID_CTRL = 0x10
_NFC_CTRL_CMD_GETFAMILY = 3
_NFC_CTRL_ATTR_FAMILY_ID = 1
_NFC_CTRL_ATTR_FAMILY_NAME = 2
_NFC_CMD_GET_DEVICE = 1
_NFC_CMD_DEV_UP = 2
_NFC_CMD_DEV_DOWN = 3
_NFC_ATTR_DEVICE_INDEX = 1
_NFC_ATTR_DEVICE_NAME = 2
_NFC_ATTR_DEVICE_POWERED = 12
_NFC_STATE_FILE = Path('/var/lib/bixi-owrt/nfc.json')
_nfc_lock = threading.Lock()


def _nfc_nla(attr_type: int, payload: bytes) -> bytes:
    length = 4 + len(payload)
    pad = (-length) & 3
    return struct.pack('HH', length, attr_type) + payload + (b'\x00' * pad)


def _nfc_parse_nlas(buf: bytes) -> dict[int, bytes]:
    attrs: dict[int, bytes] = {}
    off = 0
    while off + 4 <= len(buf):
        length, atype = struct.unpack_from('HH', buf, off)
        if length < 4:
            break
        attrs[atype & 0x3FFF] = buf[off + 4 : off + length]
        off += (length + 3) & ~3
    return attrs


def _nfc_genl_call(sock: socket.socket, seq: int, fam: int, cmd: int, attrs: bytes = b'', dump: bool = False) -> list[dict[int, bytes]]:
    flags = _NFC_NLM_F_REQUEST | (_NFC_NLM_F_DUMP if dump else _NFC_NLM_F_ACK)
    body = struct.pack('BBH', cmd, 1, 0) + attrs
    hdr = struct.pack('IHHII', 16 + len(body), fam, flags, seq, 0)
    sock.send(hdr + body)
    rows: list[dict[int, bytes]] = []
    while True:
        data = sock.recv(16384)
        off = 0
        done = False
        while off + 16 <= len(data):
            mlen, mtype, _mflags, _mseq, _mpid = struct.unpack_from('IHHII', data, off)
            payload = data[off + 16 : off + mlen]
            off += (mlen + 3) & ~3
            if mtype == _NFC_NLMSG_ERROR:
                err = struct.unpack_from('i', payload, 0)[0]
                if err != 0:
                    raise OSError(-err, os.strerror(-err))
                done = True
            elif mtype == _NFC_NLMSG_DONE:
                done = True
            elif len(payload) >= 4:
                rows.append(_nfc_parse_nlas(payload[4:]))
        if done:
            return rows


def _nfc_query_device(sock: socket.socket) -> tuple[int, dict[str, Any]] | None:
    fam_rows = _nfc_genl_call(sock, 1, _NFC_GENL_ID_CTRL, _NFC_CTRL_CMD_GETFAMILY, _nfc_nla(_NFC_CTRL_ATTR_FAMILY_NAME, b'nfc\x00'))
    if not fam_rows or _NFC_CTRL_ATTR_FAMILY_ID not in fam_rows[0]:
        return None
    nfc_fam = struct.unpack('H', fam_rows[0][_NFC_CTRL_ATTR_FAMILY_ID])[0]
    devs = _nfc_genl_call(sock, 2, nfc_fam, _NFC_CMD_GET_DEVICE, dump=True)
    if not devs:
        return None
    da = devs[0]
    idx = struct.unpack('I', da[_NFC_ATTR_DEVICE_INDEX])[0]
    name = da.get(_NFC_ATTR_DEVICE_NAME, b'nfc0').rstrip(b'\x00').decode('utf-8', 'ignore') or 'nfc0'
    powered = 1 if da.get(_NFC_ATTR_DEVICE_POWERED, b'\x00')[0] else 0
    return nfc_fam, {'index': idx, 'device': name, 'enabled': powered}


def nfc_get() -> dict[str, Any]:
    """Read-only SN220 NFC adapter status over Linux NFC Generic Netlink."""
    with _nfc_lock:
        try:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NFC_NETLINK_GENERIC)
        except OSError:
            return {'ok': True, 'supported': 0}
        try:
            sock.bind((0, 0))
            sock.settimeout(3.0)
            res = _nfc_query_device(sock)
            if res is None:
                return {'ok': True, 'supported': 0}
            _, info = res
            return {'ok': True, 'supported': 1, 'device': info['device'], 'enabled': info['enabled']}
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENODEV, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT):
                return {'ok': True, 'supported': 0}
            return {'ok': False, 'error': 'nfc_read_failed', 'detail': str(exc)}
        finally:
            sock.close()


def nfc_set(enabled: bool) -> dict[str, Any]:
    """Power ON/OFF SN220 nfc0 via NCI DEV_UP/DEV_DOWN (never touches FW or eSE)."""
    want = 1 if enabled else 0
    with _nfc_lock:
        try:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NFC_NETLINK_GENERIC)
        except OSError:
            return {'ok': False, 'error': 'nfc_unsupported'}
        try:
            sock.bind((0, 0))
            sock.settimeout(5.0)
            res = _nfc_query_device(sock)
            if res is None:
                return {'ok': False, 'error': 'nfc_unsupported'}
            nfc_fam, info = res
            if info['enabled'] != want:
                cmd = _NFC_CMD_DEV_UP if want else _NFC_CMD_DEV_DOWN
                _nfc_genl_call(sock, 3, nfc_fam, cmd, _nfc_nla(_NFC_ATTR_DEVICE_INDEX, struct.pack('I', info['index'])))
            res2 = _nfc_query_device(sock)
            actual = res2[1]['enabled'] if res2 else want
            try:
                _NFC_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
                _NFC_STATE_FILE.write_text(json.dumps({'enabled': actual, 'ts': int(time.time())}) + '\n', encoding='utf-8')
            except OSError:
                pass
            return {'ok': True, 'supported': 1, 'device': info['device'], 'enabled': actual}
        except OSError as exc:
            return {'ok': False, 'error': 'nfc_apply_failed', 'detail': str(exc)}
        finally:
            sock.close()

# ------------------------------------------------------------------ Host system controls (TTL / TCP CC / CPU / USB role / radio)

TTL_STATE_FILE = Path(os.environ.get("BIXI_TTL_STATE", "/var/lib/bixi-owrt/ttl.json"))
NETPERF_STATE_FILE = Path(os.environ.get("BIXI_NETPERF_STATE", "/var/lib/bixi-owrt/netperf.json"))
CPU_STATE_FILE = Path(os.environ.get("BIXI_CPU_STATE", "/var/lib/bixi-owrt/cpu.json"))
CPU_CORES_STATE_FILE = Path(os.environ.get("BIXI_CPU_CORES_STATE", "/var/lib/bixi-owrt/cpu-cores.json"))
CPU_BASELINE_FILE = Path(os.environ.get("BIXI_CPU_BASELINE", "/run/bixi-owrt/cpu-baseline.json"))
CPU_SYS_DIR = Path(os.environ.get("BIXI_SYS_CPU_DIR", "/sys/devices/system/cpu"))
PROC_SYS_DIR = Path(os.environ.get("BIXI_PROC_SYS_DIR", "/proc/sys"))
USB_ROLE_DIR = Path(os.environ.get("BIXI_USB_ROLE_DIR", "/sys/class/usb_role"))
NFT_BIN = os.environ.get("BIXI_NFT_BIN", "/usr/sbin/nft")
_system_lock = threading.RLock()


def _write_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


# ---- TTL (dedicated nftables table inet bixi_ttl only) ----

def _nft_run(args: list[str]) -> tuple[int, str, str]:
    nft_bin = _find_bin(NFT_BIN, ("/usr/sbin/nft", "/sbin/nft", "/usr/bin/nft"))
    if not nft_bin:
        return 127, "", "nft not found"
    return _run_cmd([nft_bin, *args], timeout=10.0)


def _owrt_default_file() -> Path:
    env_path = os.environ.get("BIXI_OWRT_DEFAULT_FILE")
    if env_path:
        return Path(env_path)
    return OWRT_DEFAULT_FILE


def _owrt_listen_lan_enabled() -> bool:
    """Return True only when /etc/default/bixi-openwrt explicitly enables BIXI_OWRT_LISTEN_LAN."""
    cfg_path = _owrt_default_file()
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    val = ""
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if not s.startswith("BIXI_OWRT_LISTEN_LAN="):
            continue
        rhs = s.split("=", 1)[1].split("#", 1)[0].strip()
        if len(rhs) >= 2 and rhs[0] == rhs[-1] and rhs[0] in ("'", '"'):
            rhs = rhs[1:-1].strip()
        val = rhs
    return val in ("1", "10.42.0.1:80")


def _valid_ap_iface(iface: object) -> str:
    """Validate a wireless AP interface name against the allowlist and IFNAMSIZ - 1 (15 bytes)."""
    if not isinstance(iface, str):
        return ""
    s = iface.strip()
    if not (1 <= len(s) <= 15):
        return ""
    return s if _AP_IFACE_RE.fullmatch(s) else ""


def _hotspot_ap_runtime() -> tuple[bool, str]:
    """Check whether the bixi hotspot AP is genuinely active and return (active, iface)."""
    try:
        st = read_hotspot_status()
    except Exception:
        return False, ""
    if not isinstance(st, dict) or not bool(st.get("active")):
        return False, ""
    iface = _valid_ap_iface(st.get("iface"))
    if not iface:
        return False, ""
    pid_file = HOTSPOT_DIR / "hostapd.pid"
    if not pid_file.is_file():
        return False, ""
    try:
        pid_txt = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        if not re.fullmatch(r"[0-9]+", pid_txt):
            return False, ""
        pid = int(pid_txt)
        if pid <= 0:
            return False, ""
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass
        except OSError:
            return False, ""
        comm_file = PROC_DIR / str(pid) / "comm"
        if not comm_file.is_file():
            return False, ""
        comm = comm_file.read_text(encoding="utf-8", errors="replace").strip().lower()
        if "hostapd" not in comm:
            return False, ""
    except (OSError, ValueError):
        return False, ""
    return True, iface


def build_owrt_guard_nft(allow_lan: bool | None = None, ap_iface: str | None = None) -> str:
    """Return idempotent nftables script restricting TCP :80 to lo and (only when active) the hotspot AP iface."""
    resolved_iface = ""
    if allow_lan is None:
        ap_active, detected_iface = _hotspot_ap_runtime()
        allow_lan = bool(_owrt_listen_lan_enabled() and ap_active)
        if allow_lan:
            resolved_iface = _valid_ap_iface(ap_iface) if ap_iface is not None else _valid_ap_iface(detected_iface)
    elif allow_lan:
        if ap_iface is not None:
            resolved_iface = _valid_ap_iface(ap_iface)
        else:
            ap_active, detected_iface = _hotspot_ap_runtime()
            resolved_iface = _valid_ap_iface(detected_iface) if ap_active else ""
    lines = [
        f"add table inet {OWRT_GUARD_TABLE}",
        f"delete table inet {OWRT_GUARD_TABLE}",
        f"table inet {OWRT_GUARD_TABLE} {{",
        "    chain input {",
        "        type filter hook input priority -10; policy accept;",
        '        tcp dport 80 iifname "lo" accept',
        '        tcp dport 80 iifname "rmnet_data*" drop',
        '        tcp dport 80 iifname "rmnet*" drop',
        '        tcp dport 80 iifname "ccmni*" drop',
        '        tcp dport 80 iifname "wwan*" drop',
        '        tcp dport 80 iifname "Meta" drop',
    ]
    if allow_lan and resolved_iface:
        lines.append(
            f'        tcp dport 80 iifname "{resolved_iface}" ip saddr 10.42.0.0/24 ip daddr 10.42.0.1 accept'
        )
    lines.extend([
        "        tcp dport 80 drop",
        "    }",
        "}",
        "",
    ])
    return "\n".join(lines)


def apply_owrt_guard_nft(allow_lan: bool | None = None, ap_iface: str | None = None) -> tuple[bool, str | None]:
    """Idempotently load inet bixi_owrt_guard to shield OpenWrt uhttpd :80."""
    nft_bin = _find_bin(NFT_BIN, ("/usr/sbin/nft", "/sbin/nft", "/usr/bin/nft"))
    if not nft_bin:
        return False, "nft not found"
    try:
        proc = subprocess.run(
            [nft_bin, "-f", "-"],
            input=build_owrt_guard_nft(allow_lan=allow_lan, ap_iface=ap_iface),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            env=SAFE_ENV,
        )
    except subprocess.TimeoutExpired:
        return False, "nft guard apply timed out"
    except OSError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, _last_line(proc.stderr or proc.stdout, f"nft guard apply failed (exit {proc.returncode})")
    return True, None


def _sync_owrt_lan_binding() -> None:
    """Sync nftables TCP :80 guard and trigger non-blocking OpenWrt uhttpd rebind when LAN mode is enabled."""
    try:
        ok_guard, err_guard = apply_owrt_guard_nft()
        if not ok_guard:
            print(f"bixi-owrt-bridge: owrt guard nft sync failed: {err_guard}", file=sys.stderr)
    except Exception as exc:
        print(f"bixi-owrt-bridge: owrt guard nft sync error: {exc}", file=sys.stderr)
    if not _owrt_listen_lan_enabled():
        return
    systemctl_bin = _find_bin(SYSTEMCTL_BIN, ("/bin/systemctl", "/usr/bin/systemctl"))
    if not systemctl_bin:
        return
    try:
        rc, out, err = _run_cmd([systemctl_bin, "try-restart", "--no-block", "bixi-openwrt.service"], timeout=5.0)
        if rc != 0:
            print(
                f"bixi-owrt-bridge: bixi-openwrt try-restart failed (exit {rc}): "
                f"{_last_line(err or out, 'unknown error')}",
                file=sys.stderr,
            )
    except Exception as exc:
        print(f"bixi-owrt-bridge: bixi-openwrt try-restart error: {exc}", file=sys.stderr)


def _apply_ttl_nft(val: int | None) -> tuple[bool, str | None]:
    """Create/replace only inet bixi_ttl postrouting chain; never touch other tables."""
    # Delete only our own dedicated table first so off/stale rules are fully replaced.
    drc, dout, derr = _nft_run(["delete", "table", "inet", "bixi_ttl"])
    if val is None:
        if drc != 0:
            lrc, _, _ = _nft_run(["list", "table", "inet", "bixi_ttl"])
            if lrc == 0:
                return False, _last_line(derr or dout, "nft delete table failed")
        return True, None
    rc, out, err = _nft_run(["add", "table", "inet", "bixi_ttl"])
    if rc != 0:
        return False, _last_line(err or out, "nft add table failed")
    rc, out, err = _nft_run([
        "add", "chain", "inet", "bixi_ttl", "postrouting",
        "{ type filter hook postrouting priority -150; policy accept; }",
    ])
    if rc != 0:
        _nft_run(["delete", "table", "inet", "bixi_ttl"])
        return False, _last_line(err or out, "nft add chain failed")
    for rule_body in (
        f"oifname {{ rmnet_data0, rmnet_data1 }} meta nfproto ipv4 ip ttl set {val}",
        f"oifname {{ rmnet_data0, rmnet_data1 }} meta nfproto ipv6 ip6 hoplimit set {val}",
    ):
        rc, out, err = _nft_run(["add", "rule", "inet", "bixi_ttl", "postrouting", rule_body])
        if rc != 0:
            _nft_run(["delete", "table", "inet", "bixi_ttl"])
            return False, _last_line(err or out, "nft add rule failed")
    return True, None


def ttl_get() -> dict[str, Any]:
    saved = _read_json_file(TTL_STATE_FILE) or {}
    val = saved.get("value")
    enabled = bool(saved.get("enabled")) and isinstance(val, int) and 1 <= val <= 255
    return {
        "ok": 1,
        "enabled": 1 if enabled else 0,
        "value": val if enabled else None,
        "backend": "nft",
        "mode": "egress",
        "offload": 0,
        "offload_hw": 0,
        "hw_paused": 0,
        "iface": ["rmnet_data0", "rmnet_data1"],
    }


def ttl_set(val: Any) -> dict[str, Any]:
    with _system_lock:
        if val is None:
            return {"ok": 0, "error": "TTL 无效"}
        if isinstance(val, str):
            v = val.strip()
            if v.lower() == "off":
                ival: int | None = None
            elif re.fullmatch(r"[1-9][0-9]{0,2}", v) and 1 <= int(v) <= 255:
                ival = int(v)
            else:
                return {"ok": 0, "error": "TTL 无效"}
        elif isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= 255:
            ival = val
        else:
            return {"ok": 0, "error": "TTL 无效"}
        ok, err = _apply_ttl_nft(ival)
        if not ok:
            return {"ok": 0, "error": "无法应用 TTL 设置", "detail": err}
        try:
            _write_json_file(TTL_STATE_FILE, {"enabled": ival is not None, "value": ival})
        except OSError as exc:
            return {"ok": 0, "error": "无法保存 TTL 设置", "detail": str(exc)}
        return ttl_get()


# ---- TCP congestion control / default qdisc ----

_NETPERF_ALGS = ("default", "cubic", "bbr")


def _sysctl_read(rel: str) -> str:
    try:
        return (PROC_SYS_DIR / rel).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _sysctl_write(rel: str, value: str) -> bool:
    p = PROC_SYS_DIR / rel
    try:
        p.write_text(str(value) + "\n", encoding="utf-8")
        for _ in range(5):
            if _sysctl_read(rel) == str(value):
                return True
            time.sleep(0.02)
        return _sysctl_read(rel) == str(value)
    except OSError:
        return False


def _netperf_available() -> list[str]:
    return [x for x in _sysctl_read("net/ipv4/tcp_available_congestion_control").split() if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", x)]


def netperf_get() -> dict[str, Any]:
    saved = _read_json_file(NETPERF_STATE_FILE) or {}
    cur_alg = _sysctl_read("net/ipv4/tcp_congestion_control")
    cur_qdisc = _sysctl_read("net/core/default_qdisc")
    defaults = saved.get("defaults") if isinstance(saved.get("defaults"), dict) else None
    base_alg = (defaults or {}).get("algorithm") or cur_alg
    base_qdisc = (defaults or {}).get("qdisc") or cur_qdisc
    sel = saved.get("algorithm") if saved.get("algorithm") in _NETPERF_ALGS else "default"
    return {
        "ok": True,
        "supported": bool(cur_alg and cur_qdisc),
        "available": _netperf_available(),
        "current": cur_alg,
        "qdisc": cur_qdisc,
        "selection": sel,
        "defaults": {"algorithm": base_alg, "qdisc": base_qdisc},
    }


def _netperf_apply_selection(selection: str, base_alg: str, base_qdisc: str) -> tuple[bool, str | None]:
    alg = base_alg if selection == "default" else selection
    qdisc = "fq" if selection == "bbr" else base_qdisc
    avail = _netperf_available()
    if alg not in avail:
        return False, "network_unsupported"
    old_alg = _sysctl_read("net/ipv4/tcp_congestion_control")
    old_qdisc = _sysctl_read("net/core/default_qdisc")
    ok_q = _sysctl_write("net/core/default_qdisc", qdisc)
    ok_a = ok_q and _sysctl_write("net/ipv4/tcp_congestion_control", alg)
    if not (ok_q and ok_a):
        rb1 = _sysctl_write("net/ipv4/tcp_congestion_control", old_alg)
        rb2 = _sysctl_write("net/core/default_qdisc", old_qdisc)
        return False, "network_apply_failed" if (rb1 and rb2) else "network_apply_failed_rollback_incomplete"
    return True, None


def netperf_set(algorithm: Any) -> dict[str, Any]:
    with _system_lock:
        if not isinstance(algorithm, str) or algorithm not in _NETPERF_ALGS:
            return {"ok": False, "error": "network_invalid"}
        saved = _read_json_file(NETPERF_STATE_FILE) or {}
        defaults = saved.get("defaults") if isinstance(saved.get("defaults"), dict) else None
        base_alg = (defaults or {}).get("algorithm") or _sysctl_read("net/ipv4/tcp_congestion_control")
        base_qdisc = (defaults or {}).get("qdisc") or _sysctl_read("net/core/default_qdisc")
        ok, err = _netperf_apply_selection(algorithm, base_alg, base_qdisc)
        if not ok:
            return {"ok": False, "error": err or "network_apply_failed"}
        try:
            _write_json_file(NETPERF_STATE_FILE, {
                "version": 1,
                "algorithm": algorithm,
                "defaults": {"algorithm": base_alg, "qdisc": base_qdisc},
            })
        except OSError:
            return {"ok": False, "error": "network_save_failed"}
        return netperf_get()


# ---- SM8750 Oryon IRQ/RPS/XPS and safe nftables flowtable acceleration ----

ACCEL_STATE_FILE = Path(os.environ.get("BIXI_ACCEL_STATE", "/var/lib/bixi-owrt/accel.json"))
MODPROBE_BIN = os.environ.get("BIXI_MODPROBE", "/sbin/modprobe")
ACCEL_TABLE = "bixi_accel"
ACCEL_FLOW_DEVICES = ("rmnet_data0", "rmnet_data1", "wlan0")
_ACCEL_BOOL_KEYS = ("enabled", "flow_offload", "irq_rps", "mihomo_bigcore")


def _accel_saved() -> dict[str, bool]:
    raw = _read_json_file(ACCEL_STATE_FILE) or {}
    out = {"enabled": False, "flow_offload": False, "irq_rps": False, "mihomo_bigcore": False}
    for key in _ACCEL_BOOL_KEYS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    return out


def _meta_iface_present() -> bool:
    if (SYS_NET_DIR / "Meta").exists():
        return True
    try:
        return any(p.name.lower() == "meta" for p in SYS_NET_DIR.iterdir())
    except OSError:
        return False


def _mihomo_pids() -> list[int]:
    pids: list[int] = []
    try:
        entries = list(PROC_DIR.iterdir())
    except OSError:
        return pids
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if comm == "mihomo":
            pids.append(int(entry.name))
    return sorted(pids)


def _accel_flow_paused() -> tuple[bool, bool, bool]:
    meta = _meta_iface_present()
    mihomo = bool(_mihomo_pids())
    return (meta or mihomo), meta, mihomo


def _nft_accel_table_present() -> bool:
    rc, _, _ = _nft_run(["list", "table", "inet", ACCEL_TABLE])
    return rc == 0


def _accel_flow_disable() -> tuple[bool, str | None]:
    rc, out, err = _nft_run(["delete", "table", "inet", ACCEL_TABLE])
    if rc != 0 and _nft_accel_table_present():
        return False, _last_line(err or out, "nft delete bixi_accel failed")
    return True, None


def _accel_flow_enable() -> tuple[bool, str | None]:
    # Device allowlist is strictly physical uplink/LAN interfaces; never include Meta.
    modprobe = _find_bin(MODPROBE_BIN, ("/sbin/modprobe", "/usr/sbin/modprobe", "/bin/modprobe"))
    if modprobe:
        for module in ("nf_flow_table", "nf_flow_table_inet", "nft_flow_offload", "nft_ct"):
            _run_cmd([modprobe, "-q", module], timeout=10.0)
    ok, err = _accel_flow_disable()
    if not ok:
        return False, err
    steps = [
        ["add", "table", "inet", ACCEL_TABLE],
        ["add", "flowtable", "inet", ACCEL_TABLE, "ft",
         "{ hook ingress priority filter - 10; devices = { rmnet_data0, rmnet_data1, wlan0 }; }"],
        ["add", "chain", "inet", ACCEL_TABLE, "forward",
         "{ type filter hook forward priority filter; policy accept; }"],
        ["add", "rule", "inet", ACCEL_TABLE, "forward", "ct state established flow offload @ft"],
    ]
    for args in steps:
        rc, out, err_s = _nft_run(args)
        if rc != 0:
            _accel_flow_disable()
            return False, _last_line(err_s or out, f"nft flowtable step failed (exit {rc})")
    return True, None


def _write_hex_affinity(path: Path, mask_hex: str) -> bool:
    try:
        if not path.is_file():
            return False
        path.write_text(mask_hex + "\n", encoding="utf-8")
        text = path.read_text(encoding="utf-8").strip().splitlines()[-1]
        return int(text.replace(",", ""), 16) == int(mask_hex, 16)
    except (OSError, ValueError, IndexError):
        return False


def _irq_is_parent_controller(controller: str, label: str) -> bool:
    """Identify parent MSI/GIC controller lines rather than child device IRQs."""
    c = controller.lower()
    has_device = bool(re.search(r"ath12k|\bipa(?:\b|[_-]|\d)|\bgsi(?:\b|[_-]|\d)|\bmhi(?:\b|[_-]|\d)", label, re.IGNORECASE))
    if c in ("its", "gic", "gicv2", "gicv3", "gic-its") and not has_device:
        return True
    # A controller-only label such as "MSI 123 Edge" without a device owner.
    return bool(re.fullmatch(r"(?:[A-Za-z0-9_-]+\s+)?(?:MSI|MSI-X)\s*\d*\s*", label))


def parse_sm8750_irq_targets(text: str) -> dict[str, list[int]]:
    """Classify child ath12k (cpu4) and IPA/GSI/MHI (cpu5) IRQ numbers."""
    ath: list[int] = []
    modem: list[int] = []
    for raw in (text or "").splitlines():
        m = re.match(r"^\s*(\d+):\s+(.*)$", raw)
        if not m:
            continue
        irq = int(m.group(1))
        body = m.group(2).split()
        idx = 0
        while idx < len(body) and re.fullmatch(r"(?:\d+|-)", body[idx]):
            idx += 1
        controller = body[idx] if idx < len(body) else ""
        label = " ".join(body[idx + 1:]) if idx < len(body) else body and " ".join(body) or ""
        if _irq_is_parent_controller(controller, label):
            continue
        full = " ".join(body)
        if re.search(r"ath12k", full, re.IGNORECASE):
            ath.append(irq)
        elif re.search(r"(?:\bipa(?:\b|[_-]|\d)|\bgsi(?:\b|[_-]|\d)|\bmhi(?:\b|[_-]|\d))", full, re.IGNORECASE):
            modem.append(irq)
    return {"ath12k": sorted(set(ath)), "ipa": sorted(set(modem))}


def _apply_irq_rps_tuning() -> dict[str, Any]:
    errors: list[str] = []
    try:
        irq_text = PROC_INTERRUPTS.read_text(encoding="utf-8", errors="replace")
    except OSError:
        irq_text = ""
    targets = parse_sm8750_irq_targets(irq_text)
    ath_ok = sum(1 for irq in targets["ath12k"] if _write_hex_affinity(PROC_IRQ_DIR / str(irq) / "smp_affinity", "10"))
    ipa_ok = sum(1 for irq in targets["ipa"] if _write_hex_affinity(PROC_IRQ_DIR / str(irq) / "smp_affinity", "20"))

    rps_devices: list[str] = []
    try:
        net_entries = sorted(SYS_NET_DIR.iterdir(), key=lambda p: p.name)
    except OSError:
        net_entries = []
    for dev in net_entries:
        if not (dev.name.startswith("rmnet_data") or dev.name == "wlan0"):
            continue
        queues = dev / "queues"
        try:
            rx_queues = [q for q in queues.iterdir() if re.fullmatch(r"rx-\d+", q.name)]
        except OSError:
            continue
        wrote_any = False
        for q in rx_queues:
            p = q / "rps_cpus"
            try:
                p.write_text("3f\n", encoding="utf-8")
                wrote_any = True
            except OSError:
                errors.append(f"{dev.name}/{q.name}/rps_cpus")
        if wrote_any:
            rps_devices.append(dev.name)

    rps_global_ok = _sysctl_write("net/core/rps_sock_flow_entries", "32768")
    if not rps_global_ok:
        errors.append("rps_sock_flow_entries")

    xps_queues = 0
    wlan_queues = SYS_NET_DIR / "wlan0" / "queues"
    try:
        tx_queues = [q for q in wlan_queues.iterdir() if re.fullmatch(r"tx-\d+", q.name)]
    except OSError:
        tx_queues = []
    # XPS only for multi-queue Wi-Fi (CPU4 mask); never touch rmnet_data* XPS.
    if len(tx_queues) > 1:
        for q in tx_queues:
            try:
                (q / "xps_cpus").write_text("10\n", encoding="utf-8")
                xps_queues += 1
            except OSError:
                errors.append(f"wlan0/{q.name}/xps_cpus")
    return {
        "ath12k_irqs": len(targets["ath12k"]), "ath12k_applied": ath_ok,
        "ipa_irqs": len(targets["ipa"]), "ipa_applied": ipa_ok,
        "rps_devices": rps_devices, "xps_queues": xps_queues,
        "errors": errors,
    }


def _apply_mihomo_bigcore(enabled: bool) -> dict[str, int]:
    if not enabled:
        return {"mihomo_pids": 0, "mihomo_affinity_applied": 0}
    applied = 0
    pids = _mihomo_pids()
    for pid in pids:
        try:
            # SM8750 Oryon prime cores are CPU6/CPU7 (0xc0).
            os.sched_setaffinity(pid, {6, 7})
            applied += 1
        except OSError:
            continue
    return {"mihomo_pids": len(pids), "mihomo_affinity_applied": applied}


def accel_get() -> dict[str, Any]:
    with _system_lock:
        cfg = _accel_saved()
        want_flow = cfg["enabled"] and cfg["flow_offload"]
        paused, meta, mihomo = _accel_flow_paused()
        present = _nft_accel_table_present()
        flow_err = None
        if want_flow and paused and present:
            ok, flow_err = _accel_flow_disable()
            present = False if ok else present
        elif want_flow and not paused and not present:
            ok, flow_err = _accel_flow_enable()
            if ok:
                present = True
        elif not want_flow and present:
            ok, flow_err = _accel_flow_disable()
            if ok:
                present = False
        result = {
            "ok": True, "supported": True, **cfg,
            "flow_active": bool(present and want_flow and not paused),
            "flow_table_present": present,
            "flow_paused_for_mihomo": bool(want_flow and paused),
            "mihomo_active": mihomo, "meta_present": meta,
            "flow_devices": list(ACCEL_FLOW_DEVICES),
            "irq_masks": {"ath12k": "0x10", "ipa": "0x20", "rps": "0x3f", "xps_wlan": "0x10"},
        }
        if flow_err:
            result["flow_error"] = flow_err
        return result


def accel_set(enabled: Any = None, flow_offload: Any = None, irq_rps: Any = None, mihomo_bigcore: Any = None) -> dict[str, Any]:
    updates = {"enabled": enabled, "flow_offload": flow_offload, "irq_rps": irq_rps, "mihomo_bigcore": mihomo_bigcore}
    with _system_lock:
        cfg = _accel_saved()
        for key, raw in updates.items():
            if raw is None:
                continue
            b = _parse_bool(raw)
            if b is None:
                return {"ok": False, "error": f"{key} must be boolean"}
            cfg[key] = b
        # Enabling flow_offload via explicit flag implies the master accelerator is on.
        if flow_offload is not None and cfg["flow_offload"] and enabled is None:
            cfg["enabled"] = True
        if not cfg["enabled"] and enabled is not None and flow_offload is None:
            # Master off disables active offload; preserve sub-toggle preference.
            pass

        want_flow = cfg["enabled"] and cfg["flow_offload"]
        paused, _, _ = _accel_flow_paused()
        if not want_flow or paused:
            ok, err = _accel_flow_disable()
            if not ok:
                return {"ok": False, "error": "offload_apply_failed", "detail": err, "rollback": False}
        else:
            ok, err = _accel_flow_enable()
            if not ok:
                return {"ok": False, "error": "offload_apply_failed", "detail": err, "rollback": True}

        irq_status = _apply_irq_rps_tuning() if cfg["irq_rps"] else None
        mihomo_status = _apply_mihomo_bigcore(cfg["mihomo_bigcore"])
        try:
            _write_json_file(ACCEL_STATE_FILE, {"version": 1, **cfg})
        except OSError:
            return {"ok": False, "error": "offload_save_failed"}
        result = accel_get()
        if irq_status is not None:
            result["irq_rps_status"] = irq_status
        result.update(mihomo_status)
        return result


def _accel_reconcile() -> None:
    with _system_lock:
        cfg = _accel_saved()
        if not (cfg["enabled"] and cfg["flow_offload"]):
            if _nft_accel_table_present():
                _accel_flow_disable()
            return
        paused, _, _ = _accel_flow_paused()
        present = _nft_accel_table_present()
        if paused and present:
            _accel_flow_disable()
        elif not paused and not present:
            _accel_flow_enable()



# ---- CPU frequency / core hotplug ----

def _read_text_file(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _read_int_file(p: Path) -> int | None:
    s = _read_text_file(p)
    return int(s) if re.fullmatch(r"[0-9]+", s) else None


def _words_file(p: Path) -> list[str]:
    return _read_text_file(p).split()


def _cpu_policies() -> list[dict[str, Any]]:
    root = CPU_SYS_DIR / "cpufreq"
    out: list[dict[str, Any]] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    for entry in entries:
        if not re.fullmatch(r"policy[0-9]+", entry.name) or not entry.is_dir():
            continue
        governors = _words_file(entry / "scaling_available_governors")
        gov = _read_text_file(entry / "scaling_governor")
        cpus = _read_text_file(entry / "related_cpus") or _read_text_file(entry / "affected_cpus")
        affected = _words_file(entry / "affected_cpus")
        mn = _read_int_file(entry / "scaling_min_freq")
        mx = _read_int_file(entry / "scaling_max_freq")
        hmn = _read_int_file(entry / "cpuinfo_min_freq")
        hmx = _read_int_file(entry / "cpuinfo_max_freq")
        freqs = [int(v) for v in _words_file(entry / "scaling_available_frequencies") if re.fullmatch(r"[0-9]+", v)]
        writable = bool(governors and affected and mn is not None and mx is not None and hmn is not None and hmx is not None and gov in governors)
        out.append({
            "id": entry.name,
            "cpus": cpus,
            "driver": _read_text_file(entry / "scaling_driver"),
            "governors": governors,
            "governor": gov,
            "min": mn,
            "max": mx,
            "hardware_min": hmn,
            "hardware_max": hmx,
            "current": _read_int_file(entry / "scaling_cur_freq"),
            "frequencies": freqs,
            "writable": writable,
        })
    return out


def _cpu_write_field(pid: str, key: str, value: Any) -> bool:
    p = CPU_SYS_DIR / "cpufreq" / pid / key
    sval = str(value)
    if _read_text_file(p) == sval:
        return True
    try:
        p.write_text(sval + "\n", encoding="utf-8")
    except OSError:
        return False
    for _ in range(10):
        if _read_text_file(p) == sval:
            return True
        time.sleep(0.01)
    return _read_text_file(p) == sval


def _cpu_set_one(c: dict[str, Any]) -> bool:
    pid = c["id"]
    cur_max = _read_int_file(CPU_SYS_DIR / "cpufreq" / pid / "scaling_max_freq")
    if cur_max is not None and c["min"] > cur_max:
        ok = _cpu_write_field(pid, "scaling_max_freq", c["max"]) and _cpu_write_field(pid, "scaling_min_freq", c["min"])
    else:
        ok = _cpu_write_field(pid, "scaling_min_freq", c["min"]) and _cpu_write_field(pid, "scaling_max_freq", c["max"])
    return bool(ok and _cpu_write_field(pid, "scaling_governor", c["governor"]))


def _cpu_apply_changes(changes: list[Any]) -> tuple[bool, str | None, bool]:
    if not isinstance(changes, list) or not changes or len(changes) > 32:
        return False, "CPU 配置无效", True
    current = _cpu_policies()
    byid = {p["id"]: p for p in current if p.get("writable")}
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for c in changes:
        if not isinstance(c, dict):
            return False, "CPU 配置无效", True
        pid = c.get("id")
        p = byid.get(pid) if isinstance(pid, str) else None
        gov = c.get("governor")
        mn, mx = c.get("min"), c.get("max")
        if (
            p is None or pid in seen or
            (c.get("cpus") is not None and c.get("cpus") != p["cpus"]) or
            not isinstance(mn, int) or isinstance(mn, bool) or
            not isinstance(mx, int) or isinstance(mx, bool) or
            mn > mx or mn < p["hardware_min"] or mx > p["hardware_max"] or
            not isinstance(gov, str) or gov not in p["governors"] or
            (p["frequencies"] and (mn not in p["frequencies"] or mx not in p["frequencies"]))
        ):
            return False, "CPU 配置无效", True
        seen.add(pid)
        validated.append({"id": pid, "cpus": p["cpus"], "governor": gov, "min": mn, "max": mx})

    old_byid = {p["id"]: p for p in current}
    changed_old: list[dict[str, Any]] = []
    error = None
    for c in validated:
        old = old_byid[c["id"]]
        snapshot = {"id": old["id"], "cpus": old["cpus"], "governor": old["governor"], "min": old["min"], "max": old["max"]}
        if _cpu_set_one(c):
            changed_old.append(snapshot)
        else:
            changed_old.append(snapshot)
            error = "CPU 配置回读不一致"
            break
    rollback = True
    if error:
        for snap in reversed(changed_old):
            if not _cpu_set_one(snap):
                rollback = False
        return False, error, rollback
    return True, None, rollback


def _cpu_saved_changes() -> list[dict[str, Any]]:
    saved = _read_json_file(CPU_STATE_FILE) or {}
    freq = saved.get("frequency") if isinstance(saved.get("frequency"), dict) else None
    changes = (freq or saved).get("changes")
    return changes if isinstance(changes, list) else []


def _ensure_cpu_baseline() -> list[dict[str, Any]]:
    existing = _read_json_file(CPU_BASELINE_FILE)
    if existing and isinstance(existing.get("changes"), list):
        return existing["changes"]
    changes = [
        {"id": p["id"], "cpus": p["cpus"], "governor": p["governor"], "min": p["min"], "max": p["max"]}
        for p in _cpu_policies() if p.get("writable")
    ]
    try:
        _write_json_file(CPU_BASELINE_FILE, {"version": 1, "changes": changes})
    except OSError:
        pass
    return changes


def cpu_get() -> dict[str, Any]:
    policies = _cpu_policies()
    saved = _cpu_saved_changes()
    saved_byid = {c.get("id"): c for c in saved if isinstance(c, dict)}
    # Persist flag reflects saved policy presence; policies always show live hardware state.
    return {
        "ok": 1,
        "policies": policies,
        "zones": [],
        "persist": bool(saved and saved_byid),
        "thermal_persist": False,
    }


def cpu_apply(payload: Any) -> dict[str, Any]:
    with _system_lock:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return {"ok": 0, "error": "CPU 配置无效"}
        if not isinstance(payload, dict):
            return {"ok": 0, "error": "CPU 配置无效"}
        scope = payload.get("scope", "frequency")
        if scope != "frequency":
            return {"ok": 0, "error": "容器桥接仅支持频率调节，不支持热区阈值修改"}
        persist = payload.get("persist", True)
        if not isinstance(persist, bool):
            return {"ok": 0, "error": "CPU 配置无效"}
        reset = payload.get("reset") is True
        if reset:
            changes = _ensure_cpu_baseline()
            ok, err, _rb = _cpu_apply_changes(changes) if changes else (True, None, True)
            if not ok:
                return {"ok": 0, "error": err}
            try:
                CPU_STATE_FILE.unlink(missing_ok=True)
            except OSError:
                pass
            return {**cpu_get(), "persist": False}
        changes = payload.get("changes")
        if not isinstance(changes, list) or not changes:
            return {"ok": 0, "error": "CPU 配置无效"}
        _ensure_cpu_baseline()
        ok, err, _rb = _cpu_apply_changes(changes)
        if not ok:
            return {"ok": 0, "error": err}
        if persist:
            # Merge with existing saved entries so applying one cluster does not forget another.
            merged = {c.get("id"): c for c in _cpu_saved_changes() if isinstance(c, dict)}
            current_byid = {p["id"]: p for p in _cpu_policies()}
            normalized = []
            for c in changes:
                p = current_byid.get(c.get("id"), {})
                normalized.append({
                    "id": c["id"], "cpus": c.get("cpus", p.get("cpus")),
                    "governor": c["governor"], "min": c["min"], "max": c["max"],
                })
                merged[c["id"]] = normalized[-1]
            order = [p["id"] for p in _cpu_policies()]
            ordered = [merged[k] for k in order if k in merged] + [v for k, v in merged.items() if k not in order]
            try:
                _write_json_file(CPU_STATE_FILE, {"version": 2, "frequency": {"changes": ordered}})
            except OSError:
                return {"ok": 0, "error": "无法保存 CPU 设置"}
        else:
            try:
                CPU_STATE_FILE.unlink(missing_ok=True)
            except OSError:
                return {"ok": 0, "error": "无法保存 CPU 设置"}
        result = cpu_get()
        result["persist"] = persist
        return result


def cpu_forget() -> dict[str, Any]:
    with _system_lock:
        try:
            CPU_STATE_FILE.unlink(missing_ok=True)
        except OSError:
            return {"ok": 0, "persist": True, "error": "无法清除 CPU 持久化设置"}
        return {"ok": 1, "persist": False}


def _cpu_present_ids(root: Path) -> set[int] | None:
    text = _read_text_file(root / "present")
    if not text:
        return None
    ids: set[int] = set()
    for part in text.split(","):
        pair = part.strip().split("-", 1)
        if not pair[0].isdigit():
            continue
        lo = int(pair[0])
        hi = int(pair[1]) if len(pair) == 2 and pair[1].isdigit() else lo
        ids.update(range(lo, hi + 1))
    return ids


def _cpu_cores_list() -> list[dict[str, Any]]:
    present = _cpu_present_ids(CPU_SYS_DIR)
    out: list[dict[str, Any]] = []
    try:
        entries = list(CPU_SYS_DIR.iterdir())
    except OSError:
        return out
    for entry in entries:
        m = re.fullmatch(r"cpu([0-9]+)", entry.name)
        if not m or not entry.is_dir():
            continue
        cid = int(m.group(1))
        if present is not None and cid not in present:
            continue
        online_path = entry / "online"
        val = _read_text_file(online_path)
        valid = val in ("0", "1")
        online = (val == "1") if valid else True
        writable = cid != 0 and valid and os.access(online_path, os.W_OK)
        out.append({"id": cid, "online": online, "writable": writable})
    return sorted(out, key=lambda c: c["id"])


def _cpu_cores_state() -> dict[str, Any]:
    saved = CPU_CORES_STATE_FILE.is_file()
    return {"ok": 1, "cores": _cpu_cores_list(), "persistent": saved, "boot_error": ""}


def cpu_cores_get() -> dict[str, Any]:
    return _cpu_cores_state()


def _cpu_cores_write(target: list[dict[str, bool | int]]) -> tuple[bool, str | None]:
    current = _cpu_cores_list()
    old_byid = {c["id"]: c for c in current}
    changed: list[dict[str, Any]] = []
    for online in (True, False):
        for item in target:
            cid = int(item["id"])
            old = old_byid.get(cid)
            if old is None or bool(item["online"]) != online or old["online"] == online:
                continue
            p = CPU_SYS_DIR / f"cpu{cid}" / "online"
            val = "1" if online else "0"
            ok = False
            try:
                p.write_text(val + "\n", encoding="utf-8")
                ok = _read_text_file(p) == val
            except OSError:
                ok = False
            if not ok:
                rb_ok = True
                for c in changed:
                    op = CPU_SYS_DIR / f"cpu{c['id']}" / "online"
                    try:
                        op.write_text(("1" if c["online"] else "0") + "\n", encoding="utf-8")
                    except OSError:
                        rb_ok = False
                return False, "cpu_cores_write" + ("" if rb_ok else "_rollback_failed")
            changed.append({"id": cid, "online": old["online"]})
    return True, None


def _validate_cores_target(raw: Any) -> list[dict[str, Any]]:
    current = _cpu_cores_list()
    if not isinstance(raw, list) or not current or len(raw) != len(current):
        raise ValueError("cpu_cores_invalid")
    byid = {c["id"]: c for c in current}
    seen: set[int] = set()
    target: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int) or isinstance(item.get("id"), bool) or not isinstance(item.get("online"), bool):
            raise ValueError("cpu_cores_invalid")
        cid = item["id"]
        found = byid.get(cid)
        if found is None or cid in seen:
            raise ValueError("cpu_cores_topology")
        seen.add(cid)
        if (cid == 0 and not item["online"]) or (not found["writable"] and item["online"] != found["online"]):
            raise ValueError("cpu_cores_fixed")
        target.append({"id": cid, "online": item["online"]})
    if not any(c["online"] for c in target):
        raise ValueError("cpu_cores_fixed")
    return sorted(target, key=lambda c: c["id"])


def cpu_cores_apply(payload: Any) -> dict[str, Any]:
    with _system_lock:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return {"ok": 0, "error": "cpu_cores_invalid"}
        if not isinstance(payload, dict):
            return {"ok": 0, "error": "cpu_cores_invalid"}
        persist = payload.get("persist", False)
        if not isinstance(persist, bool):
            return {"ok": 0, "error": "cpu_cores_invalid"}
        if payload.get("reset") is True:
            saved = _read_json_file(CPU_CORES_STATE_FILE) or {}
            raw_target = saved.get("cores")
            if not isinstance(raw_target, list):
                raw_target = [{"id": c["id"], "online": True if c["id"] == 0 else c["online"]} for c in _cpu_cores_list()]
            persist = False
        else:
            raw_target = payload.get("cores")
        try:
            target = _validate_cores_target(raw_target)
        except ValueError as exc:
            return {"ok": 0, "error": str(exc)}
        ok, err = _cpu_cores_write(target)
        if not ok:
            return {"ok": 0, "error": err, "cores": _cpu_cores_list()}
        try:
            if persist:
                _write_json_file(CPU_CORES_STATE_FILE, {"version": 1, "cores": target})
            else:
                CPU_CORES_STATE_FILE.unlink(missing_ok=True)
        except OSError:
            return {"ok": 0, "error": "cpu_cores_save", "cores": _cpu_cores_list()}
        return _cpu_cores_state()


# ---- USB role & radio ----

def usb_role_set(role: Any) -> dict[str, Any]:
    if not isinstance(role, str) or role not in ("host", "device"):
        return {"ok": False, "error": "USB role must be host or device"}
    with _system_lock:
        candidates = sorted(USB_ROLE_DIR.glob("*/role"), key=lambda p: str(p))
        role_file = next((p for p in candidates if p.is_file()), None)
        if role_file is None:
            return {"ok": False, "error": "no usb_role switch found"}
        try:
            role_file.write_text(role + "\n", encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": "usb_role write failed", "detail": str(exc)}
        for _ in range(10):
            if _read_text_file(role_file) == role:
                return {"ok": True, "role": role, "path": str(role_file)}
            time.sleep(0.05)
        actual = _read_text_file(role_file)
        return {"ok": False, "error": "usb_role verify failed", "role": actual}


def radio_set(on: Any, slot: Any = None) -> dict[str, Any]:
    if not isinstance(on, bool):
        return {"ok": False, "error": "on must be boolean"}
    if slot is not None and _parse_slot(slot) is None:
        return {"ok": False, "error": "slot must be 0 or 1"}
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}
    arg = "true" if on else "false"
    rc, out, err = _run_cmd(
        [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Modem1", "SetRadioPower", "b", arg],
        timeout=CMD_TIMEOUT_SEC,
    )
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"radio set failed (exit {rc})")}
    _invalidate_status_caches()
    return {"ok": True, "enabled": on}


def sim_radio_get() -> dict[str, Any]:
    dm = read_dmail_info()
    powered = dm.get("radio_powered")
    on = True if powered is None else bool(powered)
    return {
        "ok": 1,
        "enabled": [on, on],
        "supported": [True, True],
        "dsds_supported": False,
        "dsds_enabled": True,
    }


def modem_reset() -> dict[str, Any]:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": False, "error": "busctl not available"}
    rc, out, err = _run_cmd(
        [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Modem1", "Restart"],
        timeout=25.0,
    )
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"modem restart failed (exit {rc})")}
    _invalidate_status_caches()
    return {"ok": True}


def sim_pin_get(slot: int) -> dict[str, Any]:
    dm = read_dmail_info()
    by_slot = {s["slot"]: s for s in dm.get("sim_states", [])}
    st = str((by_slot.get(slot) or {}).get("state") or _last_reg_state.get(slot) or "").lower()
    if not st and slot == (dm.get("active_slot") if dm.get("active_slot") in (0, 1) else 0):
        st = str(dm.get("state") or "").lower()
    retries: dict[str, Any] = {}
    pr = dm.get("pin_retries")
    if isinstance(pr, int) and pr > 0 and dm.get("active_slot") in (None, slot):
        retries["pin"] = {"remaining": pr}
    if st in ("absent", "no-sim", "no_sim"):
        return {"ok": 0, "error": "未检测到 SIM 卡"}
    if st == "locked":
        return {"ok": 1, "state": "SIM PIN", "enabled": True, "retries": retries}
    if st in ("ready", "registered", "searching", "starting") or dm.get("available"):
        return {"ok": 1, "state": "READY", "enabled": None, "retries": retries}
    return {"ok": 0, "error": "调制解调器暂未返回 SIM 卡状态"}


def sim_pin_unlock(slot: int, pin: Any) -> dict[str, Any]:
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4,8}", pin):
        return {"ok": 0, "error": "PIN 应为 4–8 位数字"}
    dm = read_dmail_info(force=True)
    if dm.get("active_slot") not in (None, slot):
        return {"ok": 0, "error": "请先将该卡设为当前上网卡后再执行 PIN 解锁"}
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return {"ok": 0, "error": "busctl not available"}
    rc, out, err = _run_cmd(
        [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Modem1", "UnlockPin", "s", pin],
        timeout=CMD_TIMEOUT_SEC,
    )
    if rc != 0:
        return {"ok": 0, "error": _last_line(err or out, "PIN 解锁失败")}
    _invalidate_status_caches()
    return {"ok": 1}


_APN_NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")
_APN_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_APN_Lock = threading.Lock()


def _read_dmail_apn_override() -> str | None:
    try:
        if not DMAIL_APN_FILE.is_file():
            return None
        text = DMAIL_APN_FILE.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'^\s*apn\s*=\s*"([^"]*)"\s*$', text, re.M)
    return m.group(1).strip() if m else None


def _write_dmail_apn_override(apn_val: str | None) -> bool:
    try:
        if not apn_val:
            DMAIL_APN_FILE.unlink(missing_ok=True)
            return True
        DMAIL_APN_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        tmp = DMAIL_APN_FILE.with_name(DMAIL_APN_FILE.name + ".tmp")
        tmp.write_text(f'apn = "{apn_val}"\n', encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, DMAIL_APN_FILE)
        return True
    except OSError:
        return False


def _reconnect_dmail_data() -> None:
    busctl = _find_bin(BUSCTL_BIN)
    if not busctl:
        return
    dm = read_dmail_info(force=True)
    if dm.get("data_enabled"):
        _run_cmd(
            [busctl, "call", DMAIL_BUS_NAME, DMAIL_BUS_PATH, "org.dmail.Data1", "Reconnect"],
            timeout=CMD_TIMEOUT_SEC,
        )
    _invalidate_status_caches()


def _default_apn_profiles() -> list[dict[str, Any]]:
    return [
        {"id": "automatic", "name": "SIM default", "apn": "", "pdptype": "IPV4V6", "roaming": "IPV4V6", "auth": "none", "username": "", "attach": "0", "has_password": False},
        {"id": "cmnet", "name": "中国移动 (CMNET)", "apn": "cmnet", "pdptype": "IPV4V6", "roaming": "IPV4V6", "auth": "none", "username": "", "attach": "0", "has_password": False},
        {"id": "unicom_3gnet", "name": "中国联通 (3GNET)", "apn": "3gnet", "pdptype": "IPV4V6", "roaming": "IPV4V6", "auth": "none", "username": "", "attach": "0", "has_password": False},
        {"id": "ctnet", "name": "中国电信 (CTNET)", "apn": "ctnet", "pdptype": "IPV4V6", "roaming": "IPV4V6", "auth": "none", "username": "", "attach": "0", "has_password": False},
        {"id": "cbnet", "name": "中国广电 (CBNET)", "apn": "cbnet", "pdptype": "IPV4V6", "roaming": "IPV4V6", "auth": "none", "username": "", "attach": "0", "has_password": False},
    ]


def _load_apn_store() -> dict[str, Any]:
    raw = _read_json_file(APN_STATE_FILE)
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), list):
        return {"profiles": _default_apn_profiles(), "selected_id": "automatic", "remembered": False}
    profiles = [dict(p) for p in raw["profiles"] if isinstance(p, dict) and _APN_ID_RE.fullmatch(str(p.get("id", "")))]
    if not any(p.get("id") == "automatic" for p in profiles):
        profiles.insert(0, _default_apn_profiles()[0])
    return {
        "profiles": profiles[:32],
        "selected_id": str(raw.get("selected_id") or "automatic"),
        "remembered": bool(raw.get("remembered", False)),
    }


def _save_apn_store(store: dict[str, Any]) -> bool:
    try:
        _write_json_file(APN_STATE_FILE, store)
        return True
    except OSError:
        return False


def _auto_apn_for_plmn(plmn: str | None) -> str:
    p = (plmn or "").strip()
    if p in ("46000", "46002", "46004", "46007", "46008"):
        return "cmnet"
    if p in ("46001", "46006", "46009", "46030"):
        return "3gnet"
    if p in ("46003", "46005", "46011", "46012"):
        return "ctnet"
    if p == "46015":
        return "cbnet"
    return ""


def apn_get() -> dict[str, Any]:
    with _APN_Lock:
        store = _load_apn_store()
    dm = read_dmail_info()
    slot = dm.get("active_slot") if dm.get("active_slot") in (0, 1) else 0
    override_apn = _read_dmail_apn_override()
    live_apn = dm.get("data_apn") or ""
    sel_id = store["selected_id"]
    if override_apn is not None:
        matched = next((p for p in store["profiles"] if (p.get("apn") or "").lower() == override_apn.lower()), None)
        if matched:
            sel_id = matched["id"]
    cur_prof = next((p for p in store["profiles"] if p["id"] == sel_id), store["profiles"][0])
    shown_apn = override_apn if override_apn is not None else (cur_prof.get("apn") or live_apn or "")
    data_state = str(dm.get("data_state") or "").lower()
    connected = bool(dm.get("data_enabled") and (data_state == "connected" or bool(dm.get("data_address"))))
    connecting = bool(dm.get("data_enabled") and data_state == "connecting")
    profiles_out = []
    for p in store["profiles"]:
        row = {
            "id": p["id"],
            "name": p.get("name") or p["id"],
            "apn": p.get("apn") or "",
            "pdptype": p.get("pdptype") or "IPV4V6",
            "roaming": p.get("roaming") or p.get("pdptype") or "IPV4V6",
            "auth": p.get("auth") or "none",
            "username": p.get("username") or "",
            "attach": "1" if str(p.get("attach")) == "1" else "0",
            "has_password": bool(p.get("password")),
            "current": p["id"] == cur_prof["id"],
        }
        profiles_out.append(row)
    return {
        "ok": 1,
        "data_sim": slot,
        "connected": connected,
        "connecting": connecting,
        "remembered": bool(store.get("remembered")),
        "current": {
            "apn": shown_apn,
            "pdptype": cur_prof.get("pdptype") or "IPV4V6",
        },
        "profiles": profiles_out,
    }


def apn_set(op: Any, payload: Any) -> dict[str, Any]:
    act = str(op or "").strip()
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return {"ok": 0, "error": "apn_invalid"}
    if not isinstance(payload, dict):
        return {"ok": 0, "error": "apn_invalid"}

    with _APN_Lock:
        store = _load_apn_store()
        profiles = store["profiles"]

        if act == "save":
            name = str(payload.get("name") or "").strip()
            apn_val = str(payload.get("apn") or "").strip()
            pdp = str(payload.get("pdptype") or "IPV4V6")
            roam = str(payload.get("roaming") or pdp)
            auth = str(payload.get("auth") or "none")
            user = str(payload.get("username") or "")
            attach = "1" if str(payload.get("attach") or "0") == "1" else "0"
            if (not name or len(name) > 64 or any(ord(c) < 32 for c in name) or
                    len(apn_val) > 100 or (apn_val and (not _APN_NAME_RE.fullmatch(apn_val) or any(len(lbl) > 63 for lbl in apn_val.split(".")))) or
                    pdp not in ("IP", "IPV6", "IPV4V6") or roam not in ("IP", "IPV6", "IPV4V6") or
                    auth not in ("none", "pap", "chap", "papchap") or len(user) > 64):
                return {"ok": 0, "error": "apn_invalid"}
            pid = str(payload.get("id") or "").strip()
            existing = next((p for p in profiles if p["id"] == pid), None) if pid else None
            if pid and existing is None:
                return {"ok": 0, "error": "apn_missing"}
            if any(p["id"] != pid and (p.get("apn") or "").lower() == apn_val.lower() and (p.get("pdptype") or "IPV4V6") == pdp for p in profiles):
                return {"ok": 0, "error": "apn_duplicate"}
            if existing is None:
                if len(profiles) >= 32:
                    return {"ok": 0, "error": "apn_limit"}
                base_id = re.sub(r"[^A-Za-z0-9_]", "_", apn_val or "apn")[:24].strip("_") or "apn"
                pid = base_id
                idx = 2
                while any(p["id"] == pid for p in profiles):
                    pid = f"{base_id}_{idx}"
                    idx += 1
                entry: dict[str, Any] = {"id": pid}
                profiles.append(entry)
            else:
                entry = existing
            pwd = payload.get("password") if "password" in payload else entry.get("password", "")
            if not isinstance(pwd, str) or len(pwd) > 64:
                return {"ok": 0, "error": "apn_invalid"}
            entry.update(name=name, apn=apn_val, pdptype=pdp, roaming=roam, auth=auth, username=user, password=pwd, attach=attach)
            if not _save_apn_store(store):
                return {"ok": 0, "error": "apn_storage"}
            if store["selected_id"] == pid:
                _write_dmail_apn_override(apn_val or None)
            return {"ok": 1, "id": pid}

        if act == "delete":
            pid = str(payload.get("id") or "").strip()
            if not pid or pid == "automatic":
                return {"ok": 0, "error": "apn_current"}
            if store["selected_id"] == pid:
                return {"ok": 0, "error": "apn_current"}
            before = len(profiles)
            store["profiles"] = [p for p in profiles if p["id"] != pid]
            if len(store["profiles"]) == before:
                return {"ok": 0, "error": "apn_missing"}
            if not _save_apn_store(store):
                return {"ok": 0, "error": "apn_storage"}
            return {"ok": 1}

        if act == "apply":
            pid = str(payload.get("id") or "").strip()
            target = next((p for p in profiles if p["id"] == pid), None)
            if target is None:
                return {"ok": 0, "error": "apn_missing"}
            store["selected_id"] = pid
            store["remembered"] = bool(payload.get("remember", True))
            if not _save_apn_store(store):
                return {"ok": 0, "error": "apn_storage"}
            if not _write_dmail_apn_override(target.get("apn") or None):
                return {"ok": 0, "saved": True, "error": "apn_reload"}
            _reconnect_dmail_data()
            return {"ok": 1}

        if act == "auto":
            dm = read_dmail_info()
            slot = dm.get("active_slot") if dm.get("active_slot") in (0, 1) else 0
            plmn = dm.get("plmn")
            if not plmn:
                by_slot = {s["slot"]: s for s in dm.get("sim_states", [])}
                plmn = (by_slot.get(slot) or {}).get("plmn")
            auto_apn = _auto_apn_for_plmn(plmn)
            matched = next((p for p in profiles if (p.get("apn") or "").lower() == auto_apn.lower()), None)
            store["selected_id"] = matched["id"] if matched else "automatic"
            store["remembered"] = False
            if not _save_apn_store(store):
                return {"ok": 0, "error": "apn_storage"}
            if not _write_dmail_apn_override(auto_apn or None):
                return {"ok": 0, "saved": True, "error": "apn_reload"}
            _reconnect_dmail_data()
            return {"ok": 1, "apn": auto_apn}

    return {"ok": 0, "error": "apn_invalid"}


def _replay_persisted_state() -> None:
    """Best-effort replay of persisted host settings at bridge startup."""
    try:
        ok_guard, err_guard = apply_owrt_guard_nft()
        if not ok_guard:
            print(f"bixi-owrt-bridge: owrt guard nft apply failed: {err_guard}", file=sys.stderr)
    except Exception as exc:
        print(f"bixi-owrt-bridge: owrt guard nft error: {exc}", file=sys.stderr)
    try:
        saved = _read_json_file(TTL_STATE_FILE)
        if saved is not None:
            val = saved.get("value") if saved.get("enabled") else None
            ok, err = _apply_ttl_nft(val)
            if not ok:
                print(f"bixi-owrt-bridge: TTL replay failed: {err}", file=sys.stderr)
    except Exception as exc:
        print(f"bixi-owrt-bridge: TTL replay error: {exc}", file=sys.stderr)
    try:
        saved = _read_json_file(NETPERF_STATE_FILE)
        if saved and saved.get("algorithm") in _NETPERF_ALGS:
            netperf_set(saved["algorithm"])
    except Exception as exc:
        print(f"bixi-owrt-bridge: network performance replay error: {exc}", file=sys.stderr)
    try:
        changes = _cpu_saved_changes()
        if changes:
            with _system_lock:
                _cpu_apply_changes(changes)
    except Exception as exc:
        print(f"bixi-owrt-bridge: CPU replay error: {exc}", file=sys.stderr)
    try:
        saved = _read_json_file(CPU_CORES_STATE_FILE)
        if saved and isinstance(saved.get("cores"), list):
            target = _validate_cores_target(saved["cores"])
            with _system_lock:
                _cpu_cores_write(target)
    except Exception as exc:
        print(f"bixi-owrt-bridge: CPU cores replay error: {exc}", file=sys.stderr)
    try:
        saved = _read_json_file(ACCEL_STATE_FILE)
        if saved:
            accel_set(
                enabled=saved.get("enabled"), flow_offload=saved.get("flow_offload"),
                irq_rps=saved.get("irq_rps"), mihomo_bigcore=saved.get("mihomo_bigcore"),
            )
    except Exception:
        print("bixi-owrt-bridge: acceleration replay failed", file=sys.stderr)
    try:
        _replay_band_locks()
    except Exception:
        print("bixi-owrt-bridge: band lock replay failed", file=sys.stderr)


# ------------------------------------------------------------------ Qualcomm QRTR eUICC / lpac

LPAC_BIN = os.environ.get("BIXI_LPAC_BIN", "/usr/local/bin/bixi-lpac")
EUICC_LOCK_FILE = Path(os.environ.get("BIXI_EUICC_LOCK", "/run/lock/bixi-euicc.lock"))
EUICC_RUN_DIR = Path(os.environ.get("BIXI_EUICC_RUN_DIR", "/run/bixi-owrt/euicc"))
EUICC_TRUST_DIR = Path(os.environ.get("BIXI_EUICC_TRUST_DIR", "/usr/local/share/bixi-euicc/trust"))
_EUICC_LOCAL = threading.local()
_EUICC_ISDR = "A0000005591010FFFFFFFF8900000100"
_EUICC_ESTK = "A06573746B6D65FFFFFFFFFFFF6D6774"
_EUICC_SE_AIDS = ("A06573746B6D65FFFF4953442D522030", "A06573746B6D65FFFF4953442D522031")
_EUICC_COMPAT_AIDS = (
    "A0000005591010FFFFFFFF8900050500",
    "A0000005591010FFFFFFFF8900000177",
)
_EUICC_FALLBACK_AIDS = (_EUICC_ISDR, _EUICC_ESTK, *_EUICC_SE_AIDS, *_EUICC_COMPAT_AIDS)
_EUICC_AIDS = _EUICC_FALLBACK_AIDS
_EID_RE = re.compile(r"[0-9]{32}")
_ICCID_RE = re.compile(r"[0-9]{18,22}")
_LPAC_LPA_SECRET_RE = re.compile(r"LPA:1\$\S+", re.IGNORECASE)
_LPAC_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_LPAC_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_lpac_cap_cache: dict[str, tuple[int, int, bool]] = {}


class EuiccError(Exception):
    def __init__(self, code: str, diagnostic: str = ""):
        super().__init__(code)
        self.code = code
        self.diagnostic = diagnostic


def _lpac_supports_qmi_qrtr(path: str) -> bool:
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    cache_key = os.path.abspath(path)
    cached = _lpac_cap_cache.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    supported = False
    try:
        res = subprocess.run(
            [path, "driver", "list"],
            env=dict(SAFE_ENV),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    payload = data.get("payload")
                    if isinstance(payload, dict):
                        apdu = payload.get("LPAC_APDU")
                        if isinstance(apdu, list) and "qmi_qrtr" in apdu:
                            supported = True
                            break
    except (OSError, subprocess.SubprocessError):
        supported = False
    _lpac_cap_cache[cache_key] = (st.st_mtime_ns, st.st_size, supported)
    return supported


def _find_lpac() -> str | None:
    seen: set[str] = set()
    for cand in (LPAC_BIN, "/usr/local/bin/bixi-lpac"):
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if _lpac_supports_qmi_qrtr(cand):
            return cand
    return None


def _sanitize_lpac_diag(lines: list[str]) -> str:
    if not lines:
        return ""
    joined = " | ".join(line for line in lines if line)
    joined = _LPAC_LPA_SECRET_RE.sub("<REDACTED_LPA>", joined)
    joined = _LPAC_LONG_HEX_RE.sub("<HEX>", joined)
    joined = _LPAC_CTRL_RE.sub(" ", joined)
    joined = re.sub(r"\s+", " ", joined).strip()
    return joined[:300]


def _classify_lpac_failure(rc: int, final: dict[str, Any] | None, err_lines: list[str]) -> str:
    err_raw = "\n".join(err_lines)
    err_low = err_raw.lower()
    lpa_msg = str((final or {}).get("message") or "").lower()
    lpa_data = str((final or {}).get("data") or "").lower()
    combined = f"{err_low}\n{lpa_msg}\n{lpa_data}"
    if "no apdu driver found" in err_low:
        return "lpac_missing"
    if (
        "[err:qrtr_unavailable]" in err_low
        or "socket(af_qipcrtr)" in err_low
        or "uim service not found" in err_low
        or "getsockname failed" in err_low
    ):
        return "qrtr_service_unavailable"
    if "[err:no_sim]" in err_low or "qmi_err=0x0034" in err_low:
        return "no_sim"
    if (
        "[err:aid_not_found]" in err_low
        or "sw=6a82" in err_low
        or "sw=6a88" in err_low
        or "sw=6999" in err_low
        or "qmi_err=0x0050" in err_low
    ):
        return "not_euicc"
    if (
        "[err:channel_range]" in err_low
        or "[err:channel_open]" in err_low
        or "qmi_err=0x0044" in err_low
    ):
        return "channel_open_failed"
    if (
        "[err:apdu_io]" in err_low
        or "send_apdu failed" in err_low
        or "response too short" in err_low
    ):
        return "apdu_reply"
    if any(tok in combined for tok in ("ssl", "tls", "certificate", "cert verify", "cafile")):
        return "server_tls"
    if any(tok in combined for tok in ("timed out", "operation timeout", "curl_timeout")):
        return "server_timeout"
    if any(tok in combined for tok in ("es9p_", "could not resolve", "couldn't connect", "failed to connect", "http error")):
        return "server_unavailable"
    return "lpac_exec_failed"


_euicc_trust_cache: list[str] = []


def _euicc_trust_bundle() -> str | None:
    if _euicc_trust_cache and os.path.isfile(_euicc_trust_cache[0]):
        return _euicc_trust_cache[0]
    names = ("gsma.pem", "china.pem", "entrust.pem")
    repo_trust = Path(__file__).resolve().parent.parent / "euicc" / "trust"
    dirs = (EUICC_TRUST_DIR, repo_trust)
    chosen: list[Path] = []
    for name in names:
        for d in dirs:
            p = d / name
            if p.is_file():
                chosen.append(p)
                break
    if not chosen:
        return None
    parts: list[str] = []
    for sys_ca in (Path("/etc/ssl/certs/ca-certificates.crt"), Path("/etc/pki/tls/certs/ca-bundle.crt")):
        if sys_ca.is_file():
            try:
                parts.append(sys_ca.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
            break
    for p in chosen:
        try:
            parts.append(p.read_text(encoding="utf-8").strip() + "\n")
        except OSError:
            continue
    EUICC_RUN_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = EUICC_RUN_DIR / "trust-bundle.pem"
    tmp = EUICC_RUN_DIR / f".trust-bundle.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    _euicc_trust_cache[:] = [str(target)]
    return str(target)


@contextlib.contextmanager
def _euicc_global_lock():
    EUICC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(EUICC_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EuiccError("operation_busy")
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _process_ticks(pid: int) -> str | None:
    try:
        return (PROC_DIR / str(pid) / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _validate_activation(code: Any) -> str:
    if not isinstance(code, str):
        raise EuiccError("activation_invalid")
    code = code.strip()
    parts = code.split("$")
    if (len(parts) not in (3, 4, 5) or parts[0] != "LPA:1" or len(code) > 2048 or
            not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?", parts[1]) or
            any(ord(c) < 33 or ord(c) == 127 for c in code)):
        raise EuiccError("activation_invalid")
    return code


def _validate_euicc_job(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise EuiccError("invalid_request")
    slot = _parse_slot(data.get("slot"))
    job = data.get("job")
    if slot is None or not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{32}", job):
        raise EuiccError("invalid_request")
    action = data.get("action")
    if action not in ("scan", "download", "enable", "disable", "delete", "nickname", "notifications"):
        raise EuiccError("invalid_request")
    transport = data.get("transport", "csim")
    aid = data.get("aid", "")
    if transport not in ("csim", "logical") or aid not in ("", *_EUICC_AIDS):
        raise EuiccError("invalid_request")
    scan_se = data.get("scan_se", False)
    remove = data.get("remove", False)
    if type(scan_se) is not bool or type(remove) is not bool:
        raise EuiccError("invalid_request")
    eid = str(data.get("eid") or "")
    iccid = str(data.get("iccid") or "")
    if action != "scan" and not _EID_RE.fullmatch(eid):
        raise EuiccError("scan_required")
    if action == "scan" and eid and not _EID_RE.fullmatch(eid):
        raise EuiccError("invalid_request")
    if action in ("enable", "disable", "delete", "download") and data.get("confirm") != "yes":
        raise EuiccError("confirmation_required")
    if action in ("enable", "disable", "delete", "nickname") and not _ICCID_RE.fullmatch(iccid):
        raise EuiccError("invalid_request")
    nickname = data.get("nickname", "")
    if not isinstance(nickname, str) or len(nickname) > 64 or any(ord(c) < 32 for c in nickname):
        raise EuiccError("invalid_request")
    activation = _validate_activation(data.get("activation", "")) if action == "download" else ""
    confirmation = data.get("confirmation", "") or ""
    if not isinstance(confirmation, str) or len(confirmation) > 128 or any(ord(c) < 32 for c in confirmation):
        raise EuiccError("invalid_request")
    sequences = data.get("sequences")
    if sequences is not None and (not isinstance(sequences, list) or len(sequences) > 256 or
            any(type(n) is not int or not 0 <= n <= 0xffffffff for n in sequences)):
        raise EuiccError("invalid_request")
    if remove and data.get("confirm") != "yes":
        raise EuiccError("confirmation_required")
    return {
        "job": job, "slot": str(slot), "action": action, "transport": transport,
        "aid": aid, "scan_se": scan_se, "eid": eid, "iccid": iccid,
        "nickname": nickname if action == "nickname" else "", "activation": activation,
        "confirmation": confirmation if action == "download" else "", "confirm": data.get("confirm", ""),
        "sequences": sequences, "remove": remove,
    }


def _run_lpac(args: list[str], slot_idx: int, aid: str, timeout_sec: float = 600.0,
              progress_cb: Any = None, cancel_event: threading.Event | None = None,
              interactive_preview: bool = False, control: dict[str, Any] | None = None) -> Any:
    lpac_bin = _find_lpac()
    if not lpac_bin:
        raise EuiccError("lpac_missing")
    env = dict(SAFE_ENV)
    env.update({
        "LPAC_APDU": "qmi_qrtr",
        "LPAC_APDU_QMI_UIM_SLOT": str(slot_idx + 1),
        "LPAC_HTTP": "curl",
        "LPAC_CUSTOM_ISD_R_AID": aid or _EUICC_ISDR,
        "LPAC_CUSTOM_ES10X_MSS": "120",
    })
    trust_bundle = _euicc_trust_bundle()
    if trust_bundle:
        env["LPAC_HTTP_TRUST_STORE"] = trust_bundle
        env["CURL_CA_BUNDLE"] = trust_bundle
    try:
        proc = subprocess.Popen(
            [lpac_bin, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, start_new_session=True, bufsize=0,
        )
    except OSError:
        raise EuiccError("lpac_missing" if not os.path.exists(lpac_bin) else "lpac_exec_failed")
    if control is not None:
        control["process"] = proc
    if not interactive_preview:
        with contextlib.suppress(OSError):
            proc.stdin.close()

    events: queue.Queue[tuple[str, bytes | None]] = queue.Queue(maxsize=64)
    stopped = threading.Event()

    def pump(stream: Any, name: str) -> None:
        try:
            while not stopped.is_set():
                line = stream.readline(16 * 1024 * 1024 + 1)
                if not line:
                    break
                events.put((name, line), timeout=30)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                events.put((name, None), timeout=30)

    pumps = [threading.Thread(target=pump, args=(s, n), daemon=True)
             for s, n in ((proc.stdout, "out"), (proc.stderr, "err"))]
    for t in pumps:
        t.start()

    final: dict[str, Any] | None = None
    metadata: dict[str, str] = {}
    deadline = time.monotonic() + timeout_sec
    ended: set[str] = set()
    sizes = {"out": 0, "err": 0}
    err_lines: list[str] = []
    err_bytes = 0

    def stop_child() -> None:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(OSError):
                    proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=3)

    try:
        while len(ended) != 2:
            if cancel_event is not None and cancel_event.is_set():
                stop_child()
                raise EuiccError("cancelled")
            left = deadline - time.monotonic()
            if left <= 0:
                stop_child()
                raise EuiccError("operation_timeout")
            try:
                name, line = events.get(timeout=min(0.5, left))
            except queue.Empty:
                continue
            if line is None:
                ended.add(name)
                continue
            sizes[name] += len(line)
            if len(line) > 16 * 1024 * 1024 or sizes[name] > 128 * 1024 * 1024:
                stop_child()
                raise EuiccError("lpac_reply")
            if name == "err":
                text_line = line[:240].decode("utf-8", errors="replace").strip()
                if text_line:
                    while len(err_lines) >= 16 or (err_bytes + len(text_line) > 2048 and err_lines):
                        removed = err_lines.pop(0)
                        err_bytes -= len(removed)
                    if err_bytes + len(text_line) <= 2048:
                        err_lines.append(text_line)
                        err_bytes += len(text_line)
                continue
            if not line.strip():
                continue
            try:
                item = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(item, dict):
                continue
            kind, payload = item.get("type"), item.get("payload")
            if not isinstance(payload, dict):
                raise EuiccError("lpac_reply")
            if kind == "progress":
                raw_stage = payload.get("message")
                stage = raw_stage if isinstance(raw_stage, str) and re.fullmatch(r"[a-z0-9_]{1,80}", raw_stage) else "working"
                pdata = payload.get("data")
                if stage in ("es8p_metadata_parse", "es8p_meatadata_parse") and isinstance(pdata, dict):
                    for k in ("iccid", "serviceProviderName", "profileName", "profileClass"):
                        if pdata.get(k) is not None:
                            metadata[k] = str(pdata.get(k) or "")[:256]
                if stage == "preview" and isinstance(pdata, dict) and ("profileName" in pdata or "iccid" in pdata):
                    for k in ("iccid", "serviceProviderName", "profileName", "profileClass"):
                        if pdata.get(k) is not None:
                            metadata[k] = str(pdata.get(k) or "")[:256]
                if progress_cb:
                    progress_cb(stage, {"metadata": dict(metadata), "data": pdata if isinstance(pdata, dict) else None})
                if stage == "preview" and interactive_preview:
                    if getattr(_EUICC_LOCAL, "auto_confirm_preview", False):
                        answer = True
                    else:
                        cond = control.get("preview_cond") if control else None
                        preview_deadline = time.monotonic() + 180.0
                        if cond is None:
                            raise EuiccError("operation_failed")
                        with cond:
                            while True:
                                if cancel_event is not None and cancel_event.is_set():
                                    stop_child()
                                    raise EuiccError("cancelled")
                                ans = control.get("preview_answer")
                                if ans is not None:
                                    answer = ans
                                    break
                                rem = preview_deadline - time.monotonic()
                                if rem <= 0:
                                    stop_child()
                                    raise EuiccError("operation_timeout")
                                cond.wait(min(0.5, rem))
                            control["preview_answer"] = None
                    with contextlib.suppress(OSError, BrokenPipeError, ValueError):
                        proc.stdin.write(b"y" if answer else b"n")
                        proc.stdin.flush()
                    if progress_cb:
                        progress_cb("preview_done", {"accepted": bool(answer)})
                    if not answer:
                        stop_child()
                        raise EuiccError("cancelled")
                    deadline = time.monotonic() + timeout_sec
            elif kind == "lpa" and final is None:
                final = payload
            elif kind in ("apdu", "http"):
                raise EuiccError("lpac_reply")
            else:
                raise EuiccError("lpac_reply")
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stop_child()
            raise EuiccError("operation_timeout")
        if rc != 0 or not final or final.get("code") != 0:
            err_code = _classify_lpac_failure(rc, final, err_lines)
            diag = _sanitize_lpac_diag(err_lines)
            lpa_msg = str((final or {}).get("message") or "")[:120]
            aid_tag = (aid or _EUICC_ISDR)
            aid_short = f"{aid_tag[:12]}..{aid_tag[-4:]}" if len(aid_tag) > 16 else aid_tag
            print(
                f"bixi-owrt-bridge: euicc lpac failed code={err_code} rc={rc} slot={slot_idx} "
                f"aid={aid_short} msg={lpa_msg!r} diag={diag!r}",
                file=sys.stderr,
            )
            raise EuiccError(err_code, diag)
        return final.get("data")
    except Exception:
        stop_child()
        raise
    finally:
        stopped.set()
        for t in pumps:
            t.join(timeout=1)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                if stream and not stream.closed:
                    stream.close()
        if control is not None:
            control["process"] = None


def _clean_euicc_info(info: Any) -> dict[str, Any]:
    if not isinstance(info, dict) or not _EID_RE.fullmatch(str(info.get("eidValue", ""))):
        raise EuiccError("not_euicc")
    detail = info.get("EUICCInfo2") or {}
    if not isinstance(detail, dict) or not isinstance(detail.get("extCardResource") or {}, dict):
        raise EuiccError("lpac_reply")
    if len(json.dumps(info, ensure_ascii=False)) > 256 * 1024:
        raise EuiccError("lpac_reply")
    return {
        "eid": info["eidValue"],
        "firmware": str(detail.get("euiccFirmwareVer") or "")[:128],
        "free_bytes": (detail.get("extCardResource") or {}).get("freeNonVolatileMemory"),
        "chip": info,
    }


def _clean_profiles(rows: Any) -> list[dict[str, str]]:
    if not isinstance(rows, list) or len(rows) > 256:
        raise EuiccError("lpac_reply")
    out: list[dict[str, str]] = []
    for row in rows:
        if (not isinstance(row, dict) or not _ICCID_RE.fullmatch(str(row.get("iccid", ""))) or
                not isinstance(row.get("profileState"), str) or
                row["profileState"].lower() not in ("enabled", "disabled")):
            raise EuiccError("lpac_reply")
        out.append({k: str(row.get(k) or "")[:256] for k in
                    ("iccid", "profileState", "profileNickname", "serviceProviderName", "profileName")})
    return out


def _clean_notifications(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or len(rows) > 1024:
        raise EuiccError("lpac_reply")
    return [dict(r) for r in rows if isinstance(r, dict)]


def _euicc_perform(data: dict[str, Any], progress_cb: Any = None,
                   cancel_event: threading.Event | None = None,
                   control: dict[str, Any] | None = None) -> dict[str, Any]:
    slot_idx = int(data["slot"])
    explicit_aid = data.get("aid") or ""
    effective_aid = explicit_aid or _EUICC_ISDR
    action = data["action"]

    def run_lpac(args: list[str], timeout_sec: float = 120.0, preview: bool = False) -> Any:
        return _run_lpac(args, slot_idx, effective_aid, timeout_sec=timeout_sec, progress_cb=progress_cb,
                         cancel_event=cancel_event, interactive_preview=preview, control=control)

    _hard_errors = {
        "lpac_missing",
        "qrtr_service_unavailable",
        "no_sim",
        "cancelled",
        "operation_timeout",
        "operation_busy",
        "lpac_exec_failed",
    }

    with _euicc_global_lock():
        candidates = (explicit_aid,) if explicit_aid else _EUICC_FALLBACK_AIDS
        info: dict[str, Any] | None = None
        saw_not_euicc = False
        last_exc: EuiccError | None = None
        for cand in candidates:
            try:
                info = _clean_euicc_info(
                    _run_lpac(
                        ["chip", "info"],
                        slot_idx,
                        cand,
                        timeout_sec=90.0,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        control=control,
                    )
                )
                effective_aid = cand
                break
            except EuiccError as exc:
                if exc.code in _hard_errors:
                    raise
                if exc.code == "channel_open_failed":
                    dlow = exc.diagnostic.lower()
                    if "channel_range" in dlow or "qmi_err=0x0044" in dlow:
                        raise
                if exc.code in ("not_euicc", "apdu_select", "channel_open_failed"):
                    if exc.code in ("not_euicc", "apdu_select"):
                        saw_not_euicc = True
                    last_exc = exc
                    continue
                raise
        if info is None:
            if saw_not_euicc:
                raise EuiccError("not_euicc", last_exc.diagnostic if last_exc else "")
            if last_exc is not None:
                raise last_exc
            raise EuiccError("not_euicc")
        if action == "scan" and data.get("scan_se"):
            mask = 0
            for idx, se_aid in enumerate(_EUICC_SE_AIDS):
                if effective_aid == se_aid:
                    mask |= 1 << idx
                    continue
                try:
                    _clean_euicc_info(_run_lpac(["chip", "info"], slot_idx, se_aid, timeout_sec=60.0,
                                                cancel_event=cancel_event))
                    mask |= 1 << idx
                except EuiccError as exc:
                    if exc.code in ("cancelled", "operation_timeout", "qrtr_service_unavailable", "no_sim"):
                        raise
            info["ses"] = mask
        expected_eid = data.get("eid") or data.get("_expected_eid") or ""
        if expected_eid and info["eid"] != expected_eid:
            raise EuiccError("card_changed")

        before_notifications = None
        if action == "download":
            before_notifications = _clean_notifications(run_lpac(["notification", "list"]))
        if action in ("enable", "disable", "delete", "nickname"):
            rows = _clean_profiles(run_lpac(["profile", "list"]))
            target = next((r for r in rows if r["iccid"] == data["iccid"]), None)
            if target is None:
                raise EuiccError("profile_missing")
            if action == "delete" and target["profileState"].lower() == "enabled":
                raise EuiccError("profile_enabled")
            if action == "delete":
                before_notifications = _clean_notifications(run_lpac(["notification", "list"]))
            args = ["profile", action, data["iccid"]]
            if action == "nickname":
                args.append(data["nickname"])
            if progress_cb:
                progress_cb("submitted", {})
            try:
                run_lpac(args, timeout_sec=120.0)
            except EuiccError as error:
                if action != "delete" or error.code not in ("lpac_failed", "lpac_exec_failed", "apdu_reply"):
                    raise
                remaining = _clean_profiles(run_lpac(["profile", "list"]))
                if any(row["iccid"] == data["iccid"] for row in remaining):
                    raise
                info["diagnostic"] = "delete_response_lost_verified_absent"
            if progress_cb:
                progress_cb("command_completed", {})
        elif action == "download":
            args = ["profile", "download", "-p", "-a", data["activation"]]
            if data.get("confirmation"):
                args.extend(["-c", data["confirmation"]])
            if progress_cb:
                progress_cb("submitted", {})
            run_lpac(args, timeout_sec=600.0, preview=True)
            if progress_cb:
                progress_cb("command_completed", {})
        elif action == "notifications":
            notifications = _clean_notifications(run_lpac(["notification", "list"]))
            available = {r["seqNumber"] for r in notifications if type(r.get("seqNumber")) is int}
            sequences = data.get("sequences")
            selected = sorted(available if sequences is None else set(sequences))
            if not set(selected) <= available:
                raise EuiccError("notification_missing")
            processed = failed = 0
            if selected and progress_cb:
                progress_cb("submitted", {})
            for sequence in selected:
                try:
                    args = ["notification", "remove", str(sequence)] if data.get("remove") else ["notification", "process", "-r", str(sequence)]
                    run_lpac(args, timeout_sec=60.0)
                    processed += 1
                except EuiccError as exc:
                    if exc.code in ("cancelled", "operation_timeout"):
                        raise
                    failed += 1
            info.update(processed=processed, failed=failed)
            if progress_cb:
                progress_cb("command_completed", {})

        if progress_cb:
            progress_cb("reading_profiles", {})
        info["profiles"] = _clean_profiles(run_lpac(["profile", "list"]))
        if action in ("enable", "disable", "delete", "nickname"):
            current = next((r for r in info["profiles"] if r["iccid"] == data["iccid"]), None)
            if ((action == "delete" and current is not None) or
                    (action != "delete" and current is None) or
                    (action in ("enable", "disable") and current["profileState"].lower() !=
                     ("enabled" if action == "enable" else "disabled")) or
                    (action == "nickname" and current["profileNickname"] != data["nickname"])):
                raise EuiccError("readback_failed")
        info["notifications"] = _clean_notifications(run_lpac(["notification", "list"]))
        if before_notifications is not None:
            seen = {n.get("seqNumber") for n in before_notifications if isinstance(n, dict)}
            for item in info["notifications"]:
                sequence = item.get("seqNumber")
                if type(sequence) is int and sequence not in seen:
                    try:
                        run_lpac(["notification", "process", "-r", str(sequence)], timeout_sec=60.0)
                    except EuiccError as exc:
                        if exc.code in ("cancelled", "operation_timeout"):
                            raise
                        info["warning"] = "notification_report"
            info["notifications"] = _clean_notifications(run_lpac(["notification", "list"]))
        if explicit_aid:
            info["aid"] = explicit_aid
        elif effective_aid != _EUICC_ISDR:
            info["aid"] = effective_aid
        else:
            info["aid"] = ""
        return info


def _euicc_direct_base(slot: int, aid: str = "") -> dict[str, Any]:
    return {
        "slot": str(slot), "aid": aid, "transport": "csim", "scan_se": False,
        "iccid": "", "nickname": "", "activation": "", "confirmation": "",
        "sequences": None, "remove": False, "confirm": "",
    }


def _euicc_direct_run(data: dict[str, Any]) -> dict[str, Any]:
    try:
        info = _euicc_perform(data)
        return {"ok": True, **info}
    except EuiccError as exc:
        out = {"ok": False, "error": exc.code}
        if exc.diagnostic:
            out["diagnostic"] = exc.diagnostic
        return out
    except Exception:
        return {"ok": False, "error": "operation_failed"}


def euicc_status(slot: int, eid: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    data = {**_euicc_direct_base(slot), "action": "scan"}
    if eid:
        if not _EID_RE.fullmatch(str(eid)):
            return {"ok": False, "error": "invalid EID"}
        data["_expected_eid"] = str(eid)
    return _euicc_direct_run(data)


def euicc_scan(slot: int, aid: Any = "", scan_se: Any = False, eid: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    if aid not in ("", *_EUICC_AIDS) or type(scan_se) is not bool:
        return {"ok": False, "error": "invalid_request"}
    data = {**_euicc_direct_base(slot, str(aid)), "action": "scan", "scan_se": scan_se}
    if eid:
        if not _EID_RE.fullmatch(str(eid)):
            return {"ok": False, "error": "invalid EID"}
        data["_expected_eid"] = str(eid)
    return _euicc_direct_run(data)


def euicc_download(slot: int, activation: Any, confirmation: Any = "", eid: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    if not isinstance(eid, str) or not _EID_RE.fullmatch(eid):
        return {"ok": False, "error": "scan_required"}
    try:
        act = _validate_activation(activation)
    except EuiccError as exc:
        return {"ok": False, "error": exc.code}
    conf = confirmation or ""
    if not isinstance(conf, str) or len(conf) > 128 or any(ord(c) < 32 for c in conf):
        return {"ok": False, "error": "invalid_request"}
    data = {**_euicc_direct_base(slot), "action": "download", "activation": act,
            "confirmation": conf, "eid": eid}
    _EUICC_LOCAL.auto_confirm_preview = True
    try:
        return _euicc_direct_run(data)
    finally:
        _EUICC_LOCAL.auto_confirm_preview = False


def euicc_profile(slot: int, action: Any = None, iccid: Any = "", nickname: Any = "", eid: Any = None, confirm: Any = "yes", kind: Any = None, op: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    if isinstance(action, dict):
        payload = action
        act = str(payload.get("action") or payload.get("op") or kind or op or "")
        iccid = payload.get("iccid", iccid)
        nickname = payload.get("nickname", nickname)
        eid = payload.get("eid", eid)
        confirm = payload.get("confirm", confirm)
    else:
        act = str(action or kind or op or "")
    if act == "list":
        data = {**_euicc_direct_base(slot), "action": "scan"}
    elif act in ("enable", "disable", "delete", "nickname"):
        if not isinstance(eid, str) or not _EID_RE.fullmatch(eid):
            return {"ok": False, "error": "scan_required"}
        data = {**_euicc_direct_base(slot), "action": act, "iccid": str(iccid or ""),
                "nickname": nickname if isinstance(nickname, str) else "", "eid": eid,
                "confirm": confirm}
        try:
            _validate_euicc_job({**data, "job": "0" * 32})
        except EuiccError as exc:
            return {"ok": False, "error": exc.code}
    else:
        return {"ok": False, "error": "invalid_request"}
    return _euicc_direct_run(data)


def euicc_notifications(slot: int, sequences: Any = None, remove: Any = False, confirm: Any = None, eid: Any = None) -> dict[str, Any]:
    if slot not in (0, 1):
        return {"ok": False, "error": "slot must be 0 or 1"}
    data = {**_euicc_direct_base(slot), "action": "notifications", "sequences": sequences,
            "remove": remove, "confirm": confirm}
    if eid:
        if not _EID_RE.fullmatch(str(eid)):
            return {"ok": False, "error": "invalid EID"}
        data["eid"] = str(eid)
    try:
        probe = {**data, "job": "0" * 32}
        if data.get("eid"):
            _validate_euicc_job(probe)
        else:
            if type(remove) is not bool or (sequences is not None and (not isinstance(sequences, list) or len(sequences) > 256 or any(type(n) is not int or not 0 <= n <= 0xffffffff for n in sequences))):
                raise EuiccError("invalid_request")
            if remove and confirm != "yes":
                raise EuiccError("confirmation_required")
    except EuiccError as exc:
        return {"ok": False, "error": exc.code}
    return _euicc_direct_run(data)


_EUICC_JOB_KEYS = (
    "ok", "job", "slot", "action", "state", "stage", "preview", "metadata", "write",
    "result", "submitted", "error", "aid", "remove", "diagnostic", "warning",
)
_euicc_jobs_lock = threading.RLock()
_euicc_jobs_mem: dict[str, dict[str, Any]] = {}
_euicc_controls: dict[str, dict[str, Any]] = {}


def _euicc_job_path(key: str) -> Path:
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
        raise EuiccError("invalid_job")
    return EUICC_RUN_DIR / f"job-{key}.json"


def _euicc_public_job(state: dict[str, Any]) -> dict[str, Any]:
    clean = {k: state[k] for k in _EUICC_JOB_KEYS if k in state}
    clean["ok"] = 1
    if "slot" in clean:
        clean["slot"] = str(clean["slot"])
    return json.loads(json.dumps(clean, ensure_ascii=False))


def _euicc_write_job(state: dict[str, Any]) -> None:
    _write_json_file(_euicc_job_path(str(state["job"])), state)


def _euicc_update_job(key: str, **fields: Any) -> dict[str, Any]:
    with _euicc_jobs_lock:
        state = dict(_euicc_jobs_mem.get(key) or _read_json_file(_euicc_job_path(key)) or {"job": key})
        state.update(fields)
        _euicc_jobs_mem[key] = state
        _euicc_write_job(state)
        return _euicc_public_job(state)


def euicc_job_status(key_or_data: Any) -> dict[str, Any]:
    key = key_or_data.get("job") if isinstance(key_or_data, dict) else key_or_data
    try:
        _euicc_job_path(str(key))
    except EuiccError as exc:
        return {"ok": 0, "error": exc.code}
    key = str(key)
    with _euicc_jobs_lock:
        state = dict(_euicc_jobs_mem.get(key) or _read_json_file(_euicc_job_path(key)) or {})
        if not state:
            return {"ok": 0, "error": "invalid_job"}
        if state.get("state") == "running":
            pid = state.get("pid")
            ticks = state.get("ticks")
            current_ticks = _process_ticks(pid) if isinstance(pid, int) else None
            alive = current_ticks is not None and (not ticks or current_ticks == ticks)
            if not alive:
                state.update(state="failed", error="operation_interrupted", preview=False)
                _euicc_jobs_mem[key] = state
                with contextlib.suppress(OSError):
                    _euicc_write_job(state)
        return _euicc_public_job(state)


def euicc_job_current() -> dict[str, Any]:
    cur = _read_json_file(EUICC_RUN_DIR / "current.json")
    if cur and isinstance(cur.get("job"), str):
        return euicc_job_status(cur["job"])
    return {"ok": 1, "state": "idle"}


def euicc_job_answer(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or type(data.get("accept")) is not bool:
        return {"ok": 0, "error": "invalid_request"}
    key = str(data.get("job") or "")
    state = euicc_job_status(key)
    if not state.get("ok") or state.get("state") != "running" or not state.get("preview"):
        return {"ok": 0, "error": "invalid_request" if state.get("state") == "running" else "operation_interrupted"}
    with _euicc_jobs_lock:
        control = _euicc_controls.get(key)
    if not control:
        return {"ok": 0, "error": "operation_interrupted"}
    cond: threading.Condition = control["preview_cond"]
    with cond:
        control["preview_answer"] = bool(data["accept"])
        cond.notify_all()
    return {"ok": 1}


def euicc_job_cancel(data: Any) -> dict[str, Any]:
    key = str((data or {}).get("job") or "") if isinstance(data, dict) else ""
    state = euicc_job_status(key)
    if not state.get("ok") or state.get("state") != "running":
        return {"ok": 0, "error": "operation_interrupted"}
    with _euicc_jobs_lock:
        control = _euicc_controls.get(key)
    if control:
        control["cancel_event"].set()
        proc = control.get("process")
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.send_signal(signal.SIGINT)
    return {"ok": 1}


def _euicc_worker(key: str, data: dict[str, Any], control: dict[str, Any]) -> None:
    def progress(stage: str, extra: dict[str, Any] | None = None) -> None:
        extra = extra or {}
        if stage == "command_completed":
            _euicc_update_job(key, submitted=True)
        elif stage == "preview":
            fields: dict[str, Any] = {"stage": "preview", "preview": True}
            if extra.get("metadata"):
                fields["metadata"] = extra["metadata"]
            _euicc_update_job(key, **fields)
        elif stage == "preview_done":
            _euicc_update_job(key, preview=False, stage="writing")
        elif stage == "reading_profiles":
            _euicc_update_job(key, stage=stage)
        elif isinstance(stage, str) and re.fullmatch(r"[a-z0-9_]{1,80}", stage):
            fields = {"stage": stage}
            if extra.get("metadata"):
                fields["metadata"] = extra["metadata"]
            if isinstance(extra.get("data"), dict):
                d = extra["data"]
                if any(k in d for k in ("total", "written", "percent")):
                    fields["write"] = {k: d[k] for k in ("total", "written", "percent") if k in d}
            _euicc_update_job(key, **fields)

    try:
        result = _euicc_perform(data, progress_cb=progress, cancel_event=control["cancel_event"], control=control)
        _euicc_update_job(key, state="done", stage="done", preview=False, result=result)
    except EuiccError as exc:
        with contextlib.suppress(OSError):
            extra = {"diagnostic": exc.diagnostic} if exc.diagnostic else {}
            _euicc_update_job(key, state="failed", stage="failed", preview=False, error=exc.code, **extra)
    except Exception:
        with contextlib.suppress(OSError):
            _euicc_update_job(key, state="failed", stage="failed", preview=False, error="operation_failed")
    finally:
        with _euicc_jobs_lock:
            _euicc_controls.pop(key, None)
            finished = [k for k, s in _euicc_jobs_mem.items() if s.get("state") != "running"]
            for old in finished[:-32]:
                _euicc_jobs_mem.pop(old, None)


def _euicc_lock_free() -> bool:
    EUICC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(EUICC_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    finally:
        os.close(fd)


def euicc_job_start(data: Any) -> dict[str, Any]:
    try:
        norm = _validate_euicc_job(data)
    except EuiccError as exc:
        return {"ok": 0, "error": exc.code}
    if not _find_lpac():
        return {"ok": 0, "error": "lpac_missing"}
    key = norm["job"]
    canonical = json.dumps(dict(sorted(norm.items())), ensure_ascii=False, separators=(",", ":"))
    req_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with _euicc_jobs_lock:
        prior = _euicc_jobs_mem.get(key) or _read_json_file(_euicc_job_path(key))
        if prior:
            if prior.get("request_hash") and not hmac.compare_digest(str(prior["request_hash"]), req_hash):
                return {"ok": 0, "error": "request_changed"}
            return euicc_job_status(key)
        if any(s.get("state") == "running" for s in _euicc_jobs_mem.values()):
            return {"ok": 0, "error": "operation_busy"}
        if not _euicc_lock_free():
            return {"ok": 0, "error": "operation_busy"}
        try:
            EUICC_RUN_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            return {"ok": 0, "error": "operation_failed"}
        cond = threading.Condition()
        control = {
            "cancel_event": threading.Event(), "preview_cond": cond,
            "preview_answer": None, "process": None,
        }
        initial = {
            "ok": 1, "job": key, "slot": norm["slot"], "action": norm["action"],
            "state": "running", "aid": norm["aid"], "remove": norm["remove"],
            "stage": "preparing", "preview": False, "submitted": False,
            "pid": os.getpid(), "ticks": _process_ticks(os.getpid()), "request_hash": req_hash,
        }
        _euicc_jobs_mem[key] = initial
        _euicc_controls[key] = control
        try:
            _euicc_write_job(initial)
            _write_json_file(EUICC_RUN_DIR / "current.json", {"job": key})
            jobs = sorted(EUICC_RUN_DIR.glob("job-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in jobs[24:]:
                if old.stem[4:] not in _euicc_controls:
                    old.unlink(missing_ok=True)
            threading.Thread(target=_euicc_worker, args=(key, norm, control), daemon=True).start()
        except Exception:
            _euicc_jobs_mem.pop(key, None)
            _euicc_controls.pop(key, None)
            return {"ok": 0, "error": "operation_failed"}
        return _euicc_public_job(initial)



# ------------------------------------------------------------------ Dispatch

def handle_request(req: Any) -> dict[str, Any]:
    if not isinstance(req, dict):
        return {"ok": False, "error": "request must be a JSON object"}
    action = req.get("action")
    if action == "ping":
        return {"ok": True, "ts": int(time.time()), "control": ALLOW_CONTROL}
    if action == "qmi_status":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return read_qmi_status(slot)
    if action == "dmail_info":
        return read_dmail_info(force=bool(req.get("fresh")))
    if action == "hotspot_status":
        return read_hotspot_status()
    if action == "hotspot_config_get":
        return hotspot_config_get()
    if action == "hotspot_clients":
        return hotspot_clients()
    if action == "hotspot_qr":
        return hotspot_qr()
    if action == "hotspot_idle_get":
        return hotspot_idle_get()
    if action == "accel_get":
        return accel_get()
    if action == "plmn_scan":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return plmn_scan(slot, req.get("rat", "auto"))
    if action == "euicc_status":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return euicc_status(slot, req.get("eid"))
    if action == "euicc_scan":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return euicc_scan(slot, req.get("aid", ""), req.get("scan_se", False), req.get("eid"))
    if action == "euicc_job_status":
        return euicc_job_status(req)
    if action == "euicc_job_current":
        return euicc_job_current()
    if action == "ttl_get":
        return ttl_get()
    if action == "netperf_get":
        return netperf_get()
    if action == "cpu_get":
        return cpu_get()
    if action == "cpu_cores_get":
        return cpu_cores_get()
    if action == "sim_slots":
        return read_sim_slots()
    if action == "sms_list":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        try:
            page = int(req.get("page", 1))
        except (TypeError, ValueError):
            page = 1
        return sms_list(slot, page)
    if action == "sms_show":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        try:
            msg_id = int(req.get("id"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid message id"}
        return sms_show(slot, msg_id)
    if action == "sms_sync":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        try:
            after_id = max(0, int(req.get("after_id", 0) or 0))
        except (TypeError, ValueError):
            after_id = 0
        return sms_sync(slot, after_id)
    if action == "lock_get":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return lock_get(slot)
    if action == "nfc_get":
        return nfc_get()
    if action == "sim_radio_get":
        return sim_radio_get()
    if action == "apn_get":
        return apn_get()
    if action == "sim_pin_get":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": 0, "error": "slot must be 0 or 1"}
        return sim_pin_get(slot)

    # Allowlisted control actions
    if action in (
        "sms_send", "sms_delete", "hotspot_set", "hotspot_config_set", "data_set",
        "data_sim_set", "lock_set", "nfc_set", "hotspot_kick", "ttl_set",
        "netperf_set", "cpu_apply", "cpu_forget", "cpu_cores_apply",
        "usb_role_set", "radio_set", "modem_reset", "sim_pin_unlock", "apn_set",
        "accel_set", "hotspot_idle_set", "plmn_set",
        "euicc_download", "euicc_profile", "euicc_notifications",
        "euicc_job_start", "euicc_job_answer", "euicc_job_cancel",
    ):
        if not ALLOW_CONTROL:
            return {"ok": False, "error": "control actions are disabled"}
        if action == "sms_send":
            slot = _parse_slot(req.get("slot", 0))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return sms_send(slot, req.get("num"), req.get("text"))
        if action == "sms_delete":
            slot = _parse_slot(req.get("slot", 0))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return sms_delete(slot, req.get("id"))
        if action == "hotspot_set":
            on = _parse_bool(req.get("on"))
            if on is None:
                return {"ok": False, "error": "on must be boolean"}
            return hotspot_set(on)
        if action == "hotspot_config_set":
            return hotspot_config_set(req.get("config"))
        if action == "data_set":
            on = _parse_bool(req.get("on"))
            if on is None:
                return {"ok": False, "error": "on must be boolean"}
            return data_set(on)
        if action == "data_sim_set":
            slot = _parse_slot(req.get("slot"))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return data_sim_set(slot)
        if action == "lock_set":
            slot = _parse_slot(req.get("slot", 0))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return lock_set(slot, req.get("kind"), req.get("val"))
        if action == "nfc_set":
            on = _parse_bool(req.get("enabled"))
            if on is None:
                return {"ok": False, "error": "nfc_invalid"}
            return nfc_set(on)
        if action == "hotspot_kick":
            return hotspot_kick(req.get("mac"))
        if action == "ttl_set":
            return ttl_set(req.get("value"))
        if action == "netperf_set":
            return netperf_set(req.get("algorithm"))
        if action == "cpu_apply":
            payload = req.get("payload") if "payload" in req else req.get("config")
            return cpu_apply(payload)
        if action == "cpu_forget":
            return cpu_forget()
        if action == "cpu_cores_apply":
            payload = req.get("payload") if "payload" in req else req.get("config")
            return cpu_cores_apply(payload)
        if action == "usb_role_set":
            return usb_role_set(req.get("role"))
        if action == "radio_set":
            on = _parse_bool(req.get("on"))
            if on is None:
                return {"ok": False, "error": "on must be boolean"}
            return radio_set(on, req.get("slot"))
        if action == "modem_reset":
            return modem_reset()
        if action == "sim_pin_unlock":
            slot = _parse_slot(req.get("slot", 0))
            if slot is None:
                return {"ok": 0, "error": "slot must be 0 or 1"}
            return sim_pin_unlock(slot, req.get("pin"))
        if action == "apn_set":
            return apn_set(req.get("op"), req.get("payload"))
        if action == "accel_set":
            return accel_set(req.get("enabled"), req.get("flow_offload"), req.get("irq_rps"), req.get("mihomo_bigcore"))
        if action == "hotspot_idle_set":
            return hotspot_idle_set(req.get("minutes"))
        if action == "plmn_set":
            slot = _parse_slot(req.get("slot"))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return plmn_set(slot, req.get("mode"), req.get("mcc"), req.get("mnc"))
        if action == "euicc_download":
            slot = _parse_slot(req.get("slot"))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return euicc_download(slot, req.get("activation"), req.get("confirmation", ""), req.get("eid"))
        if action == "euicc_profile":
            slot = _parse_slot(req.get("slot"))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            op = req.get("op", req.get("profile_action", req.get("kind")))
            return euicc_profile(slot, op, req.get("iccid", ""), req.get("nickname", ""), req.get("eid"), req.get("confirm", "yes"))
        if action == "euicc_notifications":
            slot = _parse_slot(req.get("slot"))
            if slot is None:
                return {"ok": False, "error": "slot must be 0 or 1"}
            return euicc_notifications(slot, req.get("sequences"), req.get("remove", False), req.get("confirm"), req.get("eid"))
        if action == "euicc_job_start":
            job_req = {k: req[k] for k in (
                "job", "slot", "transport", "eid", "iccid", "nickname", "activation",
                "confirmation", "confirm", "aid", "scan_se", "sequences", "remove",
            ) if k in req}
            job_req["action"] = req.get("op", req.get("job_action"))
            return euicc_job_start(job_req)
        if action == "euicc_job_answer":
            return euicc_job_answer(req)
        if action == "euicc_job_cancel":
            return euicc_job_cancel(req)

    return {"ok": False, "error": "unsupported action"}


def _parse_allowed_uids(raw: str | None) -> frozenset[int]:
    if raw is None or not raw.strip():
        return frozenset({0})
    parsed: set[int] = {0}
    for token in raw.split(","):
        item = token.strip()
        if not re.fullmatch(r"[0-9]+", item):
            print(f"bixi-owrt-bridge: invalid BIXI_ALLOWED_UIDS entry {item!r}; falling back to uid 0 only", file=sys.stderr)
            return frozenset({0})
        uid_val = int(item)
        if uid_val < 0 or uid_val > 2147483647:
            print(f"bixi-owrt-bridge: out-of-range BIXI_ALLOWED_UIDS entry {item!r}; falling back to uid 0 only", file=sys.stderr)
            return frozenset({0})
        parsed.add(uid_val)
    return frozenset(parsed)


def _allowed_peer_uids() -> frozenset[int]:
    if ALLOWED_PEER_UIDS is not None:
        return frozenset(ALLOWED_PEER_UIDS)
    return _parse_allowed_uids(os.environ.get("BIXI_ALLOWED_UIDS"))


def _get_peer_cred(conn: socket.socket) -> tuple[int, int, int] | None:
    so_peercred = getattr(socket, "SO_PEERCRED", 17)
    fmt = "iII"
    size = struct.calcsize(fmt)
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, so_peercred, size)
        if len(raw) != size:
            return None
        pid, uid, gid = struct.unpack(fmt, raw)
        return (int(pid), int(uid), int(gid))
    except (OSError, struct.error):
        return None


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.connection.settimeout(5.0)
            cred = _get_peer_cred(self.connection)
            allowed_uids = _allowed_peer_uids()
            if cred is None or cred[1] not in allowed_uids:
                if cred is None:
                    print("bixi-owrt-bridge: rejected peer: SO_PEERCRED unavailable", file=sys.stderr)
                else:
                    print(
                        f"bixi-owrt-bridge: rejected unauthorized peer pid={cred[0]} uid={cred[1]} gid={cred[2]}",
                        file=sys.stderr,
                    )
                resp: dict[str, Any] = {
                    "ok": 0,
                    "error": "unauthorized_peer",
                    "detail": "peer credentials rejected",
                }
                payload = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                self.wfile.write(payload)
                self.wfile.flush()
                return
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if not raw:
                return
            if len(raw) > MAX_REQUEST_BYTES:
                resp = {"ok": False, "error": "request too large"}
            else:
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    resp = {"ok": False, "error": "invalid JSON"}
                else:
                    resp = handle_request(req)
            payload = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class ThreadedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(sock_path: str) -> int:
    _replay_persisted_state()
    parent = Path(sock_path).resolve().parent
    parent_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    if (not parent_existed) or parent.name == "bixi-owrt":
        try:
            os.chmod(parent, 0o750)
        except OSError:
            pass
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass

    old_umask = os.umask(0o117)
    try:
        server = ThreadedUnixServer(sock_path, BridgeHandler)
    finally:
        os.umask(old_umask)
    os.chmod(sock_path, 0o660)
    threading.Thread(target=_hotspot_idle_loop, daemon=True).start()

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Host QMI/dmail/SMS/hotspot bridge for OpenWrt container")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="Unix socket path")
    parser.add_argument("--apply-guard", action="store_true", help="Apply host nftables inet bixi_owrt_guard table and exit")
    args = parser.parse_args()
    if args.apply_guard:
        ok, err = apply_owrt_guard_nft()
        if not ok:
            print(f"bixi-owrt-bridge: failed to apply owrt guard nftables: {err}", file=sys.stderr)
            return 1
        return 0
    return serve(args.socket)


if __name__ == "__main__":
    sys.exit(main())
