# Commands

One line per command, with the flags that matter. `--help` on a script lists the rest, and the page
beside it is the design — nothing is repeated here. Scripts act on **vip** unless given `--host`.
Anything that deploys, soaks or measures takes `scripts/host-lock` (many take it themselves).

## Session, workspace, hygiene

| Command | Does | Detail |
|---|---|---|
| `scripts/status [--host vip] [--no-fetch]` | Every repo on the Mac and piv, the guard, the lock, `namchaind`, and whether `components.lock` and the deployed engine/`devices/` are current. **Start here.** | [workspace.md](workspace.md) |
| `scripts/workspace check\|apply\|clone\|add\|root` | Assert the layout and guard; install the root `AGENTS.md`/`CLAUDE.md`; clone what `workspace.repos` declares; add a repo; print a root or repo path | [workspace.md](workspace.md) |
| `scripts/bootstrap` | Build the whole workspace on an empty machine (git and the network only) | [workspace.md](workspace.md) |
| `scripts/host-lock [--host] [--wait s] -- cmd` | Run under the Core host's lock; `--who` names the holder | [working-across-repos.md](working-across-repos.md#the-rules) |
| `scripts/sandbox-cache [--status\|--print\|--refresh] [-- cmd]` | Run with uv's and Playwright's caches in `<workspace>/.cache/` — needed for browser tests in a sandbox | [workspace.md](workspace.md) |
| `scripts/public-check [--all\|--workspace\|--range A..B] [--no-live]` | Refuse a LAN/global IPv6/MAC address, secret or household detail in anything pushed. Pre-push hook and CI run it; allow a path in `.public-check-allow` with the reason | [operations-plan.md](operations-plan.md) |
| `scripts/components-lock [--host] [--check]` | Write or compare `devices/<host>/components.lock`; commit it with the change | [working-across-repos.md](working-across-repos.md) |

## Engine and UI

| Command | Does | Detail |
|---|---|---|
| `scripts/deploy-engine [--host] [--builder piv\|colima] [--commit] [--no-tests] [--build-only] [--install-staged]` | Build a namchain commit and run its tests (vip: on piv by default, or in the Mac's container; piv and pro build themselves), install into `/opt/namchain/<commit>/`, swap `current`, write the manifest, restart. `--build-only` stages on piv while vip is offline | `--help` |
| `scripts/deploy-rigpa [--host] [--commit] [--no-tests]` | Build rigpa on the Mac in the image container, install `/opt/rigpa/<commit>/`, swap and restart; refuses a Qt package the pedal root lacks | [working-across-repos.md](working-across-repos.md#how-a-change-reaches-the-pedal) |

## The Core host's configuration and card

| Command | Does | Detail |
|---|---|---|
| `devices/<host>/{apply,check,backup}` | Configure the host from `devices/<host>/rootfs/`. `backup` before any change; `check` asserts without changing | [working-across-repos.md](working-across-repos.md#the-rules) |
| `pedal-device apply <stage> --root <dir>` | Apply the same tree to a root that is not running (the image build); `devices/vip/test-offline-apply` checks it | — |
| `devices/vip/make-card [--image-only] [--disk /dev/diskN] [--dev] [--lock] [--remote]` | Build vip's card in colima from `devices/vip/image.lock`, secrets from 1Password vault `fx`, then write it. `--dev` builds the working trees (`-dirty`); `--lock` pins the lock to HEADs; `--remote` writes no card but installs the root on running vip through rescue, tries it once, keeps it only if the engine stays up (`--remote --previous --image <dir>` goes back) | [vip-image.md](vip-image.md) |
| `devices/vip/eeprom-fetch`; `sudo vip-eeprom status\|verify\|apply\|clean` | The bootloader EEPROM, pinned by `eeprom.lock`. **Never `-d` or `-f`**: an EEPROM write is the one act with no card-level fallback | [vip-image.md](vip-image.md) |

## The pedal service and its tests

| Command | Does | Detail |
|---|---|---|
| `devices/common/test-pedald [<test>…]` | The service's tests, diagnostics and bench-test tests, `scripts/tests`, and the bench page in Chromium. Runs on the Mac, not the Core host; run under `scripts/sandbox-cache` | [pedal-service.md](pedal-service.md) |
| `PUT http://<host>:47820/library/{models,irs}/<path>` with `If-None-Match: *` | Put a model or IR on the pedal. It never replaces a file, and `pedald` is its only writer | [pedal-service.md](pedal-service.md) |
| `sudo systemctl start pedal-diag`; `scripts/diag` | Sample the host, the codec and the link once, read-only — "look at this wire" rather than a wall of numbers | [diagnostics.md](diagnostics.md) |
| `sudo systemctl start pedal-measure` | Measure one cost row the device has no number for (P4), only while the pedal is healthy (`--dry-run` says which); fragment to `/var/lib/pedal/cost-fragments/`. Merge by hand with `devices/common/cost-merge` | [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md) |

## Firmware

| Command | Does | Detail |
|---|---|---|
| `firmware/build.sh`, `firmware/flash.sh`, `firmware/tools/{echo,protocol}-test.py` | Build, flash and bench-test the Pico 2 W firmware (SDK 2.3.1, Arm GNU 15.3 under `~/pico/`). `FW_ECHO=1` builds step 1's echo | [uart-protocol.md](uart-protocol.md) |
| `scripts/deploy-firmware [--builder piv\|local] [--commit] [--build-only] [--flash-staged]` | Stage the toolchain and build on piv, flash over USB from vip. `--build-only` while vip is offline | `--help` |
| `scripts/pico-power-test [--leg read\|reboot\|shutdown]` | Does the Pico keep its 5 V through a host reboot or shutdown? Reads its own uptime before and after; `shutdown` needs the host powered on by hand | [uart-protocol.md](uart-protocol.md) |

## Measurement and bench

| Command | Does | Detail |
|---|---|---|
| `scripts/measure-core [--host] [--seconds] [--out] [--build-only]` | One Core's cost table, measured on the device under the lock with `namchaind` stopped; fragments in `build/<host>/measure/<stamp>/` | [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md) |
| `scripts/measure-rigs [--host] [--seconds] [--out]` | T2/T3: does the cost model predict whole rigs? | [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md) |
| `scripts/codec-noise.py <capture.wav> [--selftest]` | Codec noise floor from an `arecord` capture: DC, RMS and A-weighted, hum comb. `--selftest` checks the weighting | [codec-bringup-2c.md](codec-bringup-2c.md) |
| `scripts/codec-input-noise.py [--host] --state "…" [--arms engine,playback,alone]` | That measurement as one command under the lock; retries `pcm_read: Input/output error`; writes `bench-results/<date>-codec-input-noise/`. `--rebuild DIR` re-analyses without the pedal (`scripts/noise-document.py` is the page builder alone) | [codec-bringup-2c.md](codec-bringup-2c.md), [audio-dma-irq.md](audio-dma-irq.md) |
| `scripts/benchtest [--host] [--fake]` | The bench test: `pedal.benchtest` under the lock, its page with a lamp per block, and the audio helper. `--fake` runs it on the Mac with no pedal | [diagnostics.md](diagnostics.md) |
| `scripts/check-live-scenarios` | TLC-checks every `scenarios/` case (CI runs it) | [../scenarios/README.md](../scenarios/README.md) |
| `scripts/fleet check\|status\|serve` | Validate `fleet/`, read the Cores/CI/lab (changes nothing), or serve the private dashboard on this machine only | [operations-plan.md](operations-plan.md) |

**Write evidence into a repository's `bench-results/`, never `/tmp`** (rule 8).
