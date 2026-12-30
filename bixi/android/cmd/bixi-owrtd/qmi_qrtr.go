package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	afQipcrtr       = 42
	qrtrPortCtrl    = 0xfffffffe
	qrtrTypeNewSrv  = 4
	qrtrTypeNewLook = 10

	qmiServiceDMS = 0x02
	qmiServiceNAS = 0x03

	qmiKindRequest  = 0x00
	qmiKindResponse = 0x02

	qmiTLVResult = 0x02

	qmiErrNone          = 0x0000
	qmiErrMalformedMsg  = 0x0001
	qmiErrNoEffect      = 0x001a
	qmiErrInvalidArg    = 0x0030
	qmiErrInfoUnavail   = 0x004a
	qmiErrNotSupported  = 0x005e
	qmiErrNoNetwork     = 0x000d
	qmiErrDeviceNotRdy  = 0x0034

	dmsMsgGetDeviceIDs       = 0x0025
	dmsMsgGetBandCaps        = 0x0045
	dmsMsgBindSubscription   = 0x0054
	dmsSubPrimary            = uint32(1)
	dmsSubSecondary          = uint32(2)

	nasMsgSetSelPref         = 0x0033
	nasMsgGetSelPref         = 0x0034
	nasMsgBindSubscription   = 0x0045
	nasMsgGetLteCellLock     = 0x00d7
	nasMsgSetLteCellLock     = 0x00d8
	nasMsgSetNrCellLock      = 0x010e
	nasMsgGetNrCellLock      = 0x010f
	nasMsgGetLteCellLockFull = 0x015a
	nasSubPrimary            = uint8(0)
	nasSubSecondary          = uint8(1)

	nasNrModeBoth    = uint32(0) // SA + NSA
	nasNrModeNSAOnly = uint32(1) // NSA only (SA disabled)
	nasNrModeSAOnly  = uint32(2) // SA only (NSA disabled)

	nasNrCellTypePCI   = uint32(0)
	nasNrCellTypeARFCN = uint32(1)
	nasNrCellTypeNone  = uint32(2)

	ratModeGSM     = uint16(1 << 2)
	ratModeUMTS    = uint16(1 << 3)
	ratModeLTE     = uint16(1 << 4)
	ratModeNR5G    = uint16(1 << 6)
	ratModeAutoAll = ratModeGSM | ratModeUMTS | ratModeLTE | ratModeNR5G
	ratModeNR5GLTE = ratModeLTE | ratModeNR5G
	ratModeLTEOnly = ratModeLTE
	ratModeNROnly  = ratModeNR5G
)

var (
	qmiOpMu       sync.Mutex
	qmiCapsCache  = map[int]qmiBandCapsCacheEntry{}
	qmiCapsTTL    = 5 * time.Minute
	qmiIMEICache  [2]string
	qmiIMEILoaded bool
	qmiIMEIMu     sync.Mutex
)

type qmiBandCapsCacheEntry struct {
	at   time.Time
	caps qmiBandCaps
}

// sockaddrQrtr matches Linux uapi `struct sockaddr_qrtr` (12 bytes on ARM64/x86_64).
type sockaddrQrtr struct {
	Family uint16
	Pad    uint16
	Node   uint32
	Port   uint32
}

type qrtrAddr struct {
	Node uint32
	Port uint32
}

type qmiTLV struct {
	Tag uint8
	Val []byte
}

type qmiMessage struct {
	Kind uint8
	Txn  uint16
	ID   uint16
	TLVs []qmiTLV
}

type qmiError struct {
	Code uint16
	Ctx  string
}

func (e *qmiError) Error() string {
	if e.Ctx != "" {
		return fmt.Sprintf("QMI error 0x%04x [%s]", e.Code, e.Ctx)
	}
	return fmt.Sprintf("QMI error 0x%04x", e.Code)
}

func isQmiNoEffect(err error) bool {
	var qe *qmiError
	return errors.As(err, &qe) && qe.Code == qmiErrNoEffect
}

func isQmiExtLteRetryable(err error) bool {
	var qe *qmiError
	return errors.As(err, &qe) && (qe.Code == qmiErrNotSupported || qe.Code == qmiErrInvalidArg || qe.Code == qmiErrMalformedMsg)
}

func isQmiInfoUnavail(err error) bool {
	var qe *qmiError
	return errors.As(err, &qe) && (qe.Code == qmiErrInfoUnavail || qe.Code == qmiErrNotSupported || qe.Code == qmiErrNoNetwork || qe.Code == qmiErrDeviceNotRdy)
}

func (m *qmiMessage) tlv(tag uint8) ([]byte, bool) {
	for _, t := range m.TLVs {
		if t.Tag == tag {
			return t.Val, true
		}
	}
	return nil, false
}

