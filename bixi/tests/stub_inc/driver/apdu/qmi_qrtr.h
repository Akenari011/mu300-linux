#pragma once
#include <stdint.h>

#define DRIVER_APDU 1

struct euicc_ctx;

struct euicc_apdu_interface {
    int (*connect)(struct euicc_ctx *ctx);
    void (*disconnect)(struct euicc_ctx *ctx);
    int (*logic_channel_open)(struct euicc_ctx *ctx, const uint8_t *aid, uint8_t aid_len);
    void (*logic_channel_close)(struct euicc_ctx *ctx, uint8_t channel);
    int (*transmit)(struct euicc_ctx *ctx, uint8_t **rx, uint32_t *rx_len, const uint8_t *tx, uint32_t tx_len);
    void *userdata;
};

struct euicc_ctx {
    struct {
        struct euicc_apdu_interface *interface;
    } apdu;
};

struct euicc_driver {
    int type;
    const char *name;
    int (*init)(void *ifstruct);
    int (*main)(int argc, char **argv);
    void (*fini)(void *ifstruct);
};

extern const struct euicc_driver driver_apdu_qmi_qrtr;
