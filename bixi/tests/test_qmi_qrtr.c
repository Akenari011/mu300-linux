#define _DEFAULT_SOURCE

#include "driver/apdu/qmi_qrtr.h"

#include <assert.h>
#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/qrtr.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#ifndef AF_QIPCRTR
#define AF_QIPCRTR 42
#endif

#define QMI_SERVICE_NAS              3u
#define QMI_SERVICE_UIM              11u
#define QMI_UIM_SEND_APDU            0x003Bu
#define QMI_UIM_LOGICAL_CHANNEL      0x003Fu
#define QMI_UIM_OPEN_LOGICAL_CHANNEL 0x0042u

#define MOCK_FD_BASE  1000
#define MOCK_FD_MAX   64
#define MOCK_Q_CAP    32
#define MOCK_PKT_MAX  4096

/* Real libc symbols supplied by -Wl,--wrap=... */
int __real_socket(int domain, int type, int protocol);
int __real_getsockname(int sockfd, struct sockaddr *addr, socklen_t *addrlen);
int __real_setsockopt(int sockfd, int level, int optname, const void *optval, socklen_t optlen);
ssize_t __real_sendto(int sockfd, const void *buf, size_t len, int flags,
                      const struct sockaddr *dest_addr, socklen_t addrlen);
ssize_t __real_recvfrom(int sockfd, void *buf, size_t len, int flags,
                        struct sockaddr *src_addr, socklen_t *addrlen);
int __real_poll(struct pollfd *fds, nfds_t nfds, int timeout);
int __real_close(int fd);

struct mock_pkt {
    uint8_t data[MOCK_PKT_MAX];
    size_t len;
    struct sockaddr_qrtr from;
};

struct mock_sock {
    bool open;
    bool used;
    bool sent_lookup;
    bool sent_qmi;
    uint32_t local_port;
    struct mock_pkt q[MOCK_Q_CAP];
    size_t q_head;
    size_t q_count;
};

struct reg_svc {
    uint32_t service;
    uint32_t instance;
    uint32_t node;
    uint32_t port;
};

typedef void (*qmi_handler_fn)(int fd, const struct sockaddr_qrtr *dest,
                               uint16_t txn, uint16_t msg_id,
                               const uint8_t *tlvs, size_t tlv_len);

static struct {
    struct mock_sock socks[MOCK_FD_MAX];
    int open_qrtr_fds;
    int total_qrtr_sockets;
    int lookup_sockets_opened;
    int close_channel_calls;
    uint8_t last_closed_slot;
    uint8_t last_closed_ch;
    struct sockaddr_qrtr last_qmi_dest;
    struct reg_svc registry[32];
    size_t reg_count;
    qmi_handler_fn qmi_handler;
} g_mock;

static uint16_t rd_le16(const uint8_t *p)
{
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}

static void wr_le16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xffu);
    p[1] = (uint8_t)(v >> 8);
}

static void mock_reset(void)
{
    memset(&g_mock, 0, sizeof(g_mock));
}

static void mock_reg_add(uint32_t service, uint32_t instance, uint32_t node, uint32_t port)
{
    assert(g_mock.reg_count < 32);
    g_mock.registry[g_mock.reg_count].service = service;
    g_mock.registry[g_mock.reg_count].instance = instance;
    g_mock.registry[g_mock.reg_count].node = node;
    g_mock.registry[g_mock.reg_count].port = port;
    g_mock.reg_count++;
}

static struct mock_sock *mock_get_sock(int fd)
{
    if (fd < MOCK_FD_BASE || fd >= MOCK_FD_BASE + MOCK_FD_MAX)
        return NULL;
    struct mock_sock *s = &g_mock.socks[fd - MOCK_FD_BASE];
    return s->open ? s : NULL;
}

static void mock_push_pkt(int fd, const struct sockaddr_qrtr *from, const void *data, size_t len)
{
    struct mock_sock *s = mock_get_sock(fd);
    assert(s != NULL);
    assert(s->q_count < MOCK_Q_CAP);
    assert(len <= MOCK_PKT_MAX);
    size_t idx = (s->q_head + s->q_count) % MOCK_Q_CAP;
    memcpy(s->q[idx].data, data, len);
    s->q[idx].len = len;
    s->q[idx].from = *from;
    s->q_count++;
}

