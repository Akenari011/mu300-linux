package main

import (
	"archive/tar"
	"bufio"
	"compress/gzip"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const realMixFlip2RegistrySample = `
  Phone Id=0
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), mChannelNumber=627264, duplexMode()=2, mCellBandwidths=[], mOperatorAlphaLong=中国联通, mOperatorAlphaShort=中国联通, isManualNetworkSelection=false(automatic), getRilVoiceRadioTechnology=20(NR_SA), getRilDataRadioTechnology=20(NR_SA), mCssIndicator=unsupported, mIsEmergencyOnly=false, isUsingCarrierAggregation=false, mArfcnRsrpBoost=0, mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=PS transportType=WWAN registrationState=HOME networkRegistrationState=HOME roamingType=NOT_ROAMING accessNetworkTechnology=NR rejectCause=0 cellIdentity=CellIdentityNr:{ mMcc = 460 mMnc = 01 mAlphaLong = 中国联通 mAlphaShort = 中国联通 } rRplmn=46001}], mIsDataRoamingFromRegistration=false}
    mSignalStrength=SignalStrength:{mCdma=invalid,mGsm=invalid,mWcdma=invalid,mTdscdma=invalid,mLte=invalid,mNr=CellSignalStrengthNr:{ csiRsrp = 2147483647 ssRsrp = -91 ssRsrq = -12 ssSinr = 28 miuiLevel = 4 level = 1 },primary=CellSignalStrengthNr,mNrAsPrimaryInNrNsa=false}
    mDataConnectionState=2
    mCellInfo=[CellInfoNr:{ mRegistered=YES mTimeStamp=2962433972796ns mCellConnectionStatus=0 CellIdentityNr:{ mMcc = 460 mMnc = 01 } CellSignalStrengthNr:{ ssRsrp = -84 ssRsrq = -10 ssSinr = 28 } }]
    mPhysicalChannelConfigs=[{mConnectionStatus=PrimaryServing,mCellBandwidthDownlinkKhz=100000,mCellBandwidthUplinkKhz=0,mNetworkType=NR,mFrequencyRange=MID,mDownlinkChannelNumber=627264,mUplinkChannelNumber=0,mPhysicalCellId=123,mBand=78}]
  Phone Id=1
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), mChannelNumber=1850, duplexMode()=1, mCellBandwidths=[20000], mOperatorAlphaLong=中国联通, mOperatorAlphaShort=中国联通, getRilVoiceRadioTechnology=14(LTE), getRilDataRadioTechnology=14(LTE), rRplmn=46001, mIsDataRoamingFromRegistration=true}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-57 rsrp=-80 rsrq=-4 rssnr=17 cqi=2147483647,mNr=invalid,primary=CellSignalStrengthLte}
    mDataConnectionState=0
    mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mBandwidth=20000 mMcc=460 mMnc=11 } CellSignalStrengthLte: rssi=-51 rsrp=-71 rsrq=-4 rssnr=2147483647}, CellInfoLte:{mRegistered=NO CellIdentityLte:{ mBandwidth=2147483647 } CellSignalStrengthLte: rssi=-57 rsrp=-86 rsrq=-15 rssnr=2147483647}]
    mPhysicalChannelConfigs=[{mConnectionStatus=PrimaryServing,mCellBandwidthDownlinkKhz=20000,mCellBandwidthUplinkKhz=0,mNetworkType=LTE,mDownlinkChannelNumber=0,mPhysicalCellId=330,mBand=0}]
`

func TestParseRealMixFlip2TelephonyRegistry(t *testing.T) {
	phones := parseTelephonyRegistry(realMixFlip2RegistrySample)

	p0 := phones[0]
	if p0.Tech != "NR_SA" || p0.Operator != "中国联通" || p0.PLMN != "46001" {
		t.Fatalf("unexpected slot 0 basics: %+v", p0)
	}
	if p0.ChannelNum != 627264 || p0.NrRSRP == nil || *p0.NrRSRP != -91 || p0.NrSINR == nil || *p0.NrSINR != 28 {
		t.Fatalf("unexpected slot 0 NR signal: %+v", p0)
	}
	if len(p0.Carriers) != 1 || p0.Carriers[0]["band_name"] != "n78" || p0.Carriers[0]["bw_mhz"] != 100.0 {
		t.Fatalf("unexpected slot 0 carrier: %+v", p0.Carriers)
	}

	p1 := phones[1]
	if p1.Tech != "LTE" || !p1.Roaming || p1.ChannelNum != 1850 {
		t.Fatalf("unexpected slot 1 basics: %+v", p1)
	}
	if p1.LteRSRP == nil || *p1.LteRSRP != -80 || p1.PCI == nil || *p1.PCI != 330 {
		t.Fatalf("unexpected slot 1 LTE signal/PCI: %+v", p1)
	}
	if len(p1.Carriers) != 1 || p1.Carriers[0]["band_name"] != "B3" || p1.Carriers[0]["bw_mhz"] != 20.0 {
		t.Fatalf("unexpected slot 1 carrier: %+v", p1.Carriers)
	}
	if len(p1.Neighbors) != 1 || p1.Neighbors[0]["rsrp"] != -86 {
		t.Fatalf("unexpected slot 1 neighbors: %+v", p1.Neighbors)
	}
}

func TestBandConversions(t *testing.T) {
	b, f := nrArfcnToBandFreq(627264)
	if b != 78 || f < 3400 || f > 3420 {
		t.Fatalf("expected n78 ~3408.96 MHz, got band=%d freq=%.2f", b, f)
	}
	b41, _ := nrArfcnToBandFreq(504990)
	if b41 != 41 {
		t.Fatalf("expected n41, got %d", b41)
	}
	lb, lf := lteEarfcnToBandFreq(1850)
	if lb != 3 || lf != 1870.0 {
		t.Fatalf("expected B3 1870.0 MHz, got band=%d freq=%.1f", lb, lf)
	}
}

func TestBridgeUnixSocketRoundTrip(t *testing.T) {
	tmp := t.TempDir()
	b := NewBridgeServer(tmp)
	b.allowSelfUIDForTest = true
	if err := b.Start(); err != nil {
		t.Fatalf("bridge start: %v", err)
	}
	defer b.Close()

	call := func(req string) map[string]any {
		conn, err := net.Dial("unix", b.sockPath)
		if err != nil {
			t.Fatalf("dial: %v", err)
		}
		defer conn.Close()
		_, _ = conn.Write([]byte(req + "\n"))
		line, err := bufio.NewReader(conn).ReadBytes('\n')
		if err != nil {
			t.Fatalf("read: %v", err)
		}
		var out map[string]any
		if err := json.Unmarshal(line, &out); err != nil {
			t.Fatalf("unmarshal %q: %v", string(line), err)
		}
		return out
	}

	resp := call(`{"action":"ping"}`)
	if resp["ok"] != true || resp["backend"] != "android-hyperos" {
		t.Fatalf("unexpected ping response: %+v", resp)
	}
	ttl := call(`{"action":"ttl_get"}`)
	if jsonInt(ttl["ok"], 0) != 1 || ttl["backend"] != "iptables" {
		t.Fatalf("unexpected ttl_get response: %+v", ttl)
	}
	idle := call(`{"action":"hotspot_idle_set","minutes":30}`)
	if idle["ok"] != true || jsonInt(idle["minutes"], 0) != 30 {
		t.Fatalf("unexpected hotspot_idle_set response: %+v", idle)
	}
	bad := call(`{"action":"nonexistent"}`)
	if bad["ok"] != false {
		t.Fatalf("expected unsupported action error: %+v", bad)
	}
}

func TestExtractTarGzBlocksTraversal(t *testing.T) {
	tmp := t.TempDir()
	tgz := filepath.Join(tmp, "evil.tar.gz")
	f, err := os.Create(tgz)
	if err != nil {
		t.Fatal(err)
	}
	gz := gzip.NewWriter(f)
	tw := tar.NewWriter(gz)
	payload := []byte("owned")
	_ = tw.WriteHeader(&tar.Header{Name: "../../etc/evil", Mode: 0o644, Size: int64(len(payload))})
	_, _ = tw.Write(payload)
	_ = tw.Close()
	_ = gz.Close()
	_ = f.Close()

	dst := filepath.Join(tmp, "out")
	_ = os.MkdirAll(dst, 0o755)
	err = extractTarGz(tgz, dst)
	if err == nil || !strings.Contains(err.Error(), "unsafe tar path") {
		t.Fatalf("expected traversal rejection, got %v", err)
	}
}

func TestCopyTreeFileAndDir(t *testing.T) {
	tmp := t.TempDir()
	// Single regular file (e.g. bundled .apk or /etc/shadow)
	srcFile := filepath.Join(tmp, "sample.apk")
	if err := os.WriteFile(srcFile, []byte("apk-binary-payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	dstFile := filepath.Join(tmp, "stage", "sample.apk")
	if err := copyTree(srcFile, dstFile); err != nil {
		t.Fatalf("copyTree single file failed: %v", err)
	}
	fi, err := os.Stat(dstFile)
	if err != nil {
		t.Fatalf("stat copied file: %v", err)
	}
	if fi.IsDir() {
		t.Fatalf("copied file became a directory!")
	}
	got, err := os.ReadFile(dstFile)
	if err != nil || string(got) != "apk-binary-payload" {
		t.Fatalf("unexpected file content: %q err=%v", string(got), err)
	}

	// Directory tree with nested file + symlink
	srcDir := filepath.Join(tmp, "tree")
	if err := os.MkdirAll(filepath.Join(srcDir, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcDir, "sub", "cfg"), []byte("ok"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("cfg", filepath.Join(srcDir, "sub", "cfg.lnk")); err != nil {
		t.Fatal(err)
	}
	dstDir := filepath.Join(tmp, "tree_out")
	if err := copyTree(srcDir, dstDir); err != nil {
		t.Fatalf("copyTree dir failed: %v", err)
	}
	got2, err := os.ReadFile(filepath.Join(dstDir, "sub", "cfg"))
	if err != nil || string(got2) != "ok" {
		t.Fatalf("unexpected nested content: %q err=%v", string(got2), err)
	}
	lnk, err := os.Readlink(filepath.Join(dstDir, "sub", "cfg.lnk"))
	if err != nil || lnk != "cfg" {
		t.Fatalf("unexpected symlink target: %q err=%v", lnk, err)
	}
}

