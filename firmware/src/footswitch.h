// The three footswitches (plan Phase 3, step 5; docs/build-footswitches.md).
//
// On GP12, GP10 and GP11 in the box (physical pins 16, 14 and 15), each pulled up by the Pico. As
// the player faces the pedal the right-hand switch is GP12 (cc 80), the middle GP10 (cc 81) and the
// left GP11 (cc 82); the board's FS1-FS3 order is not the player's. The box's switches are wired COM to NC, so a press opens
// the switch and the pin reads high (PRESS_OPENS in footswitch.c). Rig-switching switches (cc 81,
// 82) fire immediately on debounced press and carry the raw-edge age in microseconds; a 1 s hold on
// the right-hand switch (cc 80) keeps release-vs-hold for the tuner (`bypass_toggle`).
//
// GP13 (physical pin 17) drives an optional optical Sync LED (active high through a 330 ohm
// resistor to GND pin 18) that lights within microseconds of a raw press edge and on host slate
// commands (PROTO_CFG_SLATE_PULSE) for sub-millisecond video/audio alignment.

#ifndef PEDAL_FOOTSWITCH_H
#define PEDAL_FOOTSWITCH_H

#include <stdbool.h>
#include <stdint.h>

#define FOOTSWITCH_COUNT 3u

#define SYNC_LED_PIN 13u
#define SYNC_LED_PRESS_MS 40u
#define SYNC_LED_SLATE_MS 20u

void footswitch_init(void);
void footswitch_poll(uint32_t now_ms);
void footswitch_poll_us(uint64_t now_us);

bool footswitch_pressed(unsigned index);

void sync_led_init(void);
void sync_led_pulse(uint32_t duration_ms);
void sync_led_tick(uint64_t now_us);
bool sync_led_on(void);

#endif