static void mock_push_qmi_msg(int fd, const struct sockaddr_qrtr *from,
                              uint8_t ctl_flags, uint16_t txn, uint16_t msg_id,
                              const uint8_t *tlvs, size_t tlv_len)
{
    uint8_t pkt[MOCK_PKT_MAX];
    assert(7 + tlv_len <= sizeof(pkt));
    pkt[0] = ctl_flags;
    wr_le16(pkt + 1, txn);
    wr_le16(pkt + 3, msg_id);
    wr_le16(pkt + 5, (uint16_t)tlv_len);
    if (tlv_len > 0)
        memcpy(pkt + 7, tlvs, tlv_len);
    mock_push_pkt(fd, from, pkt, 7 + tlv_len);
}

int __wrap_socket(int domain, int type, int protocol)
{
    if (domain != AF_QIPCRTR)
        return __real_socket(domain, type, protocol);
    for (int i = 0; i < MOCK_FD_MAX; i++) {
        if (!g_mock.socks[i].open && !g_mock.socks[i].used) {
            memset(&g_mock.socks[i], 0, sizeof(g_mock.socks[i]));
            g_mock.socks[i].open = true;
            g_mock.socks[i].used = true;
            g_mock.socks[i].local_port = (uint32_t)(10000 + i);
            g_mock.open_qrtr_fds++;
            g_mock.total_qrtr_sockets++;
            return MOCK_FD_BASE + i;
        }
    }
    errno = EMFILE;
    return -1;
}

int __wrap_getsockname(int sockfd, struct sockaddr *addr, socklen_t *addrlen)
{
    struct mock_sock *s = mock_get_sock(sockfd);
    if (!s)
        return __real_getsockname(sockfd, addr, addrlen);
    struct sockaddr_qrtr sq;
    memset(&sq, 0, sizeof(sq));
    sq.sq_family = AF_QIPCRTR;
    sq.sq_node = 1u;
    sq.sq_port = s->local_port;
    size_t copy_len = sizeof(sq);
    if (*addrlen < copy_len)
        copy_len = *addrlen;
    memcpy(addr, &sq, copy_len);
    *addrlen = sizeof(sq);
    return 0;
}

int __wrap_setsockopt(int sockfd, int level, int optname, const void *optval, socklen_t optlen)
{
    if (mock_get_sock(sockfd))
        return 0;
    return __real_setsockopt(sockfd, level, optname, optval, optlen);
}

