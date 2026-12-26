#!/usr/bin/env python3
"""Offline Stage 5 regression tests (six documented rounds, no hardware mutation)."""
import base64
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
BRIDGE_PATH = REPO / "bixi/host/bixi-owrt-bridge.py"
spec = importlib.util.spec_from_file_location("bixi_bridge_s5", BRIDGE_PATH)
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class Stage5Base(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="bixi-s5-test-")
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        # Restore globals that individual tests commonly override.
        for name in ("SYS_NET_DIR", "PROC_DIR", "PROC_INTERRUPTS", "PROC_IRQ_DIR",
                     "PROC_SYS_DIR", "POWER_SUPPLY_DIR", "HOTSPOT_DIR", "HOTSPOT_SAVED",
                     "HOTSPOT_IDLE_FILE", "HOTSPOT_CTL", "ACCEL_STATE_FILE", "BAND_LOCKS_FILE",
                     "QMI_MENU_BIN", "LPAC_BIN", "EUICC_LOCK_FILE", "EUICC_RUN_DIR",
                     "EUICC_TRUST_DIR", "HOTSPOT_SAVED_LEGACY", "WIRELESS_REGDOM_FILE",
                     "OWRT_DEFAULT_FILE", "SYSTEMCTL_BIN", "ALLOWED_PEER_UIDS",
                     "DMAIL_APN_FILE", "APN_STATE_FILE", "ALLOW_CONTROL"):
            old = getattr(b, name)
            self.addCleanup(setattr, b, name, old)
        b._band_caps_cache.clear()
        b._euicc_trust_cache.clear()
        self.addCleanup(b._euicc_trust_cache.clear)
        for name in ("IW_BIN", "HOSTAPD_CLI_BIN", "BUSCTL_BIN", "_hotspot_iface", "_lpac_supports_qmi_qrtr", "_nft_run", "_run_cmd", "_find_bin", "read_hotspot_status", "hotspot_clients", "_is_external_power", "apply_owrt_guard_nft", "read_dmail_info"):
            self.addCleanup(setattr, b, name, getattr(b, name))
        b._lpac_cap_cache.clear()
        self.addCleanup(b._lpac_cap_cache.clear)
        with b._euicc_jobs_lock:
            b._euicc_jobs_mem.clear()
            b._euicc_controls.clear()
        with b._hotspot_idle_lock:
            b._hotspot_idle_rt.update(active_since=None, zero_since=None, last_stop=None)