func (m *qmiMessage) with(tag uint8, val []byte) *qmiMessage {
	cp := make([]byte, len(val))
	copy(cp, val)
	m.TLVs = append(m.TLVs, qmiTLV{Tag: tag, Val: cp})
	return m
}

func (m *qmiMessage) encode() []byte {
	bodyLen := 0
	for _, t := range m.TLVs {
		bodyLen += 3 + len(t.Val)
	}
	out := make([]byte, 7+bodyLen)
	out[0] = m.Kind
	binary.LittleEndian.PutUint16(out[1:3], m.Txn)
	binary.LittleEndian.PutUint16(out[3:5], m.ID)
	binary.LittleEndian.PutUint16(out[5:7], uint16(bodyLen))
	off := 7
	for _, t := range m.TLVs {
		out[off] = t.Tag
		binary.LittleEndian.PutUint16(out[off+1:off+3], uint16(len(t.Val)))
		copy(out[off+3:], t.Val)
		off += 3 + len(t.Val)
	}
	return out
}

func decodeQmiMessage(buf []byte) (*qmiMessage, error) {
	if len(buf) < 7 {
		return nil, errors.New("short QMI header")
	}
	bodyLen := int(binary.LittleEndian.Uint16(buf[5:7]))
	if 7+bodyLen > len(buf) {
		return nil, errors.New("truncated QMI body")
	}
	msg := &qmiMessage{
		Kind: buf[0],
		Txn:  binary.LittleEndian.Uint16(buf[1:3]),
		ID:   binary.LittleEndian.Uint16(buf[3:5]),
	}
	rest := buf[7 : 7+bodyLen]
	for len(rest) > 0 {
		if len(rest) < 3 {
			return nil, errors.New("truncated QMI TLV header")
		}
		tag := rest[0]
		tlen := int(binary.LittleEndian.Uint16(rest[1:3]))
		if 3+tlen > len(rest) {
			return nil, errors.New("truncated QMI TLV value")
		}
		val := make([]byte, tlen)
		copy(val, rest[3:3+tlen])
		msg.TLVs = append(msg.TLVs, qmiTLV{Tag: tag, Val: val})
		rest = rest[3+tlen:]
	}
	return msg, nil
}

// ---------- Low-level Linux AF_QIPCRTR socket ----------

type qrtrSocket struct {
	fd int
}

// openQrtrSocket creates a datagram AF_QIPCRTR socket without explicit bind(), matching
// bunnylock and qcom-band-menu on Android kernels (kernel auto-assigns an ephemeral port).
func openQrtrSocket() (*qrtrSocket, error) {
	r1, _, e1 := syscall.Syscall(syscall.SYS_SOCKET, uintptr(afQipcrtr), uintptr(syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC), 0)
	if e1 != 0 {
		return nil, fmt.Errorf("socket(AF_QIPCRTR): %w", e1)
	}
	return &qrtrSocket{fd: int(r1)}, nil
}

func (s *qrtrSocket) close() {
	if s != nil && s.fd >= 0 {
		_ = syscall.Close(s.fd)
		s.fd = -1
	}
}

func (s *qrtrSocket) localAddr() (qrtrAddr, error) {
	var sa sockaddrQrtr
	slen := uint32(unsafe.Sizeof(sa))
	_, _, e := syscall.Syscall(syscall.SYS_GETSOCKNAME, uintptr(s.fd), uintptr(unsafe.Pointer(&sa)), uintptr(unsafe.Pointer(&slen)))
	if e != 0 {
		return qrtrAddr{}, fmt.Errorf("getsockname(AF_QIPCRTR): %w", e)
	}
	return qrtrAddr{Node: sa.Node, Port: sa.Port}, nil
}

func (s *qrtrSocket) setRecvTimeout(d time.Duration) error {
	if d <= 0 {
		d = 50 * time.Millisecond
	}
	tv := syscall.NsecToTimeval(d.Nanoseconds())
	if tv.Sec == 0 && tv.Usec < 10000 {
		tv.Usec = 10000
	}
	return syscall.SetsockoptTimeval(s.fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &tv)
}

func (s *qrtrSocket) sendTo(buf []byte, to qrtrAddr) error {
	if len(buf) == 0 {
		return nil
	}
	sa := sockaddrQrtr{Family: afQipcrtr, Node: to.Node, Port: to.Port}
	_, _, e := syscall.Syscall6(
		syscall.SYS_SENDTO,
		uintptr(s.fd),
		uintptr(unsafe.Pointer(&buf[0])),
		uintptr(len(buf)),
		0,
		uintptr(unsafe.Pointer(&sa)),
		unsafe.Sizeof(sa),
	)
	if e != 0 {
		return fmt.Errorf("sendto(AF_QIPCRTR): %w", e)
	}
	return nil
}

