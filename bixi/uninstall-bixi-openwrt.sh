#!/usr/bin/env bash
# Clean uninstaller for Xiaomi MIX Flip 2 (bixi) containerized OpenWrt.
# Does NOT touch host NetworkManager, /run/bixi-hotspot, or bixi-qmi-menu.
set -euo pipefail

MACHINE_DIR="/var/lib/machines/openwrt"
CACHE_DIR="${BIXI_OWRT_CACHE:-/var/cache/bixi-openwrt}"
STATE_DIR="/var/lib/bixi-owrt"
BRIDGE_DST="/usr/local/libexec/bixi-owrt-bridge.py"
LPAC_BIN_DST="/usr/local/bin/bixi-lpac"
EUICC_SHARE_DIR="/usr/local/share/bixi-euicc"
BRIDGE_UNIT="/etc/systemd/system/bixi-owrt-bridge.service"
GUARD_UNIT="/etc/systemd/system/bixi-owrt-guard.service"
OWRT_UNIT="/etc/systemd/system/bixi-openwrt.service"
OWRT_DEFAULT_FILE="/etc/default/bixi-openwrt"
KEEP_CACHE=0
PURGE=0

for arg in "$@"; do
    case "$arg" in
        --keep-cache) KEEP_CACHE=1 ;;
        --purge) PURGE=1 ;;
        -h|--help)
            echo "Usage: $0 [--keep-cache] [--purge]"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "ERROR: Run as root (sudo $0)." >&2; exit 1; }

echo "==> Stopping and disabling systemd services"
systemctl stop bixi-openwrt.service 2>/dev/null || true
systemctl stop bixi-owrt-bridge.service 2>/dev/null || true
systemctl stop bixi-owrt-guard.service 2>/dev/null || true
systemctl disable bixi-openwrt.service 2>/dev/null || true
systemctl disable bixi-owrt-bridge.service 2>/dev/null || true
systemctl disable bixi-owrt-guard.service 2>/dev/null || true

echo "==> Removing dedicated nftables tables (bixi_accel, bixi_ttl, bixi_owrt_guard)"
if command -v nft >/dev/null 2>&1; then
    for tbl in bixi_accel bixi_ttl bixi_owrt_guard; do
        nft delete table inet "$tbl" 2>/dev/null || true
    done
fi

echo "==> Removing systemd units, host bridge, and eUICC assets"
rm -f "$OWRT_UNIT" "$BRIDGE_UNIT" "$GUARD_UNIT" "$BRIDGE_DST" "$LPAC_BIN_DST"
rm -rf "$EUICC_SHARE_DIR"
systemctl daemon-reload 2>/dev/null || true
rm -rf /run/bixi-owrt

echo "==> Removing container rootfs"
[ "$MACHINE_DIR" = "/var/lib/machines/openwrt" ] || { echo "ERROR: Refusing unexpected path: $MACHINE_DIR" >&2; exit 1; }
rm -rf "$MACHINE_DIR"

if [ "$KEEP_CACHE" -eq 0 ]; then
    echo "==> Removing download cache"
    rm -rf "$CACHE_DIR"
fi

if [ "$PURGE" -eq 1 ]; then
    echo "==> Purging persisted host settings ($STATE_DIR and $OWRT_DEFAULT_FILE)"
    [ "$STATE_DIR" = "/var/lib/bixi-owrt" ] || { echo "ERROR: Refusing unexpected path: $STATE_DIR" >&2; exit 1; }
    rm -rf "$STATE_DIR"
    rm -f "$OWRT_DEFAULT_FILE"
else
    echo "==> Preserving persisted settings in $STATE_DIR and $OWRT_DEFAULT_FILE (pass --purge to remove)"
fi

echo "==> Uninstall complete. Host networking and bixi-hotspot were left untouched."