class Round1StaticContracts(Stage5Base):
    def test_static_syntax_modes_certs_and_c_driver(self):
        # Python, shell, JS, JSON, git whitespace checks.
        subprocess.run(["python3", "-m", "py_compile", str(BRIDGE_PATH)], check=True)
        subprocess.run(["bash", "-n", str(REPO / "bixi/install-bixi-openwrt.sh")], check=True)
        shell_files = [
            "bixi/overlay/usr/libexec/rpcd/bixi-wifi",
            "bixi/overlay/usr/libexec/rpcd/unisoc-network-performance",
            "bixi/overlay/usr/libexec/unisoc-modem/lock",
            "bixi/overlay/usr/libexec/unisoc-modem/network-performance",
            "bixi/overlay/usr/libexec/unisoc-modem/euicc",
        ]
        for rel in shell_files:
            p = REPO / rel
            subprocess.run(["sh", "-n", str(p)], check=True)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755, rel)
        self.assertEqual(stat.S_IMODE((REPO / "bixi/overlay/usr/libexec/bixi-modemd").stat().st_mode), 0o755)
        for rel in [
            "bixi/overlay/usr/share/rpcd/acl.d/luci-app-bixi-wifi.json",
            "bixi/overlay/usr/share/rpcd/acl.d/unisoc-network-performance.json",
            "bixi/overlay/www/luci-static/resources/mu300/network-performance.js",
            "bixi/overlay/www/luci-static/resources/mu300/flow-offload.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/bixi_wifi.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/home.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/euicc.js",
        ]:
            p = REPO / rel
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644, rel)
        # Validate rpcd list JSON & ACL alignment for unisoc-network-performance
        rpcd_list = subprocess.run(
            ["sh", str(REPO / "bixi/overlay/usr/libexec/rpcd/unisoc-network-performance"), "list"],
            check=True, capture_output=True, text=True,
        )
        rpcd_methods = json.loads(rpcd_list.stdout)
        for m in ("get", "apply", "get_offload", "apply_offload", "get_accel", "apply_accel"):
            self.assertIn(m, rpcd_methods)
        np_acl = json.loads((REPO / "bixi/overlay/usr/share/rpcd/acl.d/unisoc-network-performance.json").read_text())
        self.assertIn("get_accel", np_acl["unisoc-network-performance"]["read"]["ubus"]["unisoc-network-performance"])
        self.assertIn("apply_accel", np_acl["unisoc-network-performance"]["write"]["ubus"]["unisoc-network-performance"])
        # Verify install-bixi-openwrt.sh chmod manifest covers all new overlay files
        inst_text = (REPO / "bixi/install-bixi-openwrt.sh").read_text(encoding="utf-8")
        for needle in (
            "/usr/libexec/rpcd/unisoc-network-performance",
            "/usr/share/rpcd/acl.d/unisoc-network-performance.json",
            "/www/luci-static/resources/mu300/network-performance.js",
            "/www/luci-static/resources/mu300/flow-offload.js",
            "/www/luci-static/resources/view/mu300/home.js",
            "/www/luci-static/resources/view/mu300/euicc.js",
        ):
            self.assertIn(needle, inst_text)
        # Run full zero-dependency LuCI DOM & JS syntax test suite
        subprocess.run(["node", str(REPO / "bixi/tests/test_luci_dom.js")], check=True)
        acl = json.loads((REPO / "bixi/overlay/usr/share/rpcd/acl.d/luci-app-bixi-wifi.json").read_text())
        methods = acl["luci-app-bixi-wifi"]
        self.assertIn("qr", methods["read"]["ubus"]["bixi-wifi"])
        self.assertIn("idle_get", methods["read"]["ubus"]["bixi-wifi"])
        self.assertIn("idle_set", methods["write"]["ubus"]["bixi-wifi"])

        for pem in ("gsma.pem", "china.pem", "entrust.pem"):
            p = REPO / "bixi/euicc/trust" / pem
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            subprocess.run(["openssl", "x509", "-in", str(p), "-noout"], check=True, capture_output=True)

        cfile = REPO / "bixi/euicc/bixi-lpac-qmi-qrtr.c"
        ctext = cfile.read_text()
        self.assertIn("QMI_SERVICE_NAS", ctext)
        self.assertNotIn("QMI_MODEM_NODE_DEFAULT", ctext)
        self.assertIn("ch < 1 || ch > 3", ctext)
        self.assertEqual(stat.S_IMODE(cfile.stat().st_mode), 0o644)

        # Compile C driver syntax with minimal lpac ABI header stubs.
        inc = self.tmp / "include"
        (inc / "driver/apdu").mkdir(parents=True)
        (inc / "euicc").mkdir()
        (inc / "lpac").mkdir()
        (inc / "driver/apdu/qmi_qrtr.h").write_text("""#pragma once
#include <stdint.h>
#define DRIVER_APDU 1
struct euicc_ctx;
struct euicc_apdu_interface {
 int (*connect)(struct euicc_ctx *);
 void (*disconnect)(struct euicc_ctx *);
 int (*logic_channel_open)(struct euicc_ctx *, const uint8_t *, uint8_t);
 void (*logic_channel_close)(struct euicc_ctx *, uint8_t);
 int (*transmit)(struct euicc_ctx *, uint8_t **, uint32_t *, const uint8_t *, uint32_t);
 void *userdata;
};
struct euicc_ctx { struct { struct euicc_apdu_interface *interface; } apdu; };
struct euicc_driver { int type; const char *name; int (*init)(void *); int (*main)(int,char **); void (*fini)(void *); };
extern const struct euicc_driver driver_apdu_qmi_qrtr;
""")
        (inc / "euicc/interface.h").write_text("#pragma once\n#include <stdint.h>\n")
        (inc / "lpac/utils.h").write_text("""#pragma once
#include <stdlib.h>
static inline void set_deprecated_env_name(const char *a, const char *b) {(void)a;(void)b;}
static inline int getenv_or_default(const char *n, int d) { const char *v=getenv(n); return v?atoi(v):d; }
""")
        cp = subprocess.run(["gcc", "-fsyntax-only", "-Wall", "-Wextra", "-I" + str(inc), str(cfile)], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        diff = subprocess.run(["git", "diff", "--check"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(diff.returncode, 0, diff.stdout + diff.stderr)

    def test_unix_socket_and_shell_adapter_contracts(self):
        import socket
        import shutil
        # Explicitly allow current test UID for basic RPC contract test (default allows only UID 0).
        b.ALLOWED_PEER_UIDS = frozenset({0, os.geteuid()})
        # Start real Unix socket server loop in a thread on tmpfs socket.
        sock_path = str(self.tmp / "bridge.sock")
        server = b.ThreadedUnixServer(sock_path, b.BridgeHandler)
        import threading
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            def rpc_raw(payload):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3)
                    s.connect(sock_path)
                    s.sendall(payload)
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    return data
            p = json.loads(rpc_raw(b'{"action":"ping"}\n'))
            self.assertTrue(p["ok"] and "ts" in p)
            u = json.loads(rpc_raw(b'{"action":"no_such_stage5_action"}\n'))
            self.assertEqual(u["error"], "unsupported action")
            bad = json.loads(rpc_raw(b'{broken\n'))
            self.assertEqual(bad["ok"], False)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=2)

        # Shell adapter list / error contracts that do not need ucode on build host.
        eu = str(REPO / "bixi/overlay/usr/libexec/unisoc-modem/euicc")
        listed = json.loads(subprocess.check_output([eu, "list"], text=True))
        for m in ("start", "status", "current", "answer", "cancel"):
            self.assertIn(m, listed)
        self.assertEqual(listed["start"]["slot"], "String")
        self.assertEqual(json.loads(subprocess.check_output([eu, "bogus"], text=True))["error"], "invalid_request")
        miss = subprocess.check_output([eu, "start"], input="{}", text=True, env={**os.environ, "BIXI_BRIDGE_CALL": str(self.tmp / "no-bridge")})
        self.assertTrue(json.loads(miss)["error"])

        # lock shell wrapper: validate kinds and 60000ms bridge timeout.
        libdir = self.tmp / "lib"
        libdir.mkdir()
        shutil.copy(REPO / "openwrt/luci-app-mu300/root/usr/libexec/unisoc-modem/lock-jobs.sh", libdir / "lock-jobs.sh")
        blog = self.tmp / "bridge-calls.log"
        fake_bridge = self.tmp / "fake-bridge"
        fake_bridge.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> " + json.dumps(str(blog)) + "\necho '{\"ok\":true}'\n")
        fake_bridge.chmod(0o755)
        env = {**os.environ, "MU300_DASH_BIN": str(libdir), "MU300_DASH_DIR": str(self.tmp / "dash"),
               "BIXI_BRIDGE_CALL": str(fake_bridge), "MU300_SIM_SLOT": "1"}
        lock_script = str(REPO / "bixi/overlay/usr/libexec/unisoc-modem/lock")
        subprocess.run([lock_script, "apply", "lte", "3,1"], env=env, check=True, capture_output=True)
        lines = blog.read_text().splitlines()
        req = json.loads(lines[-2])
        self.assertEqual((req["action"], req["kind"], req["val"], req["slot"]), ("lock_set", "lte", "3,1", 1))
        self.assertEqual(lines[-1], "60000")
        badv = subprocess.run([lock_script, "apply", "volte", "on"], env=env, capture_output=True)
        self.assertNotEqual(badv.returncode, 0)


class Round2AccelFlowtable(Stage5Base):
    def test_flowtable_mihomo_pause_and_resume(self):
        present = {"on": False}
        calls = []
        def fake_nft(args):
            calls.append(args)
            if args[:2] == ["list", "table"]:
                return (0, "table inet bixi_accel {}\n", "") if present["on"] else (1, "", "No such file")
            if args[:2] == ["delete", "table"]:
                present["on"] = False
                return 0, "", ""
            if args[:2] == ["add", "table"]:
                present["on"] = True
                return 0, "", ""
            return 0, "", ""
        b._nft_run = fake_nft
        modprobes = []
        b._run_cmd = lambda cmd, timeout=15: (modprobes.append(cmd[-1]) or (0, "", ""))
        b.ACCEL_STATE_FILE = self.tmp / "accel.json"
        b.SYS_NET_DIR = self.tmp / "net"
        b.PROC_DIR = self.tmp / "proc"
        b.SYS_NET_DIR.mkdir()
        b.PROC_DIR.mkdir()
        b._mihomo_pids_orig = None

        r = b.accel_set(enabled=True, flow_offload=True, irq_rps=False, mihomo_bigcore=False)
        self.assertTrue(r["ok"] and r["flow_active"] and not r["flow_paused_for_mihomo"], r)
        self.assertTrue(present["on"])
        joined = "\n".join(" ".join(c) for c in calls if c[0] == "add")
        self.assertIn("devices = { rmnet_data0, rmnet_data1, wlan0 }", joined)
        self.assertNotIn("Meta", joined)
        self.assertIn("ct state established flow offload @ft", joined)
        self.assertIn("policy accept", joined)
        for mod in ("nf_flow_table", "nf_flow_table_inet", "nft_flow_offload", "nft_ct"):
            self.assertIn(mod, modprobes)
        self.assertEqual(stat.S_IMODE(b.ACCEL_STATE_FILE.stat().st_mode), 0o600)

        # Meta interface pauses and deletes only our own table.
        (b.SYS_NET_DIR / "Meta").mkdir()
        r = b.accel_get()
        self.assertTrue(r["flow_paused_for_mihomo"])
        self.assertFalse(r["flow_active"] or present["on"])

        # Remove Meta but keep mihomo process active.
        (b.SYS_NET_DIR / "Meta").rmdir()
        (b.PROC_DIR / "4242").mkdir()
        (b.PROC_DIR / "4242/comm").write_text("mihomo\n")
        r = b.accel_get()
        self.assertTrue(r["flow_paused_for_mihomo"] and r["mihomo_active"])
        self.assertFalse(present["on"])

        # mihomo exits -> automatic resume without dropping safety.
        import shutil
        shutil.rmtree(b.PROC_DIR / "4242")
        r = b.accel_get()
        self.assertFalse(r["flow_paused_for_mihomo"])
        self.assertTrue(r["flow_active"] and present["on"])

        off = b.accel_set(flow_offload=False)
        self.assertFalse(off["flow_active"] or present["on"])

        old_allow = b.ALLOW_CONTROL
        self.addCleanup(setattr, b, "ALLOW_CONTROL", old_allow)
        b.ALLOW_CONTROL = False
        self.assertFalse(b.handle_request({"action": "accel_set", "flow_offload": True})["ok"])


class Round3OryonIrqRps(Stage5Base):
    def test_irq_rps_xps_boundaries(self):
        net = self.tmp / "net"
        irq = self.tmp / "irq"
        psys = self.tmp / "psys"
        for base, devs in ((net, ["rmnet_data0", "rmnet_data1", "wlan0"]),):
            for d in devs:
                for q in ("rx-0", "rx-1"):
                    p = base / d / "queues" / q
                    p.mkdir(parents=True)
                    (p / "rps_cpus").write_text("ff\n")
                for q in (("tx-0", "tx-1") if d == "wlan0" else ("tx-0", "tx-1")):
                    p = base / d / "queues" / q
                    p.mkdir(parents=True)
                    (p / "xps_cpus").write_text("aa\n")
        # Single queue wlan variant tested later.
        for i in range(40, 61):
            p = irq / str(i)
            p.mkdir(parents=True)
            (p / "smp_affinity").write_text("ff\n")
        (psys / "net/core").mkdir(parents=True)
        (psys / "net/core/rps_sock_flow_entries").write_text("1024\n")
        proc_int = self.tmp / "interrupts"
        proc_int.write_text(
            "40: 0 0 GICv3 40 Level MSI parent controller\n"
            "41: 0 0 MSI 41 MSI\n"
            "42: 0 0 ITS-MSI 42 Edge ath12k_rx0\n"
            "43: 0 0 PCI-MSI 43 Edge ath12k_tx\n"
            "44: 0 0 MSI 44 Edge ath12k_child_msi\n"
            "45: 0 0 GICv3 45 Level ipa_gsi0\n"
            "46: 0 0 GICv3 46 Level ipa-wan\n"
            "47: 0 0 GICv3 47 Level mhi0_pcie\n"
            "48: 0 0 GICv3 48 Level eth0\n"
        )
        b.SYS_NET_DIR, b.PROC_IRQ_DIR, b.PROC_SYS_DIR, b.PROC_INTERRUPTS = net, irq, psys, proc_int
        targets = b.parse_sm8750_irq_targets(proc_int.read_text())
        self.assertEqual(targets["ath12k"], [42, 43, 44])
        self.assertEqual(targets["ipa"], [45, 46, 47])
        for parent in (40, 41, 48):
            self.assertEqual((irq / str(parent) / "smp_affinity").read_text().strip(), "ff")

        res = b._apply_irq_rps_tuning()
        self.assertEqual((irq / "42/smp_affinity").read_text().strip(), "10")
        self.assertEqual((irq / "44/smp_affinity").read_text().strip(), "10")
        self.assertEqual((irq / "45/smp_affinity").read_text().strip(), "20")
        self.assertEqual((irq / "47/smp_affinity").read_text().strip(), "20")
        self.assertEqual(res["errors"], [], res)
        self.assertEqual((psys / "net/core/rps_sock_flow_entries").read_text().strip(), "32768")
        for d in ("rmnet_data0", "rmnet_data1", "wlan0"):
            for q in ("rx-0", "rx-1"):
                self.assertEqual((net / d / "queues" / q / "rps_cpus").read_text().strip(), "3f")
        self.assertEqual((net / "rmnet_data0/queues/tx-0/xps_cpus").read_text().strip(), "aa")
        self.assertEqual((net / "rmnet_data1/queues/tx-0/xps_cpus").read_text().strip(), "aa")
        self.assertEqual((net / "wlan0/queues/tx-0/xps_cpus").read_text().strip(), "10")
        # Single-queue wlan0 must NOT receive XPS.
        for q in ("tx-0", "tx-1"):
            (net / "wlan0/queues" / q / "xps_cpus").write_text("aa\n")
        import shutil
        shutil.rmtree(net / "wlan0/queues/tx-1")
        b._apply_irq_rps_tuning()
        self.assertEqual((net / "wlan0/queues/tx-0/xps_cpus").read_text().strip(), "aa")


class Round4QrAndIdle(Stage5Base):
    def test_qr_payload_png_and_idle_charging_rules(self):
        hdir = self.tmp / "hotspot"
        hdir.mkdir()
        b.HOTSPOT_DIR = hdir
        b.HOTSPOT_SAVED = self.tmp / "saved.json"
        secret = "Sec;ret:123"
        (hdir / "hostapd.conf").write_text(
            f"interface=wlan0\nssid=My;Wifi\nwpa_passphrase={secret}\nignore_broadcast_ssid=1\nwpa_key_mgmt=WPA-PSK\n"
        )
        (hdir / "status.json").write_text(json.dumps({"active": True, "security": "wpa3", "hidden": True, "ssid": "My;Wifi"}))
        orig_find = b._find_bin
        b._find_bin = lambda cfg, fb=(): None if "qrencode" in (cfg, *fb) else orig_find(cfg, fb)
        qr = b.hotspot_qr()
        self.assertTrue(qr["ok"], qr)
        self.assertEqual(qr["qr_text"], r"WIFI:T:WPA;S:My\;Wifi;P:Sec\;ret\:123;H:true;;")
        self.assertIsNone(qr["png_base64"])
        self.assertNotIn("password", qr)

        # Fake qrencode: writes PNG header and records argv (password must not be in argv).
        argv_log = self.tmp / "qr-argv.json"
        fake_qr = self.tmp / "qrencode"
        fake_qr.write_text("#!/usr/bin/env python3\nimport sys,json\nopen(" + json.dumps(str(argv_log)) + ",'w').write(json.dumps(sys.argv))\nsys.stdin.buffer.read()\nsys.stdout.buffer.write(b'\\x89PNG\\r\\n\\x1a\\nFAKE')\n")
        fake_qr.chmod(0o755)
        b._find_bin = lambda cfg, fb=(): str(fake_qr) if "qrencode" in (cfg, *fb) else orig_find(cfg, fb)
        qr2 = b.hotspot_qr()
        self.assertEqual(base64.b64decode(qr2["png_base64"]), b"\x89PNG\r\n\x1a\nFAKE")
        self.assertNotIn(secret, argv_log.read_text())

        # Open network -> T:nopass and no P field.
        (hdir / "hostapd.conf").write_text("interface=wlan0\nssid=OpenNet\nignore_broadcast_ssid=0\n")
        (hdir / "status.json").write_text(json.dumps({"active": True, "security": "open", "hidden": False, "ssid": "OpenNet"}))
        b._find_bin = lambda cfg, fb=(): None
        open_qr = b.hotspot_qr()
        self.assertEqual(open_qr["qr_text"], "WIFI:T:nopass;S:OpenNet;;")

        # Idle persistence and validation.
        b.HOTSPOT_IDLE_FILE = self.tmp / "idle.json"
        for bad in (-1, 3, 121, "abc", True):
            self.assertFalse(b.hotspot_idle_set(bad)["ok"])
        self.assertTrue(b.hotspot_idle_set(15)["ok"])
        self.assertEqual(b.hotspot_idle_get()["minutes"], 15)

        ctl_log = self.tmp / "ctl.log"
        fake_ctl = self.tmp / "hotspot-ctl"
        fake_ctl.write_text("#!/bin/sh\necho \"$@\" >> " + json.dumps(str(ctl_log)) + "\n")
        fake_ctl.chmod(0o755)
        b.HOTSPOT_CTL = str(fake_ctl)
        b._find_bin = orig_find
        st = {"active": True, "clients_count": 0}
        b.read_hotspot_status = lambda: dict(st)
        b._is_external_power = lambda: True
        self.assertFalse(b._hotspot_idle_tick(1000.0))
        self.assertFalse(b._hotspot_idle_tick(1000.0 + 400.0))
        self.assertFalse(ctl_log.exists())

        b._is_external_power = lambda: False
        with b._hotspot_idle_lock:
            b._hotspot_idle_rt.update(active_since=None, zero_since=None)
        self.assertFalse(b._hotspot_idle_tick(2000.0))  # starts fresh active clock
        self.assertTrue(b._hotspot_idle_tick(2301.0))   # >300s and 0 clients, unplugged
        self.assertEqual(ctl_log.read_text().strip(), "stop")


class Round5BandAndPlmn(Stage5Base):
    def test_band_caps_cache_locks_replay_and_plmn(self):
        calls = []
        caps_mode = {"old": False}
        def fake_run(cmd, timeout=15.0):
            calls.append((cmd[1:], timeout))
            if cmd[1] == "prefs":
                return 0, "Mode Pref : LTE+NR (0x50)\nNR Mode : SA + NSA\nLTE Bands : B3, B1\nNR5G SA Bands : n78\nNR5G NSA Bands : n78\n", ""
            if cmd[1] == "cell-lock-status":
                return 0, "", ""
            if cmd[1] == "band-caps":
                if caps_mode["old"]:
                    return 1, "", "unknown subcommand"
                return 0, json.dumps({"ok": True, "lte": [3, 1, 3, 28], "nr": [78, 41, 1]}) + "\n", ""
            if cmd[1] == "set-bands":
                return 0, "Applied band mask\n", ""
            if cmd[1] == "plmn-scan":
                return 0, json.dumps({"ok": True, "count": 1, "items": [{"mcc": "460", "mnc": "01", "plmn": "46001", "rat": "5G", "name": "CMCC"}]}) + "\n", ""
            if cmd[1] == "plmn-select":
                return 0, "PLMN selected\n", ""
            return 1, "", "unexpected"

        b.QMI_MENU_BIN = self.tmp / "bixi-qmi-menu"
        b.QMI_MENU_BIN.write_text("#!/bin/sh\nexit 0\n")
        b.QMI_MENU_BIN.chmod(0o755)
        b.BAND_LOCKS_FILE = self.tmp / "band-locks.json"
        b._run_cmd = fake_run

        g1 = b.lock_get(0)
        self.assertTrue(g1["ok"])
        self.assertEqual(g1["caps"], {"lte": "1,3,28", "nr": "1,41,78"})
        self.assertEqual(g1["write_caps"], g1["caps"])
        b.lock_get(0)
        self.assertEqual(sum(1 for c, _ in calls if c[0] == "band-caps"), 1, "300s cache expected")

        r = b.lock_set(0, "lte", "3,1,3")
        self.assertTrue(r["ok"])
        self.assertEqual(calls[-1][0], ["set-bands", "1,3", "keep", "keep", "--sim", "1"])
        self.assertEqual(calls[-1][1], 45.0)
        r = b.lock_set(0, "nr", "")
        self.assertTrue(r["ok"])
        self.assertEqual(calls[-1][0], ["set-bands", "keep", "default", "default", "--sim", "1"])

        # Auto apply off prevents startup replay for slot 0, while slot 1 replays.
        b.lock_set(0, "auto_apply", "off")
        b.lock_set(1, "lte", "20,3")
        before = len(calls)
        b._replay_band_locks()
        replay_cmds = [c for c, _ in calls[before:] if c and c[0] == "set-bands"]
        self.assertEqual(replay_cmds, [["set-bands", "3,20", "keep", "keep", "--sim", "2"]])
        self.assertEqual(b.lock_get(0)["auto_apply"], 0)

        # Old qmi-menu without band-caps degrades to empty capability strings.
        caps_mode["old"] = True
        with mock.patch.object(b.time, "monotonic", return_value=time.monotonic() + 10000):
            old_caps = b._read_band_caps(0)
        self.assertEqual(old_caps, {"lte": "", "nr": ""})

        scan = b.plmn_scan(1, "nr")
        self.assertTrue(scan["ok"] and scan["count"] == 1)
        self.assertEqual(calls[-1][1], 65.0)
        self.assertEqual(calls[-1][0], ["plmn-scan", "--rat", "nr", "--json", "--sim", "2"])
        sel = b.plmn_set(1, "manual", "460", "01")
        self.assertTrue(sel["ok"])
        self.assertEqual(calls[-1][0], ["plmn-select", "manual", "460", "01", "--sim", "2"])
        self.assertTrue(b.plmn_set(1, "auto")["ok"])
        self.assertEqual(calls[-1][0], ["plmn-select", "auto", "--sim", "2"])


FAKE_LPAC_PY = r'''#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
if argv == ["driver", "list"]:
    print(json.dumps({"type":"driver","payload":{"LPAC_APDU":["qmi_qrtr","stdio"],"LPAC_HTTP":["curl","stdio"]}}), flush=True)
    sys.exit(0)
STATE = sys.argv[0] + ".state.json"
LOG = sys.argv[0] + ".log"
aid_env = os.environ.get("LPAC_CUSTOM_ISD_R_AID", "")
with open(LOG, "a") as f:
    f.write(json.dumps({"argv": argv, "slot_env": os.environ.get("LPAC_APDU_QMI_UIM_SLOT"), "aid_env": aid_env, "apdu": os.environ.get("LPAC_APDU"), "http": os.environ.get("LPAC_HTTP"), "trust": bool(os.environ.get("LPAC_HTTP_TRUST_STORE"))}) + "\n")
with open(STATE) as f:
    st = json.load(f)
def emit(code, data=None, msg="ok"):
    print(json.dumps({"type":"lpa","payload":{"code":code,"message":msg,"data":data}}), flush=True)
def progress(stage, data=None):
    print(json.dumps({"type":"progress","payload":{"message":stage,"data":data}}), flush=True)
def save():
    with open(STATE, "w") as f: json.dump(st, f)
if st.get("fail_stderr"):
    sys.stderr.write(st["fail_stderr"] + "\n")
    sys.stderr.flush()
    emit(st.get("fail_code", -1), st.get("fail_data", ""), st.get("fail_msg", "euicc_init"))
    sys.exit(st.get("fail_rc", 1))
if argv == ["chip", "info"]:
    allowed = st.get("allowed_aids")
    if allowed is not None and aid_env not in allowed:
        sys.stderr.write("qmi_qrtr: [ERR:AID_NOT_FOUND] open_logical_channel failed (qmi_err=0x0003, sw=6a82)\n")
        sys.stderr.flush()
        emit(-1, "", "euicc_init")
        sys.exit(1)
    if st.get("slow_ms"): time.sleep(st["slow_ms"] / 1000.0)
    emit(0, {"eidValue": st["eid"], "EUICCInfo2": {"euiccFirmwareVer": "TEST-1", "extCardResource": {"freeNonVolatileMemory": 99999}}})
elif argv == ["profile", "list"]:
    emit(0, st["profiles"])
elif argv == ["notification", "list"]:
    emit(0, st["notifications"])
elif argv[:2] == ["profile", "enable"] or argv[:2] == ["profile", "disable"]:
    target = next((p for p in st["profiles"] if p["iccid"] == argv[2]), None)
    if target:
        target["profileState"] = "enabled" if argv[1] == "enable" else "disabled"
        save()
        emit(0, None)
    else: emit(1, None, "missing")
elif argv[:2] == ["profile", "nickname"]:
    target = next((p for p in st["profiles"] if p["iccid"] == argv[2]), None)
    if target:
        target["profileNickname"] = argv[3]; save(); emit(0, None)
    else: emit(1, None, "missing")
elif argv[:2] == ["profile", "delete"]:
    st["delete_calls"] = st.get("delete_calls", 0) + 1
    if st.get("delete_fail_no_change"):
        save(); emit(1, None, "simulated failure"); sys.exit(1)
    st["profiles"] = [p for p in st["profiles"] if p["iccid"] != argv[2]]
    save()
    if st.get("delete_lose_reply"):
        emit(1, None, "simulated lost reply after commit"); sys.exit(1)
    emit(0, None)
elif argv[:2] == ["notification", "process"] or argv[:2] == ["notification", "remove"]:
    seq = int(argv[-1])
    st["notifications"] = [n for n in st["notifications"] if n.get("seqNumber") != seq]
    save(); emit(0, None)
elif argv[:3] == ["profile", "download", "-p"]:
    progress("es8p_metadata_parse", {"iccid": "89860012345678901234", "profileName": "TestProfile", "serviceProviderName": "TestCarrier"})
    progress("preview", None)
    ch = sys.stdin.buffer.read(1)
    with open(LOG, "a") as f: f.write(json.dumps({"preview_byte": ch.decode("latin1")}) + "\n")
    if ch != b"y":
        emit(1, None, "declined"); sys.exit(1)
    st["profiles"].append({"iccid": "89860012345678901234", "profileState": "disabled", "profileNickname": "", "profileName": "TestProfile", "serviceProviderName": "TestCarrier"})
    st["notifications"].append({"seqNumber": 77})
    save()
    progress("es10b_load_bound_profile_package", {"total": 100, "written": 100, "percent": 100})
    emit(0, {"ok": True})
else:
    emit(1, None, "unsupported")
'''


class Round6EuiccQmiBridge(Stage5Base):
    EID = "89049032000000000000000000001234"
    ICCID = "8986001234567890123"

    def setUp(self):
        super().setUp()
        self.lpac = self.tmp / "bixi-lpac"
        self.lpac.write_text(FAKE_LPAC_PY)
        self.lpac.chmod(0o755)
        self.state_path = Path(str(self.lpac) + ".state.json")
        self.log_path = Path(str(self.lpac) + ".log")
        self.profiles = [{
            "iccid": self.ICCID, "profileState": "enabled",
            "profileNickname": "Main", "profileName": "Main", "serviceProviderName": "Carrier",
        }, {
            "iccid": "8986009999999999999", "profileState": "disabled",
            "profileNickname": "Spare", "profileName": "Spare", "serviceProviderName": "Other",
        }]
        self.reset_card()

        b.LPAC_BIN = str(self.lpac)
        b.EUICC_LOCK_FILE = self.tmp / "lock/euicc.lock"
        b.EUICC_RUN_DIR = self.tmp / "run-euicc"
        b.EUICC_TRUST_DIR = REPO / "bixi/euicc/trust"

    def reset_card(self, **extra):
        st = {"eid": self.EID, "profiles": json.loads(json.dumps(self.profiles)), "notifications": [{"seqNumber": 5}], "delete_calls": 0}
        st.update(extra)
        self.state_path.write_text(json.dumps(st))
        if self.log_path.exists():
            self.log_path.unlink()

    def card(self):
        return json.loads(self.state_path.read_text())

    def job_start(self, action, **kw):
        data = {
            "job": kw.pop("job", os.urandom(16).hex()), "slot": kw.pop("slot", "0"),
            "action": action, "transport": "csim", "eid": kw.pop("eid", self.EID),
            "aid": kw.pop("aid", ""), "scan_se": False,
        }
        data.update(kw)
        envelope = {"action": "euicc_job_start", **{k: v for k, v in data.items() if k != "action"}, "op": data["action"]}
        return data, b.handle_request(envelope)

    def wait_job(self, key, want_preview=False, timeout=15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            s = b.handle_request({"action": "euicc_job_status", "job": key})
            if s.get("state") != "running":
                return s
            if want_preview and s.get("preview"):
                return s
            time.sleep(0.03)
        self.fail("job timed out: " + repr(b.euicc_job_status(key)))

    def test_lpac_missing_lock_eid_preview_delete_and_jobs(self):
        # 1) Missing lpac returns honest lpac_missing without crashing.
        b.LPAC_BIN = str(self.tmp / "missing-lpac")
        missing = b.handle_request({"action": "euicc_status", "slot": 0})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "lpac_missing")
        _, started = self.job_start("scan")
        self.assertEqual(started["error"], "lpac_missing")
        b.LPAC_BIN = str(self.lpac)

        # 2) Global flock exclusion.
        fd = os.open(b.EUICC_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600) if b.EUICC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True) is None else -1
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(b.euicc_status(0)["error"], "operation_busy")
            _, jbusy = self.job_start("scan")
            self.assertEqual(jbusy["error"], "operation_busy")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 3) Scan job on slot 1 verifies QRTR slot=2 env and returns exact UI result shape.
        data, s = self.job_start("scan", slot="1")
        self.assertTrue(s["ok"] and s["slot"] == "1" and s["state"] == "running", s)
        done = self.wait_job(data["job"])
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(done["result"]["eid"], self.EID)
        self.assertIn("profiles", done["result"])
        self.assertIn("notifications", done["result"])
        log_rows = [json.loads(x) for x in self.log_path.read_text().splitlines()]
        first_env = next(r for r in log_rows if "slot_env" in r)
        self.assertEqual((first_env["slot_env"], first_env["apdu"], first_env["http"]), ("2", "qmi_qrtr", "curl"))
        self.assertTrue(first_env["trust"])

        # 4) EID mismatch refuses mutation before any profile change.
        other_eid = "89049032000000000000000000999999"
        data, s = self.job_start("disable", iccid=self.ICCID, confirm="yes", eid=other_eid)
        done = self.wait_job(data["job"])
        self.assertEqual((done["state"], done["error"]), ("failed", "card_changed"))
        self.assertEqual(self.card()["profiles"][0]["profileState"], "enabled")

        # 5) Enable/disable/nickname with readback verification.
        for action, extra, want in (
            ("disable", {"iccid": self.ICCID, "confirm": "yes"}, "disabled"),
            ("enable", {"iccid": self.ICCID, "confirm": "yes"}, "enabled"),
        ):
            data, s = self.job_start(action, **extra)
            done = self.wait_job(data["job"])
            self.assertEqual(done["state"], "done", done)
            self.assertEqual(next(p for p in self.card()["profiles"] if p["iccid"] == self.ICCID)["profileState"], want)
        data, _ = self.job_start("nickname", iccid=self.ICCID, nickname="Renamed")
        self.assertEqual(self.wait_job(data["job"])["state"], "done")
        self.assertEqual(self.card()["profiles"][0]["profileNickname"], "Renamed")

        # Enabled profile delete is refused without calling lpac delete.
        before_del = self.card()["delete_calls"]
        data, _ = self.job_start("delete", iccid=self.ICCID, confirm="yes")
        done = self.wait_job(data["job"])
        self.assertEqual(done["error"], "profile_enabled")
        self.assertEqual(self.card()["delete_calls"], before_del)

        # 6) Lost reply AFTER delete commit: never reissue delete, verify absent once -> done.
        self.reset_card(delete_lose_reply=True)
        data, _ = self.job_start("delete", iccid=self.profiles[1]["iccid"], confirm="yes")
        done = self.wait_job(data["job"])
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(done["result"]["diagnostic"], "delete_response_lost_verified_absent")
        self.assertEqual(self.card()["delete_calls"], 1)

        # Failure BEFORE delete: card unchanged and delete still attempted exactly once.
        self.reset_card(delete_fail_no_change=True)
        data, _ = self.job_start("delete", iccid=self.profiles[1]["iccid"], confirm="yes")
        done = self.wait_job(data["job"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.card()["delete_calls"], 1)
        self.assertTrue(any(p["iccid"] == self.profiles[1]["iccid"] for p in self.card()["profiles"]))

        # 7) Interactive download preview via euicc_answer and secret-free job state on disk.
        activation = "LPA:1$smdp.example.com$MATCHING123"
        self.reset_card()
        data, s = self.job_start("download", activation=activation, confirm="yes")
        key = data["job"]
        prev = self.wait_job(key, want_preview=True)
        self.assertTrue(prev["preview"] and prev["metadata"]["profileName"] == "TestProfile")
        job_file = b.EUICC_RUN_DIR / f"job-{key}.json"
        self.assertNotIn(activation, job_file.read_text())
        ans = b.handle_request({"action": "euicc_job_answer", "job": key, "accept": True})
        self.assertTrue(ans["ok"])
        done = self.wait_job(key)
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(any(p["iccid"] == "89860012345678901234" for p in done["result"]["profiles"]))

        # Rejected preview -> cancelled, profile NOT added.
        self.reset_card()
        data, _ = self.job_start("download", activation=activation, confirm="yes")
        key = data["job"]
        self.wait_job(key, want_preview=True)
        self.assertTrue(b.handle_request({"action": "euicc_job_answer", "job": key, "accept": False})["ok"])
        done = self.wait_job(key)
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "cancelled", done)
        self.assertFalse(any(p["iccid"] == "89860012345678901234" for p in self.card()["profiles"]))

        # 8) current/status idempotency and conflicting job payload rejection.
        self.assertEqual(b.euicc_job_current()["job"], key)
        changed = dict(data, confirmation="different-code")
        self.assertEqual(b.euicc_job_start(changed)["error"], "request_changed")
        self.assertEqual(b.euicc_job_status("bad"), {"ok": 0, "error": "invalid_job"})