ssize_t __wrap_sendto(int sockfd, const void *buf, size_t len, int flags,
                      const struct sockaddr *dest_addr, socklen_t addrlen)
{
    struct mock_sock *s = mock_get_sock(sockfd);
    if (!s)
        return __real_sendto(sockfd, buf, len, flags, dest_addr, addrlen);
    assert(dest_addr != NULL && addrlen >= sizeof(struct sockaddr_qrtr));
    const struct sockaddr_qrtr *dest = (const struct sockaddr_qrtr *)dest_addr;
    assert(dest->sq_family == AF_QIPCRTR);

    if (dest->sq_port == QRTR_PORT_CTRL) {
        assert(len == sizeof(struct qrtr_ctrl_pkt));
        const struct qrtr_ctrl_pkt *req = (const struct qrtr_ctrl_pkt *)buf;
        uint32_t cmd = le32toh(req->cmd);
        assert(cmd == QRTR_TYPE_NEW_LOOKUP);
        if (!s->sent_lookup) {
            s->sent_lookup = true;
            g_mock.lookup_sockets_opened++;
        }
        uint32_t want_svc = le32toh(req->server.service);
        struct sockaddr_qrtr ctrl_from = {
            .sq_family = AF_QIPCRTR,
            .sq_node = 1u,
            .sq_port = QRTR_PORT_CTRL,
        };
        for (size_t i = 0; i < g_mock.reg_count; i++) {
            if (g_mock.registry[i].service == want_svc) {
                struct qrtr_ctrl_pkt rep;
                memset(&rep, 0, sizeof(rep));
                rep.cmd = htole32(QRTR_TYPE_NEW_SERVER);
                rep.server.service = htole32(g_mock.registry[i].service);
                rep.server.instance = htole32(g_mock.registry[i].instance);
                rep.server.node = htole32(g_mock.registry[i].node);
                rep.server.port = htole32(g_mock.registry[i].port);
                mock_push_pkt(sockfd, &ctrl_from, &rep, sizeof(rep));
            }
        }
        /* End-of-lookup all-zero sentinel matching real Linux qrtr-ns */
        struct qrtr_ctrl_pkt sentinel;
        memset(&sentinel, 0, sizeof(sentinel));
        sentinel.cmd = htole32(QRTR_TYPE_NEW_SERVER);
        mock_push_pkt(sockfd, &ctrl_from, &sentinel, sizeof(sentinel));
        return (ssize_t)len;
    }

    /* QMI data message */
    assert(!s->sent_lookup); /* Data socket must never have issued NEW_LOOKUP */
    s->sent_qmi = true;
    g_mock.last_qmi_dest = *dest;
    assert(len >= 7);
    const uint8_t *p = (const uint8_t *)buf;
    assert(p[0] == 0x00);
    uint16_t txn = rd_le16(p + 1);
    uint16_t msg_id = rd_le16(p + 3);
    uint16_t plen = rd_le16(p + 5);
    assert(txn != 0);
    assert(7u + (size_t)plen == len);

    if (msg_id == QMI_UIM_LOGICAL_CHANNEL) {
        g_mock.close_channel_calls++;
        assert(plen == 8);
        assert(p[7] == 0x01 && rd_le16(p + 8) == 1);
        g_mock.last_closed_slot = p[10];
        assert(p[11] == 0x11 && rd_le16(p + 12) == 1);
        g_mock.last_closed_ch = p[14];
        uint8_t ok_tlv[7] = { 0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00 };
        mock_push_qmi_msg(sockfd, dest, 0x02, txn, msg_id, ok_tlv, sizeof(ok_tlv));
        return (ssize_t)len;
    }

    if (g_mock.qmi_handler)
        g_mock.qmi_handler(sockfd, dest, txn, msg_id, p + 7, plen);
    return (ssize_t)len;
}

int __wrap_poll(struct pollfd *fds, nfds_t nfds, int timeout)
{
    if (nfds == 1 && mock_get_sock(fds[0].fd)) {
        struct mock_sock *s = mock_get_sock(fds[0].fd);
        if (s->q_count > 0) {
            fds[0].revents = POLLIN;
            return 1;
        }
        fds[0].revents = 0;
        return 0;
    }
    return __real_poll(fds, nfds, timeout);
}

ssize_t __wrap_recvfrom(int sockfd, void *buf, size_t len, int flags,
                        struct sockaddr *src_addr, socklen_t *addrlen)
{
    struct mock_sock *s = mock_get_sock(sockfd);
    if (!s)
        return __real_recvfrom(sockfd, buf, len, flags, src_addr, addrlen);
    if (s->q_count == 0) {
        errno = EAGAIN;
        return -1;
    }
    struct mock_pkt *pkt = &s->q[s->q_head];
    size_t copy_len = pkt->len < len ? pkt->len : len;
    memcpy(buf, pkt->data, copy_len);
    if (src_addr && addrlen) {
        size_t alen = sizeof(pkt->from);
        if (*addrlen < alen)
            alen = *addrlen;
        memcpy(src_addr, &pkt->from, alen);
        *addrlen = sizeof(pkt->from);
    }
    s->q_head = (s->q_head + 1) % MOCK_Q_CAP;
    s->q_count--;
    return (ssize_t)copy_len;
}

int __wrap_close(int fd)
{
    struct mock_sock *s = mock_get_sock(fd);
    if (!s)
        return __real_close(fd);
    s->open = false;
    g_mock.open_qrtr_fds--;
    assert(g_mock.open_qrtr_fds >= 0);
    return 0;
}

/* Helper to capture stderr emitted by bixi-lpac-qmi-qrtr.c */
struct stderr_cap {
    int saved_fd;
    int pipe_r;
};

