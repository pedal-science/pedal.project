# Live-control scenarios

From the root of `pedal.project`, run:

```sh
python3 -m http.server --bind 127.0.0.1 --directory scenarios 8765
```

Open [the scenario viewer](http://127.0.0.1:8765/). Choose a scenario, then
step forward and back or jump to a timeline event. The output waveform is
illustrative. One model tick represents a playback opportunity.

```sh
scripts/check-live-scenarios
```

The check needs Python 3 and Java. It downloads TLC 1.7.4 and verifies
its SHA-256, or verifies a local copy provided via `TLA2TOOLS_JAR`. The
normal pedal test and image builds and CI call the same command.

Add cases to `catalogue.json` and `cases/` with matching stable IDs.
Each case selects the permitted actions and time bounds for the shared
TLA+ specification. The initial step gives the complete state projection.
Later steps specify the changed values and the explanation shown in
the timeline. The checker generates the TLC configurations from the same
files the viewer reads. The unrestricted model explores interleavings
with those actions and bounds. The second model checks that the illustrated
trace reaches its end and matches the displayed projection at every step.

The current models cover one remote gain edit, including a switch away from its
target rig and a return to a new load of that rig. The audio queue
has two slots and playback consumes a slot each tick when one is available.
The Wi-Fi case models detected feedback loss, permit expiry and snapshot
recovery. `interrupted-preset-save` checks that the acknowledged preset and
undo stay paired through an interrupted write. It also checks progress once
storage is available again. The storage fault in `test_commands.AutosaveOn`
exercises the corresponding runtime retry while the control loop answers
requests. `independent-playback-restart` depicts recovery of the sounding
value and preservation of the saved preset and undo. The playback checkpoint
fault and restart fixtures in `test_resume` and `test_rig_live` exercise
the storage and engine paths. `independent-output-bypass` checks the separation
of playback routing, preset selection and temporary block bypass. The engine's
file-backend test checks the corresponding output samples. Conformance with the runtime and
timing at the jack are tracked in the [implementation plan](../docs/pedal-owns-state.md#implementation-plan).

[`legacy-http-event-refused`](cases/legacy-http-event-refused.json) covers the guarded service
and engine refusing a legacy app's footswitch-shaped HTTP event and direct rig write while a
physical footswitch can still switch presets. TLC checks that the refusals and a SIGHUP refresh
leave the pedal and queued audio unchanged.
`test_guarded_http_refuses_legacy_writes_and_keeps_physical_selection` checks that an authenticated
legacy request cannot reach the mapping with fields claiming physical origin, and that guarded
app and physical selection both still work.
`test_guarded_engine_rejects_legacy_loads_and_edits_and_keeps_local_controls` exercises both gates
with retained edits, a physical effect toggle, rename and SIGHUP. [Runtime fixtures](../devices/common/tests/test_rig_live.py)

[`panic-preserves-dry-bypass`](cases/panic-preserves-dry-bypass.json) follows an eligible mute and
unmute while the dry route is latched. TLC explores expiry as the output queue grows and checks
that mute leaves the preset, undo and queued audio intact. The engine's file-backend fixture
checks expired mute, stale permits, chain isolation, dry playback and the actual silent samples.

[`panic-supersedes-bench-mute`](cases/panic-supersedes-bench-mute.json) follows a measurement
mute, a later panic and the refused restore. TLC checks that restoration needs the current
revision and that panic and a refused restore preserve queued audio. The engine fixture tests
panic on an already muted output. The live service fixture tests bench cleanup with and without
a competing mute.

[`panic-cancels-queued-bench-restore`](cases/panic-cancels-queued-bench-restore.json) follows
panic while cleanup is queued. TLC checks that preemption leaves queued audio untouched and
that a superseded unmute stays terminal even if panic itself expires. The file-backend fixture
checks that the handoff never writes an audible sample after the measurement mute.

[`bypass-feedback-loss`](cases/bypass-feedback-loss.json) follows a route-only feedback stall.
TLC checks that fresh feedback cannot resubmit a discarded click or extend an admitted click's
deadline, and that a fresh click preserves the queued audio and the preset. The ljoss fixture
delays `GET /bypass` replies while renderer and selection feedback stay live.

[`pedal-tuner-spans-preset-switch`](cases/pedal-tuner-spans-preset-switch.json) follows the engine
tuner across a preset selection, a local dismissal and a delayed app request. The model
checks that tuner changes preserve the preset and queued audio. A switch from the old view
is refused even while the rig permit is current. The engine fixture checks that refusal,
pitch and output samples. `test_pedal_tuner_survives_selection_and_foot_switch_closes_it` exercises
the selection and dismissal against a real service and engine.

[`dismiss-tuner-before-adoption`](cases/dismiss-tuner-before-adoption.json) follows a panel
closing during a queued open. TLC checks that cancelling the open preserves audible playback.
The service fixture also checks dismissal after adoption and rejection of a repeated stale scope.

`retained-edit-recovery` follows an engine edit across a preset consumer restart and a physical
takeover. TLC checks that acknowledgement requires a durable preset and undo pair, that replay
leaves the output alone, and that a consumer that stays available can finish acknowledgement.
`replaced-preset-recovery` adds the case where the original preset identity no longer exists,
checking that the replacement keeps its values and undo history. The engine test covers retention
and capacity under physical input. The `test_rig_live` fixtures exercise service replay, an
interrupted acknowledgement, storage failure during expression movement, rename and replacement,
and engine restart with an unverified playback checkpoint.

`atomic-parameter-batch`, `atomic-batch-target-unavailable` and
`atomic-batch-physical-takeover` follow a gain/delay pair through adoption, render preflight
failure and physical takeover. The model checks that no block or confirmed view can show a
partial batch. `namchain` exercises render preflight and overlapping authority, and
`test_rig_live` checks that both values replay through one durable undo step.

`cross-chain-parameter-batch` and `cross-chain-target-unavailable` apply the batch rules to guitar
gain and vocal delay on separate chains. The model checks that either chain becoming unavailable
prevents adoption and that successful changes are rendered and observed together. The viewer
shows both values in the playback blocks. The engine's file test checks the two outputs at the
same block boundary, `test_rig_live` checks shared undo after replay, and the ljoss streaming
and rigpa live tests check both client views against the engine.

`rapid-recall-awaits-applied-edit` follows Clean → Lead → Clean while the edit reader is stalled.
TLC checks that returning to the edited preset requires its working revision and that refusal
leaves the sound, selection and output queue intact. The viewer follows the buffered Clean
audio into Lead and shows the working and saved Clean values separately. The live service test
also stalls the writer, makes a fresh edit on the recalled load, and checks that a working
copy lacking that newer outcome is refused.

The structural cases follow a graph from background compilation to render adoption. They cover
[timely adoption](cases/timely-structural-edit.json), [physical takeover](cases/structural-edit-physical-takeover.json),
[a different load](cases/structural-edit-load-changed.json), [a timeout during preparation](cases/structural-edit-preparation-timeout.json),
and [a deadline missed at the output buffer](cases/structural-edit-output-deadline.json).
TLC checks that only a staged candidate can install within its scope and that affected blocks
meet their playback deadline. The model consumes the buffer in order. The engine fixtures
exercise both preparation and renderer-stage races.
The file backend verifies that the expired graph contributes no audio, and the live service
fixture checks that a confirmed graph is saved while expression remains temporary.

[`retained-structural-recovery`](cases/retained-structural-recovery.json) follows a guarded graph
edit with a temporary expression value through two service restarts. TLC checks that replay
leaves the sounding value alone, that the preset retains its own expression value, and that
acknowledgement follows the durable graph and undo step. The live service tests exercise graph
recovery between two numeric edits, a lost acknowledgement, and working recall with storage
offline.

[`structural-edit-delivery-timeout`](cases/structural-edit-delivery-timeout.json) shows an
engine refusing a graph edit whose original permit expired in transit. The ljoss fixture
delays only upstream traffic and checks that the confirmed graph stays current. The rigpa
fixture stalls a block bypass past its deadline, then submits a new bypass once the panel
has current feedback.

[Timed cold selection](cases/timed-cold-selection-expires.json),
[timely warm selection](cases/timed-warm-selection.json) and
[warm selection expiry](cases/timed-warm-selection-expires.json) distinguish preparation,
adoption and playback. Their shared model checks that a new load requires timely
adoption from the original load and that a refused switch leaves the existing sound
and queued blocks in place. The engine fixtures exercise both handoff paths and
selection cancellation.

[Cancellation before reorder](cases/bank-reorder-cancels-relative-selection.json) and
[adoption before reorder](cases/bank-reorder-follows-applied-selection.json) check both
orders of the same race. The model checks that the cursor refers to a confirmed load
under the displayed bank revision and that a reorder leaves the playback buffer alone.

[A selection expires in transit](cases/app-selection-expires-in-transit.json) follows an app
request through a Wi-Fi delay and resynchronization. The ljoss fixture holds the submit
before dispatch, verifies that Clean stays confirmed, and checks that a fresh click can
select Lead afterward.

[Store and select a new preset](cases/library-create-and-select-in-time.json) and
[storage outlasts the selection deadline](cases/library-create-commits-after-selection-expires.json)
show the file, bank and playback results independently. The service fixture holds the
file write beyond the original permit and checks that the new preset is stored while
the previous load keeps playing.

[Competing Undo requests](cases/competing-undo-same-history-head.json) and
[restart after an adopted Undo](cases/adopted-undo-replays-after-service-restart.json)
follow the renderer outcome, working history head and committed preset separately. TLC checks
that only one request moves the original head and that recovery reconstructs the same history
movement after loss of the service's uncommitted state. The shared-history fixture checks
competing requests, an expired permit, a temporary expression value and replay after restart.

[Delete races a preset save](cases/library-delete-races-preset-save.json) follows a library
request through the revision check at the file writer. TLC checks both commit orders, and the
live service fixture commits a newer revision while Delete waits. The stale Delete leaves the
file, bank and playing load intact. The app fixtures exercise a stale rename from an older view.

[Late release after reconnect](cases/momentary-dry-rejects-previous-session-release.json) follows
an output hold through a preset switch, UART session loss, a new press, and an earlier session's
late release. TLC checks that each hold belongs to the current input session and that clearing
it leaves previously queued audio alone. The live fixture sends scoped UART frames to `pedald` and
observes the renderer. The firmware host test checks queue age, nonce changes and loss of a CC.
[Momentary press misses its window](cases/momentary-dry-press-expires.json) checks that a dry hold
expires when the next available output block would play too late. The engine and service fixtures
exercise missed playback deadlines and aged UART requests, respectively.

[Effect hold ends with its load](cases/momentary-effect-ends-with-its-load.json) follows a hold
through selection and a late release against a block that also exists in the next preset. TLC
checks that a hold applies only to its own load and leaves queued audio and saved history alone.
The file backend checks the output waveform, and the live service fixture checks input ownership,
retained preset state and confirmation.