func (s *qrtrSocket) recvFrom(buf []byte, timeout time.Duration) (int, qrtrAddr, error) {
	if err := s.setRecvTimeout(timeout); err != nil {
		return 0, qrtrAddr{}, err
	}
	var sa sockaddrQrtr
	slen := uint32(unsafe.Sizeof(sa))
	for {
		n, _, e := syscall.Syscall6(
			syscall.SYS_RECVFROM,
			uintptr(s.fd),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(len(buf)),
			0,
			uintptr(unsafe.Pointer(&sa)),
			uintptr(unsafe.Pointer(&slen)),
		)
		if e == syscall.EINTR {
			continue
		}
		if e != 0 {
			return 0, qrtrAddr{}, e
		}
		return int(n), qrtrAddr{Node: sa.Node, Port: sa.Port}, nil
	}
}

func qrtrLookupService(service uint32, timeout time.Duration) (qrtrAddr, error) {
	sock, err := openQrtrSocket()
	if err != nil {
		return qrtrAddr{}, err
	}
	defer sock.close()

	ctrlNode := uint32(1)
	if local, err := sock.localAddr(); err == nil {
		ctrlNode = local.Node
	}

	var pkt [20]byte
	binary.LittleEndian.PutUint32(pkt[0:4], qrtrTypeNewLook)
	binary.LittleEndian.PutUint32(pkt[4:8], service)
	if err := sock.sendTo(pkt[:], qrtrAddr{Node: ctrlNode, Port: qrtrPortCtrl}); err != nil {
		return qrtrAddr{}, err
	}

	deadline := time.Now().Add(timeout)
	var buf [64]byte
	var found qrtrAddr
	hasFound := false
	for {
		left := time.Until(deadline)
		if left <= 0 {
			break
		}
		n, from, err := sock.recvFrom(buf[:], left)
		if err != nil {
			if errors.Is(err, syscall.EAGAIN) || errors.Is(err, syscall.EWOULDBLOCK) {
				break
			}
			return qrtrAddr{}, err
		}
		if n < 20 || from.Port != qrtrPortCtrl {
			continue
		}
		cmd := binary.LittleEndian.Uint32(buf[0:4])
		if cmd != qrtrTypeNewSrv {
			continue
		}
		svc := binary.LittleEndian.Uint32(buf[4:8])
		inst := binary.LittleEndian.Uint32(buf[8:12])
		node := binary.LittleEndian.Uint32(buf[12:16])
		port := binary.LittleEndian.Uint32(buf[16:20])
		if svc == 0 && inst == 0 && node == 0 && port == 0 {
			break
		}
		if svc == service && port != 0 && !hasFound {
			found = qrtrAddr{Node: node, Port: port}
			hasFound = true
		}
	}
	if !hasFound {
		return qrtrAddr{}, fmt.Errorf("QRTR service 0x%02x not found", service)
	}
	return found, nil
}

type qmiClient struct {
	sock *qrtrSocket
	peer qrtrAddr
	txn  uint16
}

func openQmiClient(service uint32, lookupTimeout time.Duration) (*qmiClient, error) {
	peer, err := qrtrLookupService(service, lookupTimeout)
	if err != nil {
		return nil, err
	}
	sock, err := openQrtrSocket()
	if err != nil {
		return nil, err
	}
	return &qmiClient{sock: sock, peer: peer, txn: 1}, nil
}

func (c *qmiClient) close() {
	if c != nil && c.sock != nil {
		c.sock.close()
	}
}

func (c *qmiClient) call(req *qmiMessage, timeout time.Duration) (*qmiMessage, error) {
	txn := c.txn
	c.txn++
	if c.txn == 0 {
		c.txn = 1
	}
	req.Kind = qmiKindRequest
	req.Txn = txn
	raw := req.encode()
	if err := c.sock.sendTo(raw, c.peer); err != nil {
		return nil, err
	}

	deadline := time.Now().Add(timeout)
	buf := make([]byte, 8192)
	for {
		left := time.Until(deadline)
		if left <= 0 {
			return nil, fmt.Errorf("QMI msg 0x%04x timeout", req.ID)
		}
		n, from, err := c.sock.recvFrom(buf, left)
		if err != nil {
			if errors.Is(err, syscall.EAGAIN) || errors.Is(err, syscall.EWOULDBLOCK) {
				return nil, fmt.Errorf("QMI msg 0x%04x timeout", req.ID)
			}
			return nil, err
		}
		if from.Port == qrtrPortCtrl || from != c.peer || n < 7 {
			continue
		}
		resp, err := decodeQmiMessage(buf[:n])
		if err != nil {
			continue
		}
		if resp.Kind != qmiKindResponse || resp.Txn != txn || resp.ID != req.ID {
			continue
		}
		if resTLV, ok := resp.tlv(qmiTLVResult); ok && len(resTLV) >= 4 {
			res := binary.LittleEndian.Uint16(resTLV[0:2])
			code := binary.LittleEndian.Uint16(resTLV[2:4])
			if res != 0 && code != qmiErrNone {
				return resp, &qmiError{Code: code}
			}
		}
		return resp, nil
	}
}

