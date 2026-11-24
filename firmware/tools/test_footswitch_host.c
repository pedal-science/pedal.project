#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "pico/stdlib.h"
#include "footswitch.h"
#include "protocol.h"

// Simulated Pico hardware state.
static bool sim_gpio_in[32];
static bool sim_gpio_out[32];
static bool sim_gpio_is_out[32];
static bool sim_gpio_pullup[32];
static uint64_t sim_now_us = 0;

void gpio_init(unsigned gpio) {
    assert(gpio < 32);
    sim_gpio_is_out[gpio] = false;
    sim_gpio_out[gpio] = false;
}
void gpio_set_dir(unsigned gpio, bool out) {
    assert(gpio < 32);
    sim_gpio_is_out[gpio] = out;
}
void gpio_pull_up(unsigned gpio) {
    assert(gpio < 32);
    sim_gpio_pullup[gpio] = true;
}
bool gpio_get(unsigned gpio) {
    assert(gpio < 32);
    return sim_gpio_in[gpio];
}
void gpio_put(unsigned gpio, bool value) {
    assert(gpio < 32);
    assert(sim_gpio_is_out[gpio]);
    sim_gpio_out[gpio] = value;
}
void sleep_ms(uint32_t ms) {
    sim_now_us += (uint64_t)ms * 1000ull;
}
uint64_t time_us_64(void) {
    return sim_now_us;
}

// Captured UART frames sent by protocol.c.
struct captured_frame {
    uint8_t type;
    uint8_t len;
    uint8_t payload[PROTO_MAX_PAYLOAD];
};
static struct captured_frame tx_frames[32];
static size_t tx_count = 0;

