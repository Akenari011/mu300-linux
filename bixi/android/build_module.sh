#!/usr/bin/env bash
set -euo pipefail

SCRATCH="/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/2cb2af9b-342b-468f-bff2-a1a701557f3c/scratch"
MU="$SCRATCH/mu300-linux"
PROJ="$SCRATCH/bixi-openwrt-android"
STAGE="$PROJ/.stage_overlay"
MOD="$PROJ/module"
OUT_ZIP="$PROJ/bixi_openwrt_v1.0.0-r4.zip"

echo "==> 1. Rebuilding ARM64 static bixi-owrtd & running Go tests..."
(
  cd "$PROJ/cmd/bixi-owrtd"
  go vet ./...
  go test -v -race ./...
  mkdir -p "$MOD/bin"
  CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags="-s -w" -o "$MOD/bin/bixi-owrtd" .
)

echo "==> 2. Staging luci-app-mu300 + bixi/overlay (preserving 100% of bixi-openwrt changes)..."
rm -rf "$STAGE"
mkdir -p "$STAGE/www" "$STAGE/usr/lib/lua/luci/i18n"

cp -a "$MU/openwrt/luci-app-mu300/htdocs/." "$STAGE/www/"
cp -a "$MU/openwrt/luci-app-mu300/root/." "$STAGE/"
cp -a "$MU/openwrt/luci-app-mu300/lmo/." "$STAGE/usr/lib/lua/luci/i18n/"

# Preserve pristine upstream device-usb before applying bixi wrapper
install -Dm0755 "$MU/openwrt/luci-app-mu300/root/usr/libexec/unisoc-modem/device-usb" \
  "$STAGE/usr/libexec/unisoc-modem/device-usb.upstream"

# Apply complete bixi/overlay from Akenari011/mu300-linux@bixi-openwrt
cp -a "$MU/bixi/overlay/." "$STAGE/"

echo "==> 3. Applying minimal Android-compatible container enhancements..."
python3 - "$STAGE" <<'PY'
import pathlib, sys

stage = pathlib.Path(sys.argv[1])

# (A) bixi-container-init: support BIXI_OWRT_PORT, BIXI_OWRT_LAN_IP, rmnet_data0..3, higher uhttpd concurrency, and safe cleanup without PID_NS
init_p = stage / "usr/libexec/bixi-container-init"
txt = init_p.read_text(encoding="utf-8")

old_cleanup = """cleanup() {
    STOP=1
    for p in $PIDS; do
        kill "$p" 2>/dev/null || true
    done
    killall -TERM uhttpd rpcd ubusd ucode 2>/dev/null || true
    exit 0
}"""
new_cleanup = """cleanup() {
    STOP=1
    for p in $PIDS; do
        kill "$p" 2>/dev/null || true
    done
    if [ "${BIXI_OWRT_ANDROID_HOST:-0}" != "1" ]; then
        killall -TERM uhttpd rpcd ubusd ucode 2>/dev/null || true
    fi
    exit 0
}"""
assert old_cleanup in txt, "cleanup block mismatch"
txt = txt.replace(old_cleanup, new_cleanup, 1)

old_tr = """supervise traffic /usr/bin/env MU300_TRAFFIC_DEVICES='["rmnet_data0","rmnet_data1"]' /usr/bin/ucode -g 1000 /usr/libexec/unisoc-modem/traffic"""
new_tr = """supervise traffic /usr/bin/env MU300_TRAFFIC_DEVICES='["rmnet_data0","rmnet_data1","rmnet_data2","rmnet_data3"]' /usr/bin/ucode -g 1000 /usr/libexec/unisoc-modem/traffic"""
assert old_tr in txt, "traffic line mismatch"
txt = txt.replace(old_tr, new_tr, 1)