static void stderr_cap_begin(struct stderr_cap *cap)
{
    int pfd[2];
    assert(pipe(pfd) == 0);
    fflush(stderr);
    cap->saved_fd = dup(STDERR_FILENO);
    assert(cap->saved_fd >= 0);
    assert(dup2(pfd[1], STDERR_FILENO) >= 0);
    __real_close(pfd[1]);
    cap->pipe_r = pfd[0];
}

static void stderr_cap_end(struct stderr_cap *cap, char *out, size_t cap_sz)
{
    fflush(stderr);
    assert(dup2(cap->saved_fd, STDERR_FILENO) >= 0);
    __real_close(cap->saved_fd);
    size_t off = 0;
    while (off + 1 < cap_sz) {
        ssize_t r = read(cap->pipe_r, out + off, cap_sz - 1 - off);
        if (r <= 0)
            break;
        off += (size_t)r;
    }
    out[off] = 0;
    __real_close(cap->pipe_r);
}

static const uint8_t TEST_AID[16] = {
    0xA0, 0x00, 0x00, 0x05, 0x59, 0x10, 0x10, 0xFF,
    0xFF, 0xFF, 0xFF, 0x89, 0x00, 0x00, 0x01, 0x00
};

/* --- T1: Multi-node NAS + UIM independent lookup sockets, zero fd leak --- */
static void test_t1_nas_uim_discovery(void)
{
    mock_reset();
    setenv("LPAC_APDU_QMI_UIM_SLOT", "1", 1);
    mock_reg_add(QMI_SERVICE_NAS, 0, 3u, 0x0100u);
    mock_reg_add(QMI_SERVICE_UIM, 0, 2u, 0x0200u);
    mock_reg_add(QMI_SERVICE_UIM, 1, 3u, 0x0300u);
    mock_reg_add(QMI_SERVICE_UIM, 0, 3u, 0x0301u);

    struct euicc_apdu_interface iface;
    struct euicc_ctx ctx = { .apdu = { .interface = &iface } };
    assert(driver_apdu_qmi_qrtr.init(&iface) == 0);
    assert(iface.connect(&ctx) == 0);
    /* 2 lookup sockets opened & closed + 1 clean data socket open */
    assert(g_mock.lookup_sockets_opened == 2);
    assert(g_mock.total_qrtr_sockets == 3);
    assert(g_mock.open_qrtr_fds == 1);

    /* Send close to confirm target dest is NAS node=3, smallest instance port=0x0301 */
    iface.logic_channel_close(&ctx, 1);
    assert(g_mock.last_qmi_dest.sq_node == 3u);
    assert(g_mock.last_qmi_dest.sq_port == 0x0301u);

    iface.disconnect(&ctx);
    assert(g_mock.open_qrtr_fds == 0);
    driver_apdu_qmi_qrtr.fini(&iface);
    assert(g_mock.open_qrtr_fds == 0);
}

/* --- T2: Fallback discovery when NAS is absent --- */
static void test_t2_no_nas_fallback(void)
{
    mock_reset();
    setenv("LPAC_APDU_QMI_UIM_SLOT", "1", 1);
    mock_reg_add(QMI_SERVICE_UIM, 0, 5u, 0x0500u);

    struct euicc_apdu_interface iface;
    struct euicc_ctx ctx = { .apdu = { .interface = &iface } };
    assert(driver_apdu_qmi_qrtr.init(&iface) == 0);
    assert(iface.connect(&ctx) == 0);
    assert(g_mock.lookup_sockets_opened == 2);
    assert(g_mock.open_qrtr_fds == 1);

    iface.logic_channel_close(&ctx, 1);
    assert(g_mock.last_qmi_dest.sq_node == 5u);
    assert(g_mock.last_qmi_dest.sq_port == 0x0500u);

    iface.disconnect(&ctx);
    driver_apdu_qmi_qrtr.fini(&iface);
    assert(g_mock.open_qrtr_fds == 0);
}

