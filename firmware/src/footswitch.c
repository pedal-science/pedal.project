#include "footswitch.h"

#include <stdio.h>

#include "pico/stdlib.h"
#include "protocol.h"

// The control board's pins, which the cut-down board keeps (stripboard/module_boards.py), in the
// order the player numbers the switches, left to right. The box's loom does not follow the
// board's FS1-FS3 labels: the left switch is on GP12 (FS pin 4), the middle one on GP10 (FS pin
// 2) and the right one on GP11 (FS pin 3). Found on the bench 2026-11-07
// (docs/build-footswitches.md, "As built in the box").
static const uint8_t pins[FOOTSWITCH_COUNT] = {12, 10, 11};

// The box's switches are wired COM to NC: closed at rest, open while pressed. So a press lets the
// pull-up win and the pin reads high. Set this to 0 for a loom wired COM to NO, as the design
// first drew it, where a press pulls the pin to ground.
#define PRESS_OPENS 1

// Footswitches 1-3 send the general-purpose switch controllers (U8, decided 2026-10-06).
#define CC_FIRST 80u

// A reading has to hold this long to count. The 100 nF at each switch takes the fastest bounce;
// footswitches bounce far worse than panel buttons, and 10-20 ms is the handoff's window. Ten
// keeps the press inside D10's 50 ms with room for the link and the switch.
#define DEBOUNCE_US 10000ull

// Rig-switching switches (index 1 = middle cc 81, index 2 = left cc 82) fire immediately on
// debounced press so there is zero foot-release latency. Only the bypass switch (index 0, GP12,
// cc 80) waits for release so a 1 s hold enters the tuner without tapping first.
#define BYPASS_SWITCH 0u
#define LONG_PRESS_US 1000000ull

static struct {
    bool raw;             // the last sample, true while pressed
    bool pressed;         // the debounced state
    bool edge_seen;       // first rising edge seen while !pressed
    uint64_t since_us;    // when raw last changed
    uint64_t raw_edge_us; // first rising contact edge for the pending press
    uint64_t down_us;     // when the debounced press began
    bool long_done;       // this press has already been taken as a long press
} sw[FOOTSWITCH_COUNT];

static bool sync_led_active;
static uint64_t sync_led_off_us;

static bool read_pressed(unsigned i) {
#if PRESS_OPENS
    // Pulled up, and grounded by the switch at rest: a press opens it and the pin goes high. A
    // loom that comes unplugged reads as all three held. At power-up that is no press at all
    // (footswitch_init), but pulled out while running it is three releases and, a second later,
    // the bypass hold.
    return gpio_get(pins[i]);
#else
    return !gpio_get(pins[i]);  // pulled up: the switch pulls the pin to ground
#endif
}

static void sync_led_pulse_at(uint64_t now_us, uint32_t duration_ms) {
    if (duration_ms == 0u) {
        return;
    }
    uint64_t off_us = now_us + (uint64_t)duration_ms * 1000ull;
    if (!sync_led_active || (int64_t)(off_us - sync_led_off_us) > 0) {
        sync_led_off_us = off_us;
    }
    sync_led_active = true;
    gpio_put(SYNC_LED_PIN, 1);
}

void sync_led_init(void) {
    gpio_init(SYNC_LED_PIN);
    gpio_set_dir(SYNC_LED_PIN, GPIO_OUT);
    gpio_put(SYNC_LED_PIN, 0);
    sync_led_active = false;
    sync_led_off_us = 0;
}

void sync_led_pulse(uint32_t duration_ms) {
    sync_led_pulse_at(time_us_64(), duration_ms);
}

void sync_led_tick(uint64_t now_us) {
    if (sync_led_active && (int64_t)(now_us - sync_led_off_us) >= 0) {
        gpio_put(SYNC_LED_PIN, 0);
        sync_led_active = false;
    }
}

bool sync_led_on(void) {
    return sync_led_active;
}

