#!/usr/bin/env bash
# One-click Stage 1/2 installer & in-place upgrader for Xiaomi MIX Flip 2 (SM8750 / bixi)
# Containerized OpenWrt 25.12.7 + Aurora 1.4.0 + luci-app-mu300
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

OWRT_VER="25.12.7"
OWRT_TARBALL="openwrt-${OWRT_VER}-armsr-armv8-rootfs.tar.gz"
OWRT_URL="https://downloads.openwrt.org/releases/${OWRT_VER}/targets/armsr/armv8/${OWRT_TARBALL}"
OWRT_SHA256="ed4cf6fe00c0984c58f589e7f9588fcd91deff4dd354fb91610c19e962755472"

THEME_APK="luci-theme-aurora-1.4.0-r20260920.apk"
THEME_URL="https://github.com/eamonxg/luci-theme-aurora/releases/download/v1.4.0/${THEME_APK}"
THEME_SHA256="05f9015e0a4e2859f6a153f69e472f2984481490d4ce6db19b8a41bba7264f1e"

AURORA_CONFIG_BASE="https://github.com/eamonxg/luci-app-aurora-config/releases/download/v1.2.5"
AURORA_CONFIG_MANIFEST="${REPO_ROOT}/openwrt/aurora-config-packages.sha256"

LPAC_BIN_DST="/usr/local/bin/bixi-lpac"
LPAC_URL="${BIXI_LPAC_URL:-https://github.com/Akenari011/denial-xiaomi-bixi/releases/download/bixi-lpac-r2/bixi-lpac}"
LPAC_SHA256="${BIXI_LPAC_SHA256:-a1d1361767e69fa23727d738f4231541259ae23ed80f41fc341f8be97a51df28}"

MACHINE_DIR="/var/lib/machines/openwrt"
CACHE_DIR="${BIXI_OWRT_CACHE:-/var/cache/bixi-openwrt}"
STATE_DIR="/var/lib/bixi-owrt"
BRIDGE_DST="/usr/local/libexec/bixi-owrt-bridge.py"
BRIDGE_UNIT="/etc/systemd/system/bixi-owrt-bridge.service"
GUARD_UNIT="/etc/systemd/system/bixi-owrt-guard.service"
OWRT_UNIT="/etc/systemd/system/bixi-openwrt.service"

START_SERVICES=1
FORCE_FRESH=0
FORCE_UPGRADE=0
LPAC_LOCAL_BIN=""
SKIP_LPAC=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --no-start) START_SERVICES=0 ;;
        --fresh) FORCE_FRESH=1 ;;
        --upgrade) FORCE_UPGRADE=1 ;;
        --skip-lpac) SKIP_LPAC=1 ;;
        --lpac-bin)
            shift
            [ "$#" -gt 0 ] && [ -n "$1" ] || { echo "ERROR: --lpac-bin requires a non-empty file path" >&2; exit 2; }
            LPAC_LOCAL_BIN="$1"
            ;;
        --lpac-bin=*)
            LPAC_LOCAL_BIN="${1#*=}"
            [ -n "$LPAC_LOCAL_BIN" ] || { echo "ERROR: --lpac-bin requires a non-empty file path" >&2; exit 2; }
            ;;
        -h|--help)
            echo "Usage: $0 [--no-start] [--upgrade|--fresh] [--lpac-bin <path>] [--skip-lpac]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "==> $*"; }

[ "$(id -u)" -eq 0 ] || die "Run as root (sudo $0)."
for cmd in curl sha256sum tar install systemd-nspawn systemctl python3; do
    command -v "$cmd" >/dev/null 2>&1 || die "Missing required host command: $cmd"
