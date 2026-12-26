#!/usr/bin/env bash
# Clean uninstaller for Xiaomi MIX Flip 2 (bixi) containerized OpenWrt.
# Does NOT touch host NetworkManager, /run/bixi-hotspot, or bixi-qmi-menu.
set -euo pipefail

MACHINE_DIR="/var/lib/machines/openwrt"
CACHE_DIR="${BIXI_OWRT_CACHE:-/var/cache/bixi-openwrt}"
BRIDGE_DST="/usr/local/libexec/bixi-owrt-bridge.py"
BRIDGE_UNIT="/etc/systemd/system/bixi-owrt-bridge.service"
OWRT_UNIT="/etc/systemd/system/bixi-openwrt.service"
KEEP_CACHE=0

for arg in "$@"; do
    case "$arg" in
        --keep-cache) KEEP_CACHE=1 ;;
        -h|--help)
            echo "Usage: $0 [--keep-cache]"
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
systemctl disable bixi-openwrt.service 2>/dev/null || true
systemctl disable bixi-owrt-bridge.service 2>/dev/null || true

echo "==> Removing systemd units and host bridge"
rm -f "$OWRT_UNIT" "$BRIDGE_UNIT" "$BRIDGE_DST"
systemctl daemon-reload 2>/dev/null || true
rm -rf /run/bixi-owrt

echo "==> Removing container rootfs"
[ "$MACHINE_DIR" = "/var/lib/machines/openwrt" ] || { echo "ERROR: Refusing unexpected path: $MACHINE_DIR" >&2; exit 1; }
rm -rf "$MACHINE_DIR"

if [ "$KEEP_CACHE" -eq 0 ]; then
    echo "==> Removing download cache"
    rm -rf "$CACHE_DIR"
fi

echo "==> Uninstall complete. Host networking and bixi-hotspot were left untouched."
