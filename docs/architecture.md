# Architecture

How the pedal's pieces fit, in one page. Each paragraph names the page that owns the detail; none
of it is repeated here.

```
ljoss (WiFi) ─┬──▶ namchaind ──ALSA──▶ codec ──▶ jacks
rigpa (TCP) ──┤          └──events──▶ ljoss, rigpa
              └──▶ pedald ── owns: library, banks, undo, files, mapping
                        └──events──▶ ljoss, rigpa

Pico (encoder, buttons, footswitches, MIDI, LEDs) ──UART──▶ pedald ──▶ namchaind
```

## Who owns what

- **The pedal owns its state** (D17). `pedald` and `namchaind` between them own the running rig, the
  stored rigs and banks, the undo history, the model/IR files and the block catalogue. ljoss and
  rigpa are **views**: they send edits and commands, and are told of every change with its cause
  ("Footswitch 2 → Clean"). Full design: [pedal-owns-state.md](pedal-owns-state.md).
- **`namchaind`** (namchain) renders the rig and drives ALSA directly (`alsa_raw`). No JACK,
  PipeWire or LV2. It pushes every change to its subscribers (`engine.subscribe`). The control
  protocol is namchain's: `../namchain/docs/daemon.md`.
- **`pedald`** (this repository, beside `namchaind`) owns the library, banks, resume, autosave,
  undo, uploads, the catalogue's templates, the pedal's id and name, the footswitch/MIDI mapping,
  and streams its events (`GET /events`). namchain stays a generic engine. Design and API:
  [pedal-service.md](pedal-service.md).
- **ljoss** finds pedals over DNS-SD (`_pedal._tcp`) and talks to each directly over WiFi: edits go
  to `namchaind`, commands to `pedald`. It keeps no rigs of its own; its Models & IRs library
  reaches a pedal through "Compare Files…".
- **rigpa** (its own repository) is the pedal's on-device UI on the Core host's screen, wide
  (8.8″ bar) or compact (4.3″ panel): the same kind of view as ljoss, over TCP loopback.
- **The Pico** (`firmware/`) handles physical controls only and never carries rigs or models (D2).
  Footswitch and MIDI events become identical UART messages; the contract is
  [uart-protocol.md](uart-protocol.md).

## The host and its boot

The Core host runs the pedal root, built from an image; a rescue root and two kernel slots make a
bad update recoverable, and the bootloader EEPROM is pinned. [vip-image.md](vip-image.md) is the
design, [vip-kernel-image.md](vip-kernel-image.md) the kernel half, `../rtpi/` owns both.
Everything above the kernel is `devices/<host>/` configuration as code.

## Read this before changing…

| Area | Read |
|---|---|
| Pedal behaviour, library, uploads, mapping | [pedal-service.md](pedal-service.md) |
| Live control, ordering, undo, failure recovery | [pedal-owns-state.md](pedal-owns-state.md), `scenarios/` |
| Cost, core layout, switching latency | [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md), [rig-switch-strategies.md](rig-switch-strategies.md) |
| Pico, UART, MIDI, the relay | [uart-protocol.md](uart-protocol.md), `firmware/` |
| The card, roots, fallback, boot time | [vip-image.md](vip-image.md), [vip-kernel-image.md](vip-kernel-image.md) |
| Diagnostics | [diagnostics.md](diagnostics.md) |