old_listen = """UHTTPD_LISTEN="-p 127.0.0.1:80"
if [ "${BIXI_OWRT_LISTEN_LAN:-0}" = "1" ] || [ "${BIXI_OWRT_LISTEN_LAN:-0}" = "10.42.0.1:80" ]; then
    has_lan_ip=0
    if command -v ip >/dev/null 2>&1; then
        if ip -4 -o addr show 2>/dev/null | grep -qE '^[0-9]+:[[:space:]]+(wlan|ap|uap)[^[:space:]]*[[:space:]]+inet 10\\.42\\.0\\.1/'; then
            has_lan_ip=1
        fi
    elif [ -r /proc/net/fib_trie ]; then
        if awk '/^Local:/{in_local=1; next} /^[A-Za-z]/{in_local=0} in_local && /\\|-- 10\\.42\\.0\\.1[[:space:]]*$/{hit=1; next} hit && /\\/32 host LOCAL/{found=1; exit 0} {hit=0} END{exit(found?0:1)}' /proc/net/fib_trie 2>/dev/null; then
            has_lan_ip=1
        fi
    fi
    if [ "$has_lan_ip" = "1" ]; then
        UHTTPD_LISTEN="$UHTTPD_LISTEN -p 10.42.0.1:80"
    fi
fi"""
new_listen = """OWRT_PORT="${BIXI_OWRT_PORT:-80}"
UHTTPD_LISTEN="-p 127.0.0.1:${OWRT_PORT}"
if [ "${BIXI_OWRT_LISTEN_LAN:-0}" = "1" ] && [ -n "${BIXI_OWRT_LAN_IP:-}" ]; then
    case "${BIXI_OWRT_LAN_IP}" in
        10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[0-1].*)
            UHTTPD_LISTEN="$UHTTPD_LISTEN -p ${BIXI_OWRT_LAN_IP}:${OWRT_PORT}"
            ;;
    esac
elif [ "${BIXI_OWRT_LISTEN_LAN:-0}" = "1" ] || [ "${BIXI_OWRT_LISTEN_LAN:-0}" = "10.42.0.1:80" ]; then
    has_lan_ip=0
    if command -v ip >/dev/null 2>&1; then
        if ip -4 -o addr show 2>/dev/null | grep -qE '^[0-9]+:[[:space:]]+(wlan|ap|uap)[^[:space:]]*[[:space:]]+inet 10\\.42\\.0\\.1/'; then
            has_lan_ip=1
        fi
    elif [ -r /proc/net/fib_trie ]; then
        if awk '/^Local:/{in_local=1; next} /^[A-Za-z]/{in_local=0} in_local && /\\|-- 10\\.42\\.0\\.1[[:space:]]*$/{hit=1; next} hit && /\\/32 host LOCAL/{found=1; exit 0} {hit=0} END{exit(found?0:1)}' /proc/net/fib_trie 2>/dev/null; then
            has_lan_ip=1
        fi
    fi
    if [ "$has_lan_ip" = "1" ]; then
        UHTTPD_LISTEN="$UHTTPD_LISTEN -p 10.42.0.1:${OWRT_PORT}"
    fi
fi"""
assert old_listen in txt, "listen block mismatch"
txt = txt.replace(old_listen, new_listen, 1)
assert "-n 3 -N 100" in txt, "uhttpd concurrency flag mismatch"
txt = txt.replace("-n 3 -N 100", "-n 16 -N 100", 1)
init_p.write_text(txt, encoding="utf-8", newline="\n")

# (B) dash.uc: recognize Android bixi host, normalize Android battery discharge sign, prefer live bixi_wan.iface
dash_p = stage / "usr/share/ucode/mu300/dash.uc"
dtxt = dash_p.read_text(encoding="utf-8")

old_board = """    if(match(compat,/(^| )xiaomi,bixi( |$)/) ||
       exists('/sys/class/power_supply/bq27z561-0') ||
       exists('/sys/class/power_supply/xiaomi-mca-usb'))return 'bixi';"""
new_board = """    if(getenv('BIXI_OWRT_ANDROID_HOST')=='1' ||
       match(compat,/(^| )xiaomi,bixi( |$)/) ||
       exists('/sys/class/power_supply/bq27z561-0') ||
       exists('/sys/class/power_supply/xiaomi-mca-usb'))return 'bixi';"""
assert old_board in dtxt, "dash.uc board() mismatch"
dtxt = dtxt.replace(old_board, new_board, 1)

old_pwr = """    let volts=battery?num(rd(battery+'/voltage_now')):null;
    return {present:battery?1:0,capacity:battery?num(rd(battery+'/capacity')):null,
        status:battery?text(rd(battery+'/status')):null,
        volt:volts!=null && volts>0?+sprintf('%.2f',volts/1000000.0):null,
        ua:battery?num(rd(battery+'/current_now')):null,usb};"""
new_pwr = """    let volts=battery?num(rd(battery+'/voltage_now')):null;
    let pst=battery?text(rd(battery+'/status')):null;
    let pua=battery?num(rd(battery+'/current_now')):null;
    if(getenv('BIXI_OWRT_ANDROID_HOST')=='1' && pua!=null) {
        if(pst=='Discharging' && pua>0)pua=-pua;
        else if(pst=='Charging' && pua<0)pua=-pua;
    }
    return {present:battery?1:0,capacity:battery?num(rd(battery+'/capacity')):null,
        status:pst,
        volt:volts!=null && volts>0?+sprintf('%.2f',volts/1000000.0):null,
        ua:pua,usb};"""
