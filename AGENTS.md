# Pedal project

An open guitar, bass and vocal effects pedal that runs neural amp models. This repository is the
pedal as a system: the goal, the hardware design, the diagrams, the decisions and the plan, the
Core host's configuration as code (`devices/<host>/`), the Pico firmware (`firmware/`) and the pedal
service `pedald` (`devices/common/rootfs/usr/local/lib/pedald/`). The engine (`namchain`), rig
designer (`ljoss`), kernel (`rtpi`), on-device UI (`rigpa`), DSP research (`NAMBench`), website
(`comms`) and codec HAT (`pedal-codec`) are separate repositories.

This file is canonical for every agent, and deliberately short: it holds the identity, the rules
and the pointers. Detail lives in the page each line links, indexed in
[docs/README.md](docs/README.md). `CLAUDE.md` only imports this file and
[docs/hardware-handoff.md](docs/hardware-handoff.md); change this file, not that one.

## Start here

- **Run `scripts/status`.** Every repository on the Mac and piv, the workspace guard, who holds the
  Core host's lock, what `namchaind` reports, and whether `devices/<host>/components.lock`, the
  engine and the `devices/` tree are current. Scripts default to vip (`--host piv` for piv).
- **Read `plan.md`'s "Next session starts with"** — the one record of where things are.
- At each completed D17 milestone, update the D17 entry in that section. Record what changed,
  which checks passed, what remains open, the next concrete step, and any hardware restrictions
  still in force. Keep it short enough for a fresh chat to continue from the note and working tree.
- **Read [docs/working-across-repos.md](docs/working-across-repos.md)** — what each repository
  owns, the machines, the eight rules, and how a change reaches the pedal.
- **Find a command:** [docs/commands.md](docs/commands.md). **Understand the pieces:**
  [docs/architecture.md](docs/architecture.md).

## The Core hosts

| Host | Is |
|---|---|
| **vip** | Raspberry Pi 5, 1 GB, aarch64 — **the Core host**. Built from an image (`devices/vip/make-card`), no compiler, quiet and shared. |
| **piv** | Raspberry Pi 500 — the live bench device and ARM build host. |
| **pro** | HP ProDesk 600 G5 Mini, x86-64, Ubuntu RT — the bigger case's Core host candidate. |
| **zap** | Raspberry Pi Zero 2 W — a small, possibly battery pedal; on order, unmeasured. |

Machines in full: [docs/working-across-repos.md](docs/working-across-repos.md#the-machines).
Hardware, wiring and cold-boot facts: [docs/hardware-handoff.md](docs/hardware-handoff.md).

## Constraints — ask before violating

- The Core host is **aarch64, Raspberry Pi 5-class**; vip has **1 GB of RAM** — budget memory for
  models and the service, not only CPU.
- The WM8960 codec is **I2S master**; the Core host is I2S slave. The board's own 24 MHz oscillator
  is the only MCLK, and it is not brought out.
- The Core host **owns the I2C bus** to the codec (0x1A). The Pico never writes codec registers.
- The Core host does **DSP and the screen only** (D14: rigpa, on housekeeping core 0, SCHED_OTHER,
  gated by a soak). Encoder, buttons, footswitches, MIDI, LEDs and GPIO belong to the Pico, which
  talks over UART.
- Footswitch and MIDI events produce **identical** UART messages.
- Codec ALC and 3D enhancement stay **off**. `namchaind` drives ALSA directly (`alsa_raw`): no
  JACK, PipeWire or LV2.
- The codec board is **stock**. D8 brings it up stock, then modifies and measures it. The display
  module's regulator is unverified: check whether it has an onboard LDO before first power-up, and
  run it at **3.3 V** either way.

Reasoning and schematic findings: [docs/hardware-handoff.md](docs/hardware-handoff.md).

## Working rules

The eight numbered rules are in
[docs/working-across-repos.md](docs/working-across-repos.md#the-rules); in short:

- **One home per fact.** Pedal-level material lives here and component repositories link to it. A
  contract lives with whoever implements it.
- **Work in the repository that owns the change.** Cross-repository work is opened on the
  workspace root and lands in dependency order, each commit green on its own.
- **Commit to `main`** (no pull requests), and push only when the owner asks.
- **Nothing runs on the Core host from a state nobody recorded.** Deploys go through
  `scripts/deploy-engine`; every binary carries its commit; `devices/<host>/` owns all other state.
- **The Core host is quiet and shared.** One measurement at a time, no builds on vip, no processes
  left behind. Evidence goes in `bench-results/`, never `/tmp`.

## Where to look

| Path | What it is |
|---|---|
| `plan.md` | The plan, the decisions table (D1–D17) and history; start at "Next session starts with". |
| `docs/` | Design, bring-up, machines and decisions — [docs/README.md](docs/README.md) is the index. |
| `devices/<host>/` | The Core host's configuration as code: `apply`, `check`, `backup`, `components.lock`. |
| `firmware/` | The Pico firmware; the contract is [docs/uart-protocol.md](docs/uart-protocol.md). |
| `fleet/` | The fleet as data (Cores, parts, builds, proofs); `scripts/fleet` reads it. |
| `scenarios/` | The live-control scenarios and their TLA+ model; `scripts/check-live-scenarios`. |
| `bench-results/` | Measurements, one directory per session; never `/tmp`. |
| `schematic/`, `stripboard/`, `breadboard/`, `enclosure/` | Board and case design, each with the script that checks it — [docs/design-files.md](docs/design-files.md). |
| `scripts/` | The tools — [docs/commands.md](docs/commands.md). |
| `../rigpa/` | The on-device UI (D14); its spec and plan are in its own `docs/`. |

## Current state

`plan.md`'s "Next session starts with" is the one record of where things are. It is not repeated
here.
