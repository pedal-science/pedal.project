#include "protocol.h"

#include <assert.h>
#include <string.h>

static uint8_t last[PROTO_MAX_PAYLOAD + 6u];

static void capture(const uint8_t *frame, size_t len) {
    assert(len <= sizeof(last));
    memcpy(last, frame, len);
}

static void receive(uint8_t type, const uint8_t *payload, uint8_t size) {
    uint8_t wire[PROTO_MAX_PAYLOAD + 6u] = {PROTO_SYNC0, PROTO_SYNC1, type, size};
    memcpy(wire + 4, payload, size);
    uint16_t crc = 0xffffu;
    for (unsigned i = 2; i < (unsigned)size + 4u; ++i) {
        crc ^= (uint16_t)wire[i] << 8;
        for (unsigned bit = 0; bit < 8; ++bit) {
            crc = (uint16_t)((crc << 1) ^ ((crc & 0x8000u) ? 0x1021u : 0u));
        }
    }
    wire[size + 4u] = (uint8_t)crc;
    wire[size + 5u] = (uint8_t)(crc >> 8);
    for (unsigned i = 0; i < (unsigned)size + 6u; ++i) {
        proto_on_byte(wire[i]);
    }
}

static void welcome(uint8_t nonce) {
    const uint8_t payload[13] = {2, 1, 250, 0, 0, nonce};
    receive(PROTO_MSG_WELCOME, payload, sizeof(payload));
    assert(proto_session_up());
}

int main(void) {
    proto_init(capture, 0, "host-test");
    proto_tick(0);
    assert(last[2] == PROTO_MSG_HELLO);
    welcome(1);
    assert(proto_send_event(PROTO_EV_CC, 81, 127, PROTO_SRC_MIDI));
    assert(last[2] == PROTO_MSG_EVENT && last[3] == 19 && last[15] == 1);
    const uint8_t seq = last[4];
    assert(proto_send_event(PROTO_EV_CC, 81, 0, PROTO_SRC_MIDI));
    proto_tick(80);
    receive(PROTO_MSG_ACK, &seq, 1);
    assert(last[2] == PROTO_MSG_EVENT && last[8] == 0 && last[15] == 1);
    assert(last[9] == 255 && last[10] == 255);
    assert(last[11] == 0x80 && last[12] == 0x38 && last[13] == 1 && last[14] == 0); // 80000 µs

    assert(proto_send_event(PROTO_EV_CC, 81, 127, PROTO_SRC_MIDI));
    welcome(2); // a new owner invalidates queued and unacknowledged edges
    const uint8_t old_release = last[4];
    receive(PROTO_MSG_ACK, &old_release, 1);
    proto_tick(100);
    assert(proto_events_lost() == 2);
    assert(proto_send_event(PROTO_EV_CC, 81, 127, PROTO_SRC_MIDI));
    assert(last[2] == PROTO_MSG_EVENT && last[15] == 2 && last[8] == 127);

    for (unsigned i = 0; i < 16; ++i) {
        assert(proto_send_event(PROTO_EV_CC, 81, 127, PROTO_SRC_MIDI));
    }
    assert(!proto_send_event(PROTO_EV_CC, 81, 0, PROTO_SRC_MIDI));
    assert(!proto_session_up() && last[2] == PROTO_MSG_HELLO);

    welcome(3);
    assert(proto_send_event(PROTO_EV_CC, 81, 0, PROTO_SRC_MIDI));
    for (uint32_t time = 120; time <= 220; time += 20) {
        proto_tick(time);
    }
    assert(!proto_session_up() && last[2] == PROTO_MSG_HELLO);
    return 0;
}