// ---------- Bitmask helpers (exact match to bixi-qmi-menu/src/bands.rs) ----------

func mask64ToBands(mask uint64) []uint16 {
	var out []uint16
	for bit := uint16(0); bit < 64; bit++ {
		if (mask>>bit)&1 != 0 {
			out = append(out, bit+1)
		}
	}
	return out
}

func maskWordsToBands(words []uint64) []uint16 {
	var out []uint16
	for wi, w := range words {
		if w == 0 {
			continue
		}
		base := uint16(wi * 64)
		for bit := uint16(0); bit < 64; bit++ {
			if (w>>bit)&1 != 0 {
				out = append(out, base+bit+1)
			}
		}
	}
	return out
}

func bandsToMaskWords(bands []uint16, numWords int) []uint64 {
	words := make([]uint64, numWords)
	maxBand := uint16(numWords * 64)
	for _, b := range bands {
		if b >= 1 && b <= maxBand {
			idx := int(b - 1)
			words[idx/64] |= uint64(1) << uint(idx%64)
		}
	}
	return words
}

func encodeMaskWordsLE(words []uint64) []byte {
	out := make([]byte, len(words)*8)
	for i, w := range words {
		binary.LittleEndian.PutUint64(out[i*8:(i+1)*8], w)
	}
	return out
}

func decodeMaskWordsLE(raw []byte, numWords int) ([]uint64, bool) {
	if len(raw) < numWords*8 {
		return nil, false
	}
	words := make([]uint64, numWords)
	for i := 0; i < numWords; i++ {
		words[i] = binary.LittleEndian.Uint64(raw[i*8 : (i+1)*8])
	}
	return words, true
}

func isAllZeroWords(words []uint64) bool {
	for _, w := range words {
		if w != 0 {
			return false
		}
	}
	return true
}

func formatBandsCSV(bands []uint16) string {
	if len(bands) == 0 {
		return ""
	}
	cp := append([]uint16(nil), bands...)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	parts := make([]string, 0, len(cp))
	var prev uint16
	for _, b := range cp {
		if b == 0 || b == prev {
			continue
		}
		prev = b
		parts = append(parts, strconv.Itoa(int(b)))
	}
	return strings.Join(parts, ",")
}

