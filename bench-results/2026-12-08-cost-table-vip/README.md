# vip's cost table, re-measured (2026-12-08)

vip's `cost.json` was measured on namchain `894b67c` and kernel `…-numaemu1-trimmed`
(2026-10-08, [../2026-10-08-cost-table-vip/](../2026-10-08-cost-table-vip/README.md)). The card
built on 2026-12-08 runs namchain `d1aa45c` and kernel
`7.0.0-1017-raspi-realtime-numaemu3-dmaidle1-qled2-trimmed`, so `devices/vip/check` failed the
table as stale. This is that table measured again on what vip runs now.

**How:** `scripts/measure-core --no-build --out build/vip/measure/d1aa45c`, run from piv, with
`namchain-warm-bench` built from a worktree of namchain at `d1aa45c` in the image's container
(`devices/common/image/build-bench`). 15 units, namchaind stopped under the host lock and
restarted at the end. Merged with
`devices/common/cost-merge --device vip --engine-commit d1aa45c --kernel <the release above>`.

**Result:** every row is unchanged from October except IR.4096, which fits 46 copies instead of 45
(0.0217 of a core instead of 0.0222). One A2-Full is still **0.111** of a core (n=9).
`summary.txt` has all 14 rows; `fragments.jsonl` is the raw input; `out/` has each unit's output.
