# The pedal service

**Status:** design, 2026-09-28 (plan Phase 3.2). This decides what the service owns, where it
sits, how the library is stored and uploaded, how the footswitch and MIDI vocabulary is mapped,
and how it fails. It also answers the two questions [`uart-protocol.md`](uart-protocol.md)
deferred here: the MIDI channel, settled, and the relay's rule, proposed and yours to decide.
The service's v0 was `pedal-resume`, which **retired on 2026-10-04**; **v1 is `pedald`**, landed
the same day (783a8de, dcaf0e2), deployed on vip, and running against a live Pico — see "What is
staged" at the end. Since 2026-10-07 the
service also costs the bank through the engine's `rig.cost`, keeps the verdicts, and skips a rig
the engine would refuse when stepping ("The bank's verdicts (P5)", below). Since 2026-10-09 it
also holds the rig one footswitch press away warm in the engine and switches with `rig.switch`,
so a press is a handover rather than a compile ("The ready set", below). Since 2026-11-09 it is
**v4**, D17's ([pedal-owns-state.md](pedal-owns-state.md)): the pedal owns its rigs, banks, files and
catalogue, saves edits by itself, keeps the undo history, and tells every view what changed and why;
ljoss and rigpa are its views.

**Reviewed by Claude, 2026-09-28.** The comments are at the end (R1–R15). The text already
carries the changes they propose, and where a choice is yours, it says so.

**In short.** `pedald` is one process on the Core host, beside `namchaind` and never in its signal
path. It owns the library and banks, resume, autosave, undo, uploads, the catalogue's templates, the
pedal's id and name, and the footswitch/MIDI mapping; it serves an HTTP API and streams events
(`GET /events`); audio keeps working when it is down. **Read by task:** "What it is, and what it is
not" and "Beside the engine" for the shape; "Storage" and "Files (D17, O3)"; "The upload API";
"Resume"; "The event vocabulary, and the mapping tables"; "Failure modes"; "What is staged" and
"Implementing what is left, in order" for where the work is. Status: v4, D17.

---

## What it is, and what it is not

One process on the Core host (`piv` today, `vip` when it arrives), beside `namchaind`. It is the
pedal's control plane: the library and the bank on the device, resume, uploads, the mapping
tables, the Pico link, and the rig the footswitches reach next, held warm in the engine (M3,
"The ready set" below).

