#include "protocol.h"

#include <stdio.h>
#include <string.h>

#include "pico/stdlib.h"

#define LINK_DOWN_MS 1000u
#define HELLO_EVERY_MS 1000u
#define RETRY_EVERY_MS 20u
#define RETRY_MAX 5u
#define NAME_MAX 48u
#define QUEUE_MAX 16u

static proto_send_fn send_bytes;
static proto_cfg_fn cfg_handler;
static uint16_t caps;
static char fw_version[16];

static uint32_t now_ms;
static uint32_t last_rx_ms;
static uint32_t last_tx_ms;
static uint32_t next_hello_ms;
static bool session_up;
static uint64_t input_nonce;
static uint16_t heartbeat_ms = 250;
static uint8_t ping_nonce;

static uint32_t frames_ok;
static uint32_t frames_bad;
static uint32_t events_lost;

static struct {
    bool pending;
    uint8_t seq;
    uint8_t kind;
    uint8_t a;
    uint8_t b;
    uint8_t source;
    uint16_t edge_age_us;
    uint32_t received_ms;
    uint8_t tries;
    uint32_t due_ms;
} ev;
static uint8_t next_seq;

// Behind the one in flight, events wait in order (docs/uart-protocol.md, Reliability): a press
// and its release, or two quick presses, must not refuse each other while an ACK is on its way.
struct queued {
    uint8_t kind;
    uint8_t a;
    uint8_t b;
    uint8_t source;
    uint16_t edge_age_us;
    uint32_t received_ms;
};
static struct queued queue[QUEUE_MAX];
static unsigned queue_head;
static unsigned queue_len;

static uint8_t state_flags;
static int8_t state_rig = -1;
static int8_t state_bank = -1;
static uint8_t state_bank_size;
static char state_name[NAME_MAX + 1];

