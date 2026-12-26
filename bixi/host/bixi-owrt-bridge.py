#!/usr/bin/env python3
"""Read-only host bridge daemon for Xiaomi MIX Flip 2 (bixi) OpenWrt container.

Listens on a Unix domain socket (default: /run/bixi-owrt/bridge.sock) and serves
newline-delimited JSON requests for:
  - {"action": "qmi_status", "slot": 0|1}
  - {"action": "hotspot_status"}
  - {"action": "sim_slots"}
  - {"action": "ping"}

Pure Python 3 standard library. No write operations, no arbitrary command execution.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_SOCKET = os.environ.get("BIXI_OWRT_BRIDGE_SOCK", "/run/bixi-owrt/bridge.sock")
QMI_MENU_BIN = os.environ.get("BIXI_QMI_MENU", "/usr/bin/bixi-qmi-menu")
HOTSPOT_DIR = Path(os.environ.get("BIXI_HOTSPOT_DIR", "/run/bixi-hotspot"))
SYS_NET_DIR = Path(os.environ.get("BIXI_SYS_NET_DIR", "/sys/class/net"))
CACHE_TTL_SEC = float(os.environ.get("BIXI_OWRT_CACHE_TTL", "1.0"))
QMI_TIMEOUT_SEC = float(os.environ.get("BIXI_QMI_TIMEOUT", "8.0"))
MAX_REQUEST_BYTES = 4096

SLOT_DEVICES = {0: "rmnet_data0", 1: "rmnet_data1"}

_cache_lock = threading.Lock()
_qmi_cache: dict[int, tuple[float, dict[str, Any]]] = {}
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

        # Header section (before first --- ... ---)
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
                eff_carriers.append({
                    "role": m.group(1),
                    "rat": m.group(2),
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

    # Fuse carriers: prefer effective_carriers when present, else rf_bands enriched with lte_ca_cells.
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

    # Derived primary registration/serving summaries for fast consumers.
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

    # Convenient hex strings for TAC/CID matching luci-app-mu300 conventions.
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

    if not os.path.isfile(QMI_MENU_BIN) or not os.access(QMI_MENU_BIN, os.X_OK):
        return {"ok": False, "slot": slot, "error": f"{QMI_MENU_BIN} not found or not executable"}

    cmd = [QMI_MENU_BIN, "status", "--sim", str(slot + 1)]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=QMI_TIMEOUT_SEC,
            check=False,
            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "slot": slot, "error": "bixi-qmi-menu timed out"}
    except OSError as exc:
        return {"ok": False, "slot": slot, "error": str(exc)}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()
        return {"ok": False, "slot": slot, "error": err[-1][:240] if err else f"exit {proc.returncode}"}

    result = parse_qmi_snapshot(proc.stdout, slot)
    with _cache_lock:
        _qmi_cache[slot] = (time.monotonic(), result)
    return result


def read_hotspot_status() -> dict[str, Any]:
    status_path = HOTSPOT_DIR / "status.json"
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
        "leases": [],
    }
    try:
        if status_path.is_file():
            raw = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("active", "iface", "band", "standard", "ssid", "security", "hidden"):
                    if k in raw:
                        data[k] = raw[k]
    except (OSError, json.JSONDecodeError) as exc:
        data["status_error"] = str(exc)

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


def read_sim_slots() -> dict[str, Any]:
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
        slots.append({
            "slot": slot,
            "sim": slot + 1,
            "device": dev,
            "iface_present": present,
            "operstate": operstate,
            "state": _last_reg_state.get(slot, "unknown"),
        })
    return {"ok": True, "slots": slots}


def handle_request(req: Any) -> dict[str, Any]:
    if not isinstance(req, dict):
        return {"ok": False, "error": "request must be a JSON object"}
    action = req.get("action")
    if action == "ping":
        return {"ok": True, "ts": int(time.time())}
    if action == "qmi_status":
        raw_slot = req.get("slot", 0)
        if raw_slot in (0, "0"):
            slot = 0
        elif raw_slot in (1, "1"):
            slot = 1
        else:
            return {"ok": False, "error": "slot must be 0 or 1"}
        return read_qmi_status(slot)
    if action == "hotspot_status":
        return read_hotspot_status()
    if action == "sim_slots":
        return read_sim_slots()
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
    parser = argparse.ArgumentParser(description="Read-only host QMI/hotspot bridge for OpenWrt container")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="Unix socket path")
    args = parser.parse_args()
    return serve(args.socket)


if __name__ == "__main__":
    sys.exit(main())