/* --- T3: Missing UIM emits [ERR:QRTR_UNAVAILABLE] and leaks 0 fds --- */
static void test_t3_uim_missing(void)
{
    mock_reset();
    setenv("LPAC_APDU_QMI_UIM_SLOT", "1", 1);
    mock_reg_add(QMI_SERVICE_NAS, 0, 3u, 0x0100u);

    struct euicc_apdu_interface iface;
    struct euicc_ctx ctx = { .apdu = { .interface = &iface } };
    assert(driver_apdu_qmi_qrtr.init(&iface) == 0);

    struct stderr_cap cap;
    char errbuf[2048];
    stderr_cap_begin(&cap);
    int rc = iface.connect(&ctx);
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));

    assert(rc == -1);
    assert(strstr(errbuf, "[ERR:QRTR_UNAVAILABLE]") != NULL);
    assert(g_mock.open_qrtr_fds == 0);

    driver_apdu_qmi_qrtr.fini(&iface);
    assert(g_mock.open_qrtr_fds == 0);
}

/* --- T4: OPEN_LOGICAL_CHANNEL (0x0042) scenarios --- */
static int g_t4_mode = 0;

static void t4_qmi_handler(int fd, const struct sockaddr_qrtr *dest,
                           uint16_t txn, uint16_t msg_id,
                           const uint8_t *tlvs, size_t tlv_len)
{
    assert(msg_id == QMI_UIM_OPEN_LOGICAL_CHANNEL);
    /* Verify TLV 0x01 Slot=2 and TLV 0x10 AID */
    assert(tlv_len == 4u + 3u + 1u + sizeof(TEST_AID));
    assert(tlvs[0] == 0x01 && rd_le16(tlvs + 1) == 1 && tlvs[3] == 2u);
    assert(tlvs[4] == 0x10 && rd_le16(tlvs + 5) == 1u + sizeof(TEST_AID));
    assert(tlvs[7] == sizeof(TEST_AID));
    assert(memcmp(tlvs + 8, TEST_AID, sizeof(TEST_AID)) == 0);

    if (g_t4_mode == 1) {
        /* 4a: Indication + wrong txn_id noise before valid ch=2 + SW=9000 */
        uint8_t ind_tlv[4] = { 0x10, 0x01, 0x00, 0x01 };
        mock_push_qmi_msg(fd, dest, 0x04, txn, msg_id, ind_tlv, sizeof(ind_tlv));
        uint8_t wrong_tlv[7] = { 0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00 };
        mock_push_qmi_msg(fd, dest, 0x02, (uint16_t)(txn + 7), msg_id, wrong_tlv, sizeof(wrong_tlv));
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x01, 0x00, 0x02,
            0x11, 0x02, 0x00, 0x90, 0x00
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t4_mode == 2) {
        /* 4b: Channel 4 out of range 1..3 */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x01, 0x00, 0x04
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t4_mode == 3) {
        /* 4c: QMI Failure 0x0003 + TLV 0x11 SW=6A82 */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x01, 0x00, 0x03, 0x00,
            0x11, 0x02, 0x00, 0x6A, 0x82
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t4_mode == 4) {
        /* 4d: QMI Failure 0x0034 (DeviceNotReady -> NO_SIM) */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x01, 0x00, 0x34, 0x00
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t4_mode == 5) {
        /* 4e: Missing mandatory Result TLV 0x02 */
        uint8_t resp[] = {
            0x10, 0x01, 0x00, 0x01
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t4_mode == 6) {
        /* 4f: QMI Success but Card Result TLV 0x11 SW=6A82 -> must close ch=1 & fail */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x01, 0x00, 0x01,
            0x11, 0x02, 0x00, 0x6A, 0x82
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    }
}

static void test_t4_open_logical_channel(void)
{
    mock_reset();
    setenv("LPAC_APDU_QMI_UIM_SLOT", "2", 1);
    mock_reg_add(QMI_SERVICE_NAS, 0, 3u, 0x0100u);
    mock_reg_add(QMI_SERVICE_UIM, 0, 3u, 0x0300u);
    g_mock.qmi_handler = t4_qmi_handler;

    struct euicc_apdu_interface iface;
    struct euicc_ctx ctx = { .apdu = { .interface = &iface } };
    assert(driver_apdu_qmi_qrtr.init(&iface) == 0);
    assert(iface.connect(&ctx) == 0);

    struct stderr_cap cap;
    char errbuf[2048];

    /* 4a: valid ch=2 after noise */
    g_t4_mode = 1;
    assert(iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID)) == 2);
    iface.logic_channel_close(&ctx, 2);
    assert(g_mock.close_channel_calls == 1 && g_mock.last_closed_slot == 2 && g_mock.last_closed_ch == 2);

    /* 4b: ch=4 rejected and auto-closed */
    g_t4_mode = 2;
    stderr_cap_begin(&cap);
    int ch = iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(ch == -1);
    assert(strstr(errbuf, "[ERR:CHANNEL_RANGE]") != NULL);
    assert(g_mock.close_channel_calls == 2 && g_mock.last_closed_ch == 4);

    /* 4c: QMI failure + SW=6A82 -> AID_NOT_FOUND */
    g_t4_mode = 3;
    stderr_cap_begin(&cap);
    ch = iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(ch == -1);
    assert(strstr(errbuf, "[ERR:AID_NOT_FOUND]") != NULL);
    assert(strstr(errbuf, "sw=6a82") != NULL);

    /* 4d: QMI failure 0x0034 -> NO_SIM */
    g_t4_mode = 4;
    stderr_cap_begin(&cap);
    ch = iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(ch == -1);
    assert(strstr(errbuf, "[ERR:NO_SIM]") != NULL);

    /* 4e: missing TLV 0x02 -> rejected */
    g_t4_mode = 5;
    stderr_cap_begin(&cap);
    ch = iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(ch == -1);
    assert(strstr(errbuf, "missing Result TLV 0x02") != NULL);

    /* 4f: QMI success + Card SW=6A82 -> auto-closed & AID_NOT_FOUND */
    g_t4_mode = 6;
    stderr_cap_begin(&cap);
    ch = iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(ch == -1);
    assert(strstr(errbuf, "[ERR:AID_NOT_FOUND]") != NULL);
    assert(strstr(errbuf, "sw=6a82") != NULL);
    assert(g_mock.close_channel_calls == 3 && g_mock.last_closed_ch == 1);

    iface.disconnect(&ctx);
    driver_apdu_qmi_qrtr.fini(&iface);
    assert(g_mock.open_qrtr_fds == 0);
}

