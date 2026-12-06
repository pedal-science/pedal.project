# Pedal Project — hardware handoff

The hardware context brief for picking up the pedal build: the status, the decisions in force, and
the handful of facts an agent must not get wrong. **The evidence behind it — what was read off the
SparkFun schematic, and the reasoning for each circuit — is in
[hardware-details.md](hardware-details.md).** Read this page first; open that one when the detail
matters.

## Current status

- **The Core host is vip**, a Raspberry Pi 5 (1 GB, BCM2712, aarch64), with the WM8960 wired to it.
- One NAM **A2-Full** (WaveNet) model costs **0.111 of one core** on vip, measured at 9 copies with
  p99 just under the deadline (`devices/vip/cost.json`). An hour of playing and switching rigs
  produced zero xruns (T10).
- The PREEMPT_RT kernel is built, running and stress-tested: no dropouts or glitches on a quiet
  machine. **Performance risk is closed**; remaining work is physical build and bring-up.
- In hand: the WM8960 board (stock, inspected 2026-09-26), the display module, piv. Due: the
  RP2350-USB-A. The CPC order has arrived except the OPA2197. [bom.md](bom.md), `plan.md`.

## Hardware at a glance

| Part | Notes |
|---|---|
| Core host | **vip**, a Raspberry Pi 5 (1 GB), the Core host since 2026-10-01. **piv** (Pi 500, same SoC) is the bench device and build host |
| Codec | SparkFun WM8960 Audio Codec Breakout, schematic v1.0 (Jan 2023). Retired product — consider a spare |
| Control MCU | Raspberry Pi Pico 2 (the build targets the Pico 2 W). An RP2350-USB-A is due but has too few GPIO |
| Display | **D14:** a Prechen 8.8″ 1920×480 IPS touch bar (mini-HDMI, USB power/touch), driven by the Core host and shown by rigpa. The 2.4″ ST7789 + EC11 module was the Pico's earlier plan |
| Front end | Hi-Z buffer, to be built |
| Power | Cioks DC7 **v1** (7 isolated outlets, 6 W each; USB-A 1 A; AUX 24 V 2 A), and a Raspberry Pi 45 W USB-C supply for the Core host |

**Topology: mono in, stereo out.** NAM input is mono; the chain may split into two channels running
different kernels, and those are sometimes kept as stereo rather than recombined.

## Decisions in force

**Clocking and buses.** The codec is **I2S master**; the Core host is I2S slave. The board's 24 MHz
oscillator is its only MCLK and cannot be supplied externally, so the codec must clock the link.
The Core host **owns the I2C bus** (0x1A): the Pico never writes codec registers — it sends UART
messages and the Core host applies them through ALSA.

**Codec board (D8).** The board is **stock** and is brought up stock first, then modified and
measured before and after (Phase 2c). The target state after that: AVDD-ISO cut and fed from an
external LDO; SPKVDD both open (class-D amp unpowered — a switching noise source beside the ADC
inputs); VIN unconnected. The first candidate needs no cutting: VIN from a 78L05 on the 9 V side.
As received, AVDD-ISO and SPKVDD-to-VIN are bridged, I2C and LED are bridged, and it has no
headers. **Inspect the jumpers before relying on any of this.**

**Input.** One jack, permanently 1 MΩ; a panel **Inst / Line** gain switch, not a "Hi-Z" switch.
The buffer is a non-inverting stage on 9 V with a 1 MΩ input. The device and provisional values are in [bom.md](bom.md);
the reasoning and the superseded ×10 design are in [hardware-details.md](hardware-details.md).

**Output.** Each of HP_L and HP_R gets 10 µF + 100 Ω + 1 MΩ bleed; the ring gets the same three
parts from ground, so a TRS lead into a balanced input is impedance-balanced. OUT3 is a driven
pseudo-ground and stays unused and disabled. **Balanced XLR outputs** (D15) are designed in
[balanced-outputs.md](balanced-outputs.md).

**Power and ground.** Two inputs, deliberately: 5 V for the Core host (USB-C PD, its own supply) and
9 V centre-negative from one isolated Cioks outlet for the analogue side. The analogue supply never
carries the Core host's current; the two meet only at the **star ground point**. The case is kept
out of that scheme (plastic-bodied jacks, nylon standoffs); whether to bond it to the star is
measured in Phase 4. A single-cable isolated-converter route and a 9 V battery option are proposed
and unmeasured — see [hardware-details.md](hardware-details.md).

**Control surface.** Every physical control — encoder, buttons, footswitches, MIDI, expression,
LEDs — is on the Pico; the screen moved to the Core host under D14 (rigpa). Footswitch and MIDI
events become **identical UART messages**, so the Core host's side is written once. Three SPST
momentary footswitches with long-press; DIN MIDI through an optocoupler; expression on a Pico ADC.

**Software.** `namchaind` drives ALSA directly (`alsa_raw`), opening devices by name. ljoss edits
rigs on it over WiFi (D2); `pedald` beside it owns the library, resume, uploads and mapping (D3, D4;
now D17). The Pico never carries app traffic.

## Not yet done, and open

- **Device tree** (`rtpi`): the codec as a `simple-audio-card`, WM8960 master at 0x1A, 24 MHz fixed
  clock as MCLK, `wlf,shared-lrclk`. The stock Pi overlay does not apply; the working one is
  `devices/common/rootfs/etc/pedal/codec/wm8960-codec-master.dts`.
- **ALSA mixer state as code**, applied at boot (`.../wm8960.mixer`): ALC **off**, 3D enhancement
  off, speaker amp and OUT3 off, PGA near 0 dB. `docs/ensure-codec-amp-is-off.md` is the open
  work order for it.
- **Boot-time bypass**: a relay whose de-energised state is bypass, energised only once the Core
  host reports audio ready (~30 s of boot). It is the difference between a gig-usable pedal and a
  desk toy.
- **Open:** Pico power through a Core host reboot (`plan.md` 3.6 tests it); whether the codec's 3V3
  gets its own LDO; the display module's regulator (blocks first power-up); enclosure, panel layout
  and the relay circuit.

## What not to assume

- **Don't assume the codec board's modification state.** It is stock today. Inspect the jumpers
  before either assuming stock or planning a cut.
- **The Core host is a Pi 5**, so the device tree, ALSA card and header pin map are the Pi's; the
  wiring as built is in [codec-bringup-2a.md](codec-bringup-2a.md).
- The render path's numbers come from vip or piv, never a Mac or a VM.

## References

- [hardware-details.md](hardware-details.md) — the schematic findings and the reasoning, in full.
- Block diagram: [diagrams/](diagrams/) — draw.io, two layers (blocks and connections). The small
  squares on the connection layer are routing junctions, **not components**; don't break its
  formatting, and render it to an image if it is confusing.
- SparkFun WM8960 Audio Codec Breakout schematic v1.0:
  `references/Stereo_Audio_Codec_Breakout_WM8960_v10_Schematic.pdf`. Display module:
  `references/screen-board-schematic-*.png`.