done
[ -s "$AURORA_CONFIG_MANIFEST" ] || die "Missing Aurora manifest: $AURORA_CONFIG_MANIFEST"
[ -d "${REPO_ROOT}/openwrt/luci-app-mu300" ] || die "Missing luci-app-mu300 directory"
[ -d "${SCRIPT_DIR}/overlay" ] || die "Missing bixi/overlay directory"
[ -s "${SCRIPT_DIR}/host/bixi-owrt-bridge.py" ] || die "Missing bixi-owrt-bridge.py"
for cert in gsma china entrust; do
    [ -s "${SCRIPT_DIR}/euicc/trust/${cert}.pem" ] || die "Missing eUICC trust certificate: ${cert}.pem"
done

verify_sha256() {
    local file="$1" want="$2" got
    got="$(sha256sum "$file" | awk '{print $1}')"
    if [ "$got" != "$want" ]; then
        echo "ERROR: SHA-256 mismatch for $file (expected $want, got $got)" >&2
        return 1
    fi
}

download_verified() {
    local url="$1" dst="$2" want="$3"
    if [ -s "$dst" ]; then
        if [ "$(sha256sum "$dst" | awk '{print $1}')" = "$want" ]; then
            log "Using verified cache: $(basename "$dst")"
            return 0
        fi
        rm -f "$dst"
    fi
    log "Downloading $(basename "$dst")"
    local part="${dst}.part.$$"
    curl -fL --retry 3 -o "$part" "$url" || { rm -f "$part"; die "Download failed: $url"; }
    if ! verify_sha256 "$part" "$want"; then
        rm -f "$part"
        exit 1
    fi
    mv -f "$part" "$dst"
}

# Preflight local bixi-lpac before touching services, cache, or container state.
if [ "$SKIP_LPAC" -eq 0 ] && [ -n "$LPAC_LOCAL_BIN" ]; then
    [ -f "$LPAC_LOCAL_BIN" ] && [ -s "$LPAC_LOCAL_BIN" ] || die "bixi-lpac binary not found or empty: $LPAC_LOCAL_BIN"
    log "Preflight verifying local bixi-lpac SHA-256"
    verify_sha256 "$LPAC_LOCAL_BIN" "$LPAC_SHA256" || exit 1
fi

mkdir -p "$CACHE_DIR"

# Detect existing installation for seamless in-place upgrade.
UPGRADE=0
if [ "$FORCE_FRESH" -eq 0 ] && [ -x "$MACHINE_DIR/sbin/init" ] && [ -d "$MACHINE_DIR/www/luci-static/aurora" ]; then
    UPGRADE=1
elif [ "$FORCE_UPGRADE" -eq 1 ]; then
    die "--upgrade requested, but no existing OpenWrt+Aurora install found at $MACHINE_DIR"
fi

if [ "$UPGRADE" -eq 0 ]; then
    # 1. Download and verify OpenWrt rootfs, Aurora theme, and Aurora config APKs.
    TARBALL_PATH="${CACHE_DIR}/${OWRT_TARBALL}"
    THEME_PATH="${CACHE_DIR}/${THEME_APK}"
    download_verified "$OWRT_URL" "$TARBALL_PATH" "$OWRT_SHA256"
    download_verified "$THEME_URL" "$THEME_PATH" "$THEME_SHA256"

    AURORA_CONFIG_APKS=()
    while read -r expected pkg; do
        [ -n "${pkg:-}" ] || continue
        dst="${CACHE_DIR}/${pkg}"
        download_verified "${AURORA_CONFIG_BASE}/${pkg}" "$dst" "$expected"
        AURORA_CONFIG_APKS+=("$dst")
    done < "$AURORA_CONFIG_MANIFEST"
fi

# 2. Stop existing container cleanly if reinstalling.
if systemctl is-active --quiet bixi-openwrt.service 2>/dev/null; then
    log "Stopping running bixi-openwrt.service"
    systemctl stop bixi-openwrt.service
fi

KEEP_DIR=""
cleanup_keep() {
    if [ -n "${KEEP_DIR:-}" ] && [ -d "$KEEP_DIR" ]; then
        rm -rf "$KEEP_DIR"
    fi
}
trap cleanup_keep EXIT

