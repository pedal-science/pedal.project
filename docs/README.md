# Documentation

The reading path is **`../AGENTS.md` → this page → one page below**. Nothing here is loaded
automatically: read the one page a task needs, not the folder. Every page opens with what it
answers, and links onward rather than repeating.

## Orientation

| Page | Answers |
|---|---|
| [architecture.md](architecture.md) | How the pieces fit: the pedal owns its state, who sends what to whom, which page to read before changing an area |
| [commands.md](commands.md) | Every command, one line each, with the design page beside it |
| [working-across-repos.md](working-across-repos.md) | What each repository owns, the machines, the eight rules, how a change reaches the pedal |
| [workspace.md](workspace.md) | The workspace layout, why it is not a repository, the guard, worktrees, tool caches |
| [../plan.md](../plan.md) | The plan, the decisions table (D1–D17) and history; start at "Next session starts with" |
| [../about.md](../about.md) | The goal, non-goals and design principles, in the owner's words |
| [philosophy.md](philosophy.md) | Openness and licensing, in brief; the split is in `../licensing/README.md` |

## The pedal as a system

| Page | Answers |
|---|---|
| [pedal-owns-state.md](pedal-owns-state.md) | D17: the pedal owns its state; live control, ordering, physical takeover, recovery, the implementation milestones (O1–O5) |
| [pedal-service.md](pedal-service.md) | `pedald`: what it owns, storage, uploads, the catalogue, resume, events, mapping, failure modes, security |
| [uart-protocol.md](uart-protocol.md) | The Pico ↔ Core host contract, version 2.0: framing, session, messages, timing, safety |
| [pairing.md](pairing.md) | The pedal's own Wi-Fi network, BLE pairing, the provisioning bundle, and how ljoss joins |
| [rig-switch-strategies.md](rig-switch-strategies.md) | The tiers for keeping the next rig ready and switching in ≤50 ms (D10) |
| [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md) | The cost table, core rules, runtime, P1–P9, and how a Core is measured |
| [multi-core.md](multi-core.md) | namchain M4: which parallelism axis ships, and what was measured |
| [audio-dma-irq.md](audio-dma-irq.md) | The audio DMA interrupt thread, its measured cost and priority, and `pcm_read: Input/output error` |
| [diagnostics.md](diagnostics.md) | `pedal-diag`: the three modes, what it reads, the interface model, and what it cannot see |
| [rig-edits.md](rig-edits.md) | A 2026-09-28 proposal for live rig edits, and the discussion that followed (superseded in part by D17) |

## Hardware and the build

| Page | Answers |
|---|---|
| [hardware-handoff.md](hardware-handoff.md) | Hardware status, the decisions in force, what not to assume — **start here** for hardware |
| [hardware-details.md](hardware-details.md) | What was read off the SparkFun schematic, and the reasoning behind each circuit: inputs, outputs, power, ground, control surface |
| [bom.md](bom.md) | Every part the pedal needs, what it costs, and which decision a part waits on |
| [board-a-netlist.md](board-a-netlist.md) | The analogue boards' netlist and the noise rules, each marked measured or reasoned |
| [build-board1-breadboard.md](build-board1-breadboard.md) | Board 1 on the breadboard, stage by stage, to first sound |
| [build-board1.md](build-board1.md) | Board 1 soldered: the 9 V supply, input buffer and output stage |
| [build-footswitches.md](build-footswitches.md) | The small case's three footswitches: the net, the lugs, the cut-down control board |
| [module-boards.md](module-boards.md) | First stripboard layouts for each module, checked against `diagrams/modules.html` and the netlist |
| [modules.md](modules.md) | A 2026-10-11 proposal: the circuits as pluggable boards, their cables, connectors and ground tree |
| [box-design.md](box-design.md) | **The current target** (agreed 2026-11-14): the 1590DD pedal as an audio, a Pi and a control board |
| [box-order.md](box-order.md) | What to order for the test case, item by item, and what was ordered |
| [design-files.md](design-files.md) | The stripboard, breadboard, KiCad, Blender and draw.io sources: which file is the source, which is derived, and how each is checked |
| [balanced-outputs.md](balanced-outputs.md) | D15: two XLR outputs, impedance-balanced TRS, phantom, mute, pad, ground lift, the case bond |
| [codec-bringup-2a.md](codec-bringup-2a.md) | The bench walkthrough for bringing the WM8960 up stock on piv |
| [codec-bringup-2c.md](codec-bringup-2c.md) | 2c: the shunt swap and the supply and ground legs, with `scripts/codec-noise.py` |
| [ensure-codec-amp-is-off.md](ensure-codec-amp-is-off.md) | An open work order (2026-10-16): keep DAPM from powering the class-D amp at boot |

## The machines and operations

| Page | Answers |
|---|---|
| [operations-plan.md](operations-plan.md) | Running the Cores as a fleet: builds and sets, the proof ladder, the dashboard, rebuilding from nothing |
| [vip-image.md](vip-image.md) | Building vip's card: the rescue and pedal roots, boot fallback, the bootloader EEPROM |
| [vip-kernel-image.md](vip-kernel-image.md) | vip's pedal kernel and the stock fallback beside it on the card |
| [pro.md](pro.md) | pro, the x86-64 Core host for the bigger case: what it is, its numbers, what is left |
| [zap.md](zap.md) | zap, a small battery pedal's Core host: the bench, waiting for the board |

## Records

| Path | Holds |
|---|---|
| `../plan.md` | The plan, decided and open questions, the debt register, and "Next session starts with" |
| `../bench-results/` | Every measurement, one directory per session, with its method and numbers |
| `../scenarios/` | The live-control scenario catalogue, TLA+ model and viewer (`scripts/check-live-scenarios`) |
| `../fleet/` | The fleet as data: cores, parts, builds, sets, proofs; `scripts/fleet` reads it |
| `diagrams/` | draw.io block and connection layers; junction squares are routing, not components |
| `schemas/` | The rig, engine and ljoss document schemas, examples and the schema graph |
| `wiring/`, `../schematic/`, `../stripboard/`, `../breadboard/`, `../enclosure/` | Layouts as data, each with the script that checks it |
| `../references/` | Datasheets and other makers' drawings, linked not copied |
