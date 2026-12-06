# The workspace

The pedal's software is eight repositories, and a session works on all of them at once. This page
says where they live, why they live that way, and what keeps the arrangement from rotting. It was
written on 2026-10-06, when they moved; the repositories are listed in `workspace.repos`.

## The shape

```
~/code.local/pedal/                        ← the folder a session is opened on. Not a repository.
├── .pedal-workspace                       the marker: how scripts find this root
├── AGENTS.md, CLAUDE.md                   installed from pedal.project/workspace-root/
├── .worktrees/<session>/<repo>/            per-session git worktrees
├── .cache/                                tool caches cloned in from $HOME (scripts/sandbox-cache)
├── pedal.project/                         pedal-science/pedal.project
├── namchain/                              pedal-science/namchain
│   └── vendor/NeuralAmpModelerCore/       declared submodule, rikkus/OptimisationWorkOnNeuralAmpModelerCore
├── ljoss/  rtpi/  NAMBench/  rigpa/  comms/  pedal-codec/
```

`workspace.repos` is the declaration this shape is checked against, and `scripts/workspace` reads
it.

## Why a container, and why it is not a repository

**One writable root per session.** The harness may read anywhere but writes only under the
directory the session was opened on — the cwd *is* the `workspace-write` root. There is no
additional-directory setting to configure, so the only way to give an agent all eight repositories
without asking each time is to open a directory that contains all eight.

**Not a repository, because that is where the mistake is always available.** A checkout inside a
repository is recorded as a gitlink — a pointer with no URL — and clones as an empty directory.
A repository at the root would be the one place guaranteed to contain everything and the one place
where `git add -A` costs the most. Without a `.git` there, the accident cannot happen rather than
being detected afterwards.

**Not ignored, and not submodules for the siblings.** Ignoring the children would hide them from
`rg` (measured: 178 files found normally, 7 with an ignore entry), which defeats the point.
Submodules would dirty the parent on every child commit, and a submodule of a local-only branch
clones to a state that cannot be fetched. A submodule is right for one thing only: a *vendored
dependency* at a pinned commit, which is what `namchain/vendor/NeuralAmpModelerCore` is.

## Starting from nothing

`scripts/bootstrap` makes the workspace from git and the network, with no key, account or existing
checkout: it clones `pedal.project`, and everything else follows from `workspace.repos`,
`workspace-root/` and `tools/git-hooks/`. Running it again repairs whatever is missing. It reports
missing tools, which installing is still by hand: `python3` for the service's tests, `cmake` and
`ninja` for the engine, `docker` for Pi binaries and cards, `gh` for pushing, `uv` for the bench
page, `rsync` for a Core.

## What each harness does with it

- **Open the workspace, not a repository inside it** — a session rooted at `namchain/` can read its
  siblings but not write them.
- **Claude Code** needs no configuration: no `additionalDirectories`, no settings file.
- **DeepSeek Harness** reads `AGENTS.md` and `CLAUDE.md` from the project root down to the cwd. With
  no `.git` above it, the workspace root is the project root, so its `AGENTS.md` loads first; the
  repository's own `AGENTS.md` loads as soon as a file inside it is touched. It does not expand
  Claude's `@import`, so `CLAUDE.md` contributes its import lines literally — they load anyway.
- **Cursor** is expected to read the root `AGENTS.md`.

## The guard: repositories inside repositories

A repository may be inside another **only when it is declared** — `git submodule add`, which
records the URL and pins the commit. `tools/git-hooks/` refuses a staged gitlink that nothing
declares, and refuses to publish a tip holding one. It is installed by machine, through an
`includeIf "gitdir:~/code.local/pedal/"` block in `~/.gitconfig`, so every checkout and worktree
under the workspace gets it and nothing else does. The failure to know: git ignores a missing
include target silently, so a renamed workspace loses the guard without an error —
`scripts/workspace check` is what catches that.

## scripts/workspace

| Command | Does |
|---|---|
| `check [--brief]` | Asserts the invariants below, one line per failure; `scripts/status` runs it with `--brief` |
| `apply [--dry-run]` | Installs `.pedal-workspace`, `AGENTS.md` and `CLAUDE.md` at the root from `workspace-root/`; idempotent |
| `clone` | Clones what `workspace.repos` declares and is missing, then its submodules |
| `add <url> <path>` | Adds a repository, refusing a path inside another and saying what to do instead |
| `root [--repo <name>]` | Prints the root, or one repository's path, by walking up for `.pedal-workspace` |

`check` asserts: the root is not a repository; every `workspace.repos` entry is present, a
repository, with the declared `origin`, and nothing else visible at the root; a submodule is
declared with a URL and checked out; no undeclared gitlink is in any index or `HEAD`; every
repository's `core.hooksPath` is the guard; the three root files match `workspace-root/`; no
worktree is registered outside the workspace; git-ignored nested repositories are reported as
information.

## Worktrees and tool caches

Two agents on one repository each get a worktree under `<workspace>/.worktrees/<name>/<repo>`:
hidden (so `rg` skips it), outside every repository (so it needs no exclude entry), inside the
workspace (so it is writable and guarded).

A sandboxed session cannot write `$HOME`, where uv and Playwright keep their caches, so the
browser step of `devices/common/test-pedald` cannot run there at all (and a fresh cache re-downloads
everything: 7m53s, still failing). `scripts/sandbox-cache` clones the Mac's caches into
`<workspace>/.cache/` and runs a command with `UV_CACHE_DIR`, `PLAYWRIGHT_BROWSERS_PATH` and
`UV_PYTHON_INSTALL_DIR` pointing at them. It is not a way round the sandbox for anything that is
not a cache.

## Adding the next repository

`scripts/workspace add <url> <path>` is the whole procedure: it refuses a checkout inside another
repository's tree and says whether to declare a submodule or ignore the path for that repository's
fetch script. A sibling lands at the root and is appended to `workspace.repos`, so `check` keeps
checking it.

## Alternatives that were rejected, and why

- **A repository at the workspace root, guarded by the hook** — reintroduces the mistake at the one
  level that contains everything, and puts `git clean -xfd` beside eight live repositories.
- **Submodules for the siblings** — dirties the parent on every child commit; pins a branch that is
  often local-only.
- **Ignoring the children** — measured search loss.
- **Opening `~/code.local` itself** — it holds fifty other projects, which would all become
  writable, and the workspace would have no boundary.
- **`danger-full-access`** — turns the sandbox off rather than answering the question.