func parseBandsCSV(raw string) ([]uint16, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return nil, nil
	}
	parts := strings.Split(s, ",")
	seen := map[uint16]bool{}
	var out []uint16
	for _, p := range parts {
		p = strings.TrimSpace(strings.TrimPrefix(strings.ToLower(p), "n"))
		p = strings.TrimPrefix(p, "b")
		if p == "" {
			continue
		}
		n, err := strconv.Atoi(p)
		if err != nil || n < 1 || n > 512 {
			return nil, fmt.Errorf("invalid band number: %q", p)
		}
		u := uint16(n)
		if !seen[u] {
			seen[u] = true
			out = append(out, u)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out, nil
}

// ---------- QMI DMS: IMEI & Band Capabilities ----------

type qmiBandCaps struct {
	LegacyMask uint64
	LTEBands   []uint16
	NRBands    []uint16
}

func parseDMSBandArray(raw []byte) []uint16 {
	if len(raw) < 2 {
		return nil
	}
	cnt := int(binary.LittleEndian.Uint16(raw[0:2]))
	if len(raw) < 2+cnt*2 {
		cnt = (len(raw) - 2) / 2
	}
	out := make([]uint16, 0, cnt)
	for i := 0; i < cnt; i++ {
		b := binary.LittleEndian.Uint16(raw[2+i*2 : 4+i*2])
		if b > 0 {
			out = append(out, b)
		}
	}
	return out
}

func dmsBindSlot(dms *qmiClient, slot int) error {
	sub := dmsSubPrimary
	if slot == 1 {
		sub = dmsSubSecondary
	}
	var b [4]byte
	binary.LittleEndian.PutUint32(b[:], sub)
	_, err := dms.call((&qmiMessage{ID: dmsMsgBindSubscription}).with(0x01, b[:]), 3*time.Second)
	return err
}

func cleanAsciiDigits(raw []byte) string {
	var b strings.Builder
	for _, c := range raw {
		if c >= '0' && c <= '9' {
			b.WriteByte(c)
		}
	}
	s := b.String()
	if len(s) >= 14 && len(s) <= 17 {
		return s
	}
	return ""
}

func queryQmiIMEIs() ([2]string, error) {
	qmiOpMu.Lock()
	defer qmiOpMu.Unlock()

	var imeis [2]string
	dms, err := openQmiClient(qmiServiceDMS, 2*time.Second)
	if err != nil {
		return imeis, err
	}
	defer dms.close()

	for slot := 0; slot < 2; slot++ {
		_ = dmsBindSlot(dms, slot)
		resp, err := dms.call(&qmiMessage{ID: dmsMsgGetDeviceIDs}, 3*time.Second)
		if err != nil {
			continue
		}
		if v, ok := resp.tlv(0x11); ok {
			if imei := cleanAsciiDigits(v); imei != "" {
				imeis[slot] = imei
			}
		}
	}
	if imeis[0] == "" && imeis[1] == "" {
		return imeis, errors.New("QMI DMS GetDeviceIds returned no IMEI")
	}
	return imeis, nil
}

func queryQmiBandCaps(slot int) (qmiBandCaps, error) {
	qmiOpMu.Lock()
	if e, ok := qmiCapsCache[slot]; ok && time.Since(e.at) < qmiCapsTTL {
		qmiOpMu.Unlock()
		return e.caps, nil
	}
	qmiOpMu.Unlock()

	qmiOpMu.Lock()
	defer qmiOpMu.Unlock()

	dms, err := openQmiClient(qmiServiceDMS, 2*time.Second)
	if err != nil {
		return qmiBandCaps{}, err
	}
	defer dms.close()

	_ = dmsBindSlot(dms, slot)
	resp, err := dms.call(&qmiMessage{ID: dmsMsgGetBandCaps}, 4*time.Second)
	if err != nil {
		return qmiBandCaps{}, err
	}

	var caps qmiBandCaps
	if v, ok := resp.tlv(0x01); ok && len(v) == 8 {
		caps.LegacyMask = binary.LittleEndian.Uint64(v)
	}
	lteMap := map[uint16]bool{}
	if v, ok := resp.tlv(0x10); ok && len(v) == 8 {
		for _, b := range mask64ToBands(binary.LittleEndian.Uint64(v)) {
			lteMap[b] = true
		}
	}
	if v, ok := resp.tlv(0x12); ok {
		for _, b := range parseDMSBandArray(v) {
			lteMap[b] = true
		}
	}
	for b := range lteMap {
		caps.LTEBands = append(caps.LTEBands, b)
	}
	sort.Slice(caps.LTEBands, func(i, j int) bool { return caps.LTEBands[i] < caps.LTEBands[j] })

	nrMap := map[uint16]bool{}
	if v, ok := resp.tlv(0x13); ok {
		for _, b := range parseDMSBandArray(v) {
			nrMap[b] = true
		}
	}
	for b := range nrMap {
		caps.NRBands = append(caps.NRBands, b)
	}
	sort.Slice(caps.NRBands, func(i, j int) bool { return caps.NRBands[i] < caps.NRBands[j] })

	qmiCapsCache[slot] = qmiBandCapsCacheEntry{at: time.Now(), caps: caps}
	return caps, nil
}

// ---------- QMI NAS: Selection Preferences & Cell Lock ----------

type qmiSelPrefs struct {
	HasMode       bool
	ModePref      uint16
	HasBand       bool
	BandPref      uint64
	HasLTE64      bool
	LTE64         uint64
	HasExtLTE     bool
	ExtLTE        []uint64 // 4 words
	HasNRCombined bool
	NRCombined    []uint64 // 8 words (GET 0x28)
	HasNRMode     bool
	NRMode        uint32 // GET 0x2B: 0=SA+NSA, 1=NSA only, 2=SA only
	HasNRSA       bool
	NRSA          []uint64 // 8 words (GET 0x2C)
	HasNRNSA      bool
	NRNSA         []uint64 // 8 words (GET 0x2D)
}

func (p *qmiSelPrefs) lteBands() []uint16 {
	if p.HasExtLTE {
		return maskWordsToBands(p.ExtLTE)
	}
	if p.HasLTE64 {
		return mask64ToBands(p.LTE64)
	}
	return nil
}

func (p *qmiSelPrefs) nrSABands() []uint16 {
	if p.HasNRSA {
		return maskWordsToBands(p.NRSA)
	}
	if p.HasNRCombined {
		return maskWordsToBands(p.NRCombined)
	}
	return nil
}

func (p *qmiSelPrefs) nrNSABands() []uint16 {
	if p.HasNRNSA {
		return maskWordsToBands(p.NRNSA)
	}
	if p.HasNRCombined {
		return maskWordsToBands(p.NRCombined)
	}
	return nil
}

func (p *qmiSelPrefs) nrModeDesc() string {
	if p.HasNRMode {
		switch p.NRMode {
		case nasNrModeBoth:
			return "SA + NSA"
		case nasNrModeNSAOnly:
			return "NSA Only"
		case nasNrModeSAOnly:
			return "SA Only"
		}
	}
	if !p.HasNRSA || !p.HasNRNSA {
		return "SA + NSA"
	}
	saOn := !isAllZeroWords(p.NRSA)
	nsaOn := !isAllZeroWords(p.NRNSA)
	switch {
	case saOn && nsaOn:
		return "SA + NSA"
	case saOn && !nsaOn:
		return "SA Only"
	case !saOn && nsaOn:
		return "NSA Only"
	default:
		return "Disabled"
	}
}

func describeRatMode(mask uint16) string {
	var parts []string
	if mask&ratModeNR5G != 0 {
		parts = append(parts, "5GNR")
	}
	if mask&ratModeLTE != 0 {
		parts = append(parts, "LTE")
	}
	if mask&ratModeUMTS != 0 {
		parts = append(parts, "UMTS")
	}
	if mask&ratModeGSM != 0 {
		parts = append(parts, "GSM")
	}
	if len(parts) == 0 {
		return "None"
	}
	return strings.Join(parts, " + ")
}

func parseQmiSelPrefs(resp *qmiMessage) qmiSelPrefs {
	var p qmiSelPrefs
	if v, ok := resp.tlv(0x11); ok && len(v) == 2 {
		p.HasMode = true
		p.ModePref = binary.LittleEndian.Uint16(v)
	}
	if v, ok := resp.tlv(0x12); ok && len(v) == 8 {
		p.HasBand = true
		p.BandPref = binary.LittleEndian.Uint64(v)
	}
	if v, ok := resp.tlv(0x15); ok && len(v) == 8 {
		p.HasLTE64 = true
		p.LTE64 = binary.LittleEndian.Uint64(v)
	}
	if v, ok := resp.tlv(0x23); ok {
		if w, ok2 := decodeMaskWordsLE(v, 4); ok2 {
			p.HasExtLTE = true
			p.ExtLTE = w
		}
	}
	if v, ok := resp.tlv(0x28); ok {
		if w, ok2 := decodeMaskWordsLE(v, 8); ok2 {
			p.HasNRCombined = true
			p.NRCombined = w
		}
	}
	if v, ok := resp.tlv(0x2b); ok && len(v) == 4 {
		p.HasNRMode = true
		p.NRMode = binary.LittleEndian.Uint32(v)
	}
	if v, ok := resp.tlv(0x2c); ok {
		if w, ok2 := decodeMaskWordsLE(v, 8); ok2 {
			p.HasNRSA = true
			p.NRSA = w
		}
	}
	if v, ok := resp.tlv(0x2d); ok {
		if w, ok2 := decodeMaskWordsLE(v, 8); ok2 {
			p.HasNRNSA = true
			p.NRNSA = w
		}
	}
	return p
}

func nasBindSlot(nas *qmiClient, slot int) error {
	sub := nasSubPrimary
	if slot == 1 {
		sub = nasSubSecondary
	}
	_, err := nas.call((&qmiMessage{ID: nasMsgBindSubscription}).with(0x01, []byte{sub}), 3*time.Second)
	return err
}

func openNasForSlot(slot int) (*qmiClient, error) {
	nas, err := openQmiClient(qmiServiceNAS, 2*time.Second)
	if err != nil {
		return nil, err
	}
	if err := nasBindSlot(nas, slot); err != nil {
		// SIM1 primary works even if bind_subscription is unsupported on single-sub modem
		if slot != 0 {
			nas.close()
			return nil, fmt.Errorf("NAS bind slot %d: %w", slot, err)
		}
	}
	return nas, nil
}

type qmiSelUpdate struct {
	ModePref   *uint16
	BandPref   *uint64
	ExtLTE     []uint64 // 4 words if set
	NRAll      []uint64 // 8 words: sends combined 0x2B + SA 0x2F + NSA 0x30 (bunnylock/qcom-band-menu pattern)
	NRSA       []uint64 // 8 words if set independently
	NRNSA      []uint64 // 8 words if set independently
	NRMode     *uint32  // TLV 0x2E: 0=SA+NSA, 1=NSA only, 2=SA only
	PreferExtL bool
}

func applyQmiSelUpdate(nas *qmiClient, upd qmiSelUpdate) error {
	// Match bunnylock & qcom-band-menu on Android: CHANGE_PERMANENT (0x01) prevents
	// vendor qcrild from immediately reverting power-cycle-only band selections.
	const durPermanent = uint8(0x01)
	newStep := func() *qmiMessage {
		return (&qmiMessage{ID: nasMsgSetSelPref}).with(0x17, []byte{durPermanent})
	}
	sendStep := func(name string, msg *qmiMessage) error {
		_, err := nas.call(msg, 8*time.Second)
		if err != nil && !isQmiNoEffect(err) {
			var qe *qmiError
			if errors.As(err, &qe) {
				return &qmiError{Code: qe.Code, Ctx: name}
			}
			return fmt.Errorf("%s: %w", name, err)
		}
		return nil
	}

	if upd.ModePref != nil {
		var b [2]byte
		binary.LittleEndian.PutUint16(b[:], *upd.ModePref)
		if err := sendStep("mode", newStep().with(0x11, b[:])); err != nil {
			return err
		}
	}
	if upd.BandPref != nil {
		var b [8]byte
		binary.LittleEndian.PutUint64(b[:], *upd.BandPref)
		if err := sendStep("legacy-bands", newStep().with(0x12, b[:])); err != nil {
			return err
		}
	}
	if len(upd.ExtLTE) == 4 {
		hasHigh := upd.ExtLTE[1] != 0 || upd.ExtLTE[2] != 0 || upd.ExtLTE[3] != 0
		if hasHigh || upd.PreferExtL {
			err := sendStep("lte-bands-ext", newStep().with(0x24, encodeMaskWordsLE(upd.ExtLTE)))
			if err != nil && !hasHigh && isQmiExtLteRetryable(err) {
				var b [8]byte
				binary.LittleEndian.PutUint64(b[:], upd.ExtLTE[0])
				if fbErr := sendStep("lte-bands-legacy", newStep().with(0x15, b[:])); fbErr != nil {
					return fbErr
				}
			} else if err != nil {
				return err
			}
		} else {
			var b [8]byte
			binary.LittleEndian.PutUint64(b[:], upd.ExtLTE[0])
			if err := sendStep("lte-bands", newStep().with(0x15, b[:])); err != nil {
				return err
			}
		}
	}
	if len(upd.NRAll) == 8 {
		// Per bunnylock & qcom-band-menu: write combined (0x2B), SA (0x2F), and NSA (0x30)
		// independently; succeed if at least one domain is accepted by the modem firmware.
		raw := encodeMaskWordsLE(upd.NRAll)
		var firstErr error
		anyOK := false
		for _, spec := range []struct {
			name string
			tag  uint8
		}{
			{"nr-combined", 0x2b},
			{"nr-sa", 0x2f},
			{"nr-nsa", 0x30},
		} {
			if err := sendStep(spec.name, newStep().with(spec.tag, raw)); err == nil {
				anyOK = true
			} else if firstErr == nil {
				firstErr = err
			}
		}
		if !anyOK && firstErr != nil {
			return firstErr
		}
	} else {
		if len(upd.NRSA) == 8 {
			if err := sendStep("nr-sa-bands", newStep().with(0x2f, encodeMaskWordsLE(upd.NRSA))); err != nil {
				return err
			}
		}
		if len(upd.NRNSA) == 8 {
			if err := sendStep("nr-nsa-bands", newStep().with(0x30, encodeMaskWordsLE(upd.NRNSA))); err != nil {
				return err
			}
		}
	}
	if upd.NRMode != nil {
		var b [4]byte
		binary.LittleEndian.PutUint32(b[:], *upd.NRMode)
		if err := sendStep("nr-mode", newStep().with(0x2e, b[:])); err != nil {
			return err
		}
	}
	return nil
}

func scsKhzToEnum(khz uint32) (uint32, bool) {
	switch khz {
	case 15:
		return 0, true
	case 30:
		return 1, true
	case 60:
		return 2, true
	case 120:
		return 3, true
	case 240:
		return 4, true
	default:
		return 0, false
	}
}

func queryQmiCellLocks(nas *qmiClient) []string {
	var cells []string
	// Prefer 0x015A (full 32-bit EARFCN) per bunnylock, fall back to 0x00D7 (16-bit EARFCN).
	if resp, err := nas.call(&qmiMessage{ID: nasMsgGetLteCellLockFull}, 3*time.Second); err == nil {
		if v, ok := resp.tlv(0x10); ok && len(v) >= 1 {
			cnt := int(v[0])
			for i := 0; i < cnt && 1+i*6+6 <= len(v); i++ {
				off := 1 + i*6
				pci := binary.LittleEndian.Uint16(v[off : off+2])
				earfcn := binary.LittleEndian.Uint32(v[off+2 : off+6])
				cells = append(cells, fmt.Sprintf("lte:%d,%d", earfcn, pci))
			}
		}
	} else if resp, err := nas.call(&qmiMessage{ID: nasMsgGetLteCellLock}, 3*time.Second); err == nil {
		if v, ok := resp.tlv(0x10); ok && len(v) >= 1 {
			cnt := int(v[0])
			for i := 0; i < cnt && 1+i*4+4 <= len(v); i++ {
				off := 1 + i*4
				pci := binary.LittleEndian.Uint16(v[off : off+2])
				earfcn := binary.LittleEndian.Uint16(v[off+2 : off+4])
				cells = append(cells, fmt.Sprintf("lte:%d,%d", earfcn, pci))
			}
		}
	}
	if resp, err := nas.call(&qmiMessage{ID: nasMsgGetNrCellLock}, 3*time.Second); err == nil {
		if lt, ok := resp.tlv(0x10); ok && len(lt) >= 4 {
			ltype := binary.LittleEndian.Uint32(lt[0:4])
			switch ltype {
			case nasNrCellTypePCI:
				if pv, ok := resp.tlv(0x11); ok && len(pv) >= 10 {
					pci := binary.LittleEndian.Uint16(pv[0:2])
					arfcn := binary.LittleEndian.Uint32(pv[6:10])
					cells = append(cells, fmt.Sprintf("nr:%d,%d", arfcn, pci))
				}
			case nasNrCellTypeARFCN:
				if av, ok := resp.tlv(0x12); ok && len(av) >= 9 {
					cnt := int(av[0])
					for i := 0; i < cnt && 1+i*8+8 <= len(av); i++ {
						off := 1 + i*8
						arfcn := binary.LittleEndian.Uint32(av[off : off+4])
						cells = append(cells, fmt.Sprintf("nr:%d,0", arfcn))
					}
				}
			}
		}
	}
	return cells
}

func setQmiLteCellLock(nas *qmiClient, earfcn uint32, pci uint16) error {
	val := make([]byte, 7)
	val[0] = 1
	binary.LittleEndian.PutUint16(val[1:3], pci)
	binary.LittleEndian.PutUint32(val[3:7], earfcn)
	_, err := nas.call((&qmiMessage{ID: nasMsgSetLteCellLock}).with(0x01, val).with(0x10, []byte{1}), 8*time.Second)
	if err != nil && isQmiNoEffect(err) {
		return nil
	}
	return err
}

func clearQmiLteCellLock(nas *qmiClient) error {
	_, err := nas.call((&qmiMessage{ID: nasMsgSetLteCellLock}).with(0x01, []byte{0}).with(0x10, []byte{1}), 8*time.Second)
	if err != nil && (isQmiNoEffect(err) || isQmiInfoUnavail(err)) {
		return nil
	}
	return err
}

func setQmiNrCellLockPCI(nas *qmiClient, arfcn uint32, pci uint16, scsKhz uint32, band uint16) error {
	scsEnum, ok := scsKhzToEnum(scsKhz)
	if !ok {
		return fmt.Errorf("NR SCS 须为 15/30/60/120/240 kHz")
	}
	if band < 1 || band > 512 {
		return fmt.Errorf("NR 频段超出范围: n%d", band)
	}
	mask := bandsToMaskWords([]uint16{band}, 8)
	pval := make([]byte, 74)
	binary.LittleEndian.PutUint16(pval[0:2], pci)
	binary.LittleEndian.PutUint32(pval[2:6], scsEnum)
	binary.LittleEndian.PutUint32(pval[6:10], arfcn)
	copy(pval[10:74], encodeMaskWordsLE(mask))

	var tbuf [4]byte
	binary.LittleEndian.PutUint32(tbuf[:], nasNrCellTypePCI)
	_, err := nas.call((&qmiMessage{ID: nasMsgSetNrCellLock}).with(0x01, tbuf[:]).with(0x10, pval), 8*time.Second)
	if err != nil && isQmiNoEffect(err) {
		return nil
	}
	return err
}

func setQmiNrCellLockARFCN(nas *qmiClient, arfcn uint32, scsKhz uint32) error {
	scsEnum, ok := scsKhzToEnum(scsKhz)
	if !ok {
		return fmt.Errorf("NR SCS 须为 15/30/60/120/240 kHz")
	}
	aval := make([]byte, 9)
	aval[0] = 1
	binary.LittleEndian.PutUint32(aval[1:5], arfcn)
	binary.LittleEndian.PutUint32(aval[5:9], scsEnum)

	var tbuf [4]byte
	binary.LittleEndian.PutUint32(tbuf[:], nasNrCellTypeARFCN)
	_, err := nas.call((&qmiMessage{ID: nasMsgSetNrCellLock}).with(0x01, tbuf[:]).with(0x11, aval), 8*time.Second)
	if err != nil && isQmiNoEffect(err) {
		return nil
	}
	return err
}

func clearQmiNrCellLock(nas *qmiClient) error {
	var tbuf [4]byte
	binary.LittleEndian.PutUint32(tbuf[:], nasNrCellTypeNone)
	_, err := nas.call((&qmiMessage{ID: nasMsgSetNrCellLock}).with(0x01, tbuf[:]), 8*time.Second)
	if err != nil && (isQmiNoEffect(err) || isQmiInfoUnavail(err)) {
		return nil
	}
	return err
}