assert old_pwr in dtxt, "dash.uc power() mismatch"
dtxt = dtxt.replace(old_pwr, new_pwr, 1)

old_mob = """    let mobile=device(wan.l3_device || wan.device || cfg('data_device','rmnet_data0'));"""
new_mob = """    let bixi_wan_early=obj('/tmp/unisoc-modem/wan.json') || {};
    let mobile=device(wan.l3_device || wan.device || bixi_wan_early.iface || cfg('data_device','rmnet_data0'));"""
assert old_mob in dtxt, "dash.uc mobile mismatch"
dtxt = dtxt.replace(old_mob, new_mob, 1)
dash_p.write_text(dtxt, encoding="utf-8", newline="\n")

# (C) battery-history.uc: normalize Android stock mca_business_battery discharge current sign
bh_p = stage / "usr/share/ucode/mu300/battery-history.uc"
btxt = bh_p.read_text(encoding="utf-8")
old_bh = """        let uv = int_of(path + '/voltage_now'), ua = int_of(path + '/current_now'), t = int_of(path + '/temp');
        if (uv != null && uv > 0) { vsum += uv; vn++; }"""
new_bh = """        let uv = int_of(path + '/voltage_now'), ua = int_of(path + '/current_now'), t = int_of(path + '/temp');
        if (getenv('BIXI_OWRT_ANDROID_HOST') == '1' && ua != null) {
            let bst = text(path + '/status');
            if (bst == 'Discharging' && ua > 0) ua = -ua;
            else if (bst == 'Charging' && ua < 0) ua = -ua;
        }
        if (uv != null && uv > 0) { vsum += uv; vn++; }"""
assert old_bh in btxt, "battery-history.uc read_cells mismatch"
btxt = btxt.replace(old_bh, new_bh, 1)
bh_p.write_text(btxt, encoding="utf-8", newline="\n")

print("Android enhancements applied cleanly to bixi-container-init, dash.uc, battery-history.uc.")
PY

echo "==> 4. Setting exact permissions & packing overlay.tar.gz..."
chmod 0755 "$STAGE"/etc/init.d/* "$STAGE"/usr/libexec/rpcd/* "$STAGE"/usr/libexec/unisoc-modem/* 2>/dev/null || true
chmod 0755 \
  "$STAGE/usr/libexec/bixi-container-init" \
  "$STAGE/usr/libexec/bixi-modemd" \
  "$STAGE/usr/libexec/bixi-bridge-call" \
  "$STAGE/usr/libexec/bixi-sms" \
  "$STAGE/usr/libexec/bixi-usb-role" \
  "$STAGE/opt/mu300/bin/mu300-v50-sim" \
  "$STAGE/opt/mu300/bin/mu300-sim-radio" \
  "$STAGE/opt/mu300/bin/mu300-radio-allowed"
chmod 0644 "$STAGE"/usr/share/rpcd/ucode/*.uc "$STAGE"/usr/share/ucode/mu300/*.uc 2>/dev/null || true
chmod 0600 "$STAGE/etc/config/unisoc_apn" "$STAGE/etc/config/mu300-charge" 2>/dev/null || true

# Check shell syntax on staged POSIX scripts & module scripts
sh -n "$STAGE/usr/libexec/bixi-container-init"
for s in "$MOD/customize.sh" "$MOD/service.sh" "$MOD/action.sh" "$MOD/uninstall.sh"; do
  sh -n "$s"
done

mkdir -p "$MOD/assets/apks"
tar -C "$STAGE" -czf "$MOD/assets/overlay.tar.gz" .
cp -f "$PROJ/assets/apks/"*.apk "$MOD/assets/apks/"

echo "==> 5. Packing SukiSU module ZIP..."
rm -f "$OUT_ZIP"
python3 - "$MOD" "$OUT_ZIP" <<'PY'
import pathlib, sys, zipfile

mod = pathlib.Path(sys.argv[1])
out_zip = pathlib.Path(sys.argv[2])

with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for p in sorted(mod.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(mod).as_posix()
        assert not rel.startswith("system/"), f"FORBIDDEN system/ entry in SukiSU module: {rel}"
        zi = zipfile.ZipInfo(rel)
        zi.compress_type = zipfile.ZIP_DEFLATED
        mode = p.stat().st_mode & 0o777
        zi.external_attr = (mode | 0o100000) << 16
        zf.writestr(zi, p.read_bytes())

print(f"Built {out_zip} ({out_zip.stat().st_size} bytes)")
with zipfile.ZipFile(out_zip, "r") as zf:
    for info in zf.infolist():
        print(f"  {info.filename:55s} {info.file_size:9d} B")
PY

sha256sum "$OUT_ZIP"