| Job | Owner |
|---|---|
| The rig document: library, editing, flattening into a graph | ljoss. **Superseded by D17 (2026-11-07):** the pedal (this service and `namchaind`) owns the documents, and ljoss and rigpa are views ([pedal-owns-state.md](pedal-owns-state.md)) |
| The running plan, ramps, transitions, the device and its health | `namchaind` |
| The library on the pedal, the bank, resume, uploads, the mapping tables | **the service** |
| Which rigs in the bank can play, and skipping the ones that cannot | **the service**, answered by `namchaind`'s `rig.cost` (below) |
| Which rig is held warm: the one a press reaches next | **the service** (D9, D10) |
| Holding it warm, and switching to it (`rig.warm`/`rig.cool`/`rig.switch`, M3) | `namchaind`, asked for by the service |
| The physical controls, the relay | the Pico (the display is the Core host's since D14: rigpa) |
| Audio | nobody in this table: no part of the service is in the signal path |

It never:

- touches ALSA, the codec, I2C, the render core or an audio buffer (D4, `CLAUDE.md`'s hard
  constraints);
- becomes the only route to the engine: the app keeps its direct protocol-2 connection (D2), and
  the person at the pedal keeps playing when the service is down;
- writes a file the engine is reading, or a byte outside `/var/lib/pedal` and the journal;
- treats itself as critical. **The service being down must never mean audio is down** (D4).

## Beside the engine, not in front of it

Decided: **beside**. ljoss keeps talking to `namchaind` directly (D2), and the service is a
second client of the same engine, not a gateway.

- Knob streams decide it. ljoss sends a patch every 10 ms while a control moves; a proxy would
  add a hop to every one of them and, worse, an upgrade or a crash of the service would
  interrupt live editing that the engine is happily serving. That is exactly the failure
  separation the service exists to have.
- The contract decides it too. Protocol 2 lives in namchain and its consumers link to it
  ([working-across-repos.md](working-across-repos.md), rule 2). Fronting the engine would create
  a second contract — a service protocol that proxies the first — with two places to evolve.
- What "in front" would buy is not worth it: one endpoint instead of two, one host to discover
  instead of a name with two ports, one token to store. Two ports on one host, one credential
  and one mDNS name (a debt-register item either way) cover the same ground, and a browser UI is
  a new client of the two existing contracts rather than a reason to build a third.

So the Core host has two listeners:

| Endpoint | Default | Protocol | Clients |
|---|---|---|---|
| `namchaind` | TCP 47810, token from `/etc/namchain/token` | protocol 2 (namchain's) | ljoss, `namchainctl`, the service |
| the service | HTTP 47820, same token | this document | ljoss, scripts, a browser later |

`pedal.benchtest` (`scripts/benchtest`) listens on HTTP 47830 with a token of its own while it
runs, and on nothing otherwise: it is started on demand and stops itself.

**The service reaches the engine over TCP at `127.0.0.1:47810`, not the Unix socket.** On Linux
a Unix-socket reply is one datagram, about 208 KiB with the kernel default, and `engine.assets`
or `engine.schema` is about 1 MB for a library of 1,500 impulse responses — the exact case
`docs/daemon.md` warns about. TCP has no such limit. The tiny calls pay for a length prefix, and
one transport is worth more than the prefix costs. (`namchainctl` over the Unix socket stays the
operator's tool.)

A consequence of being a network client: a document the service applies may name models and IRs
by **library id only**, never by absolute path (`path_refused`). That is the portable-rigs rule
anyway (D3), and the service refuses to *store* a rig document that contains an absolute path for
the same reason.

## The pedal's identity and its event stream (D17, O2)

The contract for what views read from pedald; `docs/pedal-owns-state.md` says why. Every route here
takes the same bearer token as the rest. Whatever the Bonjour announcement says, nothing here answers
without it.

**Identity.** `state/pedal.json` holds `{"id": <uuid4>, "name": <hostname>, "created": <UTC>}`. `pedald
seed` and `pedald run` both create it if it is missing, and the backup carries it, so a restored card
is the same pedal and a fresh card is a new one. A file that can't be read is moved aside to
`pedal.json.corrupt` and replaced, because an unreadable id can't be recovered by waiting.

| Route | Answer |
|---|---|
| `GET /pedal` | `{id, name, api: 2, service, require_guarded_http, engine: {port, protocol}, http: {port}}`. `protocol` is null until the engine has answered |
| `PUT /pedal {"name": …}` | Renames the pedal: 1 to 64 characters, no control characters. Answers as `GET /pedal` and sends a `pedal` event |
| `GET /events` | The event stream, below |

**Finding a pedal.** `/etc/systemd/dnssd/pedal.dnssd` announces `_pedal._tcp` on port 47820 under the
host's name, with TXT `api=2 engine=47810`. systemd-resolved serves it, which the Pi hosts already run
with MulticastDNS on, so no package is added; `pedal-device` restarts resolved when the file changes.

**`GET /events`** is Server-Sent Events: `text/event-stream`, one frame per event.

```
id: 3f2a91c0-17
event: action
data: {"cause": {"source": "footswitch", "kind": "cc", "a": 81, "b": 127, "label": "footswitch 2"}, "action": {"action": "load", "rig": "Clean"}, "result": {"ok": true, "rig": "Clean", "how": "warm"}}
```

- **The `id`** is `<run>-<sequence>` and is opaque to a client. `run` changes each time pedald starts, so
  an id from before a restart can't be mistaken for a position in this run's sequence.
- **Connecting:** with no `Last-Event-ID`, the stream starts with `hello`. With one this run's 512-event
  ring still covers, it continues with the events after it and no `hello`. With anything else (too old,
  from another run, malformed) it starts with `resync`, then `hello`. So a client holds what `hello` said
  plus everything after it, and treats `resync` as "drop what you hold".
- **Falling behind:** a client that has fallen more than the ring behind gets the same `resync` and
  `hello` on the same connection. A client that stops reading for 10 s is disconnected. Nothing is queued
  per client, so a slow client costs its own thread and no memory.
- **Keep-alive:** a `: ka` comment after 15 s with nothing else sent.
- **Who caused it:** a request's `Pedal-Client` header names the client; it appears as `client` in the
  cause of what that request does.

| Event | Data | Sent |
|---|---|---|
| `hello` | `{pedal, running, engine, bank, tuner}`: everything below as it stands now | On connecting, and after every `resync` |
| `resync` | `{}` | See above |
| `action` | `{cause: {source, kind, a, b, label, client?}, action, result}` | A trigger with something mapped to it did something, or could not. `source` is `footswitch`, `midi`, `panel`, `service`, `http` or `unknown`. `action` is the mapping's answer, null if no rig could play. `result` is `{ok, rig?, how?, reason?, code?, message?}`. A CC's release and a CC or PC with nothing mapped send nothing |
| `running` | `{rig, bank, position, bank_size, next, bypass, output_bypass, tuner, performance, recovery, load_id}` | The selection, rendered output route or another reported field changed. `tuner` is the tuner view. `performance` identifies temporary settings. |
| `tuner` | `{on, cause?}` with tuner state fields when available | The service mirrors the engine's confirmed tuner state in guarded mode. A local footswitch can dismiss it. `GET /tuner` reports that state and legacy `PUT /tuner` receives `unsupported`. |
| `engine` | `{reachable, state, health, mute, protocol}` | One of those changed. Counters are not events; they are on `/status` |
| `bank` | `{banks, bank}` | The banks' layout changed |
| `library` | `{library: "rigs", change: "put"\|"rename"\|"delete", name, to?}` | A file changed. Models and IRs join in O3 |
| `pedal` | `{id, name, api}` | The pedal was renamed |
| `saved` | `{rig, load_id, seq}` | The worker committed the preset and its history for this revision |
| `save_failed` | `{rig, load_id, seq, error}` | The captured revision still needs a successful write |
| `history` | `{rig, undo, redo}` | The working undo and redo counts changed |

**The HTTP server's limits** (`Server`, and `pedald.json` where a key is named). 16 connections in all
(`max_connections`) and 6 event streams (`max_event_streams`). Past the first, a connection is closed as
soon as it is accepted, with a journal line. Past the second, `GET /events` is 503 with `Retry-After`. 5 s
for a new connection's first byte, 30 s between requests on a kept connection. A handler answers JSON,
a `File` or a `Stream`. A request body is read when a handler asks for it: `request.body` buffers at most
`max_buffered_body` (1 MiB, the largest rig) and `request.stream` reads any size up to the route cap
without holding it, so an upload doesn't sit in memory (O3). A body nobody finished reading closes the
connection after the reply.

**Rigs stored over HTTP** may not name an absolute path, in any string a node holds: the engine's rule
for a network client (namchain `docs/daemon.md`, "Rig names and trust"), which it can't apply to a file
that is only stored and loaded later by name. `PUT /library/rigs/<name>` answers 400.

**The main loop.** One `select` over the UART and a wake pipe, and from O4 the engine's event socket. It
wakes for the link and the status poll, or when an HTTP thread hands it work. With no UART it sleeps until
the next thing is due. Anything that calls the engine runs on the loop: an HTTP route hands it over with
`on_loop`. The work queue is capped at the configured HTTP connection limit. A request waiting
more than 10 s expires before it starts. Live mutation routes report 503 with
`outcome: "not_started"` when refused, and 504 with `outcome: "unknown"` if a started call outlasts
the wait. The latter can still change the pedal. The end-to-end live deadlines and outcome queries
belong to the [D17 revision](pedal-owns-state.md#freshness-timeout-and-reconnection).

## The process

- `pedald`, Python 3, standard library only. The service is control-plane I/O: a 1 Hz status
  poll, a 115200-baud link, a handful of HTTP requests. Python is what `pedal-resume` is written
  in, what the user reads when something is wrong, and small enough for `vip`'s 1 GB.
- `pedald.service`: `Wants=namchaind.service` and `After=namchaind.service` (it follows the
  engine and never holds it up), `Restart=always`, `RestartSec=2`, `Nice=10`,
  `IOSchedulingClass=idle`, `CPUAffinity=0` — the one housekeeping core. Cores 1–3 render: 3 is the
  active render core, 1 and 2 keep rigs warm, and the audio interrupt is delivered to core 1, a
  render core that is never the active one (`devices/vip/rootfs/etc/pedal/tune.conf`; the rules are
  in [managing-processing-power-and-optimising-for-fast-switching.md](managing-processing-power-and-optimising-for-fast-switching.md)).
  It runs as its own user, sandboxed: see Security (R11).
- `/etc/pedal/pedald.json`, JSON like `namchaind.json` and with the same rule: an unknown key is
  an error, not a shrug. Keys: the UART device and baud, the HTTP bind/port, the size caps, the
  log level. The engine's port and token file and the three roots are read from
  `namchaind.json`, as `pedal-resume` reads them, so each has one home (R12). `devices/<host>/`
  installs it like the rest of the appliance configuration.
- `require_guarded_http` defaults to false during the rollout. When true, `POST /event` and
  selection, bank and history writes using the legacy request shapes return HTTP 409 with
  `code: "unsupported"`. Use a current selection permit and load for `PUT /running`, a current
  bank revision for `PUT /bank`, and the guarded request for Undo and Redo. Rename, delete and
  copying a stored preset require the observed preset revision. A copy of the playing preset
  requires the observed load and sequence. For `PUT /library/rigs/<name>`, use `If-Match` to
  replace an observed revision or `If-None-Match: *` to create a preset only if the name is free.
  A compound library operation can commit its file change and separately report `unsupported`
  for an unguarded selection. Physical input continues through UART.
- The resume job folds in. `pedald seed` stays namchaind's `ExecStartPre` (a one-shot that must
  run before the engine starts); `pedald run` is the service. `pedal-resume.service` retires
  when `pedald.service` lands, so there is one writer of `last.json`, not two.
- Logs go to the journal. **Nothing goes on the UART that is not a protocol frame** — the
  contract says so; the UART is not a debug port, and the Pico's USB console is where the
  firmware talks.

## Storage

```
/var/lib/pedal/                      # the roots namchaind.json already names
├── library/
│   ├── models/<id>.nam              # every .nam under the root is a model (namchain docs/assets.md)
│   ├── irs/<id>.wav | <id>.nam      # every .wav/.nam under the root is an IR
│   └── rigs/<name>.json             # saved documents; last.json, last.prev.json reserved
└── state/
    ├── bank.json                    # banks, their rigs in order, the last position
    └── midi-map.json                # triggers (PC, CC, the footswitches) → actions
```

- **Writers.** The service owns every write under `/var/lib/pedal` (D17, O3): `pedald seed`, which
  is root, gives it `models/`, `irs/` and `cache/`. The operator may drop files in by hand. Nothing
  watches the directories and nothing scans on a timer (the engine's rule): a file appears via
  `POST /library/refresh` or a reboot. A rescan by anyone is followed, because `engine.status` carries
  the scan's number.
- **Uploads stage, then link.** The bytes go to `.upload-<random>.part` at the top of the root, are
  fsynced, and are linked into place. The engine's scan skips dot-names, so a half-written file is
  invisible, and a link fails if the name is taken, so it can't replace anything. Folders are made
  only then, so a refused upload leaves none. A restart removes staged files a power cut left.
- **Writes are atomic in the `pedal-resume` way** — temp, fsync, rename, fsync the directory —
  for the library and for `state/`. A power cut costs the upload or the last few seconds of
  edits, never a good file.
- Everything the service writes lives under `/var/lib/pedal`; `/etc/pedal` and `/etc/namchain`
  are configuration installed by `devices/`, and Phase 4's overlayroot is the reason.
- `devices/<host>/backup` takes `/var/lib/pedal` less `library/models` and `library/irs`, so
  `state/` is covered as soon as it exists and **`library/rigs/` is covered too** (2026-10-05):
  `last.json`, `last.prev.json` and every stored rig have no other copy, and it is small (12 KB for
  the two resume files, against 15 MB of models and 142 MB of IRs, R13). `var/lib/pedal/cache` is left
  out too, since it can be worked out again. Soak results belong in `bench-results/` (rule 8).
  Excluding `var/lib/pedal/soak` reduced the maintenance archive from 4.9 MB to 250 KB.

## Resume

- **Boot.** After replaying unfinished preset commits, `pedald seed` reads the playback
  checkpoint and regenerates `rigs/last.json` for namchaind. An invalid checkpoint falls back to
  the selected stored rig when available, then another valid library preset or the factory
  default. The older `last.json` and matching hash-only `state/resume.json` are read on migration.
- **Checkpoint.** `state/resume.json` format 2 holds the selected rig, applied document, the
  engine load and sequence, and the classified temporary values in one checksummed atomic
  record. A worker reads `rig.get` with `checkpoint: true` on its own connection and writes
  away from the control loop. The scheduler aims to capture after 2 s of quiet or 5 s of
  sustained change, with 1 Hz polling. A busy renderer or unavailable storage is retried.
  `last.json` and `last.prev.json` are engine-readable projections. A power loss during a
  projection leaves enough information to regenerate it at boot.
- **Recovery.** Temporary values come from provenance at the same applied load and sequence.
  If the engine moves between the follower observation and the capture, the worker may keep
  the newer sound at the maximum interval, with provenance marked incomplete. On restart,
  differences without a verified cause stay in playback and do not enter the preset or undo.
  Unverified structural differences pause preset autosave for that load. A new selection uses
  the stored preset (or an in-memory working revision with a pending commit in the same run).
  The `running` event names the recovery status and its load for the views.
- **Tuner nodes.** Client nodes marked `meta.ephemeral` are removed with their connections
  healed before checkpointing. The pedal resumes with the rest of the signal chain.

- **Position.** The running document is the truth, and `state/bank.json` holds the last position
  as a hint. At boot, and after any change the service didn't make, it finds the rig's place by
  the document's own name (`engine.status`'s `rig_name`) in the current bank, starting from the
  hint. A document whose content differs from the library's copy is the same rig, **modified**
  (the panel can mark it), not a rig with no position: matching by content would lose the bank
  the first time a knob moved after a save (R3). Names are unique in the library: the upload
  API refuses a second rig with a name it already has. A name the bank doesn't have — an
  app-applied rig not saved to the library — is `rig_index` -1 in `STATE`, and from there
  `rig_up` and `rig_down` step from the hint's position.

## The upload API

HTTP/1.1 on 47820, JSON, `Authorization: Bearer <token>` on every request, `Content-Length`
required (no chunked bodies). This is the API the debt register's "no way to upload from the
app" and ljoss's "send to pedal" were waiting for.

| Method | Path | Body | Answer |
|---|---|---|---|
| `GET` | `/status` | — | service version and uptime; engine state, health, generations and the warm set; the link; the bank, the position and the verdicts; library counts |
| `GET` | `/catalogue` | — | the block templates this engine can play ("The catalogue") |
| `GET` | `/library/models`, `/library/irs` | — | `{kind, scan, readable, error, hashing, files}`: the engine's `engine.assets` scan, plus each file's `sha256` and `metadata`, without `path` ("Files") |
| `GET`, `HEAD` | `/library/models/<file>`, `/library/irs/<file>` | — | the file, with its sha256 as the `ETag`; a matching `If-None-Match` is 304 |
| `GET` | `/library/rigs` | — | `{"rigs": [{name, modified, size, revision}], "running": name or null}`: the library's rigs by name, and the one the engine runs (by its file, or by the document's name after a boot resumed `last.json`) |
| `GET`, `HEAD` | `/library/rigs/<name>` | — | the document, with its quoted revision as `ETag` |
| `PUT` | `/library/models/<file>` | the `.nam` bytes, with `If-None-Match: *` | 201 and `{id, relative, size, sha256, metadata, scan}`; a declared rate other than 48000 is 422 |
| `PUT` | `/library/irs/<file>` | the `.wav` or `.nam` bytes, with `If-None-Match: *` | the same; any rate is stored — `nc.cab.ir` resamples 44.1/96 kHz, and the engine refuses at compile time what it cannot use |
| `PUT` | `/library/rigs/<name>` | the document, with `If-Match` for conditional replacement or `If-None-Match: *` for create-only | 201 for storage, 412 for a failed precondition. Absolute model/IR paths and conflicting names are refused. |
| `DELETE` | `/library/rigs/<name>` | `{if_revision?, selection?}` | 200 with the library and bank results, 412 for a stale revision |
| `POST` | `/library/rigs/<name>/rename` | `{"to": name, "if_revision"?: revision}` | 200 with the library and bank results, 412 for a stale revision |
| `POST` | `/library/refresh` | — | `{scan, files_parsed, models, irs}` (the service does it after every upload anyway) |

A preset revision is the opaque identity of the file generation seen in the library listing or
document response. Replacement and autosave both advance it, even when the new file has the same
public document. `pedald` checks the revision again under the file writer lock. If it changed,
the client gets 412 and refreshes the library for a new decision. Clients carry the revision
originally shown when the player opened a rename or confirmation dialog. Unconditional requests
remain available during rollout.

- **A path names a file, and the id follows from it** (`assets.md`: the path under the root, less
  the extension). `PUT /library/irs/v30/57-cap.wav` stores the IR whose id is `v30/57-cap`.
  UTF-8, `/` separates group from name, and the extension is required: `.nam` for models,
  `.wav`/`.nam` for IRs. An upload that would give an id a second file (`cab.nam` beside
  `cab.wav`) is refused, because a document names the id and couldn't say which (R9). Refused
  too: absolute paths, `..`, empty or dot-leading components, control characters, backslash,
  over 200 characters. Every write path is resolved and checked to be under its root before
  anything is created. Rig names follow the same rules without the `/`; `last` and `last.prev`
  are reserved.
- **Rigs (landed 2026-10-09, for rigpa).** A rig is `rigs/<name>.json`, and its document's
  `name` must equal `<name>` (a document without one takes it). Names that differ only in case
  are one name, because the Mac's filesystem says so. A rename writes the new file before the
  old one goes; a change of case only is a rename in place. Deleting a rig is allowed, unlike a
  model or an IR: nothing else in the library names a rig, and the bank is updated with it. The
  routes write files on the server's threads and queue the change; the loop then rewrites
  `bank.json` for a rename or a delete, rebuilds the bank keeping its rig, and drops the changed
  rig's cost verdict. The MIDI map's names are not rewritten: it has no endpoint yet.
- **A file is never replaced, and is never deleted** (D17): nothing here offers either. An upload
  that doesn't say `If-None-Match: *` is 428, an existing path is 412, a second file for an id or a name
  differing only in case is 409, and so is a path being uploaded right now. Over ssh is the escape hatch.
- **Caps** (configurable): a model 16 MiB, an IR 64 MiB, a rig 1 MiB (the engine's own TCP
  request cap). The cap is checked from `Content-Length` before the body is read (413), and so is
  free space with `statvfs`: a card that would keep less than 64 MiB, counting what other uploads have
  promised, is 507, so an upload can't stop the rig being saved. `Expect: 100-continue` is answered
  only when reading starts, so a refusal costs the client no upload.
- **A rescan follows each upload**, and `scan` in the reply is its number. With the engine down the file
  is still stored, `scan` is null, and the next scan finds it.
- **A model's rate is the one thing the service refuses on.** The engine cannot resample NAM
  models (debt register), so a model that declares a rate other than 48 kHz is refused, quoting
  the rate it declares; one that declares none is stored, and the engine's load is the final
  word. The service reads the same header sniff the engine's scanner reads, and it never loads a
  model either. The rate follows the weights, at the end of the file (`assets.md`), so the check
  runs on the staged file, before the rename, not at the door.
- **Rig documents are stored, not applied** (**superseded by D17**, 2026-11-07: the pedal owns the
  document, and pedald saves what the engine plays: "Keeping the rig"). The app owns the document and applies it to the
  engine itself (D2). The library entry is what the bank and the ready set can name, and what
  the resume snapshot is compared against.
- **An empty bank means nothing happens** (found 2026-10-10, measuring T11): with the library
  synced and no bank set, `/status` reports `banks: [[]]`, `size: 0`, and the service warms nothing
  (`warm_decision: idle`, `wanted: null`) because nothing is one press away — and a footswitch press
  finds no neighbour to step to either. Banks are explicit and the endpoint that sets one is not
  written, so the default matters before the API lands: **a service with a library and no bank has one
  bank, and it is the library**, with an app's own banks taking precedence once `PUT /bank` exists.
- **Banks and the map have no endpoint yet.** Until v3 adds `GET` and `PUT` for `/bank` and
  `/midi-map`, `bank.json` and `midi-map.json` are written by hand. With no `bank.json`, the bank
  is the library's rigs by name, eight to a bank, so v1 works with nothing configured (R15).

## Files (D17, O3)

The engine's scan is the library's list, and pedald keeps the latest one. It takes a new one when
`engine.status`'s `assets.scan` moves, whoever moved it, so a listing never asks the engine anything.

- **The hash and the metadata** are worked out on one thread, `pedald-hash`, and kept in
  `cache/hashes.json`, keyed by path, size and mtime. A second listing and a restart hash nothing. A file
  not hashed yet is `sha256: null`, `hashing` says how many, and a `library` event says when they are done.
- **`metadata` is the `.nam`'s own**, found without parsing the weights: the last `"metadata"` key, since a
  slimmable model repeats it for each model it holds, and the file's own follows them. Over 4 KiB it is null.
- **A download hashes the file if the thread hasn't**, and takes the size and the mtime from the disk.
  A symlink that leaves the root is 404.
- **Events.** `library` carries `{library: "models"|"irs", change: "added", id, relative, sha256}`, then
  `{library: "files", change: "scan", scan, models, irs}`, and `{library: "files", change: "hashed", files}`.
- **After `scripts/sync-library`.** It is gone. The Mac's library reaches a pedal through these routes:
  ljoss's "Compare files…" once O8 lands, and `curl -T` until then. A host with no pedald (pro, zap) is
  copied to by hand with `rsync`.

## The catalogue (D17, O3)

`GET /catalogue` answers `{format, checked, templates, refused}`. A template is one of ljoss's 27 playable
blocks, from `pedald/templates.json`. **That file is their one home**, written by ljoss's
`Tools/export-templates`, and is checked against `engine.schema` when an engine connects: a block whose
type, parameter, option or range this engine lacks moves to `refused` with its reason. `checked` is false
until an engine has been asked.

```json
{ "id": "eq.lowcut", "name": "Low Cut", "subtitle": "Clean up the mud", "category": "eq",
  "sources": ["bass", "guitar", "vocal"], "symbol": "line.3.horizontal.decrease",
  "nodes": [ { "slot": "cut", "type": "fx.filter.cut", "fixed": {}, "assets": {} } ],
  "controls": [ { "id": "freq", "name": "Frequency", "kind": "continuous", "min": 20, "max": 500,
                  "default": 80, "unit": "Hz", "slot": "cut", "param": "low_cut",
                  "transform": { "kind": "direct" }, "engine_range": [10, 2000] } ] }
```

- **`nodes`** are in signal order, the first's input the block's and the last's output the block's.
  `assets` names each parameter that needs a file, and which kind (`model` or `ir`): a block is not added
  until it has one, so the pedal never holds a half-made block.
- **`controls`** leave out interface-only knobs, so nothing here does nothing. A control's `kind` is
  `continuous`, `stepped` (with `step`) or `options` (with `options`). A range is cut to `engine_range`
  when the knob's number is the engine's, and an option the engine lacks isn't offered.
- **`transform`** is one of `direct`, `knob_decibels` (`span`), `knob_fraction` (`top`), `knob_attenuation`
  (`floor`), `multiplied` (`by`) and `option` (`map`). Each inverts (`catalogue.to_engine`, `from_engine`),
  so a knob's position comes from the engine's value and nothing extra is stored.

**`meta`: what the apps write in the engine's document, and the engine keeps without reading.**

| Where | `meta` | Means |
|---|---|---|
| A template's node | `{"template": "eq.lowcut", "slot": "cut"}` | which block it came from |
| A lane's gain node | `{"kind": "lane_gain"}` | the level of a split's lane, not a block |
| A chain | `{"source": "guitar"}` | the chain's instrument |
| The document | `{"layout": …}` | how an editor draws it |
| The tuner's node | `{"ephemeral": "tuner"}` | a view, and never part of a saved rig |

Ids stay as both apps write them today: an element's is the block's id, and a node's is `<element>-<slot>`.

## Keeping the rig (D17, O4)

The pedal, not an app, owns the stored rig. pedald follows the engine on a second connection (named
`pedald`, subscribed to `rig` and `params`), so it sees every change and who made it.
On an engine with `live_params`, the follower asks for each parameter revision as a complete frame.
This preserves a preset edit followed shortly by a performance adjustment to the same parameter
while the follower is connected. Guarded updates carry the engine's classification.
The D17 revision tracks durable outcome recovery after a stream gap.
[Implementation milestones](pedal-owns-state.md#implementation-milestones)

**Three things are held** (`running.py`): the document as played, the document as stored, and the
**overlay**, which is the values that differ only because of a performance. A key is
`(chain, node, parameter)`, and a node's `bypass` parameter enables or disables that block. What is saved
is always the stored document.

| The change | Treated as |
|---|---|
| A rig loaded or switched to (`rig.load`, `rig.switch`, a SIGHUP, startup), by anyone | another rig: the overlay is cleared, and stored is the library's file |
| pedald's own, tagged `perf:*` | performance: its keys join the overlay, or leave it if they are back at the stored value |
| pedald's own, tagged `undo`, `redo` or `rename` | bookkeeping: pedald has already changed stored |
| From a named client | an edit: its keys leave the overlay, it is an undo step, and it is saved |
| A whole document from a named client | merged key by key: an overlay key it left at the performance value stays in the overlay, and anything else is an edit |
| A document with another name, by `rig.apply` | another rig; if the library has that name, the differences from the file are an edit |
| A tuner's mount | nothing, once ephemeral nodes are stripped |
| From an unnamed client | foreign: shown and never saved. Values join the overlay. A structural change stops saves until another rig loads |

Parsing happens on the follower's thread, so a large document doesn't hold up a press.

**Autosave.** After 1 s of quiet, or when switching away, pedald hands a working preset and its
undo and redo stacks to a storage worker. The worker writes a durable recovery record under
`state/preset-commits/`, publishes the preset and history files, and removes the record after
both writes complete. Startup replays an interrupted record. If a write fails while playing,
`save_failed` identifies the affected revision and the worker retries with bounded backoff.
`saved` identifies the captured rig, load and sequence that reached storage. On a compatible
engine, selecting a rig with a pending write activates its in-memory working preset and uses
its matching history. `pedald.json` controls whether autosave runs.

The [playback checkpoint](#resume) is independent of the preset and history commit.
After restart the latest complete preset and undo pair remain the editing baseline.

**Preset identity for edit recovery.** Each library upload or replacement receives a new opaque
identity. Existing files acquire one when first identified. Renaming or committing a working
preset preserves it. The identity is stored in the file's metadata so the preset and identity
survive the same write interruption. App-facing library reads omit this reserved metadata.
Replacement starts with the new preset's own history. A rename publishes the existing history
with the preset before removing the old name. An identity duplicated across files is unresolved.

With `retain_edit_outcomes` enabled on the engine, the service binds a verified preset identity
and graph to the current load. A checkpoint can carry that identity through engine restart.
The exact feed provides applied preset edits, complete numeric batches and structural changes,
including edits that landed while the service was away. The service processes a bounded page
at a time. It verifies the preset identity and graph and follows retained graph revisions in
order. In a structural edit, controls left at their playing values keep their existing preset
values. A graph change and any parameter changes it made reach the working preset and undo
together. Subscribed document events carry the feed position and update the playing view.
The history records the exact covered
positions for that engine run. A later service restart can recognise committed edits even when
their acknowledgement never reached the engine. If the original identity or graph cannot be
established, the service records and reports the unresolved outcome before acknowledging it.
An engine restart can lose outcomes that only existed in its memory. An unverified playback
checkpoint keeps the recovered sound separate from the saved preset and undo.

With `edit_recall`, a managed preset selection checks the target's own outstanding edits at the
engine. This applies to footswitch, MIDI and app selections. A file recall waits for durable
coverage to be acknowledged. A verified working preset can be recalled while its save is still
pending, with the matching history and a fresh load. A candidate must include the latest edit
for that target. If it is still catching up, the engine replies `edit_recovery_pending` and
keeps the current rig and bank position. The player can select another preset or make a fresh
request once the edit has been replayed. Guarded warm reuse also checks the candidate against
the file, so a previously played performance adjustment cannot return with the preset.
[Engine recall contract](../../namchain/docs/daemon.md#retained-applied-edit-feed) ·
[Rapid-recall scenario](../scenarios/cases/rapid-recall-awaits-applied-edit.json)

**Undo** (`history.py`). One history per rig, `state/history/<rig>.json`, of node-level deltas, each holding both
directions. It is written with each autosave, moves with a rename and goes with a delete. One step is one gesture
(a tag `gesture:<id>` on the requests), or a run of edits to the same control with gaps under 1.5 s. The specified
limit is [10,000 steps per rig](pedal-owns-state.md#preset-saves-undo-and-restart). With
`live_history`, clients submit the observed load, document sequence and history head together
with the latest selection permit and a fresh intent ID. The head is opaque and scoped to the
service instance and preset version. If another client moves the head or the request misses the
deadline, the service returns 409 and the client reads again. A timeout without a known renderer
outcome returns 504 `outcome_unknown`. Read confirmed feedback before offering a new Undo or Redo.

The service previews the stored preset change, reapplies valid performance settings, and sends a
guarded `rig.apply`. It moves the history cursor when it folds the renderer's retained adoption
into the working preset. The response reports `status: "applied"` and `persistence: "pending"`.
`saved` confirms the later commit of the preset and history together. Replay restores an adopted
step across a service restart, even if the original HTTP response was lost. The optional
load-and-sequence request body remains available for engines without `live_history` during rollout.

| Method | Path | Body | Answer |
|---|---|---|---|
| `GET` | `/running` | — | `{rig, in_library, modified, performance, seq, load_id, undo, redo, history_head, history_pending, save_pending, save_failed, recovery}` |
| `PUT` | `/running` | `{"rig": name}` | the footswitch's path, with the cause `app`: 200 and the result; 404 for no such rig, 409 if the engine's verdict is `over` |
| `GET` | `/bypass` | — | Renderer route and, when an action can be offered, a short-lived `permit` |
| `PUT` | `/bypass` | `{on: bool, permit}` | 202 for a queued route change, 409 for stale or expired intent. Read the resulting route from the running stream or `GET /bypass`. |
| `GET` | `/tuner` | — | `{on: bool}`: whether the tuner is up |
| `PUT` | `/tuner` | `{"on": bool}` | 200 `{on}`; 400 unless `on` is a boolean. Publishes `tuner` to every view |
| `POST` | `/undo`, `/redo` | `{if_load, if_seq, if_history, permit, intent}` | Applied result with load, sequence and counts. Read the new head from `history` feedback. 409 for a refused command, 504 for an unknown outcome |
| `GET` | `/history` | — | `{rig, load_id, seq, history_head, history_pending, undo: [steps], redo: [steps]}`, most recent first, each `{at, client, keys}` |
| `POST` | `/library/rigs` | `{name, from: null\|rig\|":running", document?, load?, from_revision?, if_source_load?, if_source_seq?}` | 201 for a new, duplicated or migrated rig. A named source can require its durable revision. `":running"` copies the current working preset without performance and can require the observed load and sequence. 412 if a supplied precondition changed. |
| `GET` | `/bank` | — | `{banks, bank, rig}` |
| `PUT` | `/bank` | `{"banks": [[name, …], …]}` | 200; 400 unless every name exists, no bank is empty and none holds more than 8 |

A **rename** also renames the running document, its history and its bank entries. **Deleting the playing rig** moves the
pedal to its bank neighbour, as a press would, and removes its history.

**Events.** `running` gains `modified` and a real `performance`, a list of `{chain, node, element, param}`.
`saved` identifies the observed revision and load with `{rig, seq, load_id}`. History uses
`{rig, undo, redo, load_id, seq, history_head, history_pending}`.

**Two new map actions** (`state/midi-map.json`). `{"block": "<element>"}` on a CC toggles that block's bypass, on the press.
`{"param": {"element", "slot", "param"}}` on a CC drives one rampable parameter across its schema range. Both are
performance changes, so they show in every UI and leave the saved preset intact.

## The event vocabulary, and the mapping tables

The UART contract fixes the vocabulary (`kind`, `a`, `b`) and says the service's tables key on
`kind`, never on `source`. This is the policy those tables implement.

A **bank** is 4–8 rigs the footswitches step through, in order (`bank.json`); the last position
is remembered. The **ready set** is the rigs the footswitches reach next — the rig one press
away, in the direction the player last stepped (D10, amended 2026-10-09): the service derives it,
holds it warm in the engine, and it is neither the bank nor "everything MIDI could jump to",
which is unbounded and is a catch-up (P8) rather than a switch.

| Kind | Default action |
|---|---|
| `rig_up`, `rig_down` | step through the current bank, wrapping at the ends, **skipping unusable rigs** |
| `rig_select` | index within the current bank, refused if that rig is unusable |
| `bank_up`, `bank_down` | the next/previous bank, landing on its first rig |
| `bank_select` | that bank, its first rig |
| `bypass_set`, `bypass_toggle` | set or toggle the output route. The right-hand footswitch hold sends `bypass_toggle`. |
| `cc` | the map: an action, or a parameter on the running rig (below) |
| `pc` | the map: an action, usually a rig **by name**; the jump may move the bank window, and the ready set follows the position it lands on (a jump outside the neighbours is a catch-up) |
| `expression` | reserved — mapped like `cc` if the expression jack survives the debt register |

**Skipping is part of stepping (P5).** Every action that lands on a rig — `rig_up`, `rig_down`,
`rig_select`, a bank move, a map entry by name — refuses a rig the engine says is `over`, logs
which rig and why, and does nothing else: `next` walks on to the next rig that can play, and a
bank where no rig can leaves the position and the player's rig exactly where they were. The
position is never moved onto a rig that will not play, because a rig the engine will refuse is
not a place to be. A rig with no verdict yet is usable here (see "The bank's verdicts"): the
mapping skips only what the engine has refused, and `rig.switch` is refused by the engine itself
if it comes to that. The same walk decides the ready set, so a rig held warm is a rig a press
can reach.

**Timed preset selection (D17).** With a `live_selection` engine, pedald resolves a physical
trigger against the confirmed bank and submits the target with the outgoing load and the
original trigger deadline. A renderer receipt and a terminal outcome are separate. The
service keeps the previous bank position while the switch is pending and confirms the new
position from adoption. A second selection during this window receives `selection_pending`.
The service continues to process mapped parameter movement and output bypass. The initial
250 ms trigger window is for development. The production window depends on measurements at
the pedal output.

ljoss and rigpa pick named presets through `PUT /running`. A `selection` event on the
service stream gives both apps a short-lived permit, the observed `load_id`, the
`bank_revision` and the lifetime in milliseconds. The apps attach the permit they held
at the click, `if_load`, and a unique `intent` to the preset name. Pedald checks the
permit, current load, bank and library context. A request with an expired permit
needs a new click. The loop keeps serving events while the HTTP request waits for a
terminal renderer result. An applied reply identifies the new load and document
revision. The apps follow the engine and service to update the confirmed preset.

`GET /bank` and the bank event carry the order's opaque `revision`. A caller can send
`if_bank_revision` with `PUT /bank` to guard the update. Before writing a changed order,
pedald asks the engine to withdraw an unresolved physical selection. If withdrawal wins,
the playing rig keeps its place in the new order wherever it appears there. If the renderer
has already adopted the selection, pedald first reconciles that selection and then places
the rig in the new order. An unresolved claim returns `selection_pending` and leaves the
order in place. `GET /running` and the running event expose `selection_pending` while the
service waits for confirmation.

If writing the bank file fails before it is replaced, the order stays the same and the
request returns `bank_storage_failed`. If the file was replaced and the directory sync
failed, the service reports the visible order with `bank_storage_unknown`. Repeating that
order attempts the durable write again.

**Library operations with a live effect.** The control loop reserves the affected preset names
before the HTTP worker writes a file. It asks the renderer to withdraw any pending selection
of those names. Physical input can still select unrelated presets during the file write.
After the file work, the control loop reconciles the bank and the renderer before changing
the order.

A create with `load: true` or a delete of the active preset can carry a `selection` object
containing `permit`, `if_load`, and `intent`. The service checks that context when it starts
the operation and again before initiating the switch, allowing for the operation's own library
and bank changes. The live deadline comes from the original permit. If the file or bank
commit outlasts it, the stored operation succeeds and the playing preset remains active.
Deleting the active preset can therefore leave its sound playing with the preset absent
from the library until the next confirmed selection.

The reply reports `library.status`, `bank.status`, and the requested `selection.status`
separately. A committed file can accompany a failed bank write or a refused switch.
`bank.status: derived` means the default order followed the library change. A timed
selection reply reports `applied` only after adoption and includes the new load. Both
apps keep their playing indicators on the state they receive from the pedal.

- **The map goes from a trigger to an action** (R8). A trigger is `pc` *n* (with its bank) or
  `cc` *n*; an action is a rig by name, a bank, any kind in the table above (`rig_up`,
  `bypass_toggle`, …), or a parameter. A MIDI controller's "next" button arrives as a `cc` or a
  `pc`, and has to reach the same action as the footswitch: the service is the one place that
  knows the map, so this is where the two meet.
- **The footswitches are triggers too** (`uart-protocol.md` draft 2, U8 — **decided 2026-10-06**).
  They send `cc` 80, 81 and 82, as a MIDI controller would, and the default map sends 80
  to `rig_down` and 81 to `rig_up`, with 82 the assignable one. Assigning it is a line in
  `midi-map.json`: a rig, a bank, a toggle. No new kind, no protocol change, and the same line
  serves a MIDI pedal sending the same controller. The Pico **takes a short press on release**
  (the release sends 127 then 0), so a hold is not first a tap; the service still acts on the
  127. A hold on the right-hand switch (cc 80) sends `bypass_toggle` and the service enters its tuner, which mutes
  the rig until there is a relay; while the tuner is up a switch press leaves it and is consumed,
  so tuning never also changes rigs. `source` stays on every event, so a map that wants a
  footswitch to mean something different from the same controller over MIDI can key on it
  without a wire change. The firmware half is 3.5's; the map here already does it.
- **Names, not indexes, in the map.** A PC entry names a rig; indexes are positions in a bank and
  a reordering must not silently repoint a MIDI pedal. `pc` may name a rig in another bank: the
  window moves to that bank and that position. A rig in no bank is legal — it joins the ready
  set, and the panel shows the name with `rig_index` -1.
- **A continuous controller drives only a rampable parameter** (R7): a MIDI knob or an expression
  pedal sends a `rig.patch` `set_param` for the latest observed sample of that control and load.
  Forward UART samples as soon as the loop drains them. On an engine advertising `live_params`,
  use the guarded physical handoff, and leave a lost receipt unresolved. The HTTP event route
  shares the map and sends its samples at most every 10 ms through the legacy parameter path.
  MIDI has no release to commit on. A parameter that isn't rampable takes a switch-type trigger, a `cc` read
  as on or off at 64, or a `pc` — and one structural patch per change.
  [Guarded engine handoff](../../namchain/docs/daemon.md#guarded-live-parameter-handoff)
- **Bank select from MIDI** is CC0 (the convention: bank, then PC); CC32 is ignored — 128 banks is
  enough, and one rule beats two.
- **Unmapped `cc`** is acknowledged (the frame-level ACK is what the Pico needs) and counted;
  a learn UI can read the recent list later.
- **A CC's target** is an `element` (and optionally a `role`) plus a parameter, learned from the
  running document and checked against `engine.schema`. An entry that resolves to nothing is
  refused with what exists (logged, and in `/status`), never silently ignored.
- **MIDI channel: decided, ignored.** One controller today, and the vocabulary has no field for
  it. When a second controller on another channel matters, the cheap fix is the reserved `CFG`
  message: the service — which owns the map — tells the Pico which channel to keep, and the Pico
  filters in firmware. No event change, no version bump until it is needed.

## The relay, bypass, and what the panel shows

The current output bypass is an engine route shared by UART and the service. The right-hand
hold toggles it. For remote control, `GET /bypass` offers one change against the observed engine
run and route revision. The service uses its followed state and withholds offers when that state
is stale or a route change is still pending. An offer is single-use and lives for 500 ms in the pedal clock. A
physical command advances the route revision. The engine checks the deadline again before
rendering, allowing for a render period and the device output buffer. An expired change leaves
the route as it was. These values are provisional until hardware timing is measured.

ljoss reads offers in advance for the displayed pedal. A button press uses the offer it already has
for the displayed run and route revision. When route feedback stalls, the control pauses and a
press during the gap stays discarded after feedback recovers.

The `output_bypass` object carries the requested and rendered selection, the last queued
`revision`, the `resolved_revision` and whether it expired. The `render_route` is `rig`, `dry`,
`muted` or `unknown`. It describes the renderer, with earlier audio still able to be in the
playback queue. Apps read it from the running stream. A remote bypass action needs the dedicated
route with a fresh offer. UART and mapped physical inputs use the local command. Bypass is scoped
to the engine run, with rig output as the default on engine startup.

A `cc` may map to `{"hold": "output_bypass"}`. A UART 2.1 CC at or above 64 requests dry
output for that hold. Its matching release below 64 restores the renderer's current latch.
The supported inputs are MIDI CC switches and the two on-pedal switches that report actual
press and release edges. CC 80 on the pedal keeps its tap and long-press behavior. The service
matches release by input session, source and CC. A link reset ends the session's hold, and
closing the service's engine connection also releases it at the renderer. Held output survives
preset selection and follows the route SSE feedback in both apps. The established latch may still
change during a hold. Engines missing `output_bypass_hold` refuse this mapping. A remote
`POST /event` cannot act as the owner of a physical hold.

A mapping of `{"hold": {"block": "<element>"}}` holds bypass on a block with one bypassable
render node. A press targets the current load and document revision. Its matching release
targets that original press and load even after a preset switch. Repeated high CC values are
part of the same press. The pedal publishes the renderer's `effect_hold` confirmation scoped
to the playing load. The preset, Undo, restart checkpoint and whole-pedal output route stay
independent of the hold. [Engine contract](../../namchain/docs/daemon.md#momentary-effect-bypass)

The tuner view mounts its own ephemeral tuning nodes and may mute the processed signal. The
dry route goes around that graph, while the engine's master mute and panic silence either route.
Leaving the tuner with a tap still consumes the tap as before. Effect-block bypass and preset
selection are separate actions. Neither action changes the whole-pedal route.

### Relay fallback proposal


The relay is the Pico's, physically (Phase 3.6): de-energised is bypass. Its rule is the
decision the contract deferred, and it is **yours to make** (R4). Proposed:

- **The relay passes the pedal only while audio is known to be flowing.** The Pico energises it
  once the session is up and `audio_ready` has held for 1 s. It drops to bypass when the link has
  been down for 5 s, or `audio_ready` has been false for 2 s, and engages again by the first rule
  when both recover. The three times are firmware constants, set on the bench in 3.6.
  - 5 s is longer than a service restart (1 s to notice, `RestartSec=2`, the next `HELLO`), so a
    crash or an upgrade of the service never clicks the relay. The engine plays on regardless.
  - 2 s is longer than `namchaind` restarting (`RestartSec=1`, then a compile and prewarm of
    ~20 ms a rig) or a device retry, so a blip is a moment of silence rather than two clicks.
  - What it covers that "leave it where it is" cannot: a Core host that hangs, or one that
    reboots while the Pico stays powered. Both run from the same 5 V, the Pico through its VSYS
    diode (`bom.md`), so a reboot is ~20 s of silence otherwise. 3.6 wants a booting Core host to
    fall back to bypass, and Phase 3 is done when "the relay covers boot and failure".
    **Measured 2026-10-05** (`scripts/pico-power-test`, plan Phase 3.6): the assumption holds —
    on the header feed the Pico does not reset across a vip reboot or a shutdown (uptime 100 s →
    135 s and 190 s → 295 s), where on a USB-A port it does (48,930 s → 20 s). So link loss is the
    Pico's *only* cue during a Core host reboot, which is exactly what this rule reads.
  - What it costs: a click each way, and a service stuck in a crash loop leaves the pedal on dry
    guitar — audio, not silence, but not the rig either.
- **The alternative**, this document's first answer: leave the relay where it is on link loss,
  and energise it once, at boot. It never clicks after boot, but a hung or rebooting Core host is
  silence until the bypass hold.
- **`audio_ready`** is `engine.status` with `state == "running"` and `audible_generation > 0`: a
  device open and a document adopted. Not `audible_generation == generation`: namchain reports
  the previous generation as audible while any chain is still moving, so that test is false for
  the length of every crossfade, and the flag would flicker on every switch and structural edit
  (R5). A running engine with no rig is not ready: the relay stays in bypass and the amp hears
  the guitar, not silence.
- The service's half of any rule: log, reopen the port with backoff, keep polling the engine,
  and let the session come back on the next `HELLO`.
- **`STATE`'s `engine_muted`** reports the engine's master mute. Relay position and effective
  analog output after relay fallback still need their own hardware indication.
- A switch that is not instant (the cold path, before M3) can leave the panel showing the
  requested rig name in a pending colour until `STATE` confirms it; the protocol's flags have
  free bits if a `switch_pending` bit is ever wanted, and this does not need one.

## The bank's verdicts (P5)

The service costs the bank through the engine's `rig.cost` and keeps the verdicts, because D9
gives the engine what a cost *means* and gives the service the bank. It never reads
`devices/<host>/cost.json`, never sums a unit's cost and never decides for itself that a rig is
too big: a second cost model at this end is exactly what D9 rules out.

- **What is asked.** `rig.cost {"rig": "<name>.json"}` for every rig in the library, one at a
  time, and the reply's `cost` object is kept as it stands. The service reads only the engine's
  own `verdict` (`fits`, `trimmed`, `over`) and the three numbers beside it for display; `over`
  is the one that means "the engine would refuse to publish this", and `trimmed` is *usable* —
  D6's Lite submodel is a different-sounding rig, not a broken one. `rig.cost` publishes
  nothing, compiles nothing and loads no model, so costing a hundred rigs does not disturb the
  rig that is playing.
- **What is remembered.** A verdict per rig, and when the engine was asked. A rig the engine
  will not describe (`rig_not_found`, `asset_missing`, `compile_failed`) keeps **no** verdict —
  that is not a failure of the service, one rig must not stop the sweep of the others, and the
  failure is logged once per kind rather than once per second. An engine that will not answer at
  all drops the *whole* map, for the same reason: a verdict is only ever the engine's word, and
  an engine that is gone has none.
- **What invalidates a verdict.** The cost table changes when the engine reloads it (SIGHUP, or
  a restart); a rig changes when the library is rescanned; the engine may come back as a new
  process with a different table. So: at startup everything is asked for; a rig that appears in
  the library is asked for at once; a rig that goes drops its verdict; an engine reconnect drops
  the whole map and rebuilds it; and every verdict is asked for again once it is `COST_POLL_S`
  (60 s) old, which is the backstop for a change nobody told the service about — a hand-edited
  table and a SIGHUP, a rescan driven straight at the engine by ljoss or `namchainctl`. The
  1 Hz status poll does **not** re-ask: the sweep asks about two rigs a tick while anything is
  due, so a large bank is covered in order rather than in one stall.
- **What it is for.** The mapping skips an unusable rig when stepping (below), `load_rig`
  refuses to activate one at all (the belt to that brace, since `resume` and a MIDI entry can
  name a rig too), and `/status` reports the verdicts so the panel and ljoss can show them and
  refuse to make one active. **A rig with no verdict is usable**: the engine still refuses a
  publish it cannot play, so a rig nobody has asked about yet is not the service's to refuse.
  And an engine that has gone away leaves no verdict either — a verdict is only ever the
  engine's word, and with the engine gone there is no word to keep.

`/status`'s `bank` block carries `verdicts` — a map of rig name to `{"verdict", "cost",
"headroom", "trimmed", "over"}`, or `null` for a rig the engine has not answered for — and
`verdict_max_age_s`, so a reader can tell "no verdict" from "stale". It is a map beside `banks`
rather than a field inside its entries: `banks` is the list the Pico's `STATE` and the mapping
already speak, and a panel wants the verdicts for the whole library, not only for the window the
current bank shows. The engine's per-node `nodes` array is deliberately **not** carried here —
it is tens of entries per rig, and this route is polled; `namchainctl` is the tool for that.

## The ready set, and the split with namchain (3.8)

**Landed 2026-10-09** (engine `a0a9cf0`, namchain's M3; the engine's design is
`namchain/docs/warm-set.md`). A rig that is held warm is compiled, prewarmed and *rendering* on
an inactive core by a thread of its own, so a switch to it is a handover and a crossfade rather
than a load — which is what D10's 50 ms and E1's "the first 170–340 ms sound wrong" are about.

- **The service owns which rig**: the one the footswitches reach next, in the direction the
  player last stepped — one rig, `Mapping.neighbour`, the same walk a press takes (D10, amended
  2026-10-09; the neighbours, not everything MIDI could jump to). It is asked for again whenever
  the position, the bank or the library changes, and the engine is never left guessing: a rig
  that stops being a neighbour leaves the warm set.
- **namchain owns how**: `rig.warm` compiles and holds a rig, `rig.cool` releases one, and
  `rig.switch` makes one audible — as a handover when it is warm and as a plain publish when it
  is not, because a press must never end in silence. The engine's reply says which happened
  (`switched`: `warm` or `cold`, with `reason`), so the service does not choose between the two
  paths; it asks for a switch. **`engine.status.warm`** is the authority for what is warm
  (per document: `state`, `core`, `blocks`, `behind_blocks`, the issue `warm_behind`), and
  `/status` carries that object as it stands rather than a summary of it.
- **Three calls, and no more.** `rig.warm <rig>` when the neighbour is not the rig we believe is
  warm — which *displaces* the old one, so nothing is cooled to make room; `rig.cool` with no rig
  when nothing is one press away (a bank with one usable rig in it); and `rig.switch <rig>` for
  every press. The service sums no cost, holds no document and knows nothing about threads or
  tiers (D9, R14): it says *which* rig, the engine says what that costs and whether it fits.
- **Warming is an optimisation and never a failure.** `warm_disabled` (a device with no
  `warm_cpus`) is a configuration: it is logged once and the service stops asking, and every
  press is then answered by `rig.load`, because the engine's switch is off with it. Any other
  refusal (`over_budget`, `compile_failed`, `asset_missing`, an unreachable engine) is logged
  once per kind and tried again when the neighbour changes, when the engine comes back, or after
  60 s — never every second, because every attempt is a compile on the machine's other core. In
  no case does it reach the player: the switch still happens, cold.
- **D4's packing is not here.** One warm rig per inactive core, and the *neighbours*: several
  rigs packed into one core by cost, and a rig that has to catch up rather than hand over (P8),
  are both later work (D4, scoped 2026-10-09). The mechanism takes them; this slice does not.

**Decided 2026-10-09: one rig, the press-away neighbour, and the engine's charge decides whether
the pedal can afford it.** The question T5 forced — what *should* the service keep warm, now that a
warm document is known to cost the rig the player is hearing real time — is answered by leaving the
judgement where D9 put it and keeping the policy narrow:

- **One rig, and it is the one a press reaches.** Not the bank, not both neighbours. With one warm
  document the audible rig's cost is charged 1.25× and with two 1.4× (`devices/<host>/cost.json`,
  factors from T5's sweep), and past the cliff a second warm document is fifty times more expensive
  than the first — at a 0.685 rig, +3,543 blocks over the deadline in two minutes against +72 for
  one. Two neighbours is D4's "one per inactive core" arriving as real work: the engine holds one
  warm document today (`kMaxDocuments` is 2), and the charge for the second is already priced.
- **Whether it fits is the engine's answer, not the service's** (`rig.warm` → `over_budget` when the
  rig that is playing could not afford another document beside it, with the arithmetic in the
  message). The service asks and believes the answer; it derives no budget of its own (R14, D9).
- **A refusal is a state, not an error** — and it is now *visible*: `/status`'s
  `engine.warm_decision` says `{state, wanted, held, reason, retry_in_s}` beside the engine's own
  `warm` object, so a panel can show "warming is paused: the rig playing is too heavy to keep a
  neighbour ready" (`refused`, `over_budget`) instead of showing nothing. The states are `held`,
  `pending`, `refused`, `idle` (nothing is one press away) and `off` (no warm cores).
- **The switch path is untouched by any of it.** A refused warm means the next press is a cold
  switch, which is the behaviour the pedal had before the ready set existed; nothing about warming
  can reach the player except as latency.

The proposals that used to be here — `rig.ready_set {"rigs": [...]}` and a per-rig
`engine.status.ready` — were namchain's to name and it named them `rig.warm`/`rig.cool`/`rig.switch`
and `engine.status.warm`, each holding one document rather than a list of tiers. R14 is settled
the way this section argued: the engine measures what fits (its cost table, `devices/<host>/cost.json`)
and the service asks for a rig, never derives a budget.

## Failure modes

The rule — the service down never means audio down — holds in every row because the service is
not in the audio path and the engine is a separate process with its own service manager.

| Failure | Audio | What the service does | What the player sees |
|---|---|---|---|
| The service is stopped, crashes or is upgraded | plays on | nothing; systemd restarts it in 2 s | link down after 1 s → panel/LED fault; presses do nothing; the relay stays (a restart is well inside 5 s), and the hold reaches nothing |
| The service restarts | plays on | waits for `HELLO` (≤ 1 s), answers `WELCOME`, sends `STATE` | the fault clears; the display converges on the truth |
| `namchaind` is down or restarting | silent | status polls fail; `STATE` health fault, `audio_ready` 0; keeps retrying | fault on the panel; bypass after 2 s, under the proposed rule |
| The engine's device is lost | silent until it returns | same; the issue is namchain's `device_lost` | fault; bypass after 2 s, and back when the device is (250 ms retries) |
| The Core host hangs | silent (check in 3.6 whether a stalled output can repeat a buffer instead) | nothing: it isn't running | link down; bypass after 5 s |
| The Core host reboots while the Pico stays powered | silent for ~20 s | restarts with it | link down; bypass after 5 s; engages again on `audio_ready` |
| The Pico resets or crashes | plays on; the de-energised relay passes dry guitar meanwhile | sees the link drop; the session returns on `HELLO` | a moment of dry guitar, then the rig once `audio_ready` has held for 1 s |
| A rig in the bank won't load (`asset_missing`, `compile_failed`) | plays the rig it had: a failed load leaves the plan as it was | keeps the old position; reports the rig and the reason | the rig's name and the error on the panel; the next press moves on |
| A warm request fails (`over_budget`, `warm_disabled`, the engine gone) | plays on; the press that follows is a cold switch | logs it once per kind, stops asking (`warm_disabled`) or asks again at the backstop, and keeps the warm switch path out of the press | nothing: warmth is the only thing lost, and `/status`'s `warm` shows what the engine really holds |
| The UART device disappears on the Core host | plays on | reopens with backoff; logs once per state change, not per attempt | link fault on the panel |
| The SD card is full or read-only | plays on | uploads 507, the resume log says what failed, the last good `last.json` stands | nothing audible; uploads refused in the app |
| Power cut mid-write | off, then on | temp-file staging means the pedal comes back to the last good rig and library | the last upload or the last 2 s of edits are gone; nothing is corrupt |
| The token was rotated | a gap: `namchaind` reads its token only at startup, so rotating it means restarting the engine | restarts with it (systemd copies the credential at start) | a moment of silence; the app says unauthorized until it has the new token |
| The service has a bug | plays on | worst case: switching, uploads and the library stop being updated | panel fault if it crashes; the engine and the app are unaffected; the relay drops to bypass only if it stays down past 5 s |
| ljoss applies a rig, or connects, while the pedal is on a rig the player chose | plays ljoss's rig | there are two writers, the service and ljoss, and the engine takes the last; the service sees the generation move, finds the position and saves as usual | today ljoss's rule on connect, "my document wins", undoes the player's choice (`rig-edits.md` C12; R6) |
| Boot order: the service first, the engine later | silent until ready | retries `engine.hello` until answered | fault, then the boot sequence as normal |

## Security

The same token model as the engine, deliberately, and no second one:

- One pre-shared secret, at least 16 characters, plaintext on a trusted LAN, a tunnel if it ever
  leaves one. The service uses the engine's `/etc/namchain/token` rather than keeping a copy of
  its own: one secret for one appliance, one credential for the app to store, and
  `deploy-engine` already generates it (root's, 0600, never in git). systemd hands it over
  (`LoadCredential=token:/etc/namchain/token`), so the file stays root's and the service never
  needs to read `/etc/namchain`. `namchaind` reads its token once, at startup
  (`src/daemon/config.cpp`), so rotating it means restarting the engine, a gap in the audio, and
  the service with it (R11).
- **The service runs unprivileged.** It is the one process with a port on the LAN that writes
  files, so it gets its own user and a sandbox: `User=pedal`, `NoNewPrivileges=yes`,
  `ProtectSystem=strict`, `ReadWritePaths=/var/lib/pedal`, `PrivateTmp=yes`, and
  `SupplementaryGroups=dialout` for the UART. A path-check bug is then a bug inside
  `/var/lib/pedal`, not a write as root. The tree under `/var/lib/pedal` belongs to that user,
  and `pedald seed`, still namchaind's `ExecStartPre`, keeps it so.
- Every HTTP request carries it (`Authorization: Bearer <token>`), compared in constant time. A
  failure is 401 and a journal line; three failures on one connection and the connection closes.
- The upload surface is the service's one new attack surface, so the rules above are enforced
  before anything is read or created: the size cap from `Content-Length`, the id rules, every
  resolved path under its root with `O_NOFOLLOW` on the final component, a dotfile staged in the
  destination directory, a `statvfs` check.
- No users, no roles, no audit log: a token holder can replace the library and the bank, exactly
  as they can rewrite the rig on the engine. That is namchain's stated threat model, and this
  design does not invent a second one.

## Testing

- The link: the frame codec, the session state machine, dedupe per session and the
  `STATE`/`PONG` behaviour are a port of `firmware/tools/protocol-test.py`. Unit-tested
  against a pseudo-terminal, and run for real on the Mac against the Pico through the Debug
  Probe — the same wiring the firmware test uses — with a fake engine (`--engine dry`), so the
  bench loopback is the service's server side, not only a test script's.
- The engine client: against a real `namchaind` (`--backend null`) on the Mac, then on piv; the
  protocol 2 calls it answers are namchain's tests' subject already.
- The mapping tables and the writer's refusals (ids, escapes, sizes, rate, free space) are unit
  tests; the snapshot rule has one too.
- The ready set and switches: after M3, the plan's 3.8 switching soak (a switch every few
  seconds through a bank, glitch detector, render tail) is the acceptance test.
- Evidence goes in a `bench-results/`, never `/tmp` (rule 8).

## What is staged

Each version lands with the plan step that needs it, engine before service where the call is
new (`working-across-repos.md`, rule 4). D10 puts 3.8 before the footswitches (3.5), so the
pedal changes rigs for real only from v2 (R1):

- **v1** (the other half of Phase 3.4, the Core host's UART): the `pedald` skeleton — config, the
  engine client over TCP loopback, resume (`pedal-resume` retires), the Pico link
  (`HELLO`/`WELCOME`, `EVENT`/`ACK` with dedupe, `PING`/`PONG`, `STATE` at 1 Hz and on change),
  `/status`, and the mapping tables. It switches with `rig.load` on the bench only, to test the
  loop from a press to the engine; D10 keeps that path off the stage.
  **Landed 2026-10-04** (783a8de, dcaf0e2, in `devices/common/rootfs/usr/local/lib/pedald/`, 114
  tests under `devices/common/tests`, run by `devices/common/test-pedald` — on the Mac, which has
  `pty` and `http.client`, not on vip). Deployed on vip the
  same evening and running against a live Pico: `pedald 0.1 up: link /dev/ttyAMA0`, `Pico says
  hello: fw '0.1', protocol 1.0`, and the save rule wrote `last.json` for the app's rig. Three
  things the implementation settled that the design above does not say:
  - **The save rule (R2) needs a third input.** Watching `generation` and `params_applied` alone
    never saves a switch: a `rig.load` moves the rig's path and name and leaves both counters
    alone, measured on vip. `pedald` watches the rig the engine reports as well.
  - **The session is re-established by any valid frame, not only by `HELLO`.** Once its own
    session is up the firmware stops sending `HELLO`, so a Core that drops its half would wait
    for a message that cannot come while its own `PONG`s kept the Pico up. Found on the bench, not
    by the unit tests; the rule now lives in [`uart-protocol.md`](uart-protocol.md).
  - **The HTTP server is ours; the link is `termios`.** The server is written out rather than
    built on `http.server`, which gives request parsing and none of the rules below, and it is
    tested as such. The UART sets its own line discipline through `termios`. Both began as
    workarounds — the Core host's Python was `python3-minimal` that evening — but the image
    carries the full `python3` now (`libpython3-stdlib`; `devices/vip/packages` lists it), so the
    link no longer shells out to `stty`, and the server stays by choice. **The service requires
    the full standard library**, and the package list is where that requirement lives. It runs
    unprivileged (`User=pedal`, `ProtectSystem=strict`, the only writable path
    `/var/lib/pedal`, the token through `LoadCredential`), and the bearer is compared with
    `hmac.compare_digest` and fails closed.
- **v1.1 — the bank's verdicts (P5 of
  [`managing-processing-power-and-optimising-for-fast-switching.md`](managing-processing-power-and-optimising-for-fast-switching.md))**:
  `engine.py`'s `rig_cost`, `daemon.RigCost` (cost every rig with `rig.cost`, cache the verdicts,
  refresh them on a library change, an engine reconnect and a 60 s backstop), the mapping's skip,
  `load_rig`'s refusal, and the verdicts in `/status`'s `bank`. **Landed 2026-10-07** in
  `devices/common/rootfs/usr/local/lib/pedald/`, 244 tests under `devices/common/tests` (35 of
  them new: the skip, the sweep and `/status`'s verdicts in `test_daemon.py` and
  `test_mapping.py`, and `rig_cost` in `test_engine.py`). Service only: it needs namchain's
  `rig.cost` (P3, landed) and nothing else, and it changes no audio path. ljoss's half — showing
  the indicator and refusing to make an unusable rig active — is still owed (P5's `lj`).
- **v2** (with Phase 3.8, once namchain's M3 answers): the ready set and `rig.switch`. From here
  the footswitches and MIDI change rigs for real, and firmware v1 (3.5) has something to drive.
  **Landed 2026-10-09** in `devices/common/rootfs/usr/local/lib/pedald/`, 272 tests under
  `devices/common/tests` (25 of them new: the warm-set policy and the switch path in
  `test_daemon.py`, `neighbour` in `test_mapping.py`, the three calls in `test_engine.py`).
  What the design above asked for and the engine did not build is worth naming: there is no
  `rig.ready_set`, so the service warms **one** rig — the neighbour — with `rig.warm`, and no
  per-rig `engine.status.ready`, so the engine reports the warm *documents* it holds
  (`engine.status.warm`) rather than a tier per candidate rig. D4 was scoped to the neighbours on
  2026-10-09, so that is the whole of what this version owes; packing more rigs into an inactive
  core by cost is optimisation, after the pedal is gig-ready. Service only: it needs namchain's
  M3 (`a0a9cf0`) and changes no audio path. ljoss's half of P5 — the trimmed indicator and
  refusing to activate an unusable rig — is still owed, and so is R6 (below), which v2 puts under
  the player's feet.
- **v3** (no plan step yet; it pays off the debt register's "no way to upload from the app"): the
  upload API and the refresh path, the `/bank` and `/midi-map` endpoints, ljoss's "send to
  pedal" and the library listing, and `sync-library` moving onto the API.
  **Its rig half landed 2026-10-09** (rigpa's plan, P1): `GET /library/rigs`, `GET`, `PUT` and
  `DELETE /library/rigs/<name>`, and `POST …/rename`, in `pedald/library.py` and the daemon's
  routes, with `httpd`'s prefix routes and `DELETE`; tests in `devices/common/tests/test_library.py`.
  Models, IRs, refresh, `/bank` and `/midi-map` are still to come. It reaches vip with the next
  `devices/` apply.
  **The rest landed with v4** (D17's O3 and O4, 2026-11-09): models and IRs listed with their
  hashes, served, and uploaded without replacing a file; `POST /library/refresh`; `GET` and
  `PUT /bank`. `sync-library` is gone rather than moved onto the API: ljoss's "Compare Files…" is
  the way a library reaches a pedal. `/midi-map` has no endpoint; the map stays a file (D17).
- **v4** (D17, milestones O2–O4, with the engine's events in namchain O1; landed 2026-11-09, 642
  tests under `devices/common/tests`): the pedal owns its state, and the apps are views.
  - **Identity and events** (O2): the pedal's id and name (`state/pedal.json`, `GET`/`PUT /pedal`),
    announced over DNS-SD as `_pedal._tcp`; `GET /events` (SSE) with `hello`, `action` (its cause
    and result), `running`, `engine`, `bank`, `library` and `pedal`. "The pedal's identity and its
    event stream", above.
  - **Files and the catalogue** (O3): "Files" and "The catalogue", above. pedald is the only writer
    of models and IRs.
  - **Keeping the rig** (O4): pedald follows the engine on a second connection, tells a
    performance from an edit, autosaves edits, brings the performance back at resume, and keeps one
    undo history per rig on the card; `/running`, `/undo`, `/redo`, `/history`, `/bank` and
    `POST /library/rigs`; the map's block toggle and CC-on-a-parameter. "Keeping the rig", above.
  - **Its clients:** rigpa follows it (O5); ljoss shows pedals, edits through them and compares
    files with them (O6–O8). R6 is closed: neither app applies a document of its own on connect.

## Implementing what is left, in order

v1 is deployed and running (2026-10-04). This is the order for the rest, and each step is meant
to be green on its own: engine before service wherever the call is new (rule 4), and nothing
here changes the audio path.

**1. v1's loose ends** (no plan step; each is small and independently checkable)

- **`log_level` is read and ignored.** `pedal-device` enforces that every key in `pedald.json`
  is one the service knows, and then the service ignores this one. Either honour it (the `log()`
  every module takes already funnels every line) or drop the key — a key that does nothing is a
  lie in the same way a misspelling would be.
- **The event path on the board.** The bank is empty because `/var/lib/pedal/library/rigs/` holds
  only `last.json` and `last.prev.json`, so a press has nothing to load. Put one rig there, press
  `e` on the Pico's console, and watch the engine change rig and `STATE` go back: that is 3.2
  v1's bench loop, and it is the one acceptance D10 allows before 3.8.
- **`/status`'s `pico` is empty after a service restart.** The firmware stops sending `HELLO`
  once its session is up, so a restarted service never learns the version until the Pico resets.
  Decide: report "unknown" (today's behaviour, honest) or add a query to the reserved `CFG`
  message. Do not invent a `HELLO` from the Core — the direction is the Pico's.

**2. The relay rule's firmware half (R4, Phase 3.6).** The service's half is already on the
wire: `STATE`'s `audio_ready` is `state == running` and `audible_generation > 0`. **The three
times are the owner's to confirm** (bypass after 5 s without the link or 2 s without
`audio_ready`; engage after 1 s of both). Then it is firmware work in `firmware/`, and it is
Phase 3's "the relay covers boot and failure".

**3. v2: the ready set and `rig.switch`** (with Phase 3.8, once namchain's M3 answers).
**Landed 2026-10-09** — "What is staged", below, names what it includes and what it leaves out.

- **Engine first** (rule 4), as it landed: `rig.warm`/`rig.cool`/`rig.switch` and
  `engine.status.warm` — namchain's names, one document rather than a list of tiers, which is the
  shape D4's 2026-10-09 scoping asks for. `rig.ready_set` and a per-rig `engine.status.ready` are
  not needed by this version and are not built.
- **Service**, as it landed: the neighbour policy (`Mapping.neighbour` — the walk a press takes, in
  the direction last stepped), the warm set following the position, the bank and the library, a
  switch on every press, and the engine's own `warm` object in `/status`. R14 is settled the way
  this section argued: the engine measures what fits, the service asks for a rig.
- **What remains of the step**: the acceptance is the 3.8 switching soak (a switch every few
  seconds through a bank, the glitch detector, the render tail — T7/T10 in
  [`managing-processing-power-and-optimising-for-fast-switching.md`](managing-processing-power-and-optimising-for-fast-switching.md)).
  R6 is now the live risk rather than a prerequisite: v2 has put rig changes under the player's
  feet, and ljoss still applies its own document on connect.

**4. v3: the upload API and the library** (no plan step; the debt register's "no way to upload
from the app"). Service only — no engine change. **Landed with v4 (2026-11-09)**, except
`/midi-map`, which stays a file; what follows is the design it was built to.

- `PUT /library/{models,irs,rigs}/<path>`, `GET` the three listings, `POST /library/refresh`,
  and `GET`/`PUT` for `/bank` and `/midi-map`. The path names the file and the id follows from it
  (R9); stage by dot-name, fsync, rename, then `engine.assets {"refresh": true}`.
- **Build the listener with `max_body=cfg.max_ir_bytes`.** `httpd.Server`'s default is 1 MiB,
  which would answer a model or an IR with 413 before its route ever saw it — this is the one
  transport detail v3 must not forget.
- Refusals to keep asserted: a declared body over the cap (413, from `Content-Length`, before
  reading), free space (`statvfs`, 507), a model whose declared rate is not 48 kHz (checked on
  the staged file, after its weights, R9), a second file for an id that already has one, absolute
  paths, `..`, control characters, an over-long id, and a rig name that another rig has.
- **The service becomes the only writer of `models/` and `irs/`** (R10, done in O3: `sync-library` is
  gone).
- **Acceptance**: upload one of each kind over the LAN from the Mac, watch the engine's scan pick
  it up, and play a rig that names the new id; then the refusals above.
- ljoss's "send to pedal" is the client of this, and lands in ljoss after it.

**5. What other repos owe this.** R6 (ljoss "my document wins" on connect) is closed by D17:
ljoss reads what the pedal plays and never sends a document of its own on connect (ljoss O6). The
MIDI channel wait for a second controller. The map's learn UI waits for ljoss to name targets
stably. The silent-input liveness check is namchain's, and the service surfaces it as an issue
once it exists.

**6. Housekeeping that keeps the above honest.** New routes arrive with tests, and the transport
rules (401, 404/405, 411, 413, the three-failures close, the `"GET /path"` key convention) stay
asserted. `devices/vip/components.lock` is re-stamped by the next apply on a clean tree (it reads
`-dirty` today). The service needs the full `python3`: keep it in `devices/vip/packages`, and
remember that an apply is what moves the running service to the tree — vip currently runs the
build from before the `termios`/`hmac` change.

## Threads: what owns one, and how to prove they come back

**Who has threads.** The HTTP server (one accept thread plus one per connection), `pedald-hash`
(one, from O3, which only reads files and writes the cache) and `pedald-follow` (one, from O4, which holds
the engine's event connection, parses, and hands frames to the loop), all daemons. The link, the engine client, resume and the mapping are single-threaded
and run on the main loop. That is also why there are no locks: the HTTP thread reads cached or
immutable state only (`self.status`, `link.open`, `session.session_up`, the counters) and never
calls the engine itself. **A route that needs the engine** hands the call to the main loop with
`on_loop` (decided in O2, 2026-11-09), so the engine client stays single-threaded.

**What is already true**, measured against the module on the Mac (2026-10-04):

| | live `pedald-http-*` threads |
|---|---|
| after `start()` | 1 |
| 50 requests, each on a fresh connection, closed properly | 1 |
| 50 clients that connect and send nothing | **51** |
| those clients closed | 1 |
| `stop()` | 0 |

So the ordinary path and shutdown are clean. The defect is **unboundedness**: a connection that
never sends a request holds a thread until it goes away, with no cap and no read timeout. A LAN
client can open sockets until the service is a thread per socket (on a 1 GB Pi 5 that is a cheap
way to exhaust it), and a client that dies without a FIN — a Wi-Fi drop, which this box has —
leaves one held for as long as the kernel keeps the socket. namchaind caps its own TCP at
`tcp_max_connections` for the same reason; this listener caps nothing.

**What to fix, and how to check it** (done in O2, 2026-11-09, with a cap of 16 rather than the 8 below;
the churn gate's result is in `bench-results/2026-11-09-pedald-foundations-vip/`):

1. **Cap concurrent connections.** `Server(..., max_connections=N)`, default 8, with a
   `max_connections` key in `pedald.json` (and in the loader's known-keys map, or it is refused
   as unknown). Past the cap, accept and close at once with a log line — not a 500, which would
   claim the request was understood.
2. **Timeout a silent connection.** A deadline for the first request byte (5 s) and between
   keep-alive requests (30 s), after which the connection closes. `_Reader` needs a socket
   timeout it can act on.
3. **Make the threads attributable.** Name them per server (`pedald-http-<port>-conn`) or hand
   back the thread objects, so a test or `pedal-diag` can count *its own* server's threads.
4. **Fix the flaky assertion.** `test_httpd`'s `test_stop_is_safe_twice_and_leaves_no_thread_running`
   counts `pedald-http-*` process-wide while handlers from earlier tests are still unwinding — it
   failed four times and passed three across the seven runs done on 2026-10-04. With (3), assert
   on that server's threads and keep the deadline.
5. **Show it on the board.** Add `threads` (and a connections counter) to `/status`, or let
   `pedal-diag` sample `/proc/<pid>/status`; either way the number is visible over time.
6. **Churn gate.** Hold the host lock and hammer `/status` from the Mac for ten minutes — fresh
   connections, keep-alive, and sockets abandoned mid-request — sampling `Threads:` before and
   after. A flat line is the pass; it also covers the engine client's connection lifetime across
   an engine restart and the link's reconnects across a Pico reset. Evidence to `bench-results/`.

**What is not a leak, so nobody "fixes" it:** the per-connection thread while a request is being
served, a handler waiting on a slow client (bounded by (1) and (2)), and the accept thread —
one, by design.

## What this leaves

- ~~**ljoss on connect**~~ (`rig-edits.md` C12, R6): closed by D17. ljoss follows the pedal's
  rig and never applies its own on connect.
- **The silent-input liveness check** (debt register, the I2S fault). It needs the capture
  stream, so it belongs in namchain; the service surfaces it as an issue and the Pico shows it
  when it exists. The relay rule can't see that fault either: the engine says it is running.
- Deletion and replace policies for library files; resampling on upload; a second controller's
  channel; MIDI learn; authoring the CC → parameter map (it needs ljoss to name targets
  stably); a browser UI. (mDNS landed with v4: `_pedal._tcp`.)
- The exact `CFG` body the channel filter would use, and the baud rate, if step 4 measures that
  115200 is not enough (the contract says it will be).

## Claude's review, 2026-09-28

The design is sound in its shape, and most of it stands: beside the engine, a second client over
TCP loopback, ids rather than paths, staging by dot-name, atomic writes, one scan (the engine's),
rigs stored but not applied, names rather than indexes in the map, one token, and the engine's
new calls proposed but left for namchain to name. Its engine facts check out against namchain
(`docs/daemon.md`, `docs/assets.md`, `src/daemon/config.cpp`) except where a comment says
otherwise. The text above already carries each change; **yours** marks a decision that is yours.

**R1. The staging contradicted D10, and 3.5 isn't uploads.** v1 switched rigs with `rig.load`
"the day the firmware lands", and uploads came "with Phase 3.5". D10 (yours, 2026-09-26) puts 3.8
before the footswitches, and 3.5 *is* the footswitches (firmware v1). The cold path isn't
"seconds" either: plan 1.7 measured 25–35 ms, but the first 170–340 ms sound wrong (E1).
Changed: v1 switches on the bench only, v2 is the ready set with 3.8, and uploads are v3, which
has no plan step yet.

**R2. Saving on a generation change would miss every knob.** A smoothed `set_param` leaves the
generation alone; `pedal-resume` says so in its own comment and polls `rig.get` instead.
Changed: watch `generation` and `params_applied`.

**R3. Matching by content lost the bank position.** The first knob moved after a save made the
running document match nothing, and nothing said what `rig_up` does from -1. Changed: match by
the document's name, "modified" when the content differs, unique names in the library; from no
position, step from the hint.

**R4. The relay rule — yours.** "Stay where it is on link loss, energise once at boot" leaves a
hung Core host, or one rebooting under a powered Pico, silent until the bypass hold. 3.6 wants
a booting Core host to fall back to bypass, and Phase 3's "Done when" says "the relay covers boot
and failure"; the failure table had no row for either case. Proposed: bypass after 5 s without the
link or 2 s without `audio_ready`; engage again after 1 s of `audio_ready`. It costs a click
each way, and dry guitar if the service crash-loops. The first answer is kept as the
alternative.

**R5. `audio_ready` would flicker.** `audible_generation == generation` is false through every
crossfade. Changed: `audible_generation > 0` with the device running.

**R6. There are two writers — yours.** The service writes too (`rig.load`), and ljoss's "my
document wins" on connect would undo the player's choice (`rig-edits.md` C12). The failure table
said the engine was the only writer. Proposed: ljoss follows the device's rig on connect, or
asks, before v2.
**Closed by D17 (2026-11-07):** ljoss follows the pedal's rig on connect and never applies its own; the
pedal owns the documents ([pedal-owns-state.md](pedal-owns-state.md)).

**R7. MIDI has no "release".** "Committed on release" is a slider's rule (namchain's
`schema.md`). Changed: a continuous controller drives rampable parameters only, streamed as
ljoss streams (10 ms, one in flight, the last value sent); a non-rampable target needs a
switch-type trigger.

**R8. The map couldn't reach an action from MIDI.** It went PC → rig and CC → parameter, so a
MIDI "next" button couldn't reach `rig_up`, and the assignable switch, as a `pc` sender, could
only ever pick a rig. Changed: trigger → action. With the protocol's U8 (yours), the footswitches
send `cc` 80–82 and the map decides what each one does.

**R9. The upload path mixed ids and files.** An id has no extension while the path required one,
and `cab.wav` beside `cab.nam` would be one id with two files. A model's rate sits after its
weights, so it can't be refused "at the door". Changed: the path names the file, a second file
for an id is refused, and the rate is checked before the rename.

**R10. `sync-library` would delete uploads.** It mirrors with `rsync --delete --delete-excluded`,
so a model sent from ljoss that the Mac doesn't have would go at the next sync. Changed: it is
the only writer of `models/` and `irs/` until v3, and then goes through the API.

**R11. Token rotation, and running as root.** "A rotation needs no restart of either process" is
wrong for the engine, which reads its token once, at startup. And a root process with an upload
port on the LAN is the wrong default. Changed: `LoadCredential=`, its own user, and a sandbox
whose only writable path is `/var/lib/pedal`.

**R12. Configuration in two places.** `pedald.json` repeated the engine's port, token path and
roots. Changed: they're read from `namchaind.json`, as `pedal-resume` reads them (rule 1).

**R13. The backup's gap is rigs, not state.** `backup` already takes `state/`; it's
`library/rigs/` that it leaves out, and nothing else keeps a copy of those. Changed.

**R14. Who owns the switching budget — yours.** This document gives "what fits" to namchain;
`rig-switch-strategies.md` ("Limits") and plan 3.8 give it to the service. I'd keep this split:
the engine measures its own costs, and admission control is its M2. Neither of the other two is
changed yet.

**R15. Smaller things.** `engine_bypass` was the engine's mute: renamed `engine_muted` (protocol
U7). Banks and the map had no endpoint: with no `bank.json` the bank is the library by name, and
the endpoints come with v3. Rig names needed rules.