class Round7M6HardeningAndFixes(Stage5Base):
    def test_m6_f1_uhttpd_binding_and_nft_guard(self):
        install_text = (REPO / "bixi/install-bixi-openwrt.sh").read_text(encoding="utf-8")
        init_text = (REPO / "bixi/overlay/usr/libexec/bixi-container-init").read_text(encoding="utf-8")
        for label, content in (("install-bixi-openwrt.sh", install_text), ("bixi-container-init", init_text)):
            self.assertNotIn("0.0.0.0:80", content, label)
            self.assertNotIn("[::]:80", content, label)
            self.assertIn("127.0.0.1:80", content, label)
        self.assertIn("BIXI_OWRT_LISTEN_LAN", init_text)
        self.assertIn("10.42.0.1:80", init_text)
        self.assertIn("bixi-owrt-guard.service", install_text)
        self.assertIn("--apply-guard", install_text)
        # Boot latency contract: no service/template under bixi/ may block on network-online.target.
        self.assertIn("After=network.target bixi-owrt-bridge.service bixi-owrt-guard.service", install_text)
        for p in (REPO / "bixi").rglob("*"):
            if p.is_file() and p.name != "test_stage5_bridge.py" and "__pycache__" not in p.parts:
                try:
                    raw = p.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                self.assertNotIn("network-online.target", raw, f"boot-blocking target in {p.relative_to(REPO)}")
        # Never unconditionally fall back with || grep to /proc/net/fib_trie.
        self.assertNotIn("|| grep -q '10\\.42\\.0\\.1' /proc/net/fib_trie", init_text)
        self.assertIn("elif [ -r /proc/net/fib_trie ]; then", init_text)

        # Verify exact /proc/net/fib_trie awk matcher against false positives (Case 2.5 & 2.6) and true local match.
        awk_prog = (
            "/^Local:/{in_local=1; next} /^[A-Za-z]/{in_local=0} "
            "in_local && /\\|-- 10\\.42\\.0\\.1[[:space:]]*$/{hit=1; next} "
            "hit && /\\/32 host LOCAL/{found=1; exit 0} {hit=0} END{exit(found?0:1)}"
        )
        self.assertIn(awk_prog, init_text)
        fp_prefix = (
            "Main:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.10\n"
            "        /32 host LOCAL\n"
            "Local:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.10\n"
            "        /32 host LOCAL\n"
        )
        fp_remote = (
            "Main:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.1\n"
            "        /32 link UNICAST\n"
            "Local:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.23\n"
            "        /32 host LOCAL\n"
        )
        tp_local = (
            "Main:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.1\n"
            "        /32 host LOCAL\n"
            "Local:\n"
            "  +-- 10.42.0.0/24\n"
            "     |-- 10.42.0.1\n"
            "        /32 host LOCAL\n"
        )
        self.assertNotEqual(subprocess.run(["awk", awk_prog], input=fp_prefix, text=True).returncode, 0)
        self.assertNotEqual(subprocess.run(["awk", awk_prog], input=fp_remote, text=True).returncode, 0)
        self.assertEqual(subprocess.run(["awk", awk_prog], input=tp_local, text=True).returncode, 0)

        # allow_lan=False: lo only, explicit cellular/Meta drops, NO 10.42.0.0/24 accept and NO blacklist != rule.
        rules_off = b.build_owrt_guard_nft(allow_lan=False)
        self.assertIn("table inet bixi_owrt_guard", rules_off)
        self.assertIn("chain input", rules_off)
        self.assertIn('tcp dport 80 iifname "lo" accept', rules_off)
        for bad_if in ("rmnet_data*", "rmnet*", "ccmni*", "wwan*", "Meta"):
            self.assertIn(f'tcp dport 80 iifname "{bad_if}" drop', rules_off)
        self.assertNotIn("10.42.0.0/24", rules_off)
        self.assertNotIn('iifname != "rmnet_data*"', rules_off)
        self.assertIn("tcp dport 80 drop", rules_off)

        # allow_lan=True with valid AP iface: strict interface whitelist, NO blacklist != rule.
        rules_on = b.build_owrt_guard_nft(allow_lan=True, ap_iface="wlan0")
        self.assertIn('tcp dport 80 iifname "wlan0" ip saddr 10.42.0.0/24 ip daddr 10.42.0.1 accept', rules_on)
        self.assertNotIn('iifname != "rmnet_data*"', rules_on)
        self.assertIn("tcp dport 80 drop", rules_on)

        # allow_lan=True with non-wireless, empty, over-IFNAMSIZ-1 (16-byte), or malicious iface: fail closed.
        for bad_iface in ("usb0", "", "   ", "wlan0123456789ab", "wlan0\"; accept; #"):
            rules_bad_if = b.build_owrt_guard_nft(allow_lan=True, ap_iface=bad_iface)
            self.assertNotIn("10.42.0.0/24", rules_bad_if, f"bad_iface={bad_iface!r}")
        # 15-byte interface name (IFNAMSIZ - 1) is the exact allowed upper bound.
        rules_max_if = b.build_owrt_guard_nft(allow_lan=True, ap_iface="wlan0123456789a")
        self.assertIn('tcp dport 80 iifname "wlan0123456789a" ip saddr 10.42.0.0/24 ip daddr 10.42.0.1 accept', rules_max_if)

        # Dynamic runtime auto-selection: requires BIXI_OWRT_LISTEN_LAN=1, valid AP iface,
        # existing hostapd.pid, live process, AND /proc/<pid>/comm matching hostapd.
        def_file = self.tmp / "etc/default/bixi-openwrt"
        def_file.parent.mkdir(parents=True)
        b.OWRT_DEFAULT_FILE = def_file
        b.HOTSPOT_DIR = self.tmp / "run/bixi-hotspot"
        b.HOTSPOT_DIR.mkdir(parents=True)
        fake_proc = self.tmp / "proc"
        fake_proc.mkdir(parents=True)
        b.PROC_DIR = fake_proc
        live_pid = os.getpid()
        pid_file = b.HOTSPOT_DIR / "hostapd.pid"
        comm_file = fake_proc / str(live_pid) / "comm"
        comm_file.parent.mkdir(parents=True)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BIXI_OWRT_DEFAULT_FILE", None)

            # 1) allow_lan=True, ap_iface=None with no active AP fails closed (no blind wlan0 fallback).
            b.read_hotspot_status = lambda: {"active": False, "iface": "wlan0"}
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft(allow_lan=True, ap_iface=None))

            # 2) active=True but MISSING hostapd.pid must fail closed.
            def_file.write_text("BIXI_OWRT_LISTEN_LAN=1\n", encoding="utf-8")
            b.read_hotspot_status = lambda: {"active": True, "iface": "wlan0"}
            self.assertEqual(b._hotspot_ap_runtime(), (False, ""))
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft())
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft(allow_lan=True, ap_iface=None))

            # 3) hostapd.pid points to live PID whose /proc/<pid>/comm is NOT hostapd (PID reuse) -> fail closed.
            pid_file.write_text(f"{live_pid}\n", encoding="utf-8")
            comm_file.write_text("python3\n", encoding="utf-8")
            self.assertEqual(b._hotspot_ap_runtime(), (False, ""))
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft())

            # 4) Valid hostapd comm, but status.json has invalid or missing iface -> fail closed (no wlan0 fallback).
            comm_file.write_text("hostapd\n", encoding="utf-8")
            for bad_st in ({"active": True, "iface": "usb0"}, {"active": True}, {"active": True, "iface": ""}):
                b.read_hotspot_status = lambda s=bad_st: s
                self.assertEqual(b._hotspot_ap_runtime(), (False, ""), bad_st)
                self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft(), bad_st)

            # 5) Genuine active AP (valid iface + live hostapd.pid + comm=hostapd), gated by BIXI_OWRT_LISTEN_LAN.
            b.read_hotspot_status = lambda: {"active": True, "iface": "wlan0"}
            self.assertEqual(b._hotspot_ap_runtime(), (True, "wlan0"))
            def_file.write_text("BIXI_OWRT_LISTEN_LAN=0\n", encoding="utf-8")
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft())

            def_file.write_text("BIXI_OWRT_LISTEN_LAN=1\n", encoding="utf-8")
            auto_on = b.build_owrt_guard_nft()
            self.assertIn('tcp dport 80 iifname "wlan0" ip saddr 10.42.0.0/24 ip daddr 10.42.0.1 accept', auto_on)

            b.read_hotspot_status = lambda: {"active": False, "iface": "wlan0"}
            self.assertEqual(b._hotspot_ap_runtime(), (False, ""))
            self.assertNotIn("10.42.0.0/24", b.build_owrt_guard_nft())

    def test_m6_f2_unix_socket_peercred_and_dir_mode(self):
        import socket
        import threading

        install_text = (REPO / "bixi/install-bixi-openwrt.sh").read_text(encoding="utf-8")
        self.assertIn("RuntimeDirectoryMode=0750", install_text)
        self.assertNotIn("RuntimeDirectoryMode=0755", install_text)

        # Strict ASCII-only BIXI_ALLOWED_UIDS parsing (fail-closed on invalid or non-ASCII Unicode digits).
        self.assertEqual(b._parse_allowed_uids(None), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids(""), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids("1000, 1001"), frozenset({0, 1000, 1001}))
        self.assertEqual(b._parse_allowed_uids("1000,bad"), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids("-1"), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids("0,,1000"), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids("\uff11\uff10\uff10\uff11"), frozenset({0}))
        self.assertEqual(b._parse_allowed_uids("\u0661\u0660\u0660\u0661"), frozenset({0}))

        # Verify serve() binds socket with 0o660 immediately under umask=0o000 (zero TOCTOU window) & parent 0o750.
        toctou_sock = self.tmp / "fresh-run-dir" / "bridge.sock"
        observed_pre_chmod = []
        real_chmod = os.chmod

        def spy_chmod(path, mode, *args, **kwargs):
            if str(path) == str(toctou_sock):
                observed_pre_chmod.append(stat.S_IMODE(os.stat(path).st_mode))
            return real_chmod(path, mode, *args, **kwargs)

        prev_umask = os.umask(0o000)
        try:
            with mock.patch.object(b, "_replay_persisted_state"), \
                 mock.patch.object(b.threading, "Thread"), \
                 mock.patch.object(b.signal, "signal"), \
                 mock.patch.object(b.ThreadedUnixServer, "serve_forever", return_value=None), \
                 mock.patch.object(b.os, "chmod", side_effect=spy_chmod):
                rc_srv = b.serve(str(toctou_sock))
                self.assertEqual(rc_srv, 0)
        finally:
            os.umask(prev_umask)
        self.assertEqual(observed_pre_chmod, [0o660], f"TOCTOU pre-chmod mode={observed_pre_chmod}")
        self.assertEqual(stat.S_IMODE(toctou_sock.parent.stat().st_mode), 0o750)

        sock_path = str(self.tmp / "auth-bridge.sock")
        server = b.ThreadedUnixServer(sock_path, b.BridgeHandler)
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            def send_ping():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3)
                    s.connect(sock_path)
                    try:
                        s.sendall(b'{"action":"ping"}\n')
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    return json.loads(data.decode("utf-8"))

            # 1) Non-allowlisted peer UID is rejected before handle_request is invoked.
            b.ALLOWED_PEER_UIDS = frozenset({0})
            with mock.patch.object(b, "_get_peer_cred", return_value=(4242, 65534, 65534)), \
                 mock.patch.object(b, "handle_request") as mock_dispatch:
                resp = send_ping()
                self.assertEqual(resp["ok"], 0)
                self.assertEqual(resp["error"], "unauthorized_peer")
                mock_dispatch.assert_not_called()

            # 2) SO_PEERCRED failure fails closed and never dispatches.
            with mock.patch.object(b, "_get_peer_cred", return_value=None), \
                 mock.patch.object(b, "handle_request") as mock_dispatch:
                resp = send_ping()
                self.assertEqual(resp["ok"], 0)
                self.assertEqual(resp["error"], "unauthorized_peer")
                mock_dispatch.assert_not_called()

            # 3) Real kernel SO_PEERCRED denies non-root under default uid-0 policy.
            if os.geteuid() != 0:
                b.ALLOWED_PEER_UIDS = None
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("BIXI_ALLOWED_UIDS", None)
                    with mock.patch.object(b, "handle_request") as mock_dispatch:
                        denied = send_ping()
                        self.assertEqual(denied["ok"], 0)
                        self.assertEqual(denied["error"], "unauthorized_peer")
                        mock_dispatch.assert_not_called()

            # 4) Real kernel SO_PEERCRED allows allowlisted UID.
            b.ALLOWED_PEER_UIDS = frozenset({0, os.geteuid()})
            ok_resp = send_ping()
            self.assertTrue(ok_resp["ok"])
            self.assertIn("ts", ok_resp)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=2)

    def test_m6_f3_country_sync_atomic_wireless_regdom(self):
        reg_file = self.tmp / "etc/conf.d/wireless-regdom"
        reg_file.parent.mkdir(parents=True)
        reg_file.write_text('# comment\nWIRELESS_REGDOM="CN"\n', encoding="utf-8")
        b.WIRELESS_REGDOM_FILE = reg_file
        b.OWRT_DEFAULT_FILE = self.tmp / "etc/default/nonexistent-bixi-openwrt"
        b.HOTSPOT_SAVED = self.tmp / "var/lib/bixi-owrt/hotspot-saved.json"
        b.HOTSPOT_DIR = self.tmp / "run/bixi-hotspot"
        b.HOTSPOT_DIR.mkdir(parents=True)

        fake_ctl = self.tmp / "bixi-hotspot-ctl"
        fake_ctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ctl.chmod(0o755)
        b.HOTSPOT_CTL = str(fake_ctl)

        calls = []
        regdom_at_start = []

        def fake_run(cmd, timeout=15.0):
            calls.append(list(cmd))
            if cmd[0] == str(fake_ctl) and len(cmd) > 1 and cmd[1] == "start":
                regdom_at_start.append(reg_file.read_text(encoding="utf-8"))
            return (0, "", "")

        b._run_cmd = fake_run
        b._find_bin = lambda cfg, fb=(): str(fake_ctl) if cfg == str(fake_ctl) else "/usr/sbin/iw"
        b.apply_owrt_guard_nft = lambda *a, **kw: (True, None)
        b.read_hotspot_status = lambda: {"active": True, "ssid": "Bixi6G", "band": "6ghz", "standard": "7", "security": "wpa3", "country": "JP"}
        b.hotspot_clients = lambda: {"clients_count": 0, "clients": []}

        res = b.hotspot_config_set({
            "enabled": True,
            "ssid": "Bixi6G",
            "band": "6ghz",
            "standard": "7",
            "security": "wpa3",
            "password": "testpassword123",
            "country": "JP",
        })
        self.assertTrue(res["ok"], res)
        final_reg = reg_file.read_text(encoding="utf-8")
        self.assertIn('#WIRELESS_REGDOM="CN"', final_reg)
        self.assertTrue(final_reg.strip().endswith('WIRELESS_REGDOM="JP"'), final_reg)
        self.assertEqual(stat.S_IMODE(reg_file.stat().st_mode), 0o644)
        self.assertEqual(list(reg_file.parent.glob("*.tmp")), [])
        self.assertTrue(regdom_at_start and 'WIRELESS_REGDOM="JP"' in regdom_at_start[0])
        self.assertTrue(any(c[:3] == ["/usr/sbin/iw", "reg", "set"] and c[3] == "JP" for c in calls), calls)

    def test_m6_f4_hotspot_saved_persistence_migration_and_wake(self):
        # Default path must live under /var/lib/bixi-owrt (survives reboot).
        if "BIXI_HOTSPOT_SAVED" not in os.environ:
            self.assertEqual(str(b.HOTSPOT_SAVED), "/var/lib/bixi-owrt/hotspot-saved.json")

        # Legacy fallback + automatic migration to new persistent location.
        new_saved = self.tmp / "persist/bixi-owrt/hotspot-saved.json"
        legacy_saved = self.tmp / "run/bixi-owrt/hotspot-saved.json"
        legacy_saved.parent.mkdir(parents=True)
        legacy_cfg = {
            "ssid": "MigratedNet",
            "band": "a",
            "standard": "7",
            "security": "wpa2",
            "hidden": False,
            "password": "migratedpassword",
        }
        legacy_saved.write_text(json.dumps(legacy_cfg), encoding="utf-8")
        b.HOTSPOT_SAVED = new_saved
        b.HOTSPOT_SAVED_LEGACY = legacy_saved

        loaded = b._load_saved_hotspot_config()
        self.assertEqual(loaded["ssid"], "MigratedNet")
        self.assertTrue(new_saved.is_file())
        self.assertEqual(stat.S_IMODE(new_saved.stat().st_mode), 0o600)
        self.assertEqual(json.loads(new_saved.read_text(encoding="utf-8"))["ssid"], "MigratedNet")

        # Invalid UTF-8 bytes in new path fall back gracefully to valid legacy path and heal new path.
        new_saved.write_bytes(b"\xff\xfe\x00\x80")
        healed = b._load_saved_hotspot_config()
        self.assertEqual(healed["ssid"], "MigratedNet")
        self.assertEqual(json.loads(new_saved.read_text(encoding="utf-8"))["ssid"], "MigratedNet")

        # Invalid UTF-8 bytes in BOTH new and legacy paths degrade cleanly to {} without raising UnicodeDecodeError.
        new_saved.write_bytes(b"\xff\xfe\x00\x80")
        legacy_saved.write_bytes(b"\xff\xfe\x00\x80")
        self.assertEqual(b._load_saved_hotspot_config(), {})

        # Restore valid saved config for start/stop + LAN binding sync tests.
        new_saved.write_text(json.dumps(legacy_cfg), encoding="utf-8")

        # Immediate _hotspot_idle_wake, apply_owrt_guard_nft, and systemctl try-restart under BIXI_OWRT_LISTEN_LAN=1.
        fake_ctl = self.tmp / "bixi-hotspot-ctl"
        fake_ctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ctl.chmod(0o755)
        b.HOTSPOT_CTL = str(fake_ctl)
        b.HOTSPOT_DIR = self.tmp / "run/bixi-hotspot"
        b.HOTSPOT_DIR.mkdir(parents=True)
        def_file = self.tmp / "etc/default/bixi-openwrt"
        def_file.parent.mkdir(parents=True)
        def_file.write_text("BIXI_OWRT_LISTEN_LAN=1\n", encoding="utf-8")
        b.OWRT_DEFAULT_FILE = def_file
        b.SYSTEMCTL_BIN = "/usr/bin/systemctl"

        run_calls = []
        guard_calls = []
        b._run_cmd = lambda cmd, timeout=15.0: (run_calls.append(list(cmd)) or (0, "", ""))
        b._find_bin = lambda cfg, fb=(): str(fake_ctl) if cfg == str(fake_ctl) else ("/usr/bin/systemctl" if cfg == "/usr/bin/systemctl" else None)
        b.apply_owrt_guard_nft = lambda *a, **kw: (guard_calls.append((a, kw)) or (True, None))
        b.read_hotspot_status = lambda: {"active": True, "iface": "wlan0", "ssid": "MigratedNet", "band": "a", "standard": "7", "security": "wpa2"}
        b.hotspot_clients = lambda: {"clients_count": 0, "clients": []}

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BIXI_OWRT_DEFAULT_FILE", None)

            b._hotspot_idle_wake.clear()
            run_calls.clear()
            guard_calls.clear()
            r_on = b.hotspot_set(True)
            self.assertTrue(r_on["ok"], r_on)
            self.assertTrue(b._hotspot_idle_wake.is_set())
            self.assertEqual(len(guard_calls), 1)
            self.assertIn(["/usr/bin/systemctl", "try-restart", "--no-block", "bixi-openwrt.service"], run_calls)

            b._hotspot_idle_wake.clear()
            run_calls.clear()
            guard_calls.clear()
            r_off = b.hotspot_set(False)
            self.assertTrue(r_off["ok"], r_off)
            self.assertTrue(b._hotspot_idle_wake.is_set())
            self.assertEqual(len(guard_calls), 1)
            self.assertIn(["/usr/bin/systemctl", "try-restart", "--no-block", "bixi-openwrt.service"], run_calls)

            b._hotspot_idle_wake.clear()
            run_calls.clear()
            guard_calls.clear()
            r_cfg = b.hotspot_config_set({"enabled": False})
            self.assertTrue(r_cfg["ok"], r_cfg)
            self.assertTrue(b._hotspot_idle_wake.is_set())
            self.assertEqual(len(guard_calls), 1)
            self.assertIn(["/usr/bin/systemctl", "try-restart", "--no-block", "bixi-openwrt.service"], run_calls)

            # hotspot_config_set & hotspot_set start failures also wake idle loop & sync LAN binding.
            b._hotspot_idle_wake.clear()
            guard_calls.clear()
            run_calls.clear()
            b._run_cmd = lambda cmd, timeout=15.0: (run_calls.append(list(cmd)) or (1, "", "simulated start error"))
            r_fail = b.hotspot_config_set({
                "enabled": True,
                "ssid": "FailNet",
                "band": "6ghz",
                "standard": "7",
                "security": "wpa3",
                "password": "testpassword123",
            })
            self.assertFalse(r_fail["ok"])
            self.assertTrue(b._hotspot_idle_wake.is_set())
            self.assertEqual(len(guard_calls), 1)
            self.assertIn(["/usr/bin/systemctl", "try-restart", "--no-block", "bixi-openwrt.service"], run_calls)

            b._hotspot_idle_wake.clear()
            guard_calls.clear()
            run_calls.clear()
            r_hs_fail = b.hotspot_set(True)
            self.assertFalse(r_hs_fail["ok"])
            self.assertTrue(b._hotspot_idle_wake.is_set())
            self.assertEqual(len(guard_calls), 1)
            self.assertIn(["/usr/bin/systemctl", "try-restart", "--no-block", "bixi-openwrt.service"], run_calls)

    def test_m6_f6_install_lpac_and_uninstall_cleanup(self):
        install_path = REPO / "bixi/install-bixi-openwrt.sh"
        install_text = install_path.read_text(encoding="utf-8")
        uninstall_path = REPO / "bixi/uninstall-bixi-openwrt.sh"
        uninstall_text = uninstall_path.read_text(encoding="utf-8")

        subprocess.run(["bash", "-n", str(install_path)], check=True)
        subprocess.run(["bash", "-n", str(uninstall_path)], check=True)
        subprocess.run(["sh", "-n", str(REPO / "bixi/overlay/usr/libexec/bixi-container-init")], check=True)

        self.assertIn("/usr/local/bin/bixi-lpac", install_text)
        self.assertIn("LPAC_SHA256=", install_text)
        self.assertIn("--lpac-bin", install_text)
        self.assertRegex(install_text, r"BIXI_LPAC_SHA256:-[0-9a-f]{64}")

        # Empty --lpac-bin values must exit 2 rather than silently falling back to online download.
        for bad_args in (["--lpac-bin="], ["--lpac-bin", ""]):
            r = subprocess.run(["bash", str(install_path), *bad_args], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (bad_args, r.stderr))

        # Local --lpac-bin preflight verification must happen BEFORE stopping bixi-openwrt.service.
        self.assertLess(
            install_text.index("Preflight verifying local bixi-lpac SHA-256"),
            install_text.index("systemctl stop bixi-openwrt.service"),
        )

        # Verify download_verified removes .part.$$ file on SHA-256 mismatch.
        dl_dir = self.tmp / "dl-test"
        dl_dir.mkdir()
        fake_src = dl_dir / "bad.bin"
        fake_src.write_bytes(b"corrupted-payload")
        dl_script = f"""
set -euo pipefail
die() {{ echo "ERROR: $*" >&2; exit 1; }}
log() {{ echo "==> $*"; }}
curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
    done
    cp "{fake_src}" "$out"
}}
""" + install_text[install_text.index("verify_sha256() {"):install_text.index("# Preflight local bixi-lpac")] + f"""
download_verified "https://example.invalid/bixi-lpac" "{dl_dir}/bixi-lpac" "0000000000000000000000000000000000000000000000000000000000000000"
"""
        r_dl = subprocess.run(["bash", "-c", dl_script], capture_output=True, text=True)
        self.assertNotEqual(r_dl.returncode, 0)
        self.assertIn("SHA-256 mismatch", r_dl.stderr)
        self.assertEqual(list(dl_dir.glob("*.part.*")), [])
        self.assertFalse((dl_dir / "bixi-lpac").exists())

        for tbl in ("bixi_accel", "bixi_ttl", "bixi_owrt_guard"):
            self.assertIn(tbl, uninstall_text)
        self.assertIn("/usr/local/share/bixi-euicc", uninstall_text)
        self.assertIn("/usr/local/bin/bixi-lpac", uninstall_text)
        self.assertIn("bixi-owrt-guard.service", uninstall_text)
        self.assertIn("--purge", uninstall_text)
        self.assertIn("/var/lib/bixi-owrt", uninstall_text)
        self.assertIn("/etc/default/bixi-openwrt", uninstall_text)


