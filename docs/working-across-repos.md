# Working across the repos

The pedal's software is spread over eight repositories and six machines. This page says what each
owns, how a change travels from an editor to the pedal, and the rules that stop the copies drifting.
The layout itself and its guard are [workspace.md](workspace.md); how the work is organised is
[operations-plan.md](operations-plan.md).

## The pieces

| Repository | Owns |
|---|---|
| `pedal.project` | The pedal as a system: goal, hardware design, diagrams, decisions, plan; the Core host's configuration (`devices/`), the Pico firmware (`firmware/`), and the pedal service `pedald` beside `namchaind` |
| `namchain` | The engine library, `namchaind`, `namchainctl`, the soak and bench tools, and **the control protocol** (protocol 2) |
| `ljoss` | The rig designer (macOS/iOS): a view of each pedal it finds, which edits rigs through `namchaind` and commands `pedald`, and keeps no rigs of its own (D17). Owns the block templates' source and the Models & IRs library |
| `rtpi` | The Core host's kernel, boot-slot safety net, RT tuning, and every **device-tree** change |
| `NAMBench` | NAM and IR kernel research; it reaches the pedal only through `namchain` |
| `rigpa` | The pedal's on-device UI (C++/Qt 6) on the Core host's screen (D14): a view, like ljoss |
| `comms` | The website and the video: the public **wording** of claims, each linked to its evidence |
| `pedal-codec` | A Raspberry Pi audio HAT around TI's TAC5242: design, plan and KiCad project |

Two things sit inside those repositories by declaration, not by accident:
`namchain/vendor/NeuralAmpModelerCore` is a **submodule** (the planar-NEON fork on
`all-optimisations`), and `NAMBench/vendor/` is a fetched, git-ignored tree. `rikkus/AudioDSPTools`
is deprecated; don't bring it back. The MIDI Commander's firmware deliberately lives outside the
workspace (it is a peripheral).

**Where a new thing goes.** If it only makes sense for this pedal, it lives in `pedal.project`. If
it stands on its own (an engine, an app, a kernel), it gets its own repository. The Pico firmware
and the process that talks to it live here, because they share the UART protocol and change
together; a reverb goes in `namchain`; a device-tree node goes in `rtpi`.

## The machines

| Host | Role | What to know |
|---|---|---|
| **M2** (MacBook Air) | Editing, agent sessions, every deploy | Holds all eight repositories under `~/code.local/pedal/`; Xcode builds ljoss |
| **vip** (Pi 5, 1 GB) | **The Core host** (from 2026-10-01) | Built from an image; no compiler, so everything arrives built. Where testing happens until it is a pedal nobody should disrupt |
| **piv** (Pi 500) | The machine that stays up: live bench device, ARM build host, build co-ordinator | Native aarch64 plus `qemu-arm-static` for armv7; builds and stages for vip while the Mac is closed |
| **pro** (HP ProDesk 600 G5 Mini, x86-64) | The **bigger case's** Core host candidate | Builds namchain itself; the same `devices/` tooling and `--host pro` in every script |
| **zap** (Pi Zero 2 W) | A small battery pedal's Core host candidate | On order, not here; its bench is ready, nothing is measured |
| **mp** (Ubuntu VM, x86-64) | Can run a harness, build and run conformance | A VM: never a source of timing numbers |

## The rules

1. **One home per fact.** Pedal-level material (hardware, diagrams, system decisions, the plan)
   lives here and nowhere else. Component repositories *link* to it. A copy is a fork nobody
   maintains.
2. **A contract lives with whoever implements it, and consumers link to it.** The engine protocol is
   namchain's; the Pico ↔ Core host UART protocol lives here, beside both ends.
3. **Work in the repository that owns the change.** Cross-cutting work is opened on the workspace
   (`~/code.local/pedal/`); a change deep in one component is opened on that component.
4. **Work lands on each repository's `main`**, committed and pushed, no pull requests for these
   repos. A change that spans repositories lands in dependency order (engine before app, bridge
   before firmware), each commit green on its own.
5. **Nothing runs on the Core host from a state nobody recorded.** Every deployed binary carries
   the commit it was built from, marked dirty if the tree was; a manifest on the host and
   `components.lock` here say what is running.
6. **Build configurations are committed.** A number is only as good as the flags behind it: the
   build that is not in git is the one you cannot rebuild.
7. **Device state is code.** Everything on the Core host above the kernel — the `namchaind` unit,
   config and token, limits, the library, ALSA mixer state, the bridge's unit — goes into
   idempotent scripts under `devices/<host>/`, following rtpi's layout. Kernel and device tree stay
   in `rtpi`. Pull a backup before changing anything.
8. **The Core host is quiet and shared.** One measurement at a time, enforced by a lock; check the
   board is idle, leave no processes behind, and write evidence into a repository's
   `bench-results/`, never `/tmp`.

## How a change reaches the pedal

| Change | Loop |
|---|---|
| Engine (`namchain`) | Test on the Mac, push, `scripts/deploy-engine` (build on piv or in colima, run the tests, install, swap, restart), check with `namchainctl`/ljoss, soak if it touches the render path |
| App (`ljoss`) | `Tools/run` builds and stamps the checkout; it finds vip over DNS-SD; `Tools/check-device.sh` and `Tools/check-streaming.sh` for the handshake and edits |
| On-device UI (`rigpa`) | Build and test on the Mac (`--layout compact` for the 4.3″ panel), `scripts/deploy-rigpa`, check it on the panel beside ljoss |
| Pico firmware | `scripts/deploy-firmware` builds on piv and flashes over USB from vip; bench tests in `firmware/tools/`, then `pedald` over UART |
| Kernel, device tree (`rtpi`) | rtpi builds and installs (`make vip-rt`, `vip-boot try-kernel`), or the image pins them in `image.lock`; a trial is promoted or rolls back; the card carries the stock kernel as fallback |
| DSP research (`NAMBench`) | Fork branch → upstream PR → a patch or port into `namchain`, proved by its parity or tolerance tests |

Rollback on the Core host is the previous symlink; for the kernel it is rtpi's known-good slot.

## Setting up a session

- **Open the workspace for cross-repo work.** One writable root per session, and the workspace
  holds all eight repositories, so no extra permissions and no per-machine settings are needed.
- **Open one repository only when the change is confined to it.** A session rooted there can read
  its siblings but not write them.
- **Pull to `origin/main` before starting.** Push only when the owner asks.
- **Two agents on one repository** each get a worktree under `<workspace>/.worktrees/<name>/<repo>`
  — inside the sandbox, outside every repository, invisible to search.
- **Each repository** has an `AGENTS.md` (purpose, commands, constraints) and a `CLAUDE.md` that
  imports it; each ends by pointing here. `pedal.project`'s `AGENTS.md` is canonical for the
  project, and its `CLAUDE.md` imports it plus [hardware-handoff.md](hardware-handoff.md).

Why the layout is this way, and what `scripts/workspace check` asserts:
[workspace.md](workspace.md). Every command: [commands.md](commands.md).