static uint16_t host_crc16(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int bit = 0; bit < 8; bit++) {
            crc = (crc & 0x8000u) ? (uint16_t)((crc << 1) ^ 0x1021u) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

static void mock_send(const uint8_t *data, size_t len) {
    assert(len >= 6);
    assert(data[0] == PROTO_SYNC0 && data[1] == PROTO_SYNC1);
    uint8_t plen = data[3];
    assert(len == (size_t)plen + 6u);
    uint16_t crc = host_crc16(&data[2], (size_t)plen + 2u);
    assert(data[4 + plen] == (uint8_t)(crc & 0xFFu));
    assert(data[5 + plen] == (uint8_t)(crc >> 8));
    assert(tx_count < 32);
    tx_frames[tx_count].type = data[2];
    tx_frames[tx_count].len = plen;
    if (plen > 0) {
        memcpy(tx_frames[tx_count].payload, &data[4], plen);
    }
    tx_count++;
}

static void feed_frame_to_pico(uint8_t type, const uint8_t *payload, uint8_t len) {
    uint8_t buf[4 + PROTO_MAX_PAYLOAD + 2];
    buf[0] = PROTO_SYNC0;
    buf[1] = PROTO_SYNC1;
    buf[2] = type;
    buf[3] = len;
    if (len > 0) {
        memcpy(&buf[4], payload, len);
    }
    uint16_t crc = host_crc16(&buf[2], (size_t)len + 2u);
    buf[4 + len] = (uint8_t)(crc & 0xFFu);
    buf[5 + len] = (uint8_t)(crc >> 8);
    for (size_t i = 0; i < (size_t)len + 6u; i++) {
        proto_on_byte(buf[i]);
    }
}

static void ack_last_event(void) {
    assert(tx_count > 0);
    const struct captured_frame *f = &tx_frames[tx_count - 1];
    assert(f->type == PROTO_MSG_EVENT);
    uint8_t seq = f->payload[0];
    feed_frame_to_pico(PROTO_MSG_ACK, &seq, 1);
}

static void on_cfg_cb(uint8_t subcmd, const uint8_t *data, size_t len) {
    if (subcmd == PROTO_CFG_SLATE_PULSE) {
        uint32_t dur = (len >= 1 && data[0] > 0) ? data[0] : SYNC_LED_SLATE_MS;
        sync_led_pulse(dur);
    }
}

int main(void) {
    memset(sim_gpio_in, 0, sizeof(sim_gpio_in));
    sim_now_us = 100000ull;

    sync_led_init();
    footswitch_init();
    assert(!sync_led_on());
    assert(!sim_gpio_out[SYNC_LED_PIN]);

    proto_init(mock_send, (uint16_t)(FOOTSWITCH_COUNT << 4), "test-fw");
    proto_set_cfg_handler(on_cfg_cb);
    proto_tick((uint32_t)(sim_now_us / 1000ull));

    // Bring session up via WELCOME(2.0, heartbeat=250ms).
    const uint8_t welcome[4] = {2, 0, 0xFA, 0x00};
    feed_frame_to_pico(PROTO_MSG_WELCOME, welcome, sizeof(welcome));
    assert(proto_session_up());
    tx_count = 0;

    // 1) FS2 (middle, GP10, index 1, cc 81): press with 2 ms bounce, then settle for 10 ms.
    // Raw rising edge at t0 should light Sync LED immediately (<10 us) before debounce completes!
    uint64_t t0 = sim_now_us;
    sim_gpio_in[10] = true;
    footswitch_poll_us(sim_now_us);
    assert(sync_led_on());
    assert(sim_gpio_out[SYNC_LED_PIN]);
    assert(tx_count == 0); // not debounced yet

    // Contact bounces low at +1 ms, then back high at +2 ms.
    sim_now_us = t0 + 1000ull;
    sim_gpio_in[10] = false;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 0);

    sim_now_us = t0 + 2000ull;
    sim_gpio_in[10] = true;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 0);

    // At +11 ms (9 ms after last bounce), still waiting for 10 ms steady contact.
    sim_now_us = t0 + 11000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 0);

    // At +12 ms (10 ms steady after +2 ms bounce), debounced press fires immediately!
    sim_now_us = t0 + 12000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 1);
    assert(tx_frames[0].type == PROTO_MSG_EVENT);
    assert(tx_frames[0].len == 7);
    assert(tx_frames[0].payload[1] == PROTO_SRC_FOOTSWITCH);
    assert(tx_frames[0].payload[2] == PROTO_EV_CC);
    assert(tx_frames[0].payload[3] == 81u);
    assert(tx_frames[0].payload[4] == 127u);
    uint16_t age_us = (uint16_t)(tx_frames[0].payload[5] | ((uint16_t)tx_frames[0].payload[6] << 8));
    assert(age_us == 12000u);
    assert(footswitch_pressed(1));
    ack_last_event();

    // Sync LED stays ON until t0 + 40 ms.
    sim_now_us = t0 + 39000ull;
    sync_led_tick(sim_now_us);
    assert(sync_led_on());
    sim_now_us = t0 + 40000ull;
    sync_led_tick(sim_now_us);
    assert(!sync_led_on());
    assert(!sim_gpio_out[SYNC_LED_PIN]);

    // Release FS2: emits cc 81 = 0 after 10 ms debounce.
    sim_gpio_in[10] = false;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 2);
    assert(tx_frames[1].payload[2] == PROTO_EV_CC);
    assert(tx_frames[1].payload[3] == 81u);
    assert(tx_frames[1].payload[4] == 0u);
    assert(!footswitch_pressed(1));
    ack_last_event();

    // 2) FS3 (left, GP11, index 2, cc 82): also fires immediately on debounced press.
    uint64_t t1 = sim_now_us;
    sim_gpio_in[11] = true;
    footswitch_poll_us(sim_now_us);
    assert(sync_led_on());
    sim_now_us = t1 + 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 3);
    assert(tx_frames[2].payload[3] == 82u);
    assert(tx_frames[2].payload[4] == 127u);
    ack_last_event();
    sim_gpio_in[11] = false;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 4);
    assert(tx_frames[3].payload[3] == 82u);
    assert(tx_frames[3].payload[4] == 0u);
    ack_last_event();

    // Sync LED clears at t1 + 40 ms.
    sim_now_us = t1 + 45000ull;
    sync_led_tick(sim_now_us);
    assert(!sync_led_on());

    // 3) FS1 (BYPASS_SWITCH, GP12, index 0, cc 80): keeps release-vs-hold.
    sim_gpio_in[12] = true;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 4); // press does NOT emit yet for BYPASS_SWITCH!
    // Hold 1000 ms -> emits PROTO_EV_BYPASS_TOGGLE, release sends only cc 80 = 0.
    sim_now_us += 1000000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 5);
    assert(tx_frames[4].payload[2] == PROTO_EV_BYPASS_TOGGLE);
    ack_last_event();
    sim_gpio_in[12] = false;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 6);
    assert(tx_frames[5].payload[2] == PROTO_EV_CC);
    assert(tx_frames[5].payload[3] == 80u);
    assert(tx_frames[5].payload[4] == 0u);
    ack_last_event();

    // Short press on FS1 sends 127 then 0 on release.
    sim_now_us += 50000ull;
    sync_led_tick(sim_now_us);
    sim_gpio_in[12] = true;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    sim_gpio_in[12] = false;
    footswitch_poll_us(sim_now_us);
    sim_now_us += 10000ull;
    footswitch_poll_us(sim_now_us);
    assert(tx_count == 7);
    assert(tx_frames[6].payload[3] == 80u && tx_frames[6].payload[4] == 127u);
    ack_last_event(); // ack 6 -> dispatches queued release 7
    assert(tx_count == 8);
    assert(tx_frames[7].payload[3] == 80u && tx_frames[7].payload[4] == 0u);
    ack_last_event(); // ack 7

    // 4) PROTO_MSG_CFG slate pulse turns Sync LED on for requested duration_ms.
    sim_now_us += 50000ull;
    sync_led_tick(sim_now_us);
    assert(!sync_led_on());
    const uint8_t cfg[2] = {PROTO_CFG_SLATE_PULSE, 25u};
    feed_frame_to_pico(PROTO_MSG_CFG, cfg, sizeof(cfg));
    assert(sync_led_on());
    sim_now_us += 24000ull;
    sync_led_tick(sim_now_us);
    assert(sync_led_on());
    sim_now_us += 1000ull;
    sync_led_tick(sim_now_us);
    assert(!sync_led_on());

    printf("test_footswitch_host: all checks passed\n");
    return 0;
}
