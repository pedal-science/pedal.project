# The pedal owns its state

D17 moved live state and presets onto the pedal in November 2026. This plan revises how the pedal
accepts changes, tells apps what happened, and recovers from failures. It records the agreed
player-facing behaviour and the [implementation sequence](#implementation-milestones), with
the starting point checked on 2026-11-27.
The original decision and rollout are recorded [below](#original-d17-plan) and in the
[project plan](../plan.md).

**In short.** D17 makes the pedal — `pedald` plus `namchaind` — the source of truth for rigs,
banks, files and the catalogue; ljoss and rigpa are views that send edits and commands and are told
what happened and why. This page is the revision plan for how that behaves under live control:
ordering and conflicts, physical takeover, freshness and reconnection, preset saves and undo, the
scenario catalogue and viewer, TLA+ checks, and the milestones O1–O5. The original D17 decision and
rollout are kept below for the reasoning. **Read by task:** the milestone you are working on, then
"State and ownership"; for a failure, the matching requirement in the first half.

---

## Implementation plan

### Player-facing requirements

- **On a healthy link, live control should feel immediate.** Continue to support ljoss, rigpa,
  footswitches and MIDI in any combination. A person can see which action took effect and hear it
  within a useful time. Remote traffic, slow clients and preset writes must leave the local
  controls and audio path responsive.
- **When the link degrades, favour a predictable performance.** A stalled request can miss its
  musical moment. Bound how late it can take effect. If an app loses a trustworthy view of the
  pedal, make that visible, pause live control, and recover from the pedal's current state. The
  player can keep using the pedal while the app reconnects.
- **Physical movement takes over immediately.** When a mapped physical control moves a parameter
  that ljoss is dragging, that movement wins and ends the app gesture for that parameter.
- **Keep pedal bypass independent of presets.** Switching presets preserves whole-pedal bypass in
  either position. Effect-block enablement is a separate control. A temporary effect adjustment
  ends when the player switches away and selects that preset again.

### State and ownership

The source of truth for what the player **asked for** is initially the interface they used. The
pedal owns what it **accepted**, what it **applied**, and what it **made durable**. Each UI can show
its own pending intent and what it has most recently learned from the pedal. Other sources can
act while that information is in transit. Even rigpa learns the outcome asynchronously.
[Intended, operational and startup state in RFC 8342](https://www.rfc-editor.org/rfc/rfc8342.html#section-5)

| Fact | Owner and meaning |
|---|---|
| Intent and receipt | The input device first knows the intent. The receiving pedal service can confirm receipt and identify the request. |
| Admitted | The pedal has validated the command and allowed it to proceed. |
| Published | `namchaind` has staged the change for the renderer. It may still expire, be superseded or fail before adoption. |
| Applied | `namchaind`'s renderer has adopted a live change, such as starting a ramp or beginning a rig handover. For other commands, the service that owns the state reports the effect at its commit point. |
| Audible | For a change to the output signal, the first affected frames have reached playback. Transition completion is a further observation. Previously rendered frames may still be queued after adoption. |
| Working and saved preset | `pedald` tracks the preset resulting from applied edits, and which revision and undo history have been committed to nonvolatile storage. |
| Restart checkpoint | `pedald` tracks the last coherent playback checkpoint committed to nonvolatile storage, including temporary performance settings and their provenance. |
| Whole-pedal bypass | The pedal owns its independent bypass setting and reports the effective output route where it can observe it. The hardware can have a separate fault fallback. |
| Observed | Each app holds a revisioned view of the pedal. Its pending requests, connection freshness and confirmed observations have distinct meanings. |

Keep the two D17 endpoints. ljoss and rigpa send engine edits to `namchaind` and pedal commands to
`pedald`. `pedald` interprets physical inputs received from the Pico over UART. Live effects from
both endpoints go through the same ordering and adoption rules. `pedald` remains the owner of
banks, library files, catalogue templates, presets and undo. The engine contract remains generic.
[Engine protocol](../../namchain/docs/daemon.md) · [Pedal service](pedal-service.md) · [UART protocol](uart-protocol.md)

```mermaid
flowchart LR
    Apps[ljoss and rigpa] -->|Engine edits| Control[namchaind control]
    Apps -->|Pedal commands| Service[pedald]
    Pico[Pico footswitch and MIDI events] --> Service
    Service -->|Live commands| Control
    Control -->|Validated handoff| Render[Renderer and playback queue]
    Render -->|Adoption| Control
    Control -->|Applied edit outcomes| Service
    Service -->|Preset and checkpoint commits| Storage[Nonvolatile storage]
```

### Ordering and conflicting requests

Use one request per live change or gesture sample and order the resulting mutations on the pedal.
Start with a single authority on `namchaind`'s control side for live mutations, including those
submitted by `pedald`. Validate the target and preconditions in the same order as publication.
Carry the validity checks through the renderer handoff so queued work can still be withdrawn.
Keep network handling, compilation, storage, and replies off the render thread. The renderer
receives bounded work at an audio block boundary. Reserve control and handoff capacity for
on-pedal and mapped MIDI inputs so remote traffic cannot crowd them out.

In the per-edit lock design, the app acquires a lock from `namchaind`, submits the edit, and waits
for application and release. The lock adds a round trip and lets a stalled client delay other
writers until recovery or expiry. Physical takeover still needs to revoke the grant and fence late
work. Pedal-side ordering gives the same serialization of mutations with a single request on the
healthy path. First-valid ordering fits operations based on a known revision. Latest-eligible
ordering fits replaceable samples of one gesture. App arrival order alone can turn delayed intent
into a new action. A small internal queue can absorb scheduling variation. Give discrete actions
an explicit outcome and keep queue age and size bounded.
[Chubby lock sequencers](https://www.usenix.org/legacy/event/osdi06/tech/full_papers/burrows/burrows.pdf) · [HTTP `If-Match`](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.1) · [ROS 2 history and lifespan](https://github.com/ros2/ros2_documentation/blob/jazzy/source/Concepts/Intermediate/About-Quality-of-Service-Settings.rst#qos-policies)

- **Identify the request and what it can touch.** Carry a request ID, source and cause, action,
  target, and any required revision, gesture and deadline. A live edit names the pedal, engine
  run, stable rig ID and particular load of that rig. Each activation gets a new load ID. An old
  sample for Clean cannot land on a second load of Clean after Clean → Lead → Clean. Use stable
  path or node IDs within that context and invalidate them on replacement where applicable.
- **Check the state on which the action depends.** Structural edits, relative operations, bank
  changes and Undo/Redo need the relevant graph, value, bank or history revision that the player
  acted on. A full-document edit needs a precondition covering everything it can overwrite. An
  unrelated expression movement should leave an edit to a different control eligible. A conflict
  leaves the current state intact and gives the app the information it needs to refresh.
- **Order cross-service actions by their effects.** `pedald` serializes its bank/library mutations
  and supplies their identities and revisions to live commands. For operations such as stepping in
  a bank or deleting the active rig, carry the relevant selection revision and expected load to the
  same live ordering point. Changes to those dependencies must participate in that order. A result
  for a compound action must describe what actually happened in each domain.
- **Coalesce replaceable motion.** Keep only the newest eligible pending sample of a gesture on a
  target. Use gesture/sample ordering and the current authority for that target. As a starting rule
  for two app gestures on one control, the first valid gesture from a shared control revision
  claims it. A new deliberate gesture from the new revision can take over. Individual samples
  from another or superseded gesture cannot claim the control. The first sample can carry the
  start of the gesture in the same request.
- **Keep slow preparation away from live activation.** Compile or warm rigs off the live path.
  Revalidate prepared content and timing before publication and adoption. If a cold rig cannot
  activate within the useful window, keep the current sound and report that the rig is preparing
  or unavailable. Activation once ready requires a fresh request. Reuse the existing warm and
  Lite-first handovers where they meet the same contract. [Rig switching strategy](rig-switch-strategies.md)

### Physical takeover

On the first valid mapped movement, advance the authority for that parameter and supersede the
app gesture. The physical value becomes the target at the first available render boundary.
Fence the interrupted gesture at admission and at adoption, including delayed starts based on
the previous authority, already queued samples, and a late final sample on release. Apply the same
rule to a concurrent rigpa drag. The app adopts the new value and can regain control with a new
deliberate gesture based on that confirmed state. The next physical movement can take over again.
Use the parameter's existing smoothing where appropriate, with takeover starting as soon as the
movement arrives.

For example, ljoss has set gain to 6 and a further sample for 7 is in flight. A MIDI expression
pedal moves gain to 2. The renderer starts moving towards 2, and the pedal reports 7 as superseded.
Already rendered gain-6 audio can still play out of the buffer. The most recent applied edit can
save gain 6 into the preset while both apps show gain 2 as the live performance value.
[QLab live adjustments and undo](https://qlab.app/docs/v5/scripting/osc-dictionary-v5/#live)

Use the pedal's current mapping and input session for physical commands. A momentary hold has a
press identity and target scope. Its release ends that hold. Define how held actions end on a rig
switch or input disconnect, and validate repeated and late edges against the configured mapping.

Give whole-pedal bypass its own state and action independent of the rig and its effect blocks.
Track tuner, engine mute, requested pedal bypass and the effective audio route separately where
the current implementation conflates them. A rig handover can proceed while the pedal is bypassed.
Exiting bypass then plays the selected rig. Test the behaviour with the current output mechanism
and with the relay where available. [Current bypass and relay design](pedal-service.md#the-relay-bypass-and-what-the-panel-shows)

### Freshness, timeout and reconnection

1. **Bound the age of live intent at the pedal.** Start with a short-lived, nonexclusive permit on
   the pedal's monotonic clock, refreshed using acknowledgements of fresh state across the services
   the action depends on. It can cover multiple requests during its lifetime. Use the permit that
   was available when the action or sample was made. A later permit cannot renew an old intent.
   This caps the age of eligible work without comparing clocks across devices.
   Check expiry at admission and before the last reversible handoff. For a change to the output
   signal, allow for the bounded output queue when checking whether the first affected frames can
   play in time. If timely playback cannot be established, decline or expire the change before it
   affects audio. A rig switch during bypass still has an adoption deadline and reports the
   bypass route. Set useful windows per action class in the timing work below.
   [Spot command expiry](https://dev.bostondynamics.com/python/bosdyn-client/src/bosdyn/client/robot_command.html#bosdyn.client.robot_command.ExpiredError)
2. **Keep pending feedback distinct from confirmed state.** The drag handle can follow the
   finger immediately. Its confirmed value follows the pedal's applied revision. A reply can
   acknowledge receipt or staging. An applied outcome confirms adoption. A separate event can
   report playback or save completion. Advance an app's confirmed revision with the state it
   describes, even while another request is pending.
3. **Suspend remote writes when the view or round trip becomes stale.** A socket can still send
   while replies and state updates stall. Heartbeats tied to the state stream and permit renewal
   also distinguish a quiet pedal from an unresponsive one. Show a clear "Pedal connection lost"
   or "Reconnecting" state, label any last-known values as stale, and pause controls until
   resynced. The pedal stops accepting remote mutations when freshness expires, even if packets
   still arrive. Keep physical inputs and audio operating while the local services are healthy.
   Keep the pedal list and ljoss's local Models & IRs library accessible.
   [Yamaha QL StageMix reconnect behaviour](https://data.yamaha.com/files/download/other_assets/0/1238370/ql_stagemix_en_ug_v8_a0.pdf#page=98)
4. **Distinguish timeout from refusal.** A lost reply can leave a request's outcome unknown even
   after the sound changed. Keep a bounded, queryable outcome record indexed by request ID. A
   duplicate returns the retained result or is rejected as too old, with no second mutation.
   Use the same ID for a status inquiry. After outcome expiry or a restart, the app may know the
   current state while the result of an old request remains unknown. Display that distinction.
   Return a definite expiry or rejection only once that request can no longer change the pedal.
   [gRPC deadline status](https://grpc.io/docs/guides/status-codes/#full-list-of-status-codes)
5. **Reconnect by reading.** Invalidate expired gestures, and fence old commands by pedal,
   service/engine run and session as applicable. Read a coherent snapshot with its stream cursors,
   then catch up from those cursors before enabling edits. Correlate `namchaind` and `pedald` data
   to the same load and epochs. A gap or epoch change requires a fresh snapshot when replay is
   unavailable. Never replay a suspended drag or switch, or write a cached rig back on reconnect.
   [Kubernetes list and watch](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes)

### Preset saves, undo and restart

- **Carry the exact applied change and its purpose.** Each applied outcome records the command's
  cause, load, class and normalized changes as an atomic revision. Distinguish preset edits,
  temporary performance changes, whole-pedal actions, and bookkeeping. Set the class from the
  authenticated action and its mapping. A multi-value change is one complete result, including
  every value. Provide a recoverable ordered feed for preset edits to `pedald`. Retain outcomes
  until a durable commit or classified recovery record covers them.
  Reserve outcome capacity before admitting preset edits so a stalled consumer can make further
  edits unavailable without affecting physical performance. If recovery cannot establish provenance,
  surface the uncertainty and protect the preset. The apps can refresh from coalesced state updates
  or a snapshot.
- **Save the resulting preset revision and undo history together.** Once the edits settle, auto-save
  the working preset and its corresponding history as one recoverable commit. A save failure means
  that this commit failed to reach nonvolatile storage. The affected revision stays marked
  unsaved, playback continues, and `pedald` retries on a bounded schedule. An older write or
  acknowledgement cannot mark a newer revision saved. Switching away and back during the same run
  uses the latest known working preset, including applied edits awaiting a write.
- **One undo history per rig, shared by both apps.** Group the applied portion of one gesture into
  one step. Retain the existing grouping for a run of untagged edits to one control with gaps under
  1.5 s. Undo and Redo target the named rig load and expected history head, preserving any
  still-valid performance settings over the edited preset. Cap history at **10,000 steps per rig**.
  A longer history is impractical for a player to navigate.
- **Checkpoint playback separately.** Commit a coherent restore record of the selected rig,
  applied state and the origin of temporary values. Bound the checkpoint age under sustained
  activity when storage is healthy. Perform the writes away from the control path. Restore the
  last valid checkpoint on restart. The stored preset and undo come from their most recent
  complete commit. If the checkpoint preserved an applied edit whose preset commit was
  interrupted, recover it as a working edit only from a verified edit and history record.
  Otherwise keep any valid recovered playback state separate and show its status. A missing or
  incompatible checkpoint falls back to a valid stored preset and reports the recovery. Selecting
  a preset again clears the preceding load's performance changes. [Existing save and resume design](pedal-service.md)

### Structured scenario catalogue

Keep a version-controlled catalogue of every identified scenario that matters to using the pedal.
Start with schema-checked definitions under `pedal.project/scenarios/`. Give each case a stable ID
shared by the viewer, TLA+ model and implementation tests. Record the player's goal, starting state,
participating devices, inputs and faults, timing and allowed orderings, and expected per-step
outcomes. Include what the player hears, what each app shows or can safely claim, and what the
pedal has applied, saved or can resume. Record which rules explain each step. Add a distinct
scenario or variant whenever a fault or ordering changes the experience or the safety of a
player's action.

| Initial cases to define | Coverage |
|---|---|
| Healthy edits and switches | Single and multi-value edits, continuous motion and structural changes, on-device and remote switches, adoption, old queued audio, ramp or crossfade, settled sound, and confirmation in multiple views. |
| Physical takeover | MIDI expression takes over an app drag. Exercise old starts or samples in transport, queued at the renderer, and arriving after the app releases. Include a second deliberate app gesture. |
| Concurrent controls | Same and separate targets in ljoss and rigpa. A structural edit competes with parameter motion. Two bank edits or Undo commands compete from the same revision. |
| Target changes | Clean → Lead → Clean with an edit or Undo in flight. Removal or replacement of a block, active-rig deletion, and bank reorder during a relative selection. |
| Footswitch and MIDI edges | Press and release of a momentary switch, repeated input, a rig switch while held, and a late release. Include the configured action and the mapping in effect. |
| Bypass and effect enablement | Switch away and back with bypass engaged, then disengaged. Test a temporary block toggle separately and the return to the preset's block setting. |
| Slow link and overload | Delay each direction independently, keep the TCP connection open, and saturate app traffic while playing locally. Exercise expiry before admission and after staging, busy results, and bounded motion coalescing. |
| Unknown outcome | Lose a reply after a change, query or duplicate the ID, then try again after a newer local edit, the retention window, or a restart. |
| Recovering applied edits | Stop `pedald` after an edit is admitted, apply an edit followed by physical movement, restart the consumer before and after the durable acknowledgement, and replay across a rig change. Fill retained edit capacity while continuing to play locally. Exercise recovery when a rig has been renamed, replaced or deleted and when the engine run ends before recovery. |
| Reconnect | Recover while the player switches rigs or moves an expression controller. Test a stream gap, a restarted service or engine, an app waking from sleep, and snapshot/delta overlap. |
| Local service and device loss | Lose UART, restart `pedald` while `namchaind` is still playing, then lose the engine or audio device. Show which local controls and output routes are available and which views have trustworthy state. |
| Cold or unavailable rig | Miss the live activation window, run out of preparation capacity, or lose a model/IR. Check the sound while preparation is underway and on a fresh valid activation. |
| Save and resume | Delay or fail a preset write, power off between commit steps, retry while a newer edit plays, and switch away before saving. Verify durable preset and undo, independent resume, and checkpoint progress during continuous performance. |
| Mixed versions and multiple pedals | Reconnect after an upgrade or rollback, and switch between two pedals with the same rig names. Confirm that commands and observations stay scoped to their pedal and supported protocol. |

Review coverage by input source, action, competing action, delivery fault, audio transition and
persistence boundary. Keep materially different cases explicit and use the models to explore the
interleavings within them. Record new cases as they are identified, including regressions found on
the bench.

### Interactive scenario viewer

Build a graphical viewer in `pedal.project` driven by the catalogue. Show the pedal with its
footswitches and rigpa display, a MIDI expression pedal and momentary footswitches, ljoss on an
iPad-sized screen, and a shared event timeline. Include the relevant `pedald`, `namchaind`, link
and storage events as they occur. Provide scenario selection, step forward and back, jump to a
timeline event, and reset. Highlight the affected controls, displays and sound at each step.
At the relevant events, show which component acted, what rule it applied, and why.

Use Rik's sketch for the output buffer. Show a horizontal strip of consecutive audio blocks with
a waveform in each. Put queued blocks to the left and the highlighted playback region to the
right, with a vertical red line at the boundary and a headphones marker above playback. Label
queued, audible and played blocks so their meaning is clear from the text as well as the colour.
As the timeline advances, show which blocks cross the playback boundary.
Show old blocks playing out, the first block affected by the new value or rig, and the crossfade
or ramp through to completion. Show dry bypass or silence where the scenario calls for it.
Distinguish modelled timing and a measured trace when both are available.

### TLA+ and build verification

Give each scenario a TLA+ specification and runnable TLC configuration, linked by its catalogue ID.
Share transition rules so variants exercise the same control, render, client and persistence
logic. Model the initial state, relevant bounds and faults, and allow the delivery orders that
matter, including races between admission, adoption and playback. Check that each illustrated
trace is admitted by the model and that its displayed state matches the checked state projection.
Run the scenario's invariant checks across all of its permitted interleavings.
[TLA+ specifications and finite models](https://lamport.azurewebsites.net/tla/high-level-view.html)

Name and check the following properties where they apply.

- **Target and revision.** Only an eligible request for the current run, load and relevant revisions
  can take effect. A discrete request has at most one effect. Multi-value outcomes stay complete.
- **Time and physical control.** A change expired or superseded before adoption contributes no
  audio. A physical takeover fences every remaining sample of the interrupted gesture. Previously
  rendered blocks leave the output queue in playback order.
- **Bypass and persistence.** Rig selection preserves whole-pedal bypass. Performance state leaves
  the preset and undo unchanged. A saved mark identifies a coherent committed preset/history pair.
  Restart recovers a coherent committed state after any modelled write interruption.
- **Edit replay.** An acknowledged feed position is covered by durable preset history or a
  durable recovery classification. Replaying a covered outcome never adds a second undo step.
  A full edit feed leaves the physical path eligible. A recovered edit cannot attach to a
  different preset or target that reused a name.
- **Client truth and progress.** A client advances its view only with the matching state and a
  valid cursor. Control requires fresh feedback. Check progress under explicit assumptions about
  a healthy link, available processing and storage, and enough time for work to complete. For
  example, a recovered app eventually gets a current view and an eligible admitted operation
  reaches an applied or terminal outcome.

Use [`scripts/check-live-scenarios`](../scripts/check-live-scenarios) to validate the catalogue and
run the pinned version of TLC for every registered case. Keep the check on the workstation or
build worker in the normal local pedal test and image build paths, and in CI. Check the sources
selected for the build, including locked image inputs. Fail the build on missing models or configured properties, mismatched viewer
traces, property failure, or checker error or timeout. Report the scenario ID, property and
counterexample when available.
Use the same IDs for deterministic integration tests against the actual services and for bench
evidence. TLC verifies the model's rules within its bounds. The integration and bench runs
establish whether the implementation follows those rules and meets its real timing requirements.

### Implementation milestones

The first end-to-end slice is in the local working trees. Both apps negotiate guarded numeric
gestures. The engine checks batches across chains and macro fan-out atomically, fences stale loads
and interrupted gestures at adoption, and reports exact results. With retention enabled,
`pedald` can recover those edits after a service restart and commit them with undo history.
Playback has a separate checkpoint, software bypass has its own output route, and the
[scenario catalogue](../scenarios/README.md) pairs checked models with viewer traces.
Managed selection checks the target's latest
edits before recall. The guarded structural path retains its applied effects across service
restarts, and both app graph editors use it when the engine advertises the capability.
The [project progress log](../plan.md#next-session-starts-with) records the tests already run.

Work in dependency order, with each change exercised through the entry point the player uses.
Keep the mutation inventory and scenario coverage current as each path moves over. Timing
instrumentation can proceed alongside the software work. Keep the current compatibility mode
during development and use milestone 6 to enable the revised contract on a pedal.

| Order | Work and owners | Evidence before moving on |
|---|---|---|
| Start alongside the first change | `pedal.project` records each writer and its scenario coverage. `namchain`, `pedald` and the apps add timestamps for the action-to-sound and action-to-view paths. | The same request can be traced from input through adoption, playback and confirmation. Cases still awaiting bench evidence are identifiable by ID. |
| First, verified locally | `namchain` retains exact structural outcomes. `pedald` replays them against the verified working preset and commits them with undo history. | The live fixture applies a graph edit between numeric edits across a service restart. It checks temporary expression, undo, working recall during storage failure and retry after a lost acknowledgement. |
| Graph editors, verified locally | ljoss and rigpa submit graph changes with the permit for the confirmed revision. Rigpa's block bypass, model selections and discrete fields also use guarded document patches. | The app fixtures observe the adopted graph and keep the previous graph when delivery misses the window. The service fixture confirms that block bypass saves independently of the output route. |
| Preset picking and bank reorder, verified locally | `pedald` uses the timed engine handoff for UART steps and preset picking in both apps. Bank order updates reconcile cancellation with the renderer. | Both apps follow confirmed selection. An expired request leaves the current sound playing. A reorder cannot silently retarget a pending step. |
| Compound library operations, verified locally | `pedald` reserves the affected preset names, commits files off the control loop, and uses the original permit for create-and-select and active deletion. | A slow create can commit the preset and bank without switching. Normal create and active delete distinguish their durable commits from the renderer's adopted selection. |
| Conditional library edits, verified locally | `pedald` checks the shown file revision under the writer lock for a conditional rename, delete, replacement or named copy. A copy from the playing preset can require its observed load and sequence. | Both apps preserve the revision shown when the player chose the action. A save racing Delete keeps the newer file, bank and playing load. A copy requested against the previous load is refused. |
| Shared history, verified locally | `pedald` guards Undo and Redo by history head and playing revision. `namchaind` records the adopted result so `pedald` can replay it. Both apps submit the scope they observed. | ljoss and rigpa Undo and Redo a second client's edit on the same load. The service refuses a competing request against the old head and an expired request. Undo preserves the active expression overlay. A restart during a storage outage reconstructs one working history movement without replaying it through the renderer. |
| Momentary output bypass, verified locally | UART 2.1 scopes input edges. An optional CC mapping holds dry output at the renderer, and both views show its confirmed state. | The hold survives a preset switch. An old release does not end a newer hold. Losing the input session or the owning control connection uncovers the current latch. |
| Remote dry bypass, verified locally | ljoss keeps a short-lived offer for the displayed route, independent of preset selection. A press uses the offer available at the time of the press. | The isolated app and pedal fixture stalls route replies with other control paths live. A press during the pause stays discarded after recovery. [Scenario](../scenarios/cases/bypass-feedback-loss.json) |
| Momentary effect bypass, verified locally | UART 2.1 carries the press and release for a block with one bypassable render node. `namchaind` applies the hold against the observed load and compiled plan. | The old hold ends on selection, a late release leaves the new effect alone, and connection loss releases an adopted hold. The renderer confirms the override separately from the preset and history. |
| Guarded service writes, opt-in | `pedald` requires the revised HTTP contracts for selection, banks, history and preset library writes. UART stays on its own input path. | The service fixtures reject legacy writes and accept scoped requests. [The legacy event scenario](../scenarios/cases/legacy-http-event-refused.json) follows the refusal and a valid physical switch through the output buffer. |
| Guarded engine rig writes, opt-in | `namchaind` requires a live handoff for legacy-compatible rig methods, with a service recall scope for retained selection. Mapped block toggles have a timed performance path. | With both gates active, the runtime fixture rejects direct legacy changes, applies a physical toggle and expression, and preserves load across rename and SIGHUP. [Engine contract](../../namchain/docs/daemon.md#guarded-structural-document-edit) |
| Guarded mute and panic | `namchaind` checks the permit and confirms adoption at the output block. A chain mute also checks the playing load and plan. | The file-backend fixture verifies expiry, stale permits, silent samples during panic and dry output after unmute. [Scenario](../scenarios/cases/panic-preserves-dry-bypass.json) |
| Diagnostic mute and restore | The bench waits for the master mute to reach the renderer and restores the previous setting conditional on the engine run and receipt revision. Panic can supersede a conditional unmute that the renderer has yet to claim. | The file backend and real-service fixture cover restore, refusal after a different master mute, and cancellation before a queued unmute produces audio. [Newer mute](../scenarios/cases/panic-supersedes-bench-mute.json) · [Queued restore](../scenarios/cases/panic-cancels-queued-bench-restore.json) |
| Pedal-owned tuner | `namchaind` owns pitch detection and tuner mute separately from the preset, dry latch and master mute. `pedald` sends a guarded dismissal for a physical footswitch. Both apps read the same tuner. | The file backend detects A4 on the capture stream and produces silence while tuning. The live service fixture selects a preset with the tuner active, then dismisses it and rejects the older request. [Scenario](../scenarios/cases/pedal-tuner-spans-preset-switch.json) |
| Release | The component owners close the remaining write paths. `pedal.project` pins and exercises the matching component set on the test pedal. | Model, viewer, runtime and hardware evidence cover the same material cases. Measured timing and a player walkthrough support the deployment decision. The previous component set can be restored. |

Use milestones 1 and 2 throughout. Milestones 3–5 describe the implementation and fault tests for
each path. Milestone 6 is the release gate. The first software changes can be verified in local
fixtures while the test pedal is unavailable. Establish production timing windows and validate the
physical controls and output jack on the pinned build before release.

#### 1. Inventory the writers and establish timing measurements

`pedal.project` owns the inventory and baseline. Instrumentation belongs in `namchain`, `pedald`
and the apps.

- Turn the inventory below into an implementation checklist. For each entry point, record the
  action class, authenticated source, target identity, revisions, deadline or freshness rule,
  side effects, terminal result, and owning implementation and tests. Trace through the normal
  app and physical entry points to the mutation. Include the compatibility, restart and
  maintenance paths so every route to the same mutation follows the same contract.
- Correlate records by request ID, run, load and applied revision where applicable. Instrument
  player input, receipt, adoption, first affected playback frame, transition completion and
  client observation. Record admission or expiry, audio backlog, missed deadlines and storage
  latency. Use test values for deadlines until the Core measurements and player walkthrough
  establish useful windows for each class.
- Run a baseline on the test pedal as soon as it is available. Cover physical movement,
  footswitches, rigpa and ljoss with healthy Wi-Fi, warm and cold selection, and ordinary storage.
  Capture both the block boundary and the output jack so the measure includes the audio already
  queued at adoption. Continue local implementation and fault tests while the bench is unavailable.

**Exit evidence.** Every live writer has an owner and a scenario or test reference. A bench trace
correlates player input with adoption, playback and confirmed display. Record baseline numbers
and their test conditions before tuning production deadlines.
[Performance and release acceptance](#performance-and-release-acceptance)

##### Mutation inventory

| Entry points | Authority and required context |
|---|---|
| ljoss and rigpa parameter patches, mapped UART and HTTP CCs | `namchaind` adopts against a specific load, graph and target authority. Remote app and HTTP input require freshness. Genuine physical sources have reserved capacity. |
| Graph and metadata edits, model changes, block enablement and mapped block toggles | `namchaind` checks the load and the revisions the operation can overwrite. A toggle also checks the state it intends to invert. |
| Direct `rig.load` / `rig.switch`, service `PUT /running`, bank and rig steps, PC and footswitch selection, and selection after library create or delete | `pedald` resolves managed library and bank operations. `namchaind` adopts the selection against the expected context and assigns a new load. Relative actions depend on the selection and bank revisions. |
| `POST /undo` and `POST /redo` | `pedald` owns the history head. `namchaind` adopts against the current load and relevant revision. Shared history advances with confirmed adoption. |
| `PUT /bank`, preset create, duplicate, rename, delete and import | `pedald` owns the commit. Validate the object and bank or library revision. A live side effect also requires selection context. |
| Pico bypass edges, `PUT /tuner`, app tuner controls, `engine.mute` and `engine.panic` | Scope the request to the pedal and applicable service or engine run. Track bypass, tuner, mute and effective output route independently. Any edit to a rig node also needs its load and graph scope. |
| Bench noise measurement mute and restore | `namchaind` confirms the mute at adoption. The restore requires the master mute revision from that receipt and the same engine run. |
| Autosave, startup and resume, library reconciliation, SIGHUP reload, warm preparation and Lite-first promotion | Check the base revisions at commit or adoption. Classify recovery and housekeeping effects explicitly to protect preset and undo provenance. |
| Model and IR upload and refresh, pedal identity changes and engine recording | Apply the owning service's file, identity or diagnostic contract. Any live effect also needs guarded adoption and its own provenance. |

#### 2. Extend the scenario catalogue, viewer and build checks with each path

`pedal.project` owns the scenario tooling. Define the affected cases before changing each path in
milestones 3–5.

- Give every identified case that materially changes the player experience a stable ID and
  explicit structured definition. Start from the [coverage matrix](#structured-scenario-catalogue).
  Link each case to its permitted orderings, checked properties, viewer trace, deterministic
  runtime fixtures and any required bench evidence. Track cases awaiting implementation and
  add real regressions to the catalogue when they are found.
- Let the player step backward and forward on the shared timeline. At each step, update the
  footswitches, MIDI expression and momentary inputs, rigpa display, and iPad-sized ljoss from
  the same scenario state. Annotate the rules at the relevant events. Preserve the sketch's
  waveform blocks, red playback marker and headphones indicator. Show blocks already committed
  to playback, the first affected block, and settled audio. Distinguish illustrative model ticks
  from measured timing.
- Reuse TLA+ transition rules and give each case its own runnable model configuration and
  properties. Check the illustrated projection and explore the races allowed by the case.
  Run `scripts/check-live-scenarios` in the ordinary local tests, CI and image build. Require it
  on the exact locked sources for a revised D17 image. Verify that the build fails on a missing
  scenario model, a mismatched trace, a counterexample or a checker error or timeout.

**Exit evidence.** Every identified material case has a checked trace that can be stepped through,
a passing model and runtime evidence linked by the same ID. Verify that deliberately broken
takeover, freshness and durable acknowledgement rules fail the checks.
[Scenario catalogue and viewer](../scenarios/README.md)

#### 3. Finish atomic engine adoption and protect slow preparation

`namchain` owns adoption. Integrate each new capability with `pedald`, ljoss and rigpa as it becomes
available.

1. **Cross-chain numeric edits.** Extend the guarded batch protocol to carry each member's
   chain and target. Negotiate the capability. Preflight every member at one render boundary
   before changing any value, then publish one exact outcome and one applied revision. Failure,
   expiry or physical supersession of any member prevents partial adoption. Keep the size and
   render work bounded. A completed batch contributes one undo step across all chains.
2. **Structural and document edits.** Move expensive compilation and warming off the live
   ordering path. Capture the candidate's load, overwrite dependencies and request validity.
   Revalidate at publication and adoption. If a candidate would erase a newer change or its
   window has passed, keep the current sound and report the result. A prepared candidate may be
   cached for a fresh request. Apply graph, block and document changes as one effect and
   publish their exact result and classification. The guarded engine handoff, retained edit
   feed and normal app graph-edit paths are verified in the local fixtures.
3. **Recovery and load.** Exercise the guarded handshake with lost replies, duplicate IDs with
   identical or changed arguments, stream gaps and a new engine run. Keep bounded request
   lookup separate from the recoverable preset-edit feed. A full feed blocks further preset
   edits before their effects while reserved physical capacity stays available. Reconnect and
   retries must preserve the distinction between a known terminal result and an unknown outcome.

**Exit evidence.** A two-chain edit changes both chains at one adoption boundary. Test a refused
second target, a graph or load change during preparation, and a physical movement overlapping one
batch member. Verify that incomplete edits reach neither the output nor the preset history, and
that the handoff adds no render-thread allocation or blocking work. Check old and new protocol
peers against the negotiated capability. [Engine protocol](../../namchain/docs/daemon.md)

#### 4. Migrate selection, discrete actions, history and physical edges

`pedald` and `namchaind` own these actions, with the Pico bridge and apps submitting the requests.

1. **Selection and bank context.** Carry the preset identity, load, selection revision and bank
   revision as required by the action. Order changes to those dependencies with the live
   effect. Specify how a bank change before adoption invalidates a pending relative step, and
   how the adopted selection is published if the bank changes afterward. Confirm a selection
   at adoption. For compound commands report the actual library or bank commit and the separate
   selection result. Exercise warm, cold and Lite-first selection, including an activation that
   expires during preparation.
2. **Rapid recall and Undo/Redo.** Before activating a preset, reconcile the retained edit feed
   through the relevant applied position and select the current working revision, even when
   its storage commit is pending. If the coherent working document is not ready in time,
   report that result and require a fresh request. Bind Undo and Redo to the intended load and
   history head, advancing history only for an adopted operation. Preserve valid temporary
   performance settings over the edited preset.
3. **Physical actions and output route.** Mapped movement takes over at the first usable render
   boundary and invalidates pending and future samples of the interrupted app gesture. Bind
   momentary press/release to the input session and target scope. End load-scoped holds when the
   load ends and unwind applicable holds on input loss. Reject stale or duplicate edges that
   could affect a later hold or load. Verify that switching presets preserves whole-pedal bypass
   and that exiting bypass plays the selected rig. Verify effect bypass, tuner, mute, and relay
   fallback as distinct states.

**Exit evidence.** Exercise Clean → Lead → Clean before the service has consumed the prior edit,
a bank reorder racing a relative step, an Undo/Redo against a changed history head, and a held
footswitch or MIDI switch across a rig change and disconnect. Check the first sound and both views
in the file-backed or loopback fixtures, then verify physical takeover and the bypass routes at
the jack on the test pedal. [Pedal service](pedal-service.md) · [UART protocol](uart-protocol.md)

#### 5. Finish durable replay and restart for the full action surface

`pedald` owns persistence, with engine feed support. Extend coverage alongside milestones 3 and 4.

- Extend the exact applied feed and the recoverable preset/history writer to each migrated edit
  class. Update the working preset from its verified results. Group the applied portion of a
  gesture into one shared undo step. Enforce the **10,000-step per-rig cap** for existing and new
  histories through save and restart.
- Start with structural edits. Reserve feed capacity by record count and payload size at
  admission. Identify the preset and graph before the edit and retain enough of the adopted
  effect to reconstruct its changes in order with adjacent numeric edits. Replay onto the
  verified working preset. An unchanged value carried in a full-document edit keeps the preset
  value if the playing value came from expression or another temporary adjustment. A graph or
  target that cannot be matched enters recovery. Make sure the new graph can accept subsequent
  guarded edits and can be recalled from the verified working revision while storage is pending.
  Test that the subscribed views and the replay worker observing the same edit produce one
  history step.
- Preserve stable preset identity across rename. Exercise replacement, deletion, incompatible
  targets and service or engine restarts at every commit boundary. Acknowledge only a contiguous
  prefix covered by durable preset/history commits or durable recovery classifications. A retry
  must neither reapply a mutation nor add a second undo step. Keep unresolved playback provenance
  visible and separate from the verified preset and history.
- Test separate playback checkpoint and preset commits during sustained activity and failing
  storage. Verify recovery from legacy records and interrupted writes, and check on representative
  Core storage that write work and retry pressure leave audio and local controls responsive.

**Exit evidence.** Fault tests show that save status identifies the load and revision actually
committed, the preset and its undo history survive as a pair, and the playback checkpoint resumes
independently. Fast recall passes with the storage worker stalled. Storage and retention pressure
leave physical input responsive. [Preset persistence and resume](#preset-saves-undo-and-restart)

#### 6. Complete the views, enforce the new contract and release the pinned set

ljoss and rigpa own the views. `pedal.project` owns release integration and evidence.

1. **Complete both views.** Finish each action after its service contract is available. Advance
   confirmed state and cursor together. Keep pending intent, confirmed state, save status and
   unknown outcomes distinct. When feedback stops, pause remote writes visibly and keep the
   last-known state marked stale. Catch up from a coherent snapshot before enabling edits.
   Exercise ljoss on Mac and iPad, both rigpa layouts, and two pedals with identically named rigs.
2. **Close compatibility paths.** Test the engine → service → client upgrade order and any Pico
   changes. Verify capabilities, existing on-pedal data and a rollback on the test set. Before
   enabling the revised mode and retained outcomes, audit every entry point in the inventory.
   When the revised mode is active, older clients must either meet the same eligibility rules or
   receive a clear unsupported result for the affected write. Pin the compatible revisions and
   configuration in the component and image records.
3. **Run the release matrix.** Run models, viewer checks and real-service fixtures against the
   pinned sources. Measure at the jack on the same component set under healthy Wi-Fi, one-way
   impairments, remote saturation and failing storage. Review the scenario playback and play
   through the pedal with Rik. Record measured timing budgets, output and UI observations,
   reload and rollback results, and the release decision.

**Exit evidence.** Each scenario has runtime conformance evidence and hardware evidence where
appropriate. The walkthrough confirms responsive healthy control, immediate physical takeover,
independent bypass, accurate save/restart status and clear recovery on a degraded link.
[Working across repos](working-across-repos.md) · [Performance and release acceptance](#performance-and-release-acceptance)

### Performance and release acceptance

Measure each interval separately under healthy conditions and under load. Capture input to
adoption, first affected frame at the output jack, transition completion, and confirmed display
update. Record the p50, p95, p99 and worst observed timing, alongside output queue depth, audio
xruns, deadline overruns, write pressure, and time to show loss and regain control. Use the
existing at-the-jack switch harness and correlate its capture with control and renderer events.
Historical Wi-Fi RTT was around 6 ms median with 40–420 ms tails. Measure the current
action-to-sound paths before setting deadline values. [Wi-Fi observations](rig-edits.md) ·
[Switch timing harness](../../namchain/docs/warm-set.md#measurements-t7-and-t8)

Test with actual footswitches, MIDI expression and momentary switches, rigpa on the pedal, and
ljoss on healthy and impaired Wi-Fi. Delay and drop traffic independently in each direction while
audio and local controls are running. Compare local and audio timing under saturated remote input
and slow or failing storage with the no-remote baseline. Exercise the warm, cold and crossfade
paths and measure the output buffer's contribution. The original D17 test simulated disconnection
by stopping both pedal services. It is a baseline for functionality, with a separate one-way link
test required here. [Original D17 test](../bench-results/2026-11-09-d17-end-to-end-vip/README.md)

Before rollout, demonstrate that healthy controls feel immediate, physical movement takes over at
the first usable boundary, and an expired command has no new audible effect. Show that impaired
Wi-Fi pauses remote control visibly, preserves local operation, and recovers with a fresh view.
Review the scenarios and play through the changes with Rik on the test pedal. Record the budgets
and the conditions under which they hold with the evidence.

## Original D17 plan

Rik approved the original D17 plan on 2026-11-07. The compact rigpa layout and first pedal-owned
implementation shipped on 2026-11-09. The following sections record that plan and its reasoning.

### Context before D17

ljoss owned the rig documents and the engine was described as "a sink, not a mirror". The
decision record behind that included the following.

- [ljoss/docs/ENGINE.md](../../ljoss/docs/ENGINE.md), which says the app owns the document and nothing
  is rehydrated from the engine.
- [namchain/docs/daemon.md](../../namchain/docs/daemon.md), which calls `rig.get` "a diagnostic, not a
  document store".
- D2 and pedal-service.md's ownership table (row 1, "The rig document … | ljoss").

pedald sat beside the engine and owned the on-pedal library, the bank, resume and the mapping.
Five features of the system reflected that split.

- **Nothing is pushed anywhere.** rigpa polls status at 2 Hz and the rig list every 5 s.
- **rigpa saves for itself.** It auto-saves its own edits and keeps its own undo.
- **ljoss overwrites the pedal.** ljoss applies "my document wins" on connect, undoing a rig the
  player chose with a footswitch (pedal-service R6, owed since 2026-10-09).
- **ljoss's library never reaches the pedal.** Files get there only through `scripts/sync-library`,
  which rsyncs with `--delete`.
- **The two apps offer different palettes.** ljoss shows about 100 block types of its own (27
  playable); rigpa shows the engine's raw types.

Separately, vip was in the **box** build (1590DD) with a Waveshare 4.3″ DSI QLED panel
(800×480, capacitive touch). Rigpa needed three changes to run on it.

- the layout is fixed at 1920×480;
- the unit starts only on an HDMI connector;
- `rotation: 270` is set for every host.

**Decision (Rik, 2026-11-07):** the pedal (pedald + namchaind) owns all data about its state and
about how that state can change: rigs, banks, the model/IR library and its files, and the catalogue
of blocks. Every UI is a view that sends commands and receives pushed updates. An update carries
both the cause and the result, e.g. "footswitch 2 pressed → rig switched to Clean", or "MIDI CC 11 →
Amp gain 6.2".

### Why ownership moved

The early design gave ljoss ownership of the rig document. When a player built a rig on the
Mac, that document answered “What does the player want the pedal to play?” Pushing it to the
engine gave the app a straightforward way to realise the player's intent. Using rigpa on the
pedal and ljoss on macOS to control the same pedal, Rik saw the two views get out of sync.
Either interface could be where the player expressed their latest intent. An edit made on the
pedal could therefore make the Mac's document stale even while the Mac was connected.

The September 28 proposal called a structured, user-initiated rig change an **Edit**. Capturing
every such change in ljoss would let someone follow one stream to see everything the player had
asked ljoss to change on the pedal. The first implementation streamed patches for knobs the
engine could ramp. Other rig edits still sent the whole document after a short pause. The
proposed ljoss edit history never shipped. On November 7, D17 gave the pedal a shared undo
history so an edit made in either view could be undone from the other. [Original rig-edit proposal](rig-edits.md)

The November 25 review made the distinction explicit. The early app-owned design answered what the
player wanted the pedal to do. The physical pedal already determined what was actually running.
The player can express intent from either app or a physical control. The request, the actual change,
and the preset or checkpoint written to storage can each arrive at a different time. The revised
[ownership definitions](#state-and-ownership) give each of those facts a source, so every view can
follow changes from every input.

### Decisions (Rik, 2026-11-07, from the question rounds)

These are recorded as **D17** in `pedal.project/plan.md`'s Decisions table (M0). Superseded text gets
the usual "Superseded by D17" markers.

**The pedal and its protocol**

- **Two endpoints stay ("beside").** Edits still stream straight to namchaind. namchaind gains a
  subscription that pushes every change to every subscriber. pedald gains an event stream for
  pedal-level events: a trigger, the action it caused and the result; library, bank and
  saved-state changes.
- **The pedal auto-saves.** pedald writes the edited rig to its library entry once an edit settles,
  whoever made it. There is no Save button anywhere.
- **Performance changes to a rig** show in every UI and leave its stored preset intact. For
  example, switching off one effect with a mapped footswitch changes what the player hears.
  Selecting that rig again recalls the effect settings in the preset. Edits come from ljoss,
  rigpa, and the encoder while it drives rigpa.
- **Pedal bypass** belongs to the pedal as a whole. Switching rigs, including switching away
  and back, preserves the pedal's bypass setting.
- **One shared undo history, kept by the pedal.** Undo in any UI steps back through the latest
  edits, whoever made them. Each rig has its own history, stored on the card beside the rig, so it
  survives switching away and restarts.
- **Resume brings back exactly what was playing,** performance changes included, as it does today.
  The pedal also remembers which values were performance changes, so they still aren't auto-saved
  after the restart.
- **The pedal serves the catalogue.** It is the engine's types plus named block templates made from
  ljoss's 27 playable blocks, with their names and 0–10 knobs, so ljoss and rigpa offer the same
  blocks. The ~75 unplayable ljoss blocks leave the palette.
- **What the engine can't play is hidden** until it can: lane pan, split modes other than a plain
  split, interface-only knobs. Visual-only data (layout, chain type, the template a block came from)
  lives in the engine document's `meta`.
- **Banks: view and reorder from both apps.** The footswitch/MIDI map stays a file for now, but
  every app sees what each press did.
- **The map file gains two actions now:** a switch that toggles a block, and a CC that moves a
  rampable parameter. Until the map editor and the MIDI firmware exist, these are the sources of
  performance changes.
- **Picking a rig plays it,** in both apps, so the rig you edit is always the one you hear.
- **Deleting the playing rig moves the pedal to its bank neighbour,** as a footswitch press would.
- **A new rig goes right after the running rig** in its bank if there is room (8 rigs). Otherwise it
  goes at the end of the last bank, starting a new bank if needed.
- **`scripts/sync-library` is retired.** pedald becomes the only writer of models and IRs.

**ljoss**

- **ljoss stops owning rigs.** Rig editing and rig management are disabled while it isn't connected.
  The offline state is empty: the pedal list and the Models & IRs library stay usable, and ljoss
  keeps no copy of any pedal's rigs.
- **Several connections, one view.** ljoss keeps a live connection to every known reachable pedal
  and shows one selected pedal.
- **The pedal list:** each pedal's name and whether it's connected, plus a "show disconnected"
  switch, off by default.
- **Recognising a pedal:** by an id generated once and stored with the pedal's data under
  `/var/lib/pedal`, carried in its backup. A restored card is the same pedal; a fresh card is a new
  one.
- **Finding pedals:** each pedal announces itself over Bonjour/mDNS, and ljoss also tries each known
  pedal's remembered address. A new pedal asks for its token once; BLE pairing stays a separate,
  later plan.
- **The first meeting with an unrecognised pedal** brings up a content-based comparison:
  - two boxes, "add to pedal" and "add to ljoss", both ticked by default, each expandable to
    per-file ticks;
  - identical content under another name counts as present;
  - a same-path clash keeps both, renaming the incoming file (e.g. `Twin (vip).nam`);
  - files coming into ljoss go to a folder chosen the first time (default: the first library
    folder), which ljoss remembers;
  - after the first meeting, a "Compare files…" action on each pedal runs the comparison on request;
  - **nothing is ever deleted, and no deletion is offered.**
- **ljoss's own rigs:** a one-off "Copy ljoss's rigs to this pedal…" offer, per rig, uploading the
  files each rig needs. Unplayable parts are reported and left out. The old files stay on disk,
  unused.
- **The model/IR picker lists the pedal's files only.** ljoss's own files reach a pedal through
  "Compare files…".
- **No "this computer" pedal.** Remove the run-locally controls from ljoss's UI, and stop the local
  start at launch. Leave the LocalEngine code in place, and build nothing new for running locally.
- **Mac only for now.** ljoss is built and checked on the Mac; iOS keeps compiling, with no device or
  simulator testing in this change.

**rigpa, 4.3″ (built first)**

- **Layout and choice:** landscape 800×480, selected at startup by a `rigpa.json` key with a
  command-line override. The bar layout stays the default.
- **Home is a big play view:** the rig name, its place in the bank and the next rig, the blocks as
  tap-to-toggle chips, and the cause of the last change. "Rigs" opens the rig list; "Edit" opens an
  ljoss-style chain editor.
- **First version:** switching rigs, editing blocks, building rigs, and the tuner. Every screen works
  by touch **and** by rotary/apply/back.

### Defaults (Claude's, approved with the plan)

- **Stale structural edits are refused.** A stale edit gets `if_seq` → `conflict`, and the app then
  adopts the pedal's document and says so. The original default for knob streams was
  last-writer-wins. See [physical takeover](#physical-takeover) for the revision.
- **Adding a block that needs a file opens the picker first,** and cancelling adds nothing. So the
  pedal never holds a half-made block.
- **What counts as one undo step:** one gesture (tagged by the app), or a run of edits to the same
  control with gaps under 1.5 s.
- The [preset and undo section](#preset-saves-undo-and-restart) gives the revised undo limit.
- **Edits from clients that don't name themselves** (old builds, scripts without `--client`) are
  shown but never saved.
- **After a crash, if `resume.json` doesn't match `last.json`,** value differences count as
  performance, so they are never baked into the stored rig.
- **A clashing incoming file is named after its source:** `Twin (vip).nam` into ljoss,
  `Twin (<computer name>).nam` onto a pedal.
- **Tokens:** a known pedal's token is tried only on a host whose Bonjour name or address matches
  that pedal. Anything else asks.
- **The panel:** its rotation (0 or 180) is set by looking at it in the box. If eglfs can't drive
  it, work stops and I report back.

### Who owns what, after D17

| What | Owner | How an app sees it |
|---|---|---|
| The running document, parameters, mute, health | namchaind | `engine.subscribe` events |
| Stored rigs, banks, saved state, undo history, the performance overlay, the pedal's id and name | pedald | `GET /events` (SSE) |
| Model/IR files and their hashes | pedald (the engine scans them) | `/library/…` and `library` events |
| The block catalogue | `engine.schema` + pedald's `templates.json` | `engine.schema`, `GET /catalogue` |
| A press, a CC → an action | Pico → pedald's map | `action` events: cause, action, result |

Edits go from the apps straight to namchaind: `rig.patch` streams, and `rig.apply` with `if_seq`,
each tagged with who made it. Commands go to pedald: switch rig, create/rename/delete rigs,
undo/redo, banks, files.

### Original milestones

Two phases, in this order. A demo on the Mac, and Rik's review, follow every milestone.

#### M0. Housekeeping (pedal.project, docs only)

- **Move this plan** here, out of the `plan/` folder that plan mode wrote it to at the workspace
  root, which `scripts/workspace check` refuses.
- **Record the decision.** Add D17 to `plan.md`'s Decisions table, and mark "Superseded by D17" on
  `docs/pedal-service.md`'s ownership row ("The rig document … | ljoss") and on R6, which this
  closes.

#### Phase A: rigpa on the 4.3″ panel (first)

##### C1. Two layouts on one `rigpa_core`: compact Play, Rigs, Tuner and Settings (rigpa)

**Choosing the layout**
- A new key `display.layout` in `rigpa.json` takes `wide` (the default) or `compact`.
- A new flag `--layout` overrides it. An invalid value exits with code 2, as `rotation` does
  (`src/app/Config.cpp`, `src/main.cpp`).

**Sizes**
- A new `src/app/LayoutSpec.{h,cpp}`, exposed to QML as `App.layout`.
  - `wide` keeps today's numbers.
  - `compact` is:
    - 800×480, a 52 px top bar, a 40 px bottom bar, and no menu or info columns;
    - tiles of 132×72, a tuner bar of 560, a flowEQ curve of 280×188;
    - an 800 px keyboard and a 60 px title on the Play view.
- Make the sizes that are fixed in C++ settable:
  - `RigEditorModel`'s style gets a setter;
  - `TunerModel::kBarWidth` and `FlowEqModel`'s curve size become members;
  - the rig-list width setting applies to `wide` only.
- `qml/Theme.qml` reads every size from `App.layout`.
- `qml/Main.qml` takes its design size from `Theme`, picks `Shell.qml` or
  `qml/compact/CompactShell.qml` with a `Loader`, and sizes the keyboard from the layout.

**The compact views** (`qml/compact/`)
- **CompactShell:**
  - top bar: the title or rig name, a health dot and DSP %, and Undo/Redo where they apply;
  - bottom bar: the apply/back hints and messages.
- **PlayView:**
  - the rig's name, large;
  - "Bank 1 · 3 of 8" and "Next: Crunch";
  - the blocks as chips you tap to switch on or off;
  - a status line;
  - buttons for Rigs, Edit, Tuner and Settings.
- **RigsView:** the rig list, full screen, with New, Rename, Copy and Delete.
- **Tuner:** the existing `TunerView`, at compact sizes.
- **Settings:** today's settings, plus a Status page holding what `InfoPanel` shows.

**New in `rigpa_core`**
- `src/rig/PlayModel.{h,cpp}`:
  - its chips come from `RigDocument::flatten`;
  - a chip toggles through `RigSession::toggleBypass`;
  - it has its own `FocusRing` and a "last change" line.
- `src/pedald/PedaldStatus.{h,cpp}`: polls `/status` once a second for the bank position and the
  next rig. It is a stopgap, replaced by events in O5.

**Navigation and the encoder**
- `Navigator`'s `MainView` gains Play and Rigs, and `--view` accepts `play`, `rigs` and `edit`.
- The encoder rows for the compact views go into `docs/spec.md`:
  - **Play:** the chips, then the buttons.
  - **Rigs:** the rows, then the buttons.
  - **Edit:** the blocks in signal order.
  - **Deeper views:** as in `wide`.
- The Mac's key stand-ins and `--input` work unchanged.

**Checks**
- New `tst_layout`: both presets, config against flag, an invalid value.
- Compact rows in `tst_navigator`, `tst_tuner` at bar width 600, and the editor wrapping at 800.
- `PlayModel`: a unit test, plus a live test where `POST /event` moves the rig and the model follows.
- Screenshots at exactly 800×480: a `.dev/rigpa-compact.json` with scale 1, then
  `QT_QPA_PLATFORM=offscreen … --view play|rigs|tuner|settings --screenshot`.
- The wide screenshots taken again, to show they haven't changed.

##### C2. Compact editing (rigpa)

- New views in `qml/compact/`:
  - `ChainView.qml`: `RigEditorPanel`'s drag, trash and auto-scroll, with the compact style, and +,
    Undo, Redo and Back;
  - `KnobsView.qml`: the node editor's grid filling 800×388, with `FlowEqPanel` at its compact size;
  - `PickerView.qml` and `AddView.qml`;
  - the rig dialog, laid out above the 800 px keyboard.
- No model changes: `NodeEditorModel`, `PickerModel`, `PaletteModel`, `RigManager` and `EditStream`
  are reused as they are.
- **Checks:** `--input` scripts that open every overlay, with a screenshot of each; the existing
  live tests still pass.
- **Demo:** build a whole rig in the compact layout, rename it on the keyboard, and use the tuner.

##### C3. vip and the panel (pedal.project, rigpa's deploy)

1. **Read-only first,** under the host lock:
   - find which DRM card publishes the DSI connector: `/sys/class/drm/card*-*/status`, each card's
     driver, and `/dev/dri/by-path/`;
   - make one eglfs run with `QT_LOGGING_RULES=qt.qpa.*=true`.

   `drm_rp1_dsi` publishes the connector, not vc4, so `devices/vip/rootfs/etc/rigpa/kms.json` (which
   names vc4) has to change.
2. **The configuration:**
   - `devices/vip/rootfs/etc/rigpa/rigpa.json` gets `"display":{"layout":"compact","rotation":0}`,
     or 180 if the panel sits upside down. The common file stays the bar's.
   - `devices/common/rootfs/etc/systemd/system/rigpa.service.d/10-pedal.conf`: `ExecCondition`
     accepts a connected DSI connector as well as HDMI.
   - Update the comment in `20-vip.conf`.
   - `rigpa/dev/vip-vnc` runs at 800×480 for the compact layout.
3. **Deploy:** back up, apply, run `scripts/deploy-rigpa` (vip still runs 179e202), then
   `scripts/components-lock`.
4. **On the panel:** taps at the corners and on keyboard keys land where touched, and the rig name
   reads from standing height.
5. **Soak:** 10-minute legs (meters off, meters on, idle, `--demo-animate`) beside a heavy rig with
   its neighbour warm. 0 xruns. Evidence to `pedal.project/bench-results/<date>-rigpa-compact-vip/`.
6. **Records:**
   - `fleet/parts/rigpa-compact.json` and `fleet/builds/box.json`;
   - the rigpa-compact row in `docs/operations-plan.md`;
   - rigpa's `docs/spec.md` and `docs/plan.md`.

#### Phase B: the pedal owns its data (engine, then service, then apps)

##### O1. namchain: events (the contract first, in `docs/daemon.md`)

**Protocol**
- `engine.hello` may carry `client: {name, version, instance}`, and the reply adds `connection`.
- New methods:
  - `engine.subscribe {events: [rig, params, state, assets], min_interval_ms, echo, documents}`;
  - `engine.unsubscribe`.
- Mutating requests may carry:
  - `tag`, which is echoed in the events;
  - `if_seq`, refused with `conflict` if the document has moved on.
- Replies and `rig.get` carry `seq`.
- New features: `events`, `client_name`, `op_tag`, `if_seq`.

**Event frames** carry `event` and no `id`:
- `rig.replaced`: why (load, apply, switch, reload or startup), the origin and the document.
- `rig.params`: coalesced values with their origins, each naming the document node it resolved to,
  from `ResolvedEdit`.
- `rig.patched`: a structural change or a block being enabled or disabled, its ops and the document.
- `engine.mute`.
- `engine.state`: state, health, issues, rig, generation, warm and cost. It is compared at most every
  100 ms; DSP load and levels stay polled.
- `engine.assets`.
- `resync`.

**Implementation** (`src/daemon/daemon.cpp`, `include/namchain/daemon/daemon.h`)
- Each session gets an id, a name and a subscription.
- Events are sent on the control thread after every successful change, and also from
  `sync_warm_switch()`, SIGHUP and startup.
- `flush_subscriptions()` runs in the loop. Pending parameter values are flushed before a
  structural event, so the order holds.
- A subscriber whose unsent output passes 256 KiB has its events dropped, and gets `resync` once it
  is below 64 KiB again. The render path is untouched.
- `namchainctl` gains `--client`, `watch` and `set --tag`.

**Docs**
- An Events section in `daemon.md`.
- Rewrite "a diagnostic, not a document store" and the "no telemetry subscription" note.
- A note in `ui-integration-plan.md` §1.1.
- `sessions.md`: the recorder skips events.
- A pedal host needs `tcp_max_connections` of at least 8.

**Checks**
- `tests/test_events.cpp`:
  - origin and tag;
  - the resolved node, including a macro addressed by element;
  - structural changes carry the document;
  - `rig.replaced` on load, apply, and warm and cold switches;
  - mute, health and assets events;
  - coalescing: 100 ops in 50 ms give at most 2 frames, last value kept, order kept;
  - `echo: false`;
  - a slow reader gets `resync` and memory stays bounded;
  - `seq` and `if_seq`;
  - an unsubscribed client never gets an unsolicited frame;
  - SEQPACKET.
- `watch` in `tests/cli/run_ctl.cmake`, and the RTSan and TSan builds.
- On vip: `deploy-engine`, then a 10-minute soak with a subscriber and a 100 Hz knob stream. 0
  xruns and render p99 unchanged.
- **Demo:** `namchainctl watch` while a footswitch is pressed.

##### O2. pedald foundations (`docs/pedal-service.md` first)

**Identity**
- `/var/lib/pedal/state/pedal.json` holds `{id: uuid4, name: hostname, created}`. `pedald seed` and
  `run` create it, and the backup carries it.
- `GET /pedal` returns `{id, name, api: 2, service, engine: {port, protocol}, http: {port}}`.
- `PUT /pedal {name}` renames the pedal.

**`httpd.py`**
- Connection caps: 16 in all and 6 event streams, as `pedald.json` keys.
- A 5 s deadline for the first byte of a request.
- Handlers can return a stream or a file as well as JSON.
- Request bodies are streamed instead of built up with `bytes +=`.
- Thread names include the port, which also fixes the flaky thread-count test.

**The main loop**
- One `select` over the UART, the engine-event socket (from O4) and a wake pipe. This stops the spin
  when there is no UART.
- HTTP routes that need the engine queue their work to the loop and wait up to 10 s.

**`GET /events` (SSE)**
- `id:` is pedald's sequence number. A 512-event ring serves `Last-Event-ID`; anything older gets
  `resync` and then `hello`.
- A `: ka` keep-alive every 15 s.
- The events:
  - `hello`;
  - `action` (the cause `{source, kind, a, b, label}`, the action and the result);
  - `running` (rig, bank position, next rig, performance keys);
  - `saved`, `history`, `library`, `bank` and `engine`.
- A `Pedal-Client` request header names who caused a change.

**mDNS:** `devices/common/rootfs/etc/systemd/dnssd/pedal.dnssd` (`_pedal._tcp`, port 47820, TXT
`api=2 engine=47810`).
- systemd-resolved serves it: vip already runs resolved with MulticastDNS on, so no package is
  added.
- `pedal-device` restarts resolved when the file changes.

**Gaps fixed:** `library.put` accepts absolute paths; `daemon.py:808` mixes seconds and
milliseconds; `rename_in_bank` misses dict-shaped banks.

**Checks**
- `test_identity`.
- `test_sse`: format, replay, resync, keep-alive, caps, a slow client.
- `test_httpd`: caps, deadline, streams, thread names.
- The loop sleeps when there is no UART, and each fixed gap has a regression test.
- On vip: the churn gate from the "Threads" section of `pedal-service.md`, including abandoned SSE
  connections. Threads stays flat.
- From the Mac: `dns-sd -B _pedal._tcp` lists vip, and `curl -N …/events` shows a footswitch press.

##### O3. pedald: files and the catalogue

**Templates**
- `ljoss/Tools/export-templates` is built from the SwiftUI-free `Catalogue/` and
  `Engine/BlockMapping.swift`, the way `Tests/run-model-tests.sh` builds its tests.
- It writes the 27 playable blocks to `pedal.project/devices/common/rootfs/usr/local/lib/pedald/
  templates.json`, which is their one home from then on. For each block:
  - names, categories and symbols;
  - node slots and types;
  - controls, with their transforms (`direct`, `knob_decibels`, `knob_fraction`,
    `knob_attenuation`, `multiplied`, `option`, plus `engine_range`).
- Interface-only knobs are left out.
- Every transform can be inverted, so a knob's position comes from the engine's value and nothing
  extra is stored.

**`meta` conventions** (written up in `pedal-service.md`)
- Template nodes: `{template, slot}`.
- Lane gains: `{kind: "lane_gain"}`.
- Chains: `{source}`. The document: `{layout}`.
- The tuner: `{ephemeral: "tuner"}`.
- Ids stay as both apps write them today: element = block id, node = `<element>-<slot>`.

**Routes**
- `GET /catalogue`: the templates, each checked against `engine.schema` when the engine connects;
  those that fail are listed under `refused`.
- `GET /library/{models,irs}`: what `engine.assets` lists, plus `sha256` and NAM metadata.
  - The hashes are cached in `/var/lib/pedal/cache/hashes.json`, keyed by path, size and mtime.
  - A worker thread computes them.
  - The cache is left out of the backup.
- `GET /library/{models,irs}/<path>`: the file itself, with its sha256 as the ETag.
- `PUT …/<path>` with `If-None-Match: *`, which never overwrites:
  - 412 if the path exists;
  - 409 if the id already has a different file;
  - 413 if it is too large, 507 if the card is full;
  - 422 for a model that isn't 48 kHz.

  The file is staged as `.part`, hashed while it streams in, fsynced and renamed, and the engine
  rescans.
- `POST /library/refresh`.

**Retiring `scripts/sync-library`**
- Delete it. `scripts/soak/soak-replay` gets `--refresh-library-at` in its place.
- Remove its mentions:
  - pedal.project's `AGENTS.md` Commands, and `plan.md`;
  - `docs/`: `working-across-repos`, `pedal-service`, `pairing`, `pro`, `zap`, `vip-image`,
    `rig-edits`, `operations-plan`;
  - `namchain/docs/assets.md`;
  - rigpa's dev scripts and `docs/plan.md`.
- `rigpa/dev/dev-pedal` gives pedald an APFS clone of the library (`cp -c -R`), never the real
  `~/Documents/Audio`, now that pedald writes files.

**Checks**
- `test_uploads`: every refusal, no overwrite, a streamed 64 MiB upload with flat memory, staged
  files invisible.
- `test_listing`: a second listing hashes nothing.
- `test_catalogue`.
- From the Mac: upload a model and an IR, play a rig that uses them, and download one with a
  matching sha256.

##### O4. pedald keeps the rig

**Following the engine:** `pedald/events.py` opens a second engine connection as `client: pedald`,
subscribed to everything. It reconnects and resyncs with `rig.get`.

**What is playing:** `pedald/running.py`, pure, holds the engine document, the stored file and the
performance overlay. It classifies every change:

| The change | Treated as |
|---|---|
| pedald's own, tagged `perf:*` | performance |
| pedald's own, tagged `undo`, `redo`, `rename` or `load` | bookkeeping; `load` clears the overlay |
| from a named client | an edit: its keys leave the overlay, it becomes an undo step, and it is saved |
| a whole-document apply | merged key by key against the overlay; a tuner mount changes nothing once stripped |
| a document with another name | another rig is now running |
| from an unnamed client | foreign: shown, never saved |

**Autosave**
- 1 s after the last edit, pedald writes the edited document through `library.put` if it differs:
  overlay keys go back to their stored values and ephemeral nodes are stripped. SSE sends `saved`.
- A new `pedald.json` key, `autosave`, stays false on vip until O5 deploys. Until then rigpa's
  autosave is the only one running.
- Edits made while pedald was down are found on reconnect and saved as one undo step.

**Resume:** `last.json` stays the engine's document as played, performance included.
`state/resume.json` holds its hash and the overlay. At start, a matching hash restores the overlay,
so performance values keep playing and are still not saved.

**Undo** (`pedald/history.py`)
- One file per rig, `state/history/<rig>.json`, holding node-level reverse deltas. Steps and limits
  follow the defaults above.
- The file is written atomically with each autosave, moves when the rig is renamed and goes when it
  is deleted.
- `POST /undo` and `POST /redo` publish with `rig.apply`, `if_seq` and a tag, then put the current
  overlay back on top. `GET /history` lists the steps, and SSE sends `history`.

**Commands**
- `PUT /running {rig}` goes through the footswitch's path, with the cause "app". It answers 409 if
  the engine's verdict is `over`.
- `POST /library/rigs {name, from: null|rig|":running", document?, load}` covers new, duplicate and
  migration. A new rig is placed as D17 says.
- Rename also renames the running document, its history and its bank entries.
- Deleting a rig removes its history; if it was playing, the pedal moves to the bank neighbour.
- `GET /bank` and `PUT /bank`: every name must exist, no bank may be empty, and a bank holds at most 8
  rigs.

**Map actions** (in `state/midi-map.json`)
- `{block: "<element>"}` toggles that block's bypass, tagged `perf:`.
- `{param: {element, slot, param}}` on a CC drives a rampable parameter only, at most every 10 ms,
  one in flight.

**Checks**
- Unit tests: `test_running`, `test_autosave`, `test_history`, `test_resume`, `test_commands`,
  `test_bank`, and `test_mapping` for the block and param actions.
- A live test against a null-backend namchaind (skipped if there isn't one):
  - an edit reaches the file within 1 s;
  - a mapped `POST /event` toggles a block, leaves the file alone, and lists the block as
    performance;
  - undo restores the edit;
  - after both daemons restart, the document and the overlay are kept;
  - switching away and back restores the stored values.
- On vip, with autosave still off: measure press-to-switch with the T7 harness. If the loop adds
  more than 20 ms, move document parsing to the worker.

##### O5. rigpa follows the pedal (both layouts)

**Engine connection**
- `EngineClient` routes event frames.
- `EngineSession` says `client: rigpa` and subscribes with echo off.
- The status poll drops to 1 Hz, for DSP and xruns only. Levels stay polled.

**`RigSession`**
- It applies `rig.params` and replaced documents instead of re-reading the rig.
- Knob drags carry `g:<uuid>` tags, and whole applies carry `if_seq`.
- Undo and redo call pedald, and `canUndo`/`canRedo` come from SSE `history`.

**pedald's events:** `src/pedald/PedaldEvents.{h,cpp}` (SSE over `QNetworkReply`) replaces
`RigList`'s 5 s poll and C1's `PedaldStatus`.

**`RigManager`**
- Its own autosave goes, and the saved state comes from SSE.
- New, copy, rename, delete and save-as go through pedald.
- Loading a rig is `PUT /running`.

**Templates** (`src/rig/Templates.{h,cpp}`, transforms in both directions)
- `PaletteModel` lists the templates plus the engine's own types, including parallel split and
  flowEQ.
- Tiles and chips use template names.
- The node editor shows a template's 0–10 controls, and schema controls for raw nodes.
- `isLaneGain` reads `meta.kind` first, so a Gain block placed last in a lane is no longer mistaken
  for the lane's level.

**Also**
- An SSE `library` event triggers a rescan.
- A Banks view: a tab in Rigs on compact, beside the rig list on wide. It reorders by touch drag or
  the encoder and saves with `PUT /bank`.
- The Play status line shows real causes, e.g. "Footswitch 2 → Clean Lead" or
  "ljoss: Amp · Bass 6.2".

**Checks**
- Unit tests: `tst_engineevents`, `tst_pedaldevents`, `tst_templates`, and the lane-gain case in
  `tst_edits`.
- Live tests:
  - rig operations through pedald;
  - undo across clients;
  - a new `tst_follow_live`: a `namchainctl` edit reaches rigpa within 100 ms, and a `POST /event`
    shows on the status line.
- Screenshots of both layouts.
- Deploy to vip with `pedald.json` `autosave: true` in the same step.

##### O6. ljoss: pedals and viewing (macOS; iOS keeps compiling)

**New files**
- SwiftUI-free, so they compile into the test runner:
  - `Ljoss/Pedal/PedalProtocol.swift`, `SSEParser.swift`, `KnownPedals.swift`;
  - `Ljoss/Engine/EngineEvents.swift`;
  - `Ljoss/Engine/DocumentDecoder.swift`. It turns the engine document, templates and schema into
    template blocks, raw blocks and lanes, keeps the original ids, and gives a read-only reason
    for any graph it can't show.
- `meta` becomes a JSON value type, since rigpa writes numbers and booleans into it.
- `PedalDiscovery.swift`: an `NWBrowser` for `_pedal._tcp`.
- `PedalClient.swift`: URLSession, plus SSE with `Last-Event-ID`.
- `PedalSession.swift`: `@Observable`, one per pedal. It holds:
  - its `EngineSession`;
  - the running document and its view;
  - rigs, bank, saved and history state;
  - the catalogue and the file listing.

  Pedals not on screen subscribe to rig and state only.
- `PedalFleet.swift`: the known pedals, the selection, and `showDisconnected` (false by default).

**Tokens**
- Keychain service `namchain.control`, one account per pedal id. The old single token moves to the
  first pedal that answers at the old host.
- A Bonjour host is matched to a known pedal by name or address before any token is tried. If it
  matches none, "Add Pedal…" asks for a token once.
- Records are merged by id.

**`EngineSession`**
- Says `client: ljoss` and subscribes.
- On connect it reads the pedal's rig instead of applying its own. This removes "my document wins"
  (`EngineSession.swift:222-224`).
- `EngineClient.deliver` routes events.

**UI**
- A pedal list at the top of the sidebar: name, a connected dot, the "Show disconnected" toggle and
  "Add Pedal…". The selected pedal's rigs are listed below it.
- The detail shows the running rig, read-only in this milestone.
- Offline, an empty state, with the Models & IRs page still working.

**Removed:** the "This Mac" section of `Views/HardwareSettingsView.swift`, and the start at launch
(`App/LjossApp.swift:88-95` and `:114`).
- `LocalEngine*.swift` and `AppDelegate` stay.
- `RigLibrary` becomes a read-only reader of the old rigs, with no starter rigs and no writes.
- `NSBonjourServices` in `project.yml` gains `_pedal._tcp`.

**Checks**
- New test groups in `Tests/run-model-tests.sh`:
  - Decoder: an old rig encoded with meta decodes back; raw nodes made by rigpa;
    `default-rig.json`; a graph it can't show;
  - SSEParser, PedalProtocol, Registry, EngineEvent.
- Every ljoss milestone builds for macOS and also runs `xcodebuild -scheme Ljoss -destination
  'generic/platform=iOS' CODE_SIGNING_ALLOWED=NO build`.
- `Tools/check-device.sh` checks the subscription.
- **Demo:** ljoss finds vip, shows its rig, and follows a footswitch press with its cause.

##### O7. ljoss: editing through the pedal

**Templates**
- `Catalogue/Templates.swift` builds the components and mappings from the pedal's templates.
- `DocumentEncoder` takes its mappings from there, writes `meta.template` and `slot`, and keeps the
  original ids.
- `ParamTransform.invert` is added.

**Edits**, compared against the pedal's document:
- rampable values are sent as tagged patches;
- structural changes go as `rig.apply` with `if_seq`; a `conflict` adopts the pedal's document, with
  a notice;
- enabling or disabling one block uses the `bypass` patch op.

**The palette:** the pedal's templates plus the engine's own types. The ~75 unplayable blocks go,
and lane pan, splits other than Y and interface-only knobs are hidden. The picker lists the pedal's
files only.

**Commands**
- Undo and Redo (menu, toolbar, ⌘Z/⇧⌘Z) call pedald.
- New, Duplicate, Rename and Delete call pedald.
- Picking a rig is `PUT /running`.
- A `BanksView` with `.onMove` saves through `PUT /bank`.
- All of these are disabled when no pedal is connected.

**Checks**
- Templates: every transform both ways, at the knob's grid points and at `engine_range`.
- Encoder: templates as the source, meta written, ids kept.
- Edits: tags and conflicts.
- `Tools/check-streaming.sh`.
- **Demo:**
  - build a rig in ljoss on vip;
  - rigpa shows the same names and knobs;
  - Undo on rigpa reverts ljoss's edit;
  - reordering a bank changes the footswitch order.

##### O8. ljoss: files and migration

**Hashing:** `AssetEntry` gains `sha256` (a SwiftData lightweight migration). It is computed when
`AssetScan` reads a file, and the size and mtime cache stays.

**`FileComparison`**, pure:
- identical content anywhere counts as present;
- the same path with different content keeps both, the incoming file renamed after its source
  (`(vip)`, then `(vip 2)`);
- nothing is deleted or overwritten.

**`CompareFilesSheet`**
- Two ticked boxes, each with a per-file list.
- Uploads are `PUT` with `If-None-Match: *`; a 412 means rename and retry.
- Downloads go to the folder chosen once (default: the first library folder), keeping sub-folders,
  then the library rescans.
- It appears the first time ljoss meets a pedal id, and after that from "Compare files…".

**"Copy ljoss's rigs to this pedal…"**, one rig at a time:
- the rig is encoded by the old encoder and mappings, with meta;
- unplayable parts are reported and left out;
- file references are rewritten by hash, and missing files are uploaded;
- it is created with `POST /library/rigs {name, document}`;
- the old files are left alone.

**Checks:** FileComparison, Migration, and Assets (unchanged files aren't read again).
- **Demo:** compare files with vip, migrate a rig, see it in rigpa.

##### O9. Close-out (docs)

- pedal.project:
  - `plan.md` "Next session starts with";
  - `AGENTS.md`: the Architecture section, and the Commands list without sync-library;
  - `docs/working-across-repos.md`: the ljoss and rigpa rows;
  - `docs/pedal-service.md`: the staged versions, now v4;
  - `docs/pairing.md`: discovery is built.
- ljoss: `docs/ENGINE.md`, `ARCHITECTURE.md`, `ASSETS.md` and `AGENTS.md`. The `Pedal/` files join
  the test runner, and the stale local-engine-branch note goes.
- rigpa: `docs/spec.md` (Data, Saving, following other clients) and `docs/plan.md`.

### Original working rules

- Work in the repo that owns the change: engine before service before apps. Change a contract in its
  doc first: namchain's `docs/daemon.md`, pedal.project's `docs/pedal-service.md`.
- Every commit is green on its own and goes to `main`. Nothing is pushed until Rik says so, and
  `scripts/public-check` runs before any push.
- On vip: `scripts/host-lock`, a backup first, and no builds. Evidence goes in a repo's
  `bench-results/`.
- After each milestone: stop, demo on the Mac (screenshots and how to run it), and wait for review.

### Original rollout risks

- **eglfs on the DSI panel** (Mesa on `rp1-dsi`) and touch mapping. The fallback is software
  rendering on linuxfb, which is Rik's call.
- **800×480 is tight:** legibility from standing height, and a dialog has about 174 px above the
  keyboard.
- **Mistaking performance for an edit** would bake performance values into stored rigs. The
  classification, merge and resume rules carry most of the tests.
- **Events under load:** coalescing and ordering bugs, and memory on a 1 GB host (bounded by the
  outbox limit and `resync`).
- **While pedald is down,** nothing is saved and there is no undo. Edits are found when it
  reconnects.
- **Footswitch latency**, if pedald's loop parses large documents. Measured after O4.
- **Connection budgets:** namchaind's 8 TCP connections (pedald 2, rigpa 1, each ljoss 1,
  namchainctl), and pedald's own caps.
- **Mixed versions during the rollout:** feature flags, `api` and the `autosave` switch handle them.
  An old ljoss counts as foreign.
- **systemd-resolved's DNS-SD responder** may misbehave. The fallback is avahi, a new package.
- **The 27 mappings exist twice** until migration is done: ljoss's old table and the pedal's
  templates. The old table goes once migration is finished.

### Verification, end to end (after O8, vip in the box)

1. ljoss starts, finds vip over Bonjour and shows it as connected. pro is hidden unless "Show
   disconnected" is on.
2. On a first meeting (a fresh card), the comparison appears with both boxes ticked. Untick one file
   and accept: files arrive both ways, a clashing file arrives renamed, and nothing is deleted.
3. Build a rig in ljoss. The pedal plays it, rigpa's play view on the panel shows the same blocks and
   names, and the pedal has saved it (`GET /library/rigs/<name>` matches) without anyone pressing
   Save.
4. Footswitch 2:
   - the rig switches;
   - ljoss and rigpa both show "Footswitch 2 → <rig>".

   Footswitch 3, mapped to a block:
   - the block toggles in every app;
   - the stored rig is unchanged;
   - switching away and back restores the block to its stored setting.
5. Undo on rigpa reverts ljoss's last edit. Toggle the block again with footswitch 3 and restart
   the pedal. Undo still works, and the performance toggle is still playing and still unsaved.
6. Take ljoss off the network: it shows the empty state, rig editing is disabled, and Models & IRs
   still works.
7. Engage pedal bypass, select another rig, then return to the first. Bypass stays engaged
   throughout. Repeat with bypass disengaged and verify it stays disengaged.

Each milestone's own checks are listed under it.