void footswitch_init(void) {
    for (unsigned i = 0; i < FOOTSWITCH_COUNT; i++) {
        gpio_init(pins[i]);
        gpio_set_dir(pins[i], GPIO_IN);
        gpio_pull_up(pins[i]);
    }
    sleep_ms(2);  // let the pull-ups charge the 100 nF before the first reading
    uint64_t now_us = time_us_64();
    for (unsigned i = 0; i < FOOTSWITCH_COUNT; i++) {
        // A switch held at power-up is taken as already down: it is not a press. Its release
        // still sends the cc's 0, which acts on nothing.
        sw[i].raw = sw[i].pressed = read_pressed(i);
        sw[i].edge_seen = false;
        sw[i].since_us = now_us;
        sw[i].raw_edge_us = now_us;
        sw[i].down_us = now_us;
        sw[i].long_done = true;
    }
    printf("fs: footswitches 1/2/3 on GP%u/GP%u/GP%u, a press %s, hold on %u (%lu ms), sync LED on GP%u\n",
           pins[0], pins[1], pins[2], PRESS_OPENS ? "opens" : "closes", BYPASS_SWITCH + 1,
           (unsigned long)(LONG_PRESS_US / 1000ull), SYNC_LED_PIN);
}

static void on_change(unsigned i, bool pressed, uint64_t now_us) {
    uint8_t cc = (uint8_t)(CC_FIRST + i);
    printf("fs: %u %s\n", i + 1, pressed ? "down" : "up");
    if (i != BYPASS_SWITCH) {
        if (pressed) {
            uint64_t age = (now_us >= sw[i].raw_edge_us) ? (now_us - sw[i].raw_edge_us) : 0ull;
            uint16_t age_u16 = (age > 65535ull) ? 65535u : (uint16_t)age;
            if (age_u16 == 0u) {
                age_u16 = 1u;
            }
            sw[i].down_us = now_us;
            proto_send_event_timed(PROTO_EV_CC, cc, 127, PROTO_SRC_FOOTSWITCH, age_u16);
        } else {
            sw[i].edge_seen = false;
            proto_send_event(PROTO_EV_CC, cc, 0, PROTO_SRC_FOOTSWITCH);
        }
        return;
    }

    if (pressed) {
        // Bypass switch only: registered on release so a 1 s hold enters the tuner cleanly.
        sw[i].down_us = now_us;
        sw[i].long_done = false;
        return;
    }
    sw[i].edge_seen = false;
    if (!sw[i].long_done) {
        // The short release is the press: the same pair a MIDI switch sends, 127 then 0.
        proto_send_event(PROTO_EV_CC, cc, 127, PROTO_SRC_FOOTSWITCH);
    }
    proto_send_event(PROTO_EV_CC, cc, 0, PROTO_SRC_FOOTSWITCH);
}

void footswitch_poll_us(uint64_t now_us) {
    for (unsigned i = 0; i < FOOTSWITCH_COUNT; i++) {
        bool raw = read_pressed(i);
        if (raw && !sw[i].pressed && !sw[i].edge_seen) {
            sw[i].edge_seen = true;
            sw[i].raw_edge_us = now_us;
            sync_led_pulse_at(now_us, SYNC_LED_PRESS_MS);
        }
        if (raw != sw[i].raw) {
            sw[i].raw = raw;
            sw[i].since_us = now_us;
        } else if (raw != sw[i].pressed && now_us - sw[i].since_us >= DEBOUNCE_US) {
            sw[i].pressed = raw;
            on_change(i, raw, now_us);
        } else if (!raw && !sw[i].pressed && sw[i].edge_seen && now_us - sw[i].since_us >= DEBOUNCE_US) {
            sw[i].edge_seen = false;
        }

        if (i == BYPASS_SWITCH && sw[i].pressed && !sw[i].long_done &&
            now_us - sw[i].down_us >= LONG_PRESS_US) {
            // Taken while the switch is still down, so the player hears it without letting go.
            // The service turns this into its tuner, whose node a client mounts to mute the rig;
            // a relay comes with step 6. The release that follows this sends 0 only, so the hold
            // is not also a tap.
            sw[i].long_done = true;
            printf("fs: hold on %u -> bypass_toggle\n", i + 1);
            proto_send_event(PROTO_EV_BYPASS_TOGGLE, 0, 0, PROTO_SRC_FOOTSWITCH);
        }
    }
}

void footswitch_poll(uint32_t now_ms) {
    footswitch_poll_us((uint64_t)now_ms * 1000ull);
}

bool footswitch_pressed(unsigned index) {
    return index < FOOTSWITCH_COUNT && sw[index].pressed;
}