class Round8HotfixRegressions(Stage5Base):
    EID = "89049032000000000000000000005678"
    ICCID = "8986009876543210123"

    def test_c_mock_qrtr_protocol_suite(self):
        out_bin = self.tmp / "test_qmi_qrtr"
        cmd = [
            "gcc", "-O2", "-g", "-Wall", "-Wextra", "-Werror", "-Wshadow",
            "-I", str(REPO / "bixi/tests/stub_inc"),
            str(REPO / "bixi/euicc/bixi-lpac-qmi-qrtr.c"),
            str(REPO / "bixi/tests/test_qmi_qrtr.c"),
            "-Wl,--wrap=socket",
            "-Wl,--wrap=getsockname",
            "-Wl,--wrap=setsockopt",
            "-Wl,--wrap=sendto",
            "-Wl,--wrap=recvfrom",
            "-Wl,--wrap=poll",
            "-Wl,--wrap=close",
            "-o", str(out_bin),
        ]
        subprocess.run(cmd, check=True)
        r = subprocess.run([str(out_bin)], check=True, capture_output=True, text=True)
        self.assertIn("T1-T6", r.stdout)

    def test_fault4_iw_station_dump_and_hostapd_cli_fallback(self):
        # Real WCN7860 ath12k SoftAP sample: signal avg is 0 dBm, ack signals carry real RSSI
        wcn7860_sample = '''Station aa:bb:cc:dd:ee:01 (on wlan0)
	inactive time:	120 ms
	rx bytes:	1048576
	tx bytes:	2097152
	signal avg:	0 dBm
	last ack signal:	-46 dBm
	avg ack signal:	-45 dBm
	tx bitrate:	1200.9 MBit/s EHT-MCS 11
	rx bitrate:	860.3 MBit/s EHT-MCS 9
	connected time:	300 seconds
Station aa:bb:cc:dd:ee:02 (on wlan0)
	signal avg:	0 dBm
	signal:	-58 dBm
	avg ack signal:	-60 dBm
Station aa:bb:cc:dd:ee:03 (on wlan0)
	signal:	-58 dBm
	signal avg:	0 dBm
Station aa:bb:cc:dd:ee:04 (on wlan0)
	signal avg:	0 dBm
	last ack signal:	-51 dBm
Station aa:bb:cc:dd:ee:05 (on wlan0)
	signal avg:	0 dBm
	signal:	12 dBm
	avg ack signal:	-150 dBm
	last ack signal:	0 dBm
'''
        parsed = b._parse_iw_station_dump(wcn7860_sample)
        by_mac = {row["mac"]: row for row in parsed}
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:01"]["signal"], -45)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:01"]["signal_dbm"], -45)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:01"]["ack_signal"], -45)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:02"]["signal"], -58)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:02"]["ack_signal"], -60)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:03"]["signal"], -58)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:04"]["signal"], -51)
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:04"]["ack_signal"], -51)
        self.assertIsNone(by_mac["aa:bb:cc:dd:ee:05"]["signal"])
        self.assertIsNone(by_mac["aa:bb:cc:dd:ee:05"]["signal_dbm"])
        self.assertIsNone(by_mac["aa:bb:cc:dd:ee:05"]["ack_signal"])

        # Test hostapd_cli -p <ctrl_dir> -i <iface> sta <mac> fallback in hotspot_clients()
        ctrl_dir = self.tmp / "hs" / "hostapd"
        ctrl_dir.mkdir(parents=True)
        fake_iw = self.tmp / "iw"
        fake_hapd = self.tmp / "hostapd_cli"
        for fp in (fake_iw, fake_hapd):
            fp.write_text("#!/bin/sh\nexit 0\n")
            fp.chmod(0o755)
        iw_zero_out = '''Station aa:bb:cc:dd:ee:10 (on wlan0)
	signal avg:	0 dBm
Station aa:bb:cc:dd:ee:11 (on wlan0)
	signal avg:	0 dBm
'''
        seen_cmds = []

        def fake_run_cmd(cmd, timeout=5.0):
            seen_cmds.append(list(cmd))
            if cmd[0] == str(fake_iw):
                return 0, iw_zero_out, ""
            if cmd[0] == str(fake_hapd):
                mac = cmd[-1]
                if mac == "aa:bb:cc:dd:ee:10":
                    return 0, "aa:bb:cc:dd:ee:10\nflags=[AUTH][ASSOC]\nsignal=-64\n", ""
                return 0, "aa:bb:cc:dd:ee:11\nsignal=0\n", ""
            return 1, "", "unexpected"

        b.HOTSPOT_DIR = self.tmp / "hs"
        b.IW_BIN = str(fake_iw)
        b.HOSTAPD_CLI_BIN = str(fake_hapd)
        b._hotspot_iface = lambda: "wlan0"
        b.read_hotspot_status = lambda: {"active": True, "leases": []}
        b._run_cmd = fake_run_cmd

        res = b.hotspot_clients()
        self.assertTrue(res["ok"])
        clients = {c["mac"]: c for c in res["clients"]}
        self.assertEqual(clients["aa:bb:cc:dd:ee:10"]["signal"], -64)
        self.assertEqual(clients["aa:bb:cc:dd:ee:10"]["signal_dbm"], -64)
        self.assertIsNone(clients["aa:bb:cc:dd:ee:11"]["signal"])
        self.assertIsNone(clients["aa:bb:cc:dd:ee:11"]["signal_dbm"])
        hapd_calls = [c for c in seen_cmds if c[0] == str(fake_hapd)]
        self.assertEqual(len(hapd_calls), 2)
        self.assertEqual(hapd_calls[0], [str(fake_hapd), "-p", str(ctrl_dir), "-i", "wlan0", "sta", "aa:bb:cc:dd:ee:10"])

    def _make_lpac(self, name: str, script: str) -> Path:
        p = self.tmp / name
        p.write_text(script)
        p.chmod(0o755)
        return p

    def setUp(self):
        super().setUp()
        b.EUICC_LOCK_FILE = self.tmp / "euicc.lock"
        b.EUICC_RUN_DIR = self.tmp / "euicc-run"

    def test_fault2_find_lpac_strict_and_error_classification(self):
        b._lpac_cap_cache.clear()
        # 1. Binary without qmi_qrtr (e.g. generic /usr/bin/lpac) must be rejected -> lpac_missing
        no_qrtr = self._make_lpac("lpac-no-qrtr", '''#!/usr/bin/env python3
import json, sys
if sys.argv[1:] == ["driver", "list"]:
    print(json.dumps({"type":"driver","payload":{"LPAC_APDU":["stdio","pcsc"],"LPAC_HTTP":["curl"]}}))
    sys.exit(0)
sys.exit(1)
''')
        b.LPAC_BIN = str(no_qrtr)
        # Ensure we do not accidentally pick up a real host /usr/local/bin/bixi-lpac during test
        orig_supports = b._lpac_supports_qmi_qrtr
        b._lpac_supports_qmi_qrtr = lambda path: False if path == "/usr/local/bin/bixi-lpac" else orig_supports(path)
        self.assertIsNone(b._find_lpac())
        r_miss = b.euicc_status(0)
        self.assertFalse(r_miss["ok"])
        self.assertEqual(r_miss["error"], "lpac_missing")

        # 2. Valid qmi_qrtr binary + all error classes & redaction
        lpac = self._make_lpac("bixi-lpac-err", FAKE_LPAC_PY)
        state_path = Path(str(lpac) + ".state.json")
        log_path = Path(str(lpac) + ".log")
        b.LPAC_BIN = str(lpac)
        b._lpac_cap_cache.clear()
        self.assertEqual(b._find_lpac(), str(lpac))

        cases = [
            ("qmi_qrtr: [ERR:QRTR_UNAVAILABLE] UIM service not found on NAS QRTR node(s)", "qrtr_service_unavailable", 1),
            ("qmi_qrtr: [ERR:NO_SIM] open_logical_channel failed (qmi_err=0x0034)", "no_sim", 1),
            ("qmi_qrtr: [ERR:CHANNEL_RANGE] logical channel 4 outside allowed range 1..3", "channel_open_failed", 1),
            ("qmi_qrtr: [ERR:CHANNEL_OPEN] open_logical_channel failed (qmi_err=0x0044)", "channel_open_failed", 1),
            ("qmi_qrtr: [ERR:APDU_IO] send_apdu response too short (1 bytes)", "apdu_reply", 1),
            ("unexpected fatal crash without marker", "lpac_exec_failed", 1),
            ("qmi_qrtr: [ERR:AID_NOT_FOUND] open_logical_channel failed (qmi_err=0x0003, sw=6a82)", "not_euicc", len(b._EUICC_FALLBACK_AIDS)),
        ]
        for stderr_line, expected_code, expected_attempts in cases:
            if log_path.exists():
                log_path.unlink()
            state_path.write_text(json.dumps({
                "eid": self.EID, "profiles": [], "notifications": [],
                "fail_stderr": stderr_line, "fail_rc": 1,
            }))
            res = b.euicc_status(0)
            self.assertFalse(res["ok"], stderr_line)
            self.assertEqual(res["error"], expected_code, (stderr_line, res))
            attempts = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(attempts), expected_attempts, (stderr_line, attempts))

        # 3. Verify stderr diagnostic redaction strips LPA secrets & >=16-char hex/digits while keeping short codes
        secret_line = (
            "qmi_qrtr: [ERR:CHANNEL_OPEN] qmi_err=0x0044 sw=6a82 "
            "LPA:1$smdp.example.com$MYSECRETACTIVATIONTOKEN999 "
            "eid=89049032000000000000000000005678 apdu=A0000005591010FFFFFFFF8900000100"
        )
        diag = b._sanitize_lpac_diag([secret_line])
        self.assertIn("[ERR:CHANNEL_OPEN]", diag)
        self.assertIn("qmi_err=0x0044", diag)
        self.assertIn("sw=6a82", diag)
        self.assertIn("<REDACTED_LPA>", diag)
        self.assertNotIn("MYSECRETACTIVATIONTOKEN999", diag)
        self.assertNotIn("89049032000000000000000000005678", diag)
        self.assertNotIn("A0000005591010FFFFFFFF8900000100", diag)

    def test_fault2_multi_aid_fallback_and_propagation(self):
        b._lpac_cap_cache.clear()
        lpac = self._make_lpac("bixi-lpac-fb", FAKE_LPAC_PY)
        state_path = Path(str(lpac) + ".state.json")
        log_path = Path(str(lpac) + ".log")
        b.LPAC_BIN = str(lpac)

        target_aid = b._EUICC_SE_AIDS[1]
        state_path.write_text(json.dumps({
            "eid": self.EID,
            "allowed_aids": [target_aid],
            "profiles": [{
                "iccid": self.ICCID, "profileState": "enabled",
                "profileNickname": "eSTK-SE1", "serviceProviderName": "Carrier", "profileName": "P1",
            }],
            "notifications": [],
        }))

        res = b.euicc_status(0)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["eid"], self.EID)
        self.assertEqual(res["aid"], target_aid)
        self.assertEqual(len(res["profiles"]), 1)

        calls = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        chip_aids = [c["aid_env"] for c in calls if c["argv"] == ["chip", "info"]]
        self.assertEqual(chip_aids, [b._EUICC_ISDR, b._EUICC_ESTK, b._EUICC_SE_AIDS[0], target_aid])
        prof_calls = [c for c in calls if c["argv"] == ["profile", "list"]]
        notif_calls = [c for c in calls if c["argv"] == ["notification", "list"]]
        self.assertTrue(prof_calls and all(c["aid_env"] == target_aid for c in prof_calls))
        self.assertTrue(notif_calls and all(c["aid_env"] == target_aid for c in notif_calls))

        # Standard ISD-R hit still returns aid == "" when caller did not pass explicit aid
        log_path.unlink()
        state_path.write_text(json.dumps({
            "eid": self.EID,
            "allowed_aids": [b._EUICC_ISDR],
            "profiles": [],
            "notifications": [],
        }))
        res_std = b.euicc_status(0)
        self.assertTrue(res_std["ok"])
        self.assertEqual(res_std["aid"], "")