if [ "$UPGRADE" -eq 1 ]; then
    log "Performing in-place upgrade (preserving user configs, SMS pool, and traffic history)"
    KEEP_DIR="$(mktemp -d /tmp/bixi-owrt-keep.XXXXXX)"
    for p in \
        etc/config \
        etc/shadow \
        etc/mu300/sms \
        etc/unisoc-modem/forward \
        etc/unisoc-modem/lock-state.d \
        etc/unisoc-modem/traffic \
        var/lib/unisoc-traffic; do
        if [ -e "$MACHINE_DIR/$p" ]; then
            mkdir -p "$KEEP_DIR/$(dirname "$p")"
            cp -a "$MACHINE_DIR/$p" "$KEEP_DIR/$p"
        fi
    done
    mkdir -p "$MACHINE_DIR/run/bixi-owrt" "$MACHINE_DIR/run/bixi-hotspot" "$MACHINE_DIR/var/lock"
else
    # 3. Extract OpenWrt rootfs strictly into /var/lib/machines/openwrt.
    log "Extracting OpenWrt ${OWRT_VER} rootfs to ${MACHINE_DIR}"
    [ "$MACHINE_DIR" = "/var/lib/machines/openwrt" ] || die "Refusing unexpected MACHINE_DIR: $MACHINE_DIR"
    rm -rf "$MACHINE_DIR"
    mkdir -p "$MACHINE_DIR"
    tar -xzf "$TARBALL_PATH" -C "$MACHINE_DIR" --numeric-owner
    mkdir -p "$MACHINE_DIR/proc" "$MACHINE_DIR/sys" "$MACHINE_DIR/dev" "$MACHINE_DIR/tmp" \
        "$MACHINE_DIR/run" "$MACHINE_DIR/run/bixi-owrt" "$MACHINE_DIR/run/bixi-hotspot" \
        "$MACHINE_DIR/var/lock"
    chmod 1777 "$MACHINE_DIR/tmp"

    # Provide temporary DNS for apk inside the container.
    if [ -e /etc/resolv.conf ]; then
        rm -f "$MACHINE_DIR/etc/resolv.conf"
        cp -L /etc/resolv.conf "$MACHINE_DIR/etc/resolv.conf"
    fi

    # 4. Install packages via apk inside systemd-nspawn (no Docker, no host mutation).
    log "Installing LuCI, ucode modules, and Aurora packages inside container"
    PKG_STAGE="$MACHINE_DIR/root/bixi-apks"
    mkdir -p "$PKG_STAGE"
    cp "$THEME_PATH" "$PKG_STAGE/luci-theme-aurora.apk"
    for f in "${AURORA_CONFIG_APKS[@]}"; do
        cp "$f" "$PKG_STAGE/$(basename "$f")"
    done

    systemd-nspawn --quiet --directory="$MACHINE_DIR" /bin/sh -e -c '
        apk update
        apk add --no-cache \
            luci luci-i18n-base-zh-cn \
            ucode ucode-mod-fs ucode-mod-ubus ucode-mod-uci ucode-mod-uloop \
            ucode-mod-nl80211 ucode-mod-rtnl ucode-mod-socket \
            rpcd-mod-ucode jsonfilter flock curl ca-bundle openssl-util msmtp
        apk add --allow-untrusted /root/bixi-apks/*.apk
        apk del procd-ujail procd-seccomp >/dev/null 2>&1 || true
    '
    rm -rf "$PKG_STAGE"
fi

# Both fresh installs and in-place upgrades ensure forwarding dependencies exist.
log "Ensuring openssl-util and msmtp packages in container"
systemd-nspawn --quiet --directory="$MACHINE_DIR" /bin/sh -e -c '
    missing=""
    for pkg in openssl-util msmtp; do
        if ! apk info -e "$pkg" >/dev/null 2>&1; then
            missing="$missing $pkg"
        fi
    done
    if [ -n "$missing" ]; then
        apk update
        # shellcheck disable=SC2086
        apk add --no-cache $missing
    fi
'

# 5. Install full luci-app-mu300 and bixi/overlay.
log "Installing luci-app-mu300 and bixi/overlay"
MU300_SRC="${REPO_ROOT}/openwrt/luci-app-mu300"
mkdir -p "$MACHINE_DIR/www" "$MACHINE_DIR/usr/lib/lua/luci/i18n"
cp -a "${MU300_SRC}/htdocs/." "$MACHINE_DIR/www/"
cp -a "${MU300_SRC}/root/." "$MACHINE_DIR/"
cp -a "${MU300_SRC}/lmo/." "$MACHINE_DIR/usr/lib/lua/luci/i18n/"

chmod 0755 "$MACHINE_DIR"/etc/init.d/* "$MACHINE_DIR"/usr/libexec/rpcd/* \
    "$MACHINE_DIR"/usr/libexec/unisoc-modem/* 2>/dev/null || true
chmod 0644 "$MACHINE_DIR"/usr/share/rpcd/ucode/*.uc "$MACHINE_DIR"/usr/share/ucode/mu300/*.uc 2>/dev/null || true
chmod 0600 "$MACHINE_DIR"/etc/config/unisoc_apn "$MACHINE_DIR"/etc/config/mu300-charge 2>/dev/null || true

# Always take device-usb.upstream from pristine luci-app-mu300 sources, never from
# a previously overlaid wrapper (prevents wrapper recursion on upgrade).
install -Dm0755 "${MU300_SRC}/root/usr/libexec/unisoc-modem/device-usb" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/device-usb.upstream"
cp -a "${SCRIPT_DIR}/overlay/." "$MACHINE_DIR/"
chmod 0755 "$MACHINE_DIR/usr/libexec/bixi-container-init" \
    "$MACHINE_DIR/usr/libexec/bixi-modemd" \
    "$MACHINE_DIR/usr/libexec/bixi-bridge-call" \
    "$MACHINE_DIR/usr/libexec/bixi-sms" \
    "$MACHINE_DIR/usr/libexec/bixi-usb-role" \
    "$MACHINE_DIR/etc/init.d/bixi-modemd" \
    "$MACHINE_DIR/opt/mu300/bin/mu300-v50-sim" \
    "$MACHINE_DIR/opt/mu300/bin/mu300-sim-radio" \
    "$MACHINE_DIR/opt/mu300/bin/mu300-radio-allowed" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/action" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/apn" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/data-sim" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/lock" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/nfc" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/product-form" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/roaming" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/sim-pin" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/device-usb" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/ttl" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/network-performance" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/cpu" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/cpu-cores" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/traffic-policy" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/euicc" \
    "$MACHINE_DIR/usr/libexec/rpcd/unisoc-euicc" \
    "$MACHINE_DIR/usr/libexec/rpcd/unisoc-network-performance" \
    "$MACHINE_DIR/usr/libexec/rpcd/bixi-wifi"
chmod 0644 "$MACHINE_DIR/usr/share/ucode/mu300/dash.uc" \
    "$MACHINE_DIR/usr/share/ucode/mu300/battery-history.uc" \
    "$MACHINE_DIR/usr/share/ucode/mu300/rates.uc" \
    "$MACHINE_DIR/usr/libexec/unisoc-modem/traffic-alert.uc" \
    "$MACHINE_DIR/usr/share/rpcd/ucode/bixi_system.uc" \
    "$MACHINE_DIR/usr/share/luci/menu.d/luci-app-mu300.json" \
    "$MACHINE_DIR/usr/share/luci/menu.d/luci-app-bixi-wifi.json" \
    "$MACHINE_DIR/usr/share/rpcd/acl.d/luci-app-bixi-wifi.json" \
    "$MACHINE_DIR/usr/share/rpcd/acl.d/unisoc-network-performance.json" \
    "$MACHINE_DIR/www/luci-static/resources/mu300/network-performance.js" \
    "$MACHINE_DIR/www/luci-static/resources/mu300/flow-offload.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/bixi_wifi.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/device.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/home.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/locks.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/settings.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/sms.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/euicc.js" \
    "$MACHINE_DIR/usr/share/luci/menu.d/unisoc-euicc.json" \
    "$MACHINE_DIR/usr/share/rpcd/acl.d/unisoc-euicc.json" \
    "$MACHINE_DIR/etc/config/unisoc_modem"

# Restore preserved user configs and state on in-place upgrade.
if [ "$UPGRADE" -eq 1 ] && [ -n "$KEEP_DIR" ] && [ -d "$KEEP_DIR" ]; then
    cp -a "$KEEP_DIR/." "$MACHINE_DIR/"
fi

# 6. Strictly whitelist container rc.d services so OpenWrt never starts
# network (netifd), firewall, dnsmasq, odhcpd, sysctl, or dropbear on host netns.
log "Configuring container services and uhttpd (:80, Aurora theme)"
rm -rf "$MACHINE_DIR/etc/rc.d"
mkdir -p "$MACHINE_DIR/etc/rc.d"
ln -sf ../init.d/ubusd "$MACHINE_DIR/etc/rc.d/S10ubusd" 2>/dev/null || true
ln -sf ../init.d/rpcd "$MACHINE_DIR/etc/rc.d/S12rpcd"
ln -sf ../init.d/uhttpd "$MACHINE_DIR/etc/rc.d/S50uhttpd"
ln -sf ../init.d/bixi-modemd "$MACHINE_DIR/etc/rc.d/S94bixi-modemd"
ln -sf ../init.d/unisoc-battery-history "$MACHINE_DIR/etc/rc.d/S96unisoc-battery-history"
ln -sf ../init.d/unisoc-traffic "$MACHINE_DIR/etc/rc.d/S96unisoc-traffic"
ln -sf ../init.d/unisoc-sms-forward "$MACHINE_DIR/etc/rc.d/S96unisoc-sms-forward"

# Configure uhttpd on :80 and Aurora default theme via uci inside container.
systemd-nspawn --quiet --directory="$MACHINE_DIR" /bin/sh -e -c '
    # Idempotent Stage 2 config migration while keeping user overrides.
    if [ -f /etc/config/unisoc_modem ]; then
        cur_sms=$(uci -q get unisoc_modem.main.sms_command 2>/dev/null || true)
        if [ -z "$cur_sms" ]; then
            uci set unisoc_modem.main.sms_command="/usr/libexec/bixi-sms"
            uci commit unisoc_modem
        fi
        cur_pool=$(uci -q get unisoc_modem.main.sms_pool 2>/dev/null || true)
        if [ -z "$cur_pool" ]; then
            uci set unisoc_modem.main.sms_pool="/etc/mu300/sms"
            uci commit unisoc_modem
        fi
        cur_slots=$(uci -q get unisoc_modem.main.sim_slots 2>/dev/null || true)
        if [ -z "$cur_slots" ]; then
            uci set unisoc_modem.main.sim_slots="2"
            uci commit unisoc_modem
        fi
    fi
    mkdir -p /etc/mu300/sms/msg /etc/mu300/sms/sim1/msg /etc/unisoc-modem/forward
    mkdir -p /etc/config
    [ -f /etc/config/uhttpd ] || printf "config uhttpd main\n" > /etc/config/uhttpd
    uci -q delete uhttpd.main.listen_http || true
    uci add_list uhttpd.main.listen_http="127.0.0.1:80"
    uci -q delete uhttpd.main.listen_https || true
    uci set uhttpd.main.redirect_https="0"
    uci commit uhttpd
    [ -f /etc/config/luci ] || printf "config core main\nconfig internal themes\n" > /etc/config/luci
    uci set luci.main.mediaurlbase="/luci-static/aurora"
    uci set luci.main.lang="zh_cn"
    uci set luci.themes.Aurora="/luci-static/aurora"
    uci commit luci
    if [ ! -f /etc/config/system ] || ! uci -q get system.@system[0] >/dev/null 2>&1; then
        printf "config system\n\toption hostname '''bixi-openwrt'''\n\toption timezone '''CST-8'''\n\toption zonename '''Asia/Shanghai'''\n" > /etc/config/system
    else
        uci set system.@system[0].hostname="bixi-openwrt"
        uci commit system
    fi
    # Trim stock LuCI menus whose bare-metal daemons (netifd/firewall/procd-init) are intentionally disabled in container mode.
    if [ -d /usr/share/luci/menu.d ]; then
        cat > /usr/share/luci/menu.d/luci-mod-network.json <<JSON
{
  "admin/network": {
    "title": "Network",
    "order": 40,
    "action": { "type": "firstchild" }
  }
}
JSON
        rm -f /usr/share/luci/menu.d/luci-app-firewall.json 2>/dev/null || true
        if [ -f /usr/share/luci/menu.d/luci-mod-system.json ] && command -v ucode >/dev/null 2>&1; then
            ucode -e '\''
                import * as fs from "fs";
                let p = "/usr/share/luci/menu.d/luci-mod-system.json";
                let d = json(fs.readfile(p) || "{}");
                for (let k in ["admin/system/reboot", "admin/system/startup", "admin/system/mounts", "admin/system/leds"])
                    delete d[k];
                fs.writefile(p, sprintf("%.2J\n", d));
            '\'' 2>/dev/null || true
        fi
    fi
    rm -f /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null || true
'

# Validate key container assets.
[ -d "$MACHINE_DIR/www/luci-static/aurora" ] || die "Aurora theme assets missing"
[ -s "$MACHINE_DIR/usr/share/ucode/mu300/dash.uc" ] || die "dash.uc missing"
[ -x "$MACHINE_DIR/usr/libexec/bixi-modemd" ] || die "bixi-modemd missing"
[ -x "$MACHINE_DIR/usr/libexec/bixi-bridge-call" ] || die "bixi-bridge-call missing"
[ -x "$MACHINE_DIR/usr/libexec/bixi-sms" ] || die "bixi-sms missing"

# 7. Install host bridge and systemd units.
log "Installing host bridge and systemd units"
install -Dm755 "${SCRIPT_DIR}/host/bixi-owrt-bridge.py" "$BRIDGE_DST"
python3 -m py_compile "$BRIDGE_DST"
for cert in gsma china entrust; do
    install -Dm0644 "${SCRIPT_DIR}/euicc/trust/${cert}.pem" "/usr/local/share/bixi-euicc/trust/${cert}.pem"
done
install -Dm0644 "${SCRIPT_DIR}/euicc/bixi-lpac-qmi-qrtr.c" "/usr/local/share/bixi-euicc/src/bixi-lpac-qmi-qrtr.c"
chmod 0644 "$MACHINE_DIR/www/luci-static/resources/view/mu300/bixi_wifi.js" \
    "$MACHINE_DIR/www/luci-static/resources/view/mu300/euicc.js" \
    "$MACHINE_DIR/usr/share/rpcd/acl.d/luci-app-bixi-wifi.json" \
    "$MACHINE_DIR/usr/share/rpcd/acl.d/unisoc-euicc.json" \
    "$MACHINE_DIR/usr/share/luci/menu.d/luci-app-bixi-wifi.json" \
    "$MACHINE_DIR/usr/share/luci/menu.d/unisoc-euicc.json"
if [ "$SKIP_LPAC" -eq 0 ]; then
    if [ -n "$LPAC_LOCAL_BIN" ]; then
        [ -f "$LPAC_LOCAL_BIN" ] && [ -s "$LPAC_LOCAL_BIN" ] || die "bixi-lpac binary not found or empty: $LPAC_LOCAL_BIN"
        log "Verifying local bixi-lpac SHA-256"
        verify_sha256 "$LPAC_LOCAL_BIN" "$LPAC_SHA256" || exit 1
        install -Dm0755 "$LPAC_LOCAL_BIN" "$LPAC_BIN_DST"
    else
        LPAC_CACHE="${CACHE_DIR}/bixi-lpac"
        download_verified "$LPAC_URL" "$LPAC_CACHE" "$LPAC_SHA256"
        install -Dm0755 "$LPAC_CACHE" "$LPAC_BIN_DST"
    fi
    log "Installed verified bixi-lpac to $LPAC_BIN_DST"
else
    log "Skipping bixi-lpac installation (--skip-lpac)"
fi

install -d -m 0750 /run/bixi-owrt "$STATE_DIR"
mkdir -p /run/bixi-hotspot

cat > "$GUARD_UNIT" <<'EOF'
[Unit]
Description=Xiaomi bixi OpenWrt nftables HTTP :80 host guard
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 /usr/local/libexec/bixi-owrt-bridge.py --apply-guard
ExecStop=-/usr/sbin/nft delete table inet bixi_owrt_guard

[Install]
WantedBy=multi-user.target
EOF

cat > "$BRIDGE_UNIT" <<'EOF'
[Unit]
Description=Xiaomi bixi OpenWrt QMI/dmail/SMS/hotspot control bridge
After=network.target bixi-owrt-guard.service
Wants=bixi-owrt-guard.service

[Service]
Type=simple
RuntimeDirectory=bixi-owrt
RuntimeDirectoryMode=0750
ExecStart=/usr/bin/python3 /usr/local/libexec/bixi-owrt-bridge.py --socket /run/bixi-owrt/bridge.sock
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > "$OWRT_UNIT" <<'EOF'
[Unit]
Description=Xiaomi bixi containerized OpenWrt 25.12.7 (LuCI Aurora + mu300)
After=network.target bixi-owrt-bridge.service bixi-owrt-guard.service
Requires=bixi-owrt-bridge.service
Wants=bixi-owrt-guard.service

[Service]
Type=simple
Environment=BIXI_OWRT_LISTEN_LAN=0
EnvironmentFile=-/etc/default/bixi-openwrt
ExecStartPre=/usr/bin/install -d -m 0750 /run/bixi-owrt /var/lib/bixi-owrt
ExecStartPre=/usr/bin/mkdir -p /run/bixi-hotspot
ExecStart=/usr/bin/systemd-nspawn --quiet --keep-unit --console=pipe --machine=openwrt --directory=/var/lib/machines/openwrt --drop-capability=CAP_NET_ADMIN,CAP_NET_RAW,CAP_SYS_ADMIN --setenv=BIXI_OWRT_LISTEN_LAN=${BIXI_OWRT_LISTEN_LAN} --bind=/run/bixi-owrt:/run/bixi-owrt --bind-ro=/run/bixi-hotspot:/run/bixi-hotspot /usr/libexec/bixi-container-init
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=15
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable bixi-owrt-guard.service bixi-owrt-bridge.service bixi-openwrt.service

if [ "$START_SERVICES" -eq 1 ]; then
    log "Starting bixi-owrt-guard.service, bixi-owrt-bridge.service, and bixi-openwrt.service"
    systemctl restart bixi-owrt-guard.service
    systemctl restart bixi-owrt-bridge.service
    systemctl restart bixi-openwrt.service
    log "Done! Open http://127.0.0.1 (phone). Set BIXI_OWRT_LISTEN_LAN=1 in /etc/default/bixi-openwrt to also bind http://10.42.0.1 for hotspot clients."
else
    log "Installed without starting (--no-start)."
fi