/* --- T5: SEND_APDU (0x003B) byte-exact TLV, 61xx passthrough, malformed defense --- */
static int g_t5_mode = 0;
static const uint8_t TEST_APDU_TX[5] = { 0x81, 0xE2, 0x91, 0x00, 0x06 };

static void t5_qmi_handler(int fd, const struct sockaddr_qrtr *dest,
                           uint16_t txn, uint16_t msg_id,
                           const uint8_t *tlvs, size_t tlv_len)
{
    if (msg_id == QMI_UIM_OPEN_LOGICAL_CHANNEL) {
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x01, 0x00, 0x01,
            0x11, 0x02, 0x00, 0x90, 0x00
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
        return;
    }
    assert(msg_id == QMI_UIM_SEND_APDU);
    /* Verify TLV 0x01 Slot=1, TLV 0x02 (len_le + APDU), TLV 0x10 Channel=1 */
    assert(tlv_len == 4u + 3u + 2u + sizeof(TEST_APDU_TX) + 4u);
    assert(tlvs[0] == 0x01 && rd_le16(tlvs + 1) == 1 && tlvs[3] == 1u);
    assert(tlvs[4] == 0x02 && rd_le16(tlvs + 5) == 2u + sizeof(TEST_APDU_TX));
    assert(rd_le16(tlvs + 7) == sizeof(TEST_APDU_TX));
    assert(memcmp(tlvs + 9, TEST_APDU_TX, sizeof(TEST_APDU_TX)) == 0);
    size_t ch_off = 9u + sizeof(TEST_APDU_TX);
    assert(tlvs[ch_off] == 0x10 && rd_le16(tlvs + ch_off + 1) == 1 && tlvs[ch_off + 3] == 1u);

    if (g_t5_mode == 1) {
        /* 5a: 3 bytes payload + SW 61 10 (must pass through verbatim) */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x07, 0x00, 0x05, 0x00, 0xDE, 0xAD, 0xBE, 0x61, 0x10
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t5_mode == 2) {
        /* 5b: alen = 1 (< 2 bytes SW) -> must reject without allocating *rx_out */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x03, 0x00, 0x01, 0x00, 0x90
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    } else if (g_t5_mode == 3) {
        /* 5c: alen = 10 > tlv_len - 2 -> must reject */
        uint8_t resp[] = {
            0x02, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x10, 0x04, 0x00, 0x0A, 0x00, 0x90, 0x00
        };
        mock_push_qmi_msg(fd, dest, 0x02, txn, msg_id, resp, sizeof(resp));
    }
}