class Round9Stage5R8AuditFixes(Stage5Base):
    def test_r8_overlay_permissions_and_apn_pin_radio_ims_contracts(self):
        # 1. Verify all new r8 overlay scripts & static files permissions and shell syntax
        for rel in (
            "bixi/overlay/opt/mu300/bin/mu300-v50-sim",
            "bixi/overlay/opt/mu300/bin/mu300-sim-radio",
            "bixi/overlay/opt/mu300/bin/mu300-radio-allowed",
            "bixi/overlay/usr/libexec/unisoc-modem/action",
            "bixi/overlay/usr/libexec/unisoc-modem/product-form",
        ):
            p = REPO / rel
            subprocess.run(["sh", "-n", str(p)], check=True)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755, rel)
        for rel in (
            "bixi/overlay/usr/libexec/unisoc-modem/apn",
            "bixi/overlay/usr/libexec/unisoc-modem/roaming",
            "bixi/overlay/usr/libexec/unisoc-modem/sim-pin",
        ):
            p = REPO / rel
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755, rel)
        for rel in (
            "bixi/overlay/usr/share/luci/menu.d/luci-app-mu300.json",
            "bixi/overlay/www/luci-static/resources/view/mu300/device.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/locks.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/settings.js",
            "bixi/overlay/www/luci-static/resources/view/mu300/sms.js",
        ):
            p = REPO / rel
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644, rel)

        # product-form and mu300-v50-sim return clean supported:false JSON
        pf = json.loads(subprocess.check_output(["sh", str(REPO / "bixi/overlay/usr/libexec/unisoc-modem/product-form")], text=True))
        self.assertEqual(pf, {"ok": 1, "supported": False})
        v50 = json.loads(subprocess.check_output(["sh", str(REPO / "bixi/overlay/opt/mu300/bin/mu300-v50-sim"), "status"], text=True))
        self.assertEqual(v50, {"ok": 1, "supported": False})
        subprocess.run(["sh", str(REPO / "bixi/overlay/opt/mu300/bin/mu300-radio-allowed")], check=True)

        # 2. Test APN CRUD + /etc/dmail/apn.toml atomic write + Data1.Reconnect trigger
        b.ALLOW_CONTROL = True
        b.DMAIL_APN_FILE = self.tmp / "etc/dmail/apn.toml"
        b.APN_STATE_FILE = self.tmp / "var/lib/bixi-owrt/apn.json"
        bus_calls = []
        b._find_bin = lambda p: "/usr/bin/busctl"
        b._run_cmd = lambda cmd, timeout=10.0: (bus_calls.append(list(cmd)) or (0, "", ""))
        b.read_dmail_info = lambda force=False: {
            "available": True,
            "active_slot": 1,
            "state": "registered",
            "radio_powered": True,
            "ims": "registered",
            "pin_retries": 3,
            "data_enabled": True,
            "data_state": "connected",
            "data_apn": "3gnet",
            "data_address": "10.1.2.3",
            "sim_states": [
                {"slot": 0, "present": True, "active": False, "state": "ready"},
                {"slot": 1, "present": True, "active": True, "state": "locked"},
            ],
        }

        g0 = b.handle_request({"action": "apn_get"})
        self.assertEqual(g0["ok"], 1)
        self.assertEqual(g0["data_sim"], 1)
        self.assertTrue(g0["connected"])
        self.assertEqual(g0["current"]["apn"], "3gnet")

        s1 = b.handle_request({"action": "apn_set", "op": "save", "payload": {
            "name": "联通专用", "apn": "wonet", "pdptype": "IPV4V6",
        }})
        self.assertEqual(s1["ok"], 1)
        new_id = s1["id"]

        a1 = b.handle_request({"action": "apn_set", "op": "apply", "payload": {"id": new_id}})
        self.assertEqual(a1["ok"], 1)
        self.assertEqual(b.DMAIL_APN_FILE.read_text(encoding="utf-8"), 'apn = "wonet"\n')
        self.assertTrue(any("Reconnect" in c for c in bus_calls), bus_calls)

        auto1 = b.handle_request({"action": "apn_set", "op": "auto", "payload": {}})
        self.assertEqual(auto1["ok"], 1)
        self.assertFalse(b.DMAIL_APN_FILE.exists())

        # 3. Test sim_radio_get, radio_set(slot), modem_reset, sim_pin_get & sim_pin_unlock
        sr = b.handle_request({"action": "sim_radio_get"})
        self.assertEqual(sr["ok"], 1)
        self.assertEqual(sr["enabled"], [True, True])

        bus_calls.clear()
        rs = b.handle_request({"action": "radio_set", "slot": 1, "on": False})
        self.assertTrue(rs["ok"])
        self.assertTrue(any("SetRadioPower" in c and "false" in c for c in bus_calls))

        bus_calls.clear()
        mr = b.handle_request({"action": "modem_reset"})
        self.assertTrue(mr["ok"])
        self.assertTrue(any("Restart" in c for c in bus_calls))

        p0 = b.handle_request({"action": "sim_pin_get", "slot": 0})
        self.assertEqual(p0["ok"], 1)
        self.assertEqual(p0["state"], "READY")

        p1 = b.handle_request({"action": "sim_pin_get", "slot": 1})
        self.assertEqual(p1["ok"], 1)
        self.assertEqual(p1["state"], "SIM PIN")
        self.assertEqual(p1["retries"]["pin"]["remaining"], 3)

        bad_pin = b.handle_request({"action": "sim_pin_unlock", "slot": 1, "pin": "12ab"})
        self.assertEqual(bad_pin["ok"], 0)
        wrong_slot = b.handle_request({"action": "sim_pin_unlock", "slot": 0, "pin": "1234"})
        self.assertEqual(wrong_slot["ok"], 0)

        bus_calls.clear()
        ok_pin = b.handle_request({"action": "sim_pin_unlock", "slot": 1, "pin": "1234"})
        self.assertEqual(ok_pin["ok"], 1)
        self.assertTrue(any("UnlockPin" in c and "1234" in c for c in bus_calls))

        # 4. Test lock_get returns ims_managed + ims_state for VoLTE/VoNR UI
        b.BAND_LOCKS_FILE = self.tmp / "band-locks.json"
        b.QMI_MENU_BIN = "/bin/true"
        lg = b.handle_request({"action": "lock_get", "slot": 1})
        self.assertTrue(lg["ims_managed"])
        self.assertEqual(lg["ims_state"], "registered")


if __name__ == "__main__":
    unittest.main(verbosity=2)
