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

Allowlisted control actions (disabled when BIXI_ALLOW_CONTROL=0):
  - {"action": "sms_send", "slot": 0|1, "num": "<digits>", "text": "<msg>"}
  - {"action": "sms_delete", "slot": 0|1, "id": <int>|"all"}
  - {"action": "hotspot_set", "on": true|false}
  - {"action": "data_set", "on": true|false}
  - {"action": "data_sim_set", "slot": 0|1}
  - {"action": "lock_set", "slot": 0|1, "kind": "<kind>", "val": "<val>"}

Pure Python 3 standard library. Strict argument allowlists, no shell execution.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import signal
import errno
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
HOTSPOT_SAVED = Path(os.environ.get("BIXI_HOTSPOT_SAVED", "/run/bixi-owrt/hotspot-saved.json"))
HOSTAPD_CLI_BIN = os.environ.get("BIXI_HOSTAPD_CLI", "/usr/bin/hostapd_cli")
IW_BIN = os.environ.get("BIXI_IW_BIN", "/usr/sbin/iw")
DMAILCTL_BIN = os.environ.get("BIXI_DMAILCTL", "/usr/bin/dmailctl")
BUSCTL_BIN = os.environ.get("BIXI_BUSCTL", "/usr/bin/busctl")
DMAIL_DB = Path(os.environ.get("BIXI_DMAIL_DB", "/var/lib/dmail/messages.db"))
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


def _save_hotspot_config(cfg: dict[str, Any]) -> None:
    try:
        HOTSPOT_SAVED.parent.mkdir(parents=True, exist_ok=True)
        tmp = HOTSPOT_SAVED.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False)
        os.replace(tmp, HOTSPOT_SAVED)
    except OSError:
        pass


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
        return {"ok": True, "active": False, "hotspot": read_hotspot_status()}

    cfg = None
    if HOTSPOT_SAVED.is_file():
        try:
            raw = json.loads(HOTSPOT_SAVED.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = raw
        except (OSError, json.JSONDecodeError):
            cfg = None
    if not cfg:
        cfg = _capture_hotspot_config()
    if not cfg or not cfg.get("ssid"):
        return {"ok": False, "error": "no saved hotspot configuration to start"}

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
            return {"ok": False, "error": "saved hotspot password missing or too short"}
        cmd.append(pw)
    rc, out, err = _run_cmd(cmd, timeout=20.0)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"hotspot start failed (exit {rc})")}
    return {"ok": True, "active": True, "hotspot": read_hotspot_status()}



def _load_saved_hotspot_config() -> dict[str, Any]:
    if HOTSPOT_SAVED.is_file():
        try:
            raw = json.loads(HOTSPOT_SAVED.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def hotspot_config_get() -> dict[str, Any]:
    st = read_hotspot_status()
    live = _capture_hotspot_config() or {}
    saved = _load_saved_hotspot_config()
    merged = {**saved, **live}
    pw = str(merged.get('password') or '')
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
        'clients_count': st.get('clients_count'),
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
    }
    _save_hotspot_config(new_cfg)

    if country:
        iw_bin = _find_bin(IW_BIN, ('/sbin/iw', '/usr/bin/iw'))
        if iw_bin:
            _run_cmd([iw_bin, 'reg', 'set', country], timeout=3.0)

    if not enabled:
        rc, out, err = _run_cmd([ctl, 'stop'], timeout=CMD_TIMEOUT_SEC)
        if rc != 0:
            return {'ok': False, 'error': _last_line(err or out, f'hotspot stop failed (exit {rc})')}
        return {'ok': True, 'config': hotspot_config_get()}

    cmd = [ctl, 'start', ssid, band, std, sec, '1' if hidden_b else '0']
    if sec != 'open':
        cmd.append(pw)
    rc, out, err = _run_cmd(cmd, timeout=25.0)
    if rc != 0:
        return {'ok': False, 'error': _last_line(err or out, f'hotspot start failed (exit {rc})')}
    return {'ok': True, 'config': hotspot_config_get()}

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


def sms_sync(slot: int) -> dict[str, Any]:
    try:
        rows, total, unread, max_id = _query_sms_rows(slot, limit=200, offset=0, incoming_only=True, asc=True)
        return {
            "ok": True,
            "slot": slot,
            "total": total,
            "unread": unread,
            "max_id": max_id,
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
    return {
        "ok": True,
        "ts": int(time.time()),
        "auto_apply": 0,
        "mode": parsed["mode"],
        "endc": parsed["endc"],
        "lte": parsed["lte"],
        "nr": parsed["nr"],
        "cell": cells[0] if cells else "",
        "cells": cells,
        # bixi-qmi-menu does not yet expose individual band-lock masks via CLI;
        # leave write_caps empty so locks.js disables unsupported band buttons honestly.
        "write_caps": {"nr": "", "lte": ""},
        "caps": parsed["caps"],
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
    elif k in ("lte", "nr", "volte", "vonr", "auto_apply"):
        return {"ok": False, "error": f"lock kind '{k}' is not supported by bixi-qmi-menu yet"}
    else:
        return {"ok": False, "error": f"unknown lock kind: {k}"}

    rc, out, err = _run_cmd(cmd, timeout=CMD_TIMEOUT_SEC)
    if rc != 0:
        return {"ok": False, "error": _last_line(err or out, f"lock command failed (exit {rc})")}
    _invalidate_status_caches(slot)
    return {"ok": True, "kind": k, "val": v, "output": _last_line(out, "ok")}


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
        return sms_sync(slot)
    if action == "lock_get":
        slot = _parse_slot(req.get("slot", 0))
        if slot is None:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return lock_get(slot)
    if action == "nfc_get":
        return nfc_get()

    # Allowlisted control actions
    if action in ("sms_send", "sms_delete", "hotspot_set", "hotspot_config_set", "data_set", "data_sim_set", "lock_set", "nfc_set"):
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

    return {"ok": False, "error": "unsupported action"}


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.connection.settimeout(5.0)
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
    parent = os.path.dirname(os.path.abspath(sock_path))
    os.makedirs(parent, mode=0o755, exist_ok=True)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass

    server = ThreadedUnixServer(sock_path, BridgeHandler)
    os.chmod(sock_path, 0o660)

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
    args = parser.parse_args()
    return serve(args.socket)


if __name__ == "__main__":
    sys.exit(main())