static uint16_t crc16(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int bit = 0; bit < 8; bit++) {
            crc = (crc & 0x8000u) ? (uint16_t)((crc << 1) ^ 0x1021u) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

static void send_frame(uint8_t type, const uint8_t *payload, uint8_t len) {
    uint8_t frame[4 + PROTO_MAX_PAYLOAD + 2];
    frame[0] = PROTO_SYNC0;
    frame[1] = PROTO_SYNC1;
    frame[2] = type;
    frame[3] = len;
    if (len) {
        memcpy(&frame[4], payload, len);
    }
    uint16_t crc = crc16(&frame[2], (size_t)len + 2);
    frame[4 + len] = (uint8_t)(crc & 0xFF);
    frame[5 + len] = (uint8_t)(crc >> 8);
    send_bytes(frame, (size_t)len + 6);
    last_tx_ms = now_ms;
}

static void send_hello(void) {
    uint8_t payload[4 + 1 + sizeof(fw_version)];
    payload[0] = PROTO_VERSION_MAJOR;
    payload[1] = PROTO_VERSION_MINOR;
    payload[2] = (uint8_t)(caps & 0xFF);
    payload[3] = (uint8_t)(caps >> 8);
    size_t n = strlen(fw_version);
    if (n > sizeof(fw_version) - 1) {
        n = sizeof(fw_version) - 1;
    }
    payload[4] = (uint8_t)n;  // str8: one length byte, then the bytes (draft 2, U2)
    memcpy(&payload[5], fw_version, n);
    send_frame(PROTO_MSG_HELLO, payload, (uint8_t)(5 + n));
    printf("proto: hello sent (v%u.%u caps=0x%04x)\n", PROTO_VERSION_MAJOR, PROTO_VERSION_MINOR,
           (unsigned)caps);
}

// ERROR carries a code and a str8 text (docs/uart-protocol.md, Messages). Long text is cut
// on a byte boundary: everything this end says in one is ASCII.
static void send_error(uint8_t code, const char *text) {
    uint8_t payload[1 + 48];
    size_t n = strlen(text);
    if (n > sizeof(payload) - 2) {
        n = sizeof(payload) - 2;
    }
    payload[0] = code;
    payload[1] = (uint8_t)n;
    memcpy(&payload[2], text, n);
    send_frame(PROTO_MSG_ERROR, payload, (uint8_t)(2 + n));
}

static void send_event(void) {
    uint64_t elapsed_us = (uint64_t)(now_ms - ev.received_ms) * 1000u + ev.edge_age_us;
    uint32_t age = elapsed_us > UINT32_MAX ? UINT32_MAX : (uint32_t)elapsed_us;
    uint16_t legacy = age > UINT16_MAX ? UINT16_MAX : (uint16_t)age;
    uint8_t payload[19] = {ev.seq, ev.source, ev.kind, ev.a, ev.b,
                           (uint8_t)legacy, (uint8_t)(legacy >> 8),
                           (uint8_t)age, (uint8_t)(age >> 8), (uint8_t)(age >> 16), (uint8_t)(age >> 24)};
    for (unsigned i = 0; i < 8u; i++) {
        payload[11u + i] = (uint8_t)(input_nonce >> (8u * i));
    }
    send_frame(PROTO_MSG_EVENT, payload, input_nonce != 0 ? 19u : age > UINT16_MAX ? 11u : age > 0 ? 7u : 5u);
}

// Puts an event in flight now. Its seq is taken here, so seqs go out in the order they are sent.
static void start_event(uint8_t kind, uint8_t a, uint8_t b, uint8_t source, uint16_t edge_age_us,
                        uint32_t received_ms) {
    ev.seq = next_seq++;
    ev.kind = kind;
    ev.a = a;
    ev.b = b;
    ev.source = source;
    ev.edge_age_us = edge_age_us;
    ev.received_ms = received_ms;
    ev.tries = 0;
    ev.due_ms = now_ms + RETRY_EVERY_MS;
    ev.pending = true;
    send_event();
    printf("proto: event %u kind=0x%02x a=%u b=%u source=%u age=%u us sent\n", (unsigned)ev.seq,
           (unsigned)kind, (unsigned)a, (unsigned)b, (unsigned)source, (unsigned)edge_age_us);
}

// The next waiting event, once nothing is in flight.
static void start_next(void) {
    if (ev.pending || queue_len == 0) {
        return;
    }
    struct queued q = queue[queue_head];
    queue_head = (queue_head + 1) % QUEUE_MAX;
    queue_len--;
    start_event(q.kind, q.a, q.b, q.source, q.edge_age_us, q.received_ms);
}

// Everything not yet acknowledged goes with the session: sent after a reconnect, a press would
// act seconds after it was made (docs/uart-protocol.md, Reliability).
static void drop_events(void) {
    if (ev.pending) {
        ev.pending = false;
        events_lost++;
        printf("proto: event %u dropped with the session\n", (unsigned)ev.seq);
    }
    if (queue_len) {
        printf("proto: %u queued events dropped with the session\n", queue_len);
    }
    events_lost += queue_len;
    queue_head = 0;
    queue_len = 0;
}

static void restart_after_lost_cc(void) {
    // A CC may be a momentary release. Re-handshake so the service unwinds that session's holds.
    session_up = false;
    drop_events();
    send_hello();
    next_hello_ms = now_ms + HELLO_EVERY_MS;
}

static void handle_state(const uint8_t *p, uint8_t len) {
    if (len < 5) {  // flags, rig i8, bank i8, bank size, then the name's length byte
        return;
    }
    state_flags = p[0];
    state_rig = (int8_t)p[1];
    state_bank = (int8_t)p[2];
    state_bank_size = p[3];
    // The name is a str8: one length byte, then that many bytes. Anything after it is
    // ignored, which is what lets STATE grow at its end (docs/uart-protocol.md, U2).
    size_t n = p[4];
    if (n > (size_t)(len - 5)) {
        n = (size_t)(len - 5);
    }
    if (n > NAME_MAX) {
        n = NAME_MAX;
    }
    memcpy(state_name, &p[5], n);
    state_name[n] = '\0';
    printf("proto: state audio_ready=%u muted=%u health=%u rig=%d bank=%d/%u name='%s'\n",
           (unsigned)(state_flags & PROTO_STATE_AUDIO_READY ? 1 : 0),
           (unsigned)(state_flags & PROTO_STATE_ENGINE_MUTED ? 1 : 0),
           (unsigned)((state_flags & PROTO_STATE_HEALTH_MASK) >> 2), (int)state_rig,
           (int)state_bank, (unsigned)state_bank_size, state_name);
}

static void handle_frame(uint8_t type, const uint8_t *p, uint8_t len) {
    last_rx_ms = now_ms;
    frames_ok++;

    // Everything but the handshake belongs to a session: with none, the Core's PINGs, STATEs
    // and ACKs are not answered. A Core we cannot talk to therefore sees the link go down
    // rather than a half-session it cannot use (docs/uart-protocol.md, Session).
    if (!session_up && type != PROTO_MSG_WELCOME && type != PROTO_MSG_ERROR) {
        printf("proto: ignoring type 0x%02x with no session\n", (unsigned)type);
        return;
    }

    switch (type) {
        case PROTO_MSG_WELCOME:
            if (len < 4) {
                printf("proto: short welcome\n");
                return;
            }
            if (p[0] != PROTO_VERSION_MAJOR) {
                // A protocol error, not a session: say so with ERROR and stay out of the
                // session, so a half-swapped or wrong service is visible at both ends.
                char text[48];
                snprintf(text, sizeof(text), "Pico speaks %u.%u, service %u.%u",
                         PROTO_VERSION_MAJOR, PROTO_VERSION_MINOR, (unsigned)p[0],
                         (unsigned)p[1]);
                printf("proto: version mismatch (%s)\n", text);
                session_up = false;
                drop_events();
                send_error(PROTO_ERR_VERSION, text);
                return;
            }
            heartbeat_ms = (uint16_t)(p[2] | (p[3] << 8));
            if (heartbeat_ms == 0) {
                heartbeat_ms = 250;
            }
            uint64_t nonce = 0;
            if (len >= 5 && p[1] >= 1u) {
                size_t tail = 5u + p[4];
                if (tail + 8u <= len) {
                    for (unsigned i = 0; i < 8u; i++) {
                        nonce |= (uint64_t)p[tail + i] << (8u * i);
                    }
                }
            }
            if (input_nonce != nonce) {
                drop_events();
                input_nonce = nonce;
            }
            session_up = true;
            last_tx_ms = now_ms;
            printf("proto: session up (service v%u.%u, heartbeat %u ms)\n", (unsigned)p[0],
                   (unsigned)p[1], (unsigned)heartbeat_ms);
            break;

        case PROTO_MSG_PING:
            if (len >= 1) {
                send_frame(PROTO_MSG_PONG, p, 1);
                printf("proto: ping %u -> pong\n", (unsigned)p[0]);
            }
            break;

        case PROTO_MSG_PONG:
            printf("proto: pong %u\n", len >= 1 ? (unsigned)p[0] : 0u);
            break;

        case PROTO_MSG_STATE:
            handle_state(p, len);
            break;

        case PROTO_MSG_ACK:
            if (len >= 1 && ev.pending && p[0] == ev.seq) {
                ev.pending = false;
                printf("proto: event %u acked after %u retries\n", (unsigned)ev.seq,
                       (unsigned)ev.tries);
                start_next();
            }
            break;

        case PROTO_MSG_ERROR: {
            // code, then a str8 text.
            size_t n = len >= 2 ? p[1] : 0u;
            if (n > (size_t)(len >= 2 ? len - 2 : 0u)) {
                n = (size_t)(len >= 2 ? len - 2 : 0u);
            }
            printf("proto: error code=%u text='%.*s'\n", len >= 1 ? (unsigned)p[0] : 0u, (int)n,
                   len >= 2 ? (const char *)&p[2] : "");
            break;
        }

        case PROTO_MSG_CFG:
            if (len >= 1 && cfg_handler != NULL) {
                cfg_handler(p[0], len > 1 ? &p[1] : NULL, (size_t)(len - 1));
            }
            break;

        default:
            printf("proto: ignoring type 0x%02x len=%u\n", (unsigned)type, (unsigned)len);
            break;
    }
}

void proto_init(proto_send_fn send, uint16_t board_caps, const char *version) {
    send_bytes = send;
    caps = board_caps;
    snprintf(fw_version, sizeof(fw_version), "%s", version);
    next_hello_ms = 0;
    last_rx_ms = 0;
    last_tx_ms = 0;
    session_up = false;
}

void proto_set_cfg_handler(proto_cfg_fn handler) {
    cfg_handler = handler;
}

// The bytes of the frame being assembled. After a bad length or a bad CRC the parser rescans
// them from the byte after the first sync byte (docs/uart-protocol.md, Framing), so a corrupted
// len cannot swallow the good frames behind it. A frame is never longer than this, so the
// buffer never holds more than one frame's worth.
static uint8_t rx[4 + PROTO_MAX_PAYLOAD + 2];
static size_t rx_len;

static void rx_drop(size_t n) {
    memmove(rx, rx + n, rx_len - n);
    rx_len -= n;
}

void proto_on_byte(uint8_t byte) {
    if (rx_len == sizeof(rx)) {
        rx_drop(1);  // cannot happen: a frame is dealt with once it is complete
    }
    rx[rx_len++] = byte;

    for (;;) {
        // Skip to a sync pair, keeping a first sync byte that may be the start of one.
        size_t start = 0;
        while (start < rx_len && !(rx[start] == PROTO_SYNC0 &&
                                   (start + 1 == rx_len || rx[start + 1] == PROTO_SYNC1))) {
            start++;
        }
        if (start > 0) {
            rx_drop(start);
        }
        if (rx_len < 4) {
            return;
        }

        uint8_t type = rx[2];
        uint8_t len = rx[3];
        if (len > PROTO_MAX_PAYLOAD) {
            frames_bad++;
            printf("proto: bad length %u (type 0x%02x)\n", (unsigned)len, (unsigned)type);
            rx_drop(1);
            continue;
        }
        size_t total = 4u + len + 2u;
        if (rx_len < total) {
            return;
        }

        uint16_t want = (uint16_t)(rx[4 + len] | ((uint16_t)rx[5 + len] << 8));
        if (crc16(&rx[2], (size_t)len + 2) == want) {
            handle_frame(type, &rx[4], len);
            rx_drop(total);
        } else {
            frames_bad++;
            printf("proto: bad crc (type 0x%02x len %u)\n", (unsigned)type, (unsigned)len);
            rx_drop(1);
        }
    }
}

void proto_tick(uint32_t ms) {
    now_ms = ms;

    if (!session_up) {
        if ((int32_t)(now_ms - next_hello_ms) >= 0) {
            send_hello();
            next_hello_ms = now_ms + HELLO_EVERY_MS;
        }
        return;
    }

    if (ev.pending && (int32_t)(now_ms - ev.due_ms) >= 0) {
        if (ev.tries < RETRY_MAX) {
            send_event();
            ev.tries++;
            ev.due_ms = now_ms + RETRY_EVERY_MS;
            printf("proto: event %u retransmit %u\n", (unsigned)ev.seq, (unsigned)ev.tries);
        } else if (ev.kind == PROTO_EV_CC) {
            restart_after_lost_cc();
            return;
        } else {
            ev.pending = false;
            events_lost++;
            printf("proto: event %u lost\n", (unsigned)ev.seq);
            start_next();
        }
    }

    if ((int32_t)(now_ms - last_rx_ms) > (int32_t)LINK_DOWN_MS) {
        session_up = false;
        next_hello_ms = now_ms + HELLO_EVERY_MS;
        drop_events();
        printf("proto: link down\n");
        return;
    }

    if ((int32_t)(now_ms - last_tx_ms) >= (int32_t)heartbeat_ms) {
        uint8_t nonce = ++ping_nonce;
        send_frame(PROTO_MSG_PING, &nonce, 1);
    }
}

bool proto_session_up(void) {
    return session_up;
}

bool proto_send_event(uint8_t kind, uint8_t a, uint8_t b, uint8_t source) {
    return proto_send_event_timed(kind, a, b, source, 0u);
}

bool proto_send_event_timed(uint8_t kind, uint8_t a, uint8_t b, uint8_t source, uint16_t edge_age_us) {
    if (!session_up) {
        printf("proto: event refused, no session\n");
        return false;
    }
    if (!ev.pending) {
        start_event(kind, a, b, source, edge_age_us, now_ms);
        return true;
    }
    if (queue_len < QUEUE_MAX) {
        queue[(queue_head + queue_len) % QUEUE_MAX] = (struct queued){kind, a, b, source, edge_age_us, now_ms};
        queue_len++;
        return true;
    }
    // Full. A new value for a controller already waiting replaces it, since the newest value is
    // the one that matters; anything else is dropped and counted.
    if (kind == PROTO_EV_EXPRESSION) {
        for (unsigned i = 0; i < queue_len; i++) {
            struct queued *q = &queue[(queue_head + i) % QUEUE_MAX];
            if (q->kind == kind && q->a == a) {
                q->b = b;
                q->source = source;
                q->edge_age_us = edge_age_us;
                q->received_ms = now_ms;
                return true;
            }
        }
    }
    events_lost++;
    printf("proto: event kind=0x%02x dropped, queue full\n", (unsigned)kind);
    if (kind == PROTO_EV_CC) {
        restart_after_lost_cc();
    }
    return false;
}

uint8_t proto_state_flags(void) {
    return state_flags;
}

int8_t proto_state_rig_index(void) {
    return state_rig;
}

const char *proto_state_rig_name(void) {
    return state_name;
}

uint32_t proto_frames_ok(void) {
    return frames_ok;
}

uint32_t proto_frames_bad(void) {
    return frames_bad;
}

uint32_t proto_events_lost(void) {
    return events_lost;
}