static void test_t5_send_apdu_and_t6_idempotent_close(void)
{
    mock_reset();
    setenv("LPAC_APDU_QMI_UIM_SLOT", "1", 1);
    mock_reg_add(QMI_SERVICE_NAS, 0, 3u, 0x0100u);
    mock_reg_add(QMI_SERVICE_UIM, 0, 3u, 0x0300u);
    g_mock.qmi_handler = t5_qmi_handler;

    struct euicc_apdu_interface iface;
    struct euicc_ctx ctx = { .apdu = { .interface = &iface } };
    assert(driver_apdu_qmi_qrtr.init(&iface) == 0);
    assert(iface.connect(&ctx) == 0);
    assert(iface.logic_channel_open(&ctx, TEST_AID, sizeof(TEST_AID)) == 1);

    /* 5a: 61xx passthrough */
    g_t5_mode = 1;
    uint8_t *rx = NULL;
    uint32_t rx_len = 0;
    assert(iface.transmit(&ctx, &rx, &rx_len, TEST_APDU_TX, sizeof(TEST_APDU_TX)) == 0);
    assert(rx != NULL && rx_len == 5u);
    const uint8_t expected[5] = { 0xDE, 0xAD, 0xBE, 0x61, 0x10 };
    assert(memcmp(rx, expected, 5u) == 0);
    free(rx);

    /* 5b: alen < 2 rejected */
    struct stderr_cap cap;
    char errbuf[2048];
    g_t5_mode = 2;
    rx = (uint8_t *)0x1;
    rx_len = 99;
    stderr_cap_begin(&cap);
    int rc = iface.transmit(&ctx, &rx, &rx_len, TEST_APDU_TX, sizeof(TEST_APDU_TX));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(rc == -1 && rx == NULL && rx_len == 0);
    assert(strstr(errbuf, "[ERR:APDU_IO]") != NULL);
    assert(strstr(errbuf, "too short") != NULL);

    /* 5c: alen > tlv_len - 2 rejected */
    g_t5_mode = 3;
    stderr_cap_begin(&cap);
    rc = iface.transmit(&ctx, &rx, &rx_len, TEST_APDU_TX, sizeof(TEST_APDU_TX));
    stderr_cap_end(&cap, errbuf, sizeof(errbuf));
    assert(rc == -1 && rx == NULL && rx_len == 0);
    assert(strstr(errbuf, "[ERR:APDU_IO]") != NULL);

    /* T6: close -> disconnect -> fini idempotency & zero leaks */
    assert(g_mock.close_channel_calls == 0);
    iface.logic_channel_close(&ctx, 1);
    assert(g_mock.close_channel_calls == 1);
    assert(g_mock.last_closed_slot == 1 && g_mock.last_closed_ch == 1);
    iface.disconnect(&ctx);
    assert(g_mock.close_channel_calls == 1);
    assert(g_mock.open_qrtr_fds == 0);
    driver_apdu_qmi_qrtr.fini(&iface);
    assert(g_mock.close_channel_calls == 1);
    assert(g_mock.open_qrtr_fds == 0);
}

int main(void)
{
    test_t1_nas_uim_discovery();
    test_t2_no_nas_fallback();
    test_t3_uim_missing();
    test_t4_open_logical_channel();
    test_t5_send_apdu_and_t6_idempotent_close();
    printf("ALL 6 QMI QRTR PROTOCOL TESTS (T1-T6) PASSED!\n");
    return 0;
}
