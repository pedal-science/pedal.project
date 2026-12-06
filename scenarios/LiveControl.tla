---------------------------- MODULE LiveControl ----------------------------
EXTENDS Naturals, Sequences, TLC

CONSTANTS Events, EndTick, LeaseEnd, Witness
VARIABLES state, position
vars == <<state, position>>

Block(value, due) == [value |-> value, due |-> due, delay |-> 12]
UseHistory == "confirmHistory" \in Events
UseOutputHold == "adoptOutputHold" \in Events
UseMute == "adoptMute" \in Events
UseBenchMute == "adoptBenchMute" \in Events
UseBypassOffer == "readBypassOffer" \in Events
UseTuner == "openTuner" \in Events
UseEffectHold == "adoptEffectHold" \in Events
HistoryRequest == [status |-> "idle", head |-> 0, load |-> 0, due |-> 0]
Init ==
    /\ position = 0
    /\ state = [now |-> 0, queue |-> <<Block(4, 0)>>, played |-> Block(4, 0),
                load |-> 1, requestLoad |-> 0, appliedLoad |-> 0, localLoad |-> 1, observedLoad |-> 1,
                playedAt |-> 0, applied |-> 4, working |-> 4, saved |-> 4,
                expression |-> 4, retainedExpression |-> 0, workingExpression |-> 4,
                journalExpression |-> 4, savedExpression |-> 4,
                delay |-> 12, savedDelay |-> 12, observedDelay |-> 12, localDelay |-> 12,
                targetReady |-> TRUE, voiceReady |-> TRUE,
                savedUndo |-> IF UseHistory THEN 1 ELSE 0, filePreset |-> 4,
                fileUndo |-> IF UseHistory THEN 1 ELSE 0,
                journal |-> 0, storage |-> "idle", interrupted |-> FALSE,
                consumer |-> TRUE, retained |-> FALSE, covered |-> FALSE, acknowledged |-> FALSE,
                presetIdentity |-> 1, retainedIdentity |-> 0, classified |-> FALSE,
                checkpoint |-> 0, checkpointOrigin |-> "none", rebooted |-> FALSE,
                observed |-> 4, observedLocal |-> 4,
                dry |-> FALSE, localDry |-> FALSE, observedDry |-> FALSE, effectBypass |-> FALSE,
                bypassFeedback |-> TRUE, bypassOfferDue |-> 0, bypassIntent |-> "idle",
                bypassIntentDue |-> 0,
                muted |-> FALSE, muteRequest |-> "idle", muteDue |-> 0,
                localMuted |-> FALSE, observedMuted |-> FALSE,
                masterRevision |-> 0, benchReceipt |-> 0, previousMute |-> FALSE,
                benchRestore |-> "idle", panicApplied |-> FALSE, panicQueued |-> FALSE,
                tunerOn |-> FALSE, tunerRevision |-> 0, staleTunerRefused |-> FALSE,
                observedTunerRevision |-> 0,
                tunerOpening |-> FALSE, tunerOpenCancelled |-> FALSE,
                inputSession |-> 1, outputHold |-> "idle", holdSession |-> 0, holdDue |-> 0, staleRelease |-> FALSE,
                effectHold |-> "idle", effectHoldLoad |-> 0, oldEffectIgnored |-> FALSE,
                wired |-> TRUE, synced |-> TRUE,
                permit |-> IF UseBypassOffer THEN EndTick + 1 ELSE LeaseEnd,
                request |-> "idle", due |-> LeaseEnd, physical |-> "idle", recall |-> "idle",
                bankRevision |-> 1, requestBank |-> 0, bankLoad |-> 1, bankPosition |-> 0,
                legacyRefused |-> FALSE, legacyRigWriteRefused |-> FALSE, assetsRefreshed |-> FALSE,
                libraryWrite |-> "idle", libraryBank |-> "idle",
                libraryRevision |-> 1, requestedLibraryRevision |-> 0,
                historyHead |-> 1, historyWinner |-> 0,
                historyRequests |-> <<HistoryRequest, HistoryRequest>>,
                preparation |-> "idle"]
Fresh == state.wired /\ state.synced /\ state.now < state.permit
UseFeed == "replayEdit" \in Events
UseBatch == "rejectBatch" \in Events
UseCrossChain == "loseVoiceTarget" \in Events
UseRecall == "refuseRecall" \in Events
UseSelection == "adoptSelection" \in Events
UseBanks == "reorderBank" \in Events
UseHttpGate == "refuseLegacyEvent" \in Events
UseLibrary == "commitLibraryBank" \in Events
UseLibraryRevision == "resolveLibraryDelete" \in Events
UseDocument == "stageDocument" \in Events \/ "stageWarmSelection" \in Events
RecoverDocument == UseDocument /\ UseFeed
TargetsReady == state.targetReady /\ state.voiceReady

Send ==
    /\ Fresh /\ state.request = "idle" /\ state.physical = "idle" /\ state.load = 1
    /\ UseBanks => state.bankRevision = 1
    /\ state' = [state EXCEPT !.request = "sent", !.due = state.permit, !.requestLoad = state.load,
                             !.requestBank = IF UseBanks THEN state.bankRevision ELSE @]
Admit ==
    /\ state.request = "sent" /\ state.now < state.due /\ state.requestLoad = state.load
    /\ state.physical = "idle"
    /\ UseLibrary => state.libraryBank = "committed"
    /\ state' = [state EXCEPT !.request = "admitted", !.preparation = IF UseDocument THEN "compiling" ELSE @]
FinishCompile ==
    /\ state.preparation = "compiling"
    /\ state' = [state EXCEPT !.preparation = IF state.request = "admitted" THEN "ready" ELSE "discarded"]
StageDocument ==
    /\ state.preparation = "ready" /\ state.request = "admitted"
    /\ state.load = state.requestLoad /\ state.now < state.due
    /\ state' = [state EXCEPT !.preparation = "staged"]
RejectLateDocument ==
    /\ state.preparation = "staged" /\ state.request = "admitted"
    /\ state.now + Len(state.queue) + 1 > state.due
    /\ state' = [state EXCEPT !.request = "expired", !.preparation = "discarded"]
Adopt ==
    /\ state.request = "admitted" /\ state.physical = "idle" /\ state.requestLoad = state.load
    /\ TargetsReady
    /\ UseDocument => state.preparation = "staged"
    /\ Len(state.queue) < 2
    /\ state.now + Len(state.queue) + 1 <= state.due
    /\ state' = [state EXCEPT !.request = "applied", !.applied = 6,
                  !.delay = IF UseBatch THEN 19 ELSE @,
                  !.working = IF ~UseFeed \/ (state.consumer /\ ~UseDocument) THEN 6 ELSE @,
                  !.retained = UseFeed,
                  !.retainedIdentity = IF UseFeed THEN state.presetIdentity ELSE 0,
                  !.retainedExpression = IF RecoverDocument THEN state.expression ELSE @,
                  !.preparation = IF UseDocument THEN "installed" ELSE @,
                  !.appliedLoad = state.load,
                  !.queue = Append(@, [Block(6, state.due) EXCEPT !.delay = IF UseBatch THEN 19 ELSE @])]
LoseBatchTarget ==
    /\ state.request = "admitted" /\ state.targetReady
    /\ state' = [state EXCEPT !.targetReady = FALSE]
LoseVoiceTarget ==
    /\ state.request = "admitted" /\ state.voiceReady
    /\ state' = [state EXCEPT !.voiceReady = FALSE]
RejectBatch ==
    /\ state.request = "admitted" /\ ~TargetsReady
    /\ state' = [state EXCEPT !.request = "unavailable"]
MoveExpressionBeforeEdit ==
    /\ state.request = "idle" /\ state.expression = 4
    /\ state' = [state EXCEPT !.expression = 2]
Expire ==
    /\ state.request \in {"sent", "admitted"}
    /\ state.now >= state.due
    /\ state' = [state EXCEPT !.request = "expired"]
Move ==
    /\ state.physical = "idle" /\ ~state.rebooted
    /\ state' = [state EXCEPT !.physical = "pending",
                  !.request = IF @ \in {"sent", "admitted"} THEN "superseded" ELSE @]
AdoptPhysical ==
    /\ state.physical = "pending" /\ Len(state.queue) < 2
    /\ state' = [state EXCEPT !.physical = "applied", !.applied = 2,
                  !.queue = Append(@, [Block(2, 0) EXCEPT !.delay = state.delay])]
Tick ==
    /\ state.now < EndTick
    /\ state' = IF Len(state.queue) = 0
                 THEN [state EXCEPT !.now = @ + 1]
                 ELSE [state EXCEPT !.now = @ + 1, !.playedAt = state.now + 1,
                                     !.played = Head(state.queue), !.queue = Tail(@)]
Observe ==
    /\ Fresh /\ (state.observed # state.applied \/ state.observedLoad # state.load \/ state.observedDry # state.dry
                 \/ state.observedMuted # state.muted)
    /\ state' = [state EXCEPT !.observed = state.applied, !.observedLoad = state.load, !.observedDelay = state.delay,
                  !.observedDry = state.dry, !.observedMuted = state.muted]
ObserveLocal ==
    /\ (state.observedLocal # state.applied \/ state.localLoad # state.load \/ state.localDry # state.dry
        \/ state.localMuted # state.muted)
    /\ state' = [state EXCEPT !.observedLocal = state.applied, !.localLoad = state.load, !.localDelay = state.delay,
                  !.localDry = state.dry, !.localMuted = state.muted]
Lose ==
    /\ state.wired /\ state.synced /\ state.permit = LeaseEnd
    /\ state' = [state EXCEPT !.wired = FALSE, !.synced = FALSE]
Restore ==
    /\ ~state.wired
    /\ state' = [state EXCEPT !.wired = TRUE]
Resync ==
    /\ state.wired /\ ~state.synced
    /\ state' = [state EXCEPT !.synced = TRUE, !.observed = state.applied,
                  !.permit = EndTick + 1, !.observedLoad = state.load, !.observedDry = state.dry]
UndoCount(gain) == IF gain = 6 THEN 1 ELSE 0
Save ==
    /\ state.working # state.saved
    /\ state.storage = "idle"
    /\ state' = [state EXCEPT !.saved = state.working, !.filePreset = state.working,
                  !.savedDelay = state.delay,
                  !.savedUndo = UndoCount(state.working), !.fileUndo = UndoCount(state.working)]
BeginSave ==
    /\ state.working # state.saved /\ state.storage = "idle"
    /\ ~UseFeed \/ state.consumer
    /\ state' = [state EXCEPT !.journal = state.working, !.storage = "journal",
                  !.journalExpression = state.workingExpression]
ProjectPreset ==
    /\ state.storage = "journal"
    /\ ~UseFeed \/ state.consumer
    /\ state' = [state EXCEPT !.filePreset = state.journal, !.storage = "preset"]
InterruptSave ==
    /\ state.storage \in {"journal", "preset", "history"} /\ ~state.interrupted
    /\ state' = [state EXCEPT !.storage = "interrupted", !.interrupted = TRUE]
RecoverSave ==
    /\ state.storage = "interrupted"
    /\ state' = [state EXCEPT !.storage = "journal"]
ProjectHistory ==
    /\ state.storage = "preset"
    /\ ~UseFeed \/ state.consumer
    /\ state' = [state EXCEPT !.fileUndo = UndoCount(state.journal), !.storage = "history"]
FinishSave ==
    /\ state.storage = "history"
    /\ ~UseFeed \/ state.consumer
    /\ state' = [state EXCEPT !.saved = state.journal, !.savedUndo = state.fileUndo,
                  !.savedExpression = state.journalExpression,
                  !.journal = 0, !.storage = "idle", !.covered = UseFeed]
StopConsumer ==
    LET reconstruct == UseHistory /\ state.historyHead = 2 /\ state.savedUndo = 1 IN
    /\ state.consumer
    /\ state' = [state EXCEPT !.consumer = FALSE,
                  !.working = IF state.storage = "idle" THEN state.saved ELSE @,
                  !.workingExpression = IF state.storage = "idle" THEN state.savedExpression ELSE @,
                  !.historyHead = IF reconstruct THEN 1 ELSE @,
                  !.historyRequests = IF reconstruct
                      THEN [@ EXCEPT ![state.historyWinner].status = "adopted"] ELSE @]
StartConsumer ==
    /\ ~state.consumer
    /\ state' = [state EXCEPT !.consumer = TRUE]
ReplayEdit ==
    /\ state.consumer /\ state.retained
    /\ state.retainedIdentity = state.presetIdentity
    /\ state' = IF state.covered THEN state ELSE
        [state EXCEPT !.working = 6, !.workingExpression = state.savedExpression]
ReplacePreset ==
    /\ state.presetIdentity = 1 /\ state.retained /\ ~state.covered /\ state.storage = "idle"
    /\ state' = [state EXCEPT !.presetIdentity = 2, !.working = state.saved]
ClassifyEdit ==
    /\ state.consumer /\ state.retained /\ state.retainedIdentity # state.presetIdentity
    /\ state' = [state EXCEPT !.classified = TRUE]
AcknowledgeEdit ==
    /\ state.consumer /\ state.retained /\ (state.covered \/ state.classified)
    /\ state' = [state EXCEPT !.retained = FALSE, !.acknowledged = TRUE]
CapturePlayback ==
    /\ state.checkpoint = 0 /\ state.applied # 4 /\ state.load = 1
    /\ state' = [state EXCEPT !.checkpoint = state.applied,
                  !.checkpointOrigin = IF state.physical = "applied" THEN "physical" ELSE "edit"]
RebootPlayback ==
    /\ state.checkpoint # 0 /\ ~state.rebooted
    /\ state' = [state EXCEPT !.rebooted = TRUE, !.applied = state.checkpoint,
                  !.working = state.saved, !.load = 3, !.wired = FALSE, !.synced = FALSE,
                  !.physical = IF state.checkpointOrigin = "physical" THEN "applied" ELSE "idle",
                  !.request = IF @ \in {"sent", "admitted"} THEN "stale" ELSE @,
                  !.played = Block(0, 0), !.queue = <<Block(state.checkpoint, 0)>>]

LeadGain == IF "renderOutput" \in Events \/ UseRecall \/ UseSelection THEN 8 ELSE 4
RefuseLegacyEvent ==
    /\ ~state.legacyRefused
    /\ state' = [state EXCEPT !.legacyRefused = TRUE]
RefuseLegacyRigWrite ==
    /\ ~state.legacyRigWriteRefused
    /\ state' = [state EXCEPT !.legacyRigWriteRefused = TRUE]
RefreshAssets ==
    /\ ~state.assetsRefreshed
    /\ state' = [state EXCEPT !.assetsRefreshed = TRUE]
SendPhysicalSelection ==
    /\ state.request = "idle" /\ state.load = 1
    /\ state' = [state EXCEPT !.request = "sent", !.requestLoad = state.load,
                             !.due = state.now + LeaseEnd]
StageWarmSelection ==
    /\ state.request = "sent" /\ state.requestLoad = state.load /\ state.now < state.due
    /\ state' = [state EXCEPT !.request = "admitted", !.preparation = "staged"]
AdoptSelection ==
    /\ state.request = "admitted" /\ state.preparation = "staged"
    /\ state.requestLoad = state.load /\ Len(state.queue) < 2
    /\ state.now + Len(state.queue) + 1 <= state.due
    /\ UseBanks => state.requestBank = state.bankRevision
    /\ state' = [state EXCEPT !.load = @ + 1, !.appliedLoad = state.load,
                  !.request = "applied", !.preparation = "installed", !.applied = LeadGain,
                  !.queue = Append(@, Block(LeadGain, state.due))]
CancelSelection ==
    /\ state.request \in {"sent", "admitted"}
    /\ state' = [state EXCEPT !.request = "superseded", !.preparation = "discarded"]
PositionInBank(load, revision) == IF revision = 1 THEN load - 1 ELSE 2 - load
ConfirmBankSelection ==
    /\ state.request = "applied" /\ state.bankLoad # state.load
    /\ state' = [state EXCEPT !.bankLoad = state.load,
                  !.bankPosition = PositionInBank(state.load, state.bankRevision)]
ReorderBank ==
    /\ state.bankRevision = 1
    /\ state.request \notin {"sent", "admitted"} /\ state.bankLoad = state.load
    /\ state' = [state EXCEPT !.bankRevision = 2, !.bankPosition = PositionInBank(state.load, 2)]
BeginLibraryWrite ==
    /\ state.request \in {"sent", "expired"} /\ state.libraryWrite = "idle"
    /\ state' = [state EXCEPT !.libraryWrite = "writing"]
CommitLibraryWrite ==
    /\ state.libraryWrite = "writing"
    /\ state' = [state EXCEPT !.libraryWrite = "committed"]
CommitLibraryBank ==
    /\ state.libraryWrite = "committed" /\ state.libraryBank = "idle"
    /\ state' = [state EXCEPT !.libraryBank = "committed"]
RequestLibraryDelete ==
    /\ state.libraryWrite = "idle" /\ state.requestedLibraryRevision = 0
    /\ state' = [state EXCEPT !.requestedLibraryRevision = state.libraryRevision,
                  !.libraryWrite = "writing"]
SaveLibraryRevision ==
    /\ state.libraryRevision = 1 /\ state.libraryWrite # "committed"
    /\ state' = [state EXCEPT !.libraryRevision = 2]
ResolveLibraryDelete ==
    /\ state.libraryWrite = "writing"
    /\ IF state.requestedLibraryRevision = state.libraryRevision
          THEN state' = [state EXCEPT !.libraryWrite = "committed", !.libraryBank = "committed"]
          ELSE state' = [state EXCEPT !.libraryWrite = "stale"]
SendHistory(i) ==
    /\ Fresh /\ state.consumer /\ state.historyRequests[i].status = "idle"
    /\ state' = [state EXCEPT !.historyRequests[i] =
        [status |-> "sent", head |-> state.historyHead, load |-> state.load, due |-> state.permit]]
HistoryCurrent(i) ==
    /\ state.historyRequests[i].head = state.historyHead
    /\ state.historyRequests[i].load = state.load
AdoptHistory(i) ==
    /\ state.historyRequests[i].status = "sent" /\ HistoryCurrent(i)
    /\ state.historyWinner = 0 /\ state.historyHead = 1
    /\ Len(state.queue) < 2 /\ state.now + Len(state.queue) + 1 <= state.historyRequests[i].due
    /\ state' = [state EXCEPT !.historyRequests[i].status = "adopted",
                  !.historyWinner = i, !.applied = 3,
                  !.queue = Append(@, Block(3, state.historyRequests[i].due))]
RejectHistory(i) ==
    /\ state.historyRequests[i].status = "sent"
    /\ ~HistoryCurrent(i) \/ state.historyWinner # 0 \/
       state.now + Len(state.queue) + 1 > state.historyRequests[i].due
    /\ state' = [state EXCEPT !.historyRequests[i].status =
          IF ~HistoryCurrent(i) THEN "stale" ELSE IF state.historyWinner # 0 THEN "busy" ELSE "expired"]
ConfirmHistory ==
    LET i == state.historyWinner IN
    /\ i # 0 /\ state.consumer /\ state.historyHead = 1
    /\ state' = [state EXCEPT !.historyHead = 2, !.working = 3, !.historyRequests[i].status = "applied"]
SaveHistory ==
    /\ state.consumer /\ state.historyHead = 2 /\ state.savedUndo = 1
    /\ state' = [state EXCEPT !.saved = state.working, !.savedUndo = 0,
                              !.filePreset = state.working, !.fileUndo = 0]
RecallBlocked == state.load = 2 /\ state.retained /\ state.working # 6
SwitchRig ==
    /\ state.load < 3
    /\ UseRecall => (~RecallBlocked /\ Len(state.queue) < 2)
    /\ state' = [state EXCEPT !.load = @ + 1,
                  !.applied = IF state.load = 1 THEN LeadGain ELSE state.working,
                  !.queue = IF UseRecall THEN Append(@, Block(
                                IF state.load = 1 THEN LeadGain ELSE state.working, 0)) ELSE @,
                  !.recall = IF UseRecall /\ state.load = 2 THEN "applied" ELSE @,
                  !.effectHold = IF UseEffectHold /\ @ \in {"queued", "held"} THEN "stale" ELSE @,
                  !.effectBypass = FALSE]
RefuseRecall ==
    /\ RecallBlocked /\ state.recall = "idle"
    /\ state' = [state EXCEPT !.recall = "pending"]
ToggleOutput ==
    state' = [state EXCEPT !.dry = ~@]
LoseBypassFeedback ==
    /\ state.bypassFeedback
    /\ state' = [state EXCEPT !.bypassFeedback = FALSE]
RestoreBypassFeedback ==
    /\ ~state.bypassFeedback
    /\ state' = [state EXCEPT !.bypassFeedback = TRUE]
ReadBypassOffer ==
    /\ state.bypassFeedback /\ state.observedDry = state.dry
    /\ state' = [state EXCEPT !.bypassOfferDue = state.now + LeaseEnd]
DropBypassClick ==
    /\ state.now >= state.bypassOfferDue /\ state.bypassIntent = "idle"
    /\ state' = [state EXCEPT !.bypassIntent = "discarded"]
SendBypassClick ==
    /\ state.now < state.bypassOfferDue /\ state.observedDry = state.dry
    /\ state.bypassIntent \in {"idle", "discarded"}
    /\ state' = [state EXCEPT !.bypassIntent = "sent", !.bypassIntentDue = state.bypassOfferDue]
AdoptBypassClick ==
    /\ state.bypassIntent = "sent"
    /\ state.now + Len(state.queue) + 1 <= state.bypassIntentDue
    /\ state' = [state EXCEPT !.dry = ~@, !.bypassIntent = "applied", !.bypassOfferDue = 0]
ExpireBypassClick ==
    /\ state.bypassIntent = "sent"
    /\ state.now + Len(state.queue) + 1 > state.bypassIntentDue
    /\ state' = [state EXCEPT !.bypassIntent = "expired"]
RequestMute ==
    /\ Fresh /\ state.muteRequest # "queued"
    /\ state' = [state EXCEPT !.muteRequest = "queued", !.muteDue = state.permit]
AdoptMute ==
    /\ state.muteRequest = "queued"
    /\ state.now + Len(state.queue) + 1 <= state.muteDue
    /\ state' = [state EXCEPT !.muteRequest = "applied", !.muted = ~@]
ExpireMute ==
    /\ state.muteRequest = "queued"
    /\ state.now + Len(state.queue) + 1 > state.muteDue
    /\ state' = [state EXCEPT !.muteRequest = "expired"]
AdoptBenchMute ==
    /\ Fresh /\ state.benchReceipt = 0
    /\ state.now + Len(state.queue) + 1 <= state.permit
    /\ state' = [state EXCEPT !.muted = TRUE, !.previousMute = state.muted,
                  !.masterRevision = @ + 1, !.benchReceipt = state.masterRevision + 1]
AdoptPanic ==
    /\ Fresh /\ ~state.panicApplied
    /\ ("queueBenchPanic" \in Events) => state.panicQueued
    /\ state.now + Len(state.queue) + 1 <= state.permit
    /\ state' = [state EXCEPT !.muted = TRUE, !.masterRevision = @ + 1, !.panicApplied = TRUE,
                  !.panicQueued = FALSE]
QueueBenchPanic ==
    /\ Fresh /\ state.benchRestore = "queued" /\ ~state.panicQueued /\ ~state.panicApplied
    /\ state' = [state EXCEPT !.benchRestore = "superseded", !.panicQueued = TRUE]
ExpireBenchPanic ==
    /\ state.panicQueued /\ state.now + Len(state.queue) + 1 > state.permit
    /\ state' = [state EXCEPT !.panicQueued = FALSE]
QueueBenchRestore ==
    /\ Fresh /\ state.benchReceipt > 0 /\ state.benchReceipt = state.masterRevision
    /\ state.benchRestore = "idle"
    /\ state' = [state EXCEPT !.benchRestore = "queued"]
RestoreBenchMute ==
    /\ state.benchReceipt > 0
    /\ state.benchRestore = IF "queueBenchRestore" \in Events THEN "queued" ELSE "idle"
    /\ IF state.benchReceipt # state.masterRevision
          THEN state' = [state EXCEPT !.benchRestore = "conflict"]
          ELSE /\ Fresh /\ state.now + Len(state.queue) + 1 <= state.permit
               /\ state' = [state EXCEPT !.benchRestore = "applied", !.muted = state.previousMute,
                             !.masterRevision = @ + 1]
OpenTuner ==
    /\ Fresh /\ state.tunerRevision = 0
    /\ ("queueTunerOpen" \in Events) => state.tunerOpening
    /\ state.now + Len(state.queue) + 1 <= state.permit
    /\ state' = [state EXCEPT !.tunerOn = TRUE, !.tunerRevision = 1, !.tunerOpening = FALSE]
QueueTunerOpen ==
    /\ Fresh /\ state.tunerRevision = 0 /\ ~state.tunerOpening
    /\ state' = [state EXCEPT !.tunerOpening = TRUE]
DismissPendingTuner ==
    /\ Fresh /\ state.tunerOpening
    /\ state' = [state EXCEPT !.tunerOpening = FALSE, !.tunerRevision = 2, !.tunerOpenCancelled = TRUE]
CloseTunerLocally ==
    /\ state.tunerOn
    /\ state' = [state EXCEPT !.tunerOn = FALSE, !.tunerRevision = 2]
ReadTunerRevision ==
    /\ Fresh /\ state.tunerOn /\ state.observedTunerRevision = 0
    /\ state' = [state EXCEPT !.observedTunerRevision = state.tunerRevision]
RefuseOldTuner ==
    /\ state.tunerRevision = 2 /\ ~state.staleTunerRefused
    /\ ("readTunerRevision" \in Events) =>
        (Fresh /\ state.observedTunerRevision = 1)
    /\ state' = [state EXCEPT !.staleTunerRefused = TRUE]
PressOutputHold ==
    /\ state.outputHold = "idle"
    /\ state' = [state EXCEPT !.outputHold = "pending", !.holdSession = state.inputSession, !.holdDue = state.permit]
AdoptOutputHold ==
    /\ state.outputHold = "pending" /\ state.holdSession = state.inputSession
    /\ state.now + Len(state.queue) + 1 <= state.holdDue
    /\ state' = [state EXCEPT !.outputHold = "held", !.dry = TRUE]
ExpireOutputHold ==
    /\ state.outputHold = "pending"
    /\ state.now + Len(state.queue) + 1 > state.holdDue
    /\ state' = [state EXCEPT !.outputHold = "expired"]
ResetHoldInput ==
    /\ state.inputSession = 1
    /\ state' = [state EXCEPT !.inputSession = 2, !.outputHold = "idle", !.holdSession = 0, !.dry = FALSE]
StaleOutputRelease ==
    /\ state.outputHold = "held" /\ state.inputSession = 2 /\ ~state.staleRelease
    /\ state' = [state EXCEPT !.staleRelease = TRUE]
ReleaseOutputHold ==
    /\ state.outputHold # "idle" /\ state.holdSession = state.inputSession
    /\ state' = [state EXCEPT !.outputHold = "idle", !.holdSession = 0, !.dry = FALSE]
PressEffectHold ==
    /\ state.effectHold \in {"idle", "released", "stale", "expired"}
    /\ state' = [state EXCEPT !.effectHold = "queued", !.effectHoldLoad = state.load]
AdoptEffectHold ==
    /\ state.effectHold = "queued" /\ state.effectHoldLoad = state.load
    /\ state.now + Len(state.queue) + 1 <= LeaseEnd
    /\ state' = [state EXCEPT !.effectHold = "held", !.effectBypass = TRUE]
ExpireEffectHold ==
    /\ state.effectHold = "queued" /\ state.now + Len(state.queue) + 1 > LeaseEnd
    /\ state' = [state EXCEPT !.effectHold = "expired"]
ReleaseEffectHold ==
    /\ state.effectHold \in {"queued", "held"} /\ state.effectHoldLoad = state.load
    /\ state' = [state EXCEPT !.effectHold = "released", !.effectBypass = FALSE]
StaleEffectRelease ==
    /\ state.effectHold = "held" /\ state.effectHoldLoad # 1 /\ ~state.oldEffectIgnored
    /\ state' = [state EXCEPT !.oldEffectIgnored = TRUE]
ToggleEffect ==
    state' = [state EXCEPT !.effectBypass = ~@]
RenderOutput ==
    /\ Len(state.queue) < 2
    /\ state' = [state EXCEPT !.queue = Append(@, Block(
          IF state.muted \/ state.tunerOn THEN 0 ELSE IF state.dry THEN 9 ELSE IF state.effectBypass THEN 5 ELSE state.applied, 0))]
RejectLoad ==
    /\ state.request \in {"sent", "admitted"} /\ state.requestLoad # state.load
    /\ state' = [state EXCEPT !.request = "stale"]

Act(event) ==
    CASE event = "send" -> Send
      [] event = "admit" -> Admit
      [] event = "finishCompile" -> FinishCompile
      [] event = "stageDocument" -> StageDocument
      [] event = "stageWarmSelection" -> StageWarmSelection
      [] event = "adoptSelection" -> AdoptSelection
      [] event = "cancelSelection" -> CancelSelection
      [] event = "confirmBankSelection" -> ConfirmBankSelection
      [] event = "reorderBank" -> ReorderBank
      [] event = "beginLibraryWrite" -> BeginLibraryWrite
      [] event = "commitLibraryWrite" -> CommitLibraryWrite
      [] event = "commitLibraryBank" -> CommitLibraryBank
      [] event = "requestLibraryDelete" -> RequestLibraryDelete
      [] event = "saveLibraryRevision" -> SaveLibraryRevision
      [] event = "resolveLibraryDelete" -> ResolveLibraryDelete
      [] event = "firstUndo" -> SendHistory(1)
      [] event = "secondUndo" -> SendHistory(2)
      [] event = "adoptFirstUndo" -> AdoptHistory(1)
      [] event = "adoptSecondUndo" -> AdoptHistory(2)
      [] event = "rejectFirstUndo" -> RejectHistory(1)
      [] event = "rejectSecondUndo" -> RejectHistory(2)
      [] event = "confirmHistory" -> ConfirmHistory
      [] event = "saveHistory" -> SaveHistory
      [] event = "moveExpressionBeforeEdit" -> MoveExpressionBeforeEdit
      [] event = "rejectLateDocument" -> RejectLateDocument
      [] event = "refuseLegacyEvent" -> RefuseLegacyEvent
      [] event = "refuseLegacyRigWrite" -> RefuseLegacyRigWrite
      [] event = "refreshAssets" -> RefreshAssets
      [] event = "sendPhysicalSelection" -> SendPhysicalSelection
      [] event = "adopt" -> Adopt
      [] event = "loseBatchTarget" -> LoseBatchTarget
      [] event = "loseVoiceTarget" -> LoseVoiceTarget
      [] event = "rejectBatch" -> RejectBatch
      [] event = "expire" -> Expire
      [] event = "move" -> Move
      [] event = "adoptPhysical" -> AdoptPhysical
      [] event = "tick" -> Tick
      [] event = "observe" -> Observe
      [] event = "observeLocal" -> ObserveLocal
      [] event = "lose" -> Lose
      [] event = "restore" -> Restore
      [] event = "resync" -> Resync
      [] event = "save" -> Save
      [] event = "beginSave" -> BeginSave
      [] event = "projectPreset" -> ProjectPreset
      [] event = "interruptSave" -> InterruptSave
      [] event = "recoverSave" -> RecoverSave
      [] event = "projectHistory" -> ProjectHistory
      [] event = "finishSave" -> FinishSave
      [] event = "stopConsumer" -> StopConsumer
      [] event = "startConsumer" -> StartConsumer
      [] event = "replayEdit" -> ReplayEdit
      [] event = "replacePreset" -> ReplacePreset
      [] event = "classifyEdit" -> ClassifyEdit
      [] event = "acknowledgeEdit" -> AcknowledgeEdit
      [] event = "capturePlayback" -> CapturePlayback
      [] event = "rebootPlayback" -> RebootPlayback
      [] event = "switchRig" -> SwitchRig
      [] event = "refuseRecall" -> RefuseRecall
      [] event = "toggleOutput" -> ToggleOutput
      [] event = "loseBypassFeedback" -> LoseBypassFeedback
      [] event = "restoreBypassFeedback" -> RestoreBypassFeedback
      [] event = "readBypassOffer" -> ReadBypassOffer
      [] event = "dropBypassClick" -> DropBypassClick
      [] event = "sendBypassClick" -> SendBypassClick
      [] event = "adoptBypassClick" -> AdoptBypassClick
      [] event = "expireBypassClick" -> ExpireBypassClick
      [] event = "requestMute" -> RequestMute
      [] event = "adoptMute" -> AdoptMute
      [] event = "expireMute" -> ExpireMute
      [] event = "adoptBenchMute" -> AdoptBenchMute
      [] event = "adoptPanic" -> AdoptPanic
      [] event = "queueBenchRestore" -> QueueBenchRestore
      [] event = "queueBenchPanic" -> QueueBenchPanic
      [] event = "expireBenchPanic" -> ExpireBenchPanic
      [] event = "restoreBenchMute" -> RestoreBenchMute
      [] event = "openTuner" -> OpenTuner
      [] event = "queueTunerOpen" -> QueueTunerOpen
      [] event = "dismissPendingTuner" -> DismissPendingTuner
      [] event = "closeTunerLocally" -> CloseTunerLocally
      [] event = "readTunerRevision" -> ReadTunerRevision
      [] event = "refuseOldTuner" -> RefuseOldTuner
      [] event = "pressOutputHold" -> PressOutputHold
      [] event = "adoptOutputHold" -> AdoptOutputHold
      [] event = "expireOutputHold" -> ExpireOutputHold
      [] event = "resetHoldInput" -> ResetHoldInput
      [] event = "staleOutputRelease" -> StaleOutputRelease
      [] event = "releaseOutputHold" -> ReleaseOutputHold
      [] event = "pressEffectHold" -> PressEffectHold
      [] event = "adoptEffectHold" -> AdoptEffectHold
      [] event = "expireEffectHold" -> ExpireEffectHold
      [] event = "releaseEffectHold" -> ReleaseEffectHold
      [] event = "staleEffectRelease" -> StaleEffectRelease
      [] event = "toggleEffect" -> ToggleEffect
      [] event = "renderOutput" -> RenderOutput
      [] event = "rejectLoad" -> RejectLoad
      [] OTHER -> FALSE

Next == /\ \E event \in Events : Act(event)
        /\ UNCHANGED position
Spec == Init /\ [][Next]_vars
RecoveryAction(event) == /\ event \in Events /\ Act(event) /\ UNCHANGED position
RecoverySpec ==
    /\ Spec
    /\ WF_vars(RecoveryAction("recoverSave")) /\ WF_vars(RecoveryAction("projectPreset"))
    /\ WF_vars(RecoveryAction("projectHistory")) /\ WF_vars(RecoveryAction("finishSave"))
AcceptedCommitFinishes == (state.journal # 0) ~> (state.storage = "idle")
FeedSpec ==
    /\ Spec
    /\ WF_vars(RecoveryAction("replayEdit")) /\ WF_vars(RecoveryAction("beginSave"))
    /\ WF_vars(RecoveryAction("projectPreset")) /\ WF_vars(RecoveryAction("projectHistory"))
    /\ WF_vars(RecoveryAction("finishSave")) /\ WF_vars(RecoveryAction("acknowledgeEdit"))
    /\ WF_vars(RecoveryAction("classifyEdit"))
StableConsumerAcknowledges == (<>[]state.consumer) => (state.retained ~> state.acknowledged)
ReplayKeepsAudio ==
    [][(ReplayEdit \/ ClassifyEdit) =>
        UNCHANGED <<state.applied, state.queue, state.played, state.expression>>]_vars

AudioDeadline ==
    /\ state.played.due = 0 \/ state.playedAt <= state.played.due
    /\ \A i \in 1..Len(state.queue) :
          state.queue[i].due = 0 \/ state.now + i <= state.queue[i].due
PhysicalPriority ==
    /\ state.physical # "idle" => state.request \notin {"sent", "admitted"}
    /\ state.physical = "applied" => state.applied = 2
PresetIntegrity ==
    /\ IF UseHistory THEN state.working \in {4, 3}
       ELSE IF UseFeed THEN state.working = 6 => state.request = "applied"
       ELSE state.working = (IF state.rebooted \/ UseSelection THEN state.saved
                             ELSE IF state.request = "applied" THEN 6 ELSE 4)
    /\ state.saved = 4 \/ state.saved = state.working
DurableEditAcknowledgement ==
    /\ state.covered => (state.saved = 6 /\ state.savedUndo = 1)
    /\ state.acknowledged => ((state.covered \/ state.classified) /\ ~state.retained)
    /\ UseFeed /\ state.request = "applied" /\ ~state.acknowledged => state.retained
StructuralReplayKeepsPresetExpression ==
    RecoverDocument =>
    /\ state.workingExpression = 4 /\ state.savedExpression = 4
    /\ state.retained => state.retainedExpression = state.expression
    /\ state.covered => state.preparation = "installed"
ReplacementKeepsItsPreset ==
    state.presetIdentity = 2 => (state.working = 4 /\ state.savedUndo = 0 /\ ~state.covered)
BatchIsAtomic ==
    UseBatch =>
    /\ (state.delay = 19) <=> (state.request = "applied")
    /\ (state.savedDelay = 19) <=> (state.saved = 6)
    /\ state.observed = 6 => state.observedDelay = 19
    /\ state.observedLocal = 6 => state.localDelay = 19
    /\ \A block \in {state.queue[i] : i \in 1..Len(state.queue)} \cup {state.played} :
          block.value = 6 => block.delay = 19
CrossChainPreflight ==
    UseCrossChain /\ ~TargetsReady => state.request # "applied"
RecallUsesWorkingEdit ==
    UseRecall /\ state.load = 3 /\ state.request = "applied" => state.applied = 6
DocumentRequiresStaging ==
    [][(state.preparation' = "installed" /\ state.preparation # "installed") =>
       (state.preparation = "staged" /\ state.requestLoad = state.load /\ state.physical = "idle") ]_vars
ExpiredUndeliveredDocumentHasNoEffect ==
    [][(state.request = "sent" /\ state.request' = "expired") =>
       UNCHANGED <<state.preparation, state.applied, state.queue, state.working, state.saved, state.savedUndo>>]_vars
SelectionAdoptionIsScoped ==
    [][(state.load' # state.load) => AdoptSelection]_vars
LegacyEventKeepsPedalState ==
    [][(state.legacyRefused' # state.legacyRefused) => state = [state' EXCEPT !.legacyRefused = FALSE]]_vars
LegacyRigWriteKeepsPedalState ==
    [][(state.legacyRigWriteRefused' # state.legacyRigWriteRefused) =>
       state = [state' EXCEPT !.legacyRigWriteRefused = FALSE]]_vars
AssetRefreshKeepsPedalState ==
    [][(state.assetsRefreshed' # state.assetsRefreshed) =>
       state = [state' EXCEPT !.assetsRefreshed = FALSE]]_vars
SelectionRefusalKeepsSound ==
    UseSelection /\ state.request \in {"expired", "superseded"} =>
        /\ state.load = 1 /\ state.applied = 4 /\ state.played.value = 4
        /\ \A i \in 1..Len(state.queue) : state.queue[i].value = 4
BankPositionIsConfirmed ==
    UseBanks =>
      /\ state.bankPosition = PositionInBank(state.bankLoad, state.bankRevision)
      /\ state.bankLoad = 2 => state.request = "applied"
      /\ state.bankRevision = 2 => state.bankLoad = state.load
BankChangesKeepPlayback ==
    [][(state.bankRevision' # state.bankRevision) =>
       UNCHANGED <<state.load, state.applied, state.queue, state.dry>>]_vars
CompoundSelectionFollowsCommits ==
    UseLibrary =>
      /\ state.libraryBank = "committed" => state.libraryWrite = "committed"
      /\ state.request = "applied" => state.libraryBank = "committed"
CompoundCommitsAreIndependentOfPlayback ==
    [][(state.libraryWrite' # state.libraryWrite \/ state.libraryBank' # state.libraryBank) =>
       UNCHANGED <<state.load, state.applied, state.queue, state.dry>>]_vars
ConditionalLibraryChange ==
    UseLibraryRevision =>
      /\ (state.libraryWrite = "committed" => state.requestedLibraryRevision = state.libraryRevision)
      /\ (state.libraryWrite = "stale" => state.libraryBank = "idle")
HistoryFollowsAdoption ==
    UseHistory =>
      /\ (state.historyHead = 2) <=> (state.historyWinner # 0 /\ state.working = 3)
      /\ state.historyWinner # 0 => state.applied = 3
      /\ state.savedUndo = 0 => (state.saved = 3 /\ state.historyHead = 2)
      /\ \A i \in 1..2 : state.historyRequests[i].status \in {"adopted", "applied"} =>
            (i = state.historyWinner /\ state.historyRequests[i].head = 1)
HistoryHeadMovesOnConfirmation ==
    [][ /\ (state.historyHead' > state.historyHead) => ConfirmHistory
        /\ (state.historyHead' < state.historyHead) => (StopConsumer /\ state.savedUndo = 1)]_vars
HistoryRecoveryKeepsPlayback ==
    [][(UseHistory /\ (ConfirmHistory \/ SaveHistory \/ StopConsumer \/ StartConsumer)) =>
        UNCHANGED <<state.load, state.applied, state.queue, state.played>>]_vars
RefusalKeepsPlayback ==
    [][RefuseRecall => UNCHANGED <<state.load, state.applied, state.queue, state.saved>>]_vars
IndependentPlayback ==
    /\ state.checkpoint = 2 => state.checkpointOrigin = "physical"
    /\ state.rebooted => (state.working = state.saved /\ state.applied = state.checkpoint)
PlaybackKeepsCommittedPair ==
    [][(state.rebooted' /\ ~state.rebooted) =>
        UNCHANGED <<state.saved, state.savedUndo, state.filePreset, state.fileUndo>>]_vars
OutputRouteIsIndependent ==
    [][(state.load' # state.load \/ state.effectBypass' # state.effectBypass) =>
        UNCHANGED <<state.dry, state.queue>>]_vars
BypassKeepsCommittedPair ==
    [][(state.dry' # state.dry) =>
        UNCHANGED <<state.working, state.saved, state.savedUndo, state.filePreset, state.fileUndo>>]_vars
BypassFeedbackCannotReplayIntent ==
    [][(ReadBypassOffer \/ RestoreBypassFeedback \/ DropBypassClick \/ ExpireBypassClick) =>
        UNCHANGED <<state.dry, state.queue, state.played>>]_vars
BypassRenewalKeepsSentDeadline ==
    [][ReadBypassOffer => UNCHANGED <<state.bypassIntent, state.bypassIntentDue>>]_vars
BypassAdoptionNeedsFreshAction ==
    [][(state.dry' # state.dry) =>
        /\ state.bypassIntent = "sent"
        /\ state.now + Len(state.queue) + 1 <= state.bypassIntentDue
        /\ UNCHANGED <<state.queue, state.working, state.saved, state.savedUndo>>]_vars
MuteKeepsPresetAndBypass ==
    [][(state.muted' # state.muted) =>
        /\ AdoptMute
        /\ UNCHANGED <<state.load, state.dry, state.queue, state.working, state.saved, state.savedUndo>>]_vars
ExpiredMuteKeepsPlayback ==
    [][(state.muteRequest' = "expired" /\ state.muteRequest # "expired") =>
        UNCHANGED <<state.muted, state.dry, state.played, state.queue>>]_vars
BenchRestoreRequiresCurrentReceipt ==
    [][(state.benchRestore' = "applied" /\ state.benchRestore # "applied") =>
        /\ state.benchReceipt = state.masterRevision
        /\ state.muted' = state.previousMute]_vars
BenchConflictKeepsOutput ==
    [][(state.benchRestore' = "conflict" /\ state.benchRestore = "idle") =>
        /\ state.benchReceipt # state.masterRevision
        /\ UNCHANGED <<state.muted, state.masterRevision, state.queue, state.played>>]_vars
BenchMuteKeepsPresetAndQueue ==
    [][(state.masterRevision' # state.masterRevision) =>
        UNCHANGED <<state.load, state.dry, state.queue, state.working, state.saved, state.savedUndo>>]_vars
BenchPanicSupersedesQueue ==
    [][(~state.panicQueued /\ state.panicQueued') =>
        /\ state.benchRestore = "queued" /\ state.benchRestore' = "superseded"
        /\ UNCHANGED <<state.muted, state.masterRevision, state.queue, state.played>>]_vars
SupersededBenchRestoreStaysTerminal ==
    [][state.benchRestore = "superseded" => state.benchRestore' = "superseded"]_vars
TunerKeepsPresetAndRoute ==
    [][(state.tunerOn' # state.tunerOn) =>
        UNCHANGED <<state.load, state.dry, state.muted, state.played, state.queue,
                    state.working, state.saved, state.savedUndo>>]_vars
OldTunerIntentKeepsPlayback ==
    [][(state.staleTunerRefused' # state.staleTunerRefused) =>
        state = [state' EXCEPT !.staleTunerRefused = FALSE]]_vars
SelectionKeepsTuner ==
    [][state.load' # state.load => UNCHANGED <<state.tunerOn, state.tunerRevision>>]_vars
CancelledTunerStaysOff ==
    state.tunerOpenCancelled => ~state.tunerOn
OutputHoldIsScoped ==
    UseOutputHold =>
      /\ (state.outputHold # "idle" => state.holdSession = state.inputSession)
      /\ state.dry = (state.outputHold = "held")
OutputHoldKeepsQueuedAudio ==
    [][(UseOutputHold /\ (ResetHoldInput \/ StaleOutputRelease \/ ReleaseOutputHold \/ ExpireOutputHold)) =>
        UNCHANGED <<state.queue, state.played, state.load>>]_vars
EffectHoldIsScoped ==
    UseEffectHold =>
      /\ (state.effectHold \in {"queued", "held"} => state.effectHoldLoad = state.load)
      /\ state.effectBypass = (state.effectHold = "held")
EffectHoldKeepsSavedAndQueued ==
    [][(UseEffectHold /\ (PressEffectHold \/ AdoptEffectHold \/ ExpireEffectHold \/ ReleaseEffectHold \/ StaleEffectRelease)) =>
        UNCHANGED <<state.queue, state.played, state.load, state.dry, state.saved, state.savedUndo>>]_vars
SavedPair ==
    /\ state.savedUndo = (IF UseHistory THEN IF state.saved = 4 THEN 1 ELSE 0 ELSE UndoCount(state.saved))
    /\ IF state.storage = "idle"
          THEN /\ state.journal = 0
               /\ state.filePreset = state.saved /\ state.fileUndo = state.savedUndo
          ELSE /\ state.journal = state.working
               /\ state.filePreset \in {state.saved, state.journal}
               /\ state.fileUndo \in {state.savedUndo, UndoCount(state.journal)}
    /\ state.storage = "history" =>
          state.filePreset = state.journal /\ state.fileUndo = UndoCount(state.journal)
FeedbackSafety ==
    /\ state.synced => state.wired
    /\ state.observed = 6 => state.request = "applied"
    /\ state.observed = 2 /\ state.observedLoad = state.load => state.physical = "applied"
    /\ state.observedLocal = 6 => state.request = "applied"
    /\ state.observedLocal = 2 /\ state.localLoad = state.load => state.physical = "applied"
    /\ UseHistory /\ (state.observed = 3 \/ state.observedLocal = 3) => state.historyWinner # 0

LoadScope ==
    /\ state.request = "applied" => state.appliedLoad = state.requestLoad
    /\ state.request = "stale" => state.appliedLoad = 0
    /\ state.load = 2 => state.applied = LeadGain

RigName(load) == IF load = 2 THEN "Lead" ELSE "Clean"
BaseView ==
    [tick |-> state.now, queued |-> [i \in 1..Len(state.queue) |-> state.queue[i].value],
     audible |-> state.played.value, applied |-> state.applied,
     load |-> state.load, rig |-> RigName(state.load), observedRig |-> RigName(state.observedLoad),
     localRig |-> RigName(state.localLoad),
     working |-> IF state.load = 2 THEN LeadGain ELSE state.working,
     saved |-> IF state.load = 2 THEN LeadGain ELSE state.saved,
     storage |-> state.storage, savedUndo |-> IF state.load = 2 THEN 0 ELSE state.savedUndo,
     checkpoint |-> state.checkpoint,
     dry |-> state.dry, localDry |-> state.localDry, observedDry |-> state.observedDry,
     effectBypass |-> state.effectBypass,
     observed |-> state.observed, observedLocal |-> state.observedLocal,
     link |-> IF Fresh THEN "live" ELSE "paused", request |-> state.request,
     physical |-> state.physical]
View == IF UseTuner THEN BaseView @@
    [tunerOn |-> state.tunerOn, tunerRevision |-> state.tunerRevision, staleTunerRefused |-> state.staleTunerRefused] @@
    (IF "readTunerRevision" \in Events THEN [observedTunerRevision |-> state.observedTunerRevision] ELSE <<>>) @@
    (IF "queueTunerOpen" \in Events THEN
      [tunerOpening |-> state.tunerOpening, tunerOpenCancelled |-> state.tunerOpenCancelled] ELSE <<>>)
  ELSE IF UseBypassOffer THEN BaseView @@
    [bypassFeedback |-> state.bypassFeedback, bypassIntent |-> state.bypassIntent,
     bypassReady |-> state.now < state.bypassOfferDue /\ state.observedDry = state.dry]
  ELSE IF UseBenchMute THEN BaseView @@
    [muted |-> state.muted, localMuted |-> state.localMuted, observedMuted |-> state.observedMuted,
     masterRevision |-> state.masterRevision, benchReceipt |-> state.benchReceipt,
     benchRestore |-> state.benchRestore] @@
    (IF "queueBenchPanic" \in Events THEN [panicQueued |-> state.panicQueued] ELSE <<>>)
  ELSE IF UseMute THEN BaseView @@
    [muted |-> state.muted, muteRequest |-> state.muteRequest,
     localMuted |-> state.localMuted, observedMuted |-> state.observedMuted]
  ELSE IF UseHistory THEN BaseView @@
    [historyHead |-> state.historyHead, historyFirst |-> state.historyRequests[1].status,
     historySecond |-> state.historyRequests[2].status, historyConsumer |-> state.consumer]
  ELSE IF UseEffectHold THEN BaseView @@
    [effectHold |-> state.effectHold, effectHoldLoad |-> state.effectHoldLoad, oldEffectIgnored |-> state.oldEffectIgnored]
  ELSE IF UseOutputHold THEN BaseView @@
    [inputSession |-> state.inputSession, outputHold |-> state.outputHold, staleRelease |-> state.staleRelease]
  ELSE IF UseLibraryRevision THEN BaseView @@
    [libraryRevision |-> state.libraryRevision, requestedLibraryRevision |-> state.requestedLibraryRevision,
     libraryWrite |-> state.libraryWrite, libraryBank |-> state.libraryBank]
  ELSE IF UseLibrary THEN BaseView @@
    [preparation |-> state.preparation, libraryWrite |-> state.libraryWrite, libraryBank |-> state.libraryBank]
  ELSE IF UseBanks THEN BaseView @@
    [preparation |-> state.preparation, bankRevision |-> state.bankRevision,
     bankPosition |-> state.bankPosition, bankRig |-> RigName(state.bankLoad)]
  ELSE IF UseFeed THEN BaseView @@
    [consumer |-> state.consumer, retained |-> state.retained, covered |-> state.covered,
     acknowledged |-> state.acknowledged, classified |-> state.classified] @@
    (IF UseRecall THEN [recall |-> state.recall, recallWorking |-> state.working,
                         recallSaved |-> state.saved] ELSE <<>>) @@
    (IF UseDocument THEN [preparation |-> state.preparation, expression |-> state.expression,
                           workingExpression |-> state.workingExpression,
                           savedExpression |-> state.savedExpression] ELSE <<>>)
  ELSE IF UseBatch THEN BaseView @@
    [delay |-> state.delay, savedDelay |-> state.savedDelay, observedDelay |-> state.observedDelay,
     localDelay |-> state.localDelay, audibleDelay |-> state.played.delay] @@
    (IF UseCrossChain THEN
        [voiceReady |-> state.voiceReady,
         queuedDelay |-> [i \in 1..Len(state.queue) |-> state.queue[i].delay]]
     ELSE <<>>)
  ELSE IF UseDocument THEN BaseView @@ [preparation |-> state.preparation] @@
    (IF UseHttpGate THEN [legacyRefused |-> state.legacyRefused,
                         legacyRigWriteRefused |-> state.legacyRigWriteRefused,
                         assetsRefreshed |-> state.assetsRefreshed] ELSE <<>>)
  ELSE BaseView

TraceNext ==
    /\ position < Len(Witness) - 1
    /\ Witness[position + 2].event \in Events
    /\ Act(Witness[position + 2].event)
    /\ position' = position + 1
TraceSpec == Init /\ [][TraceNext]_vars /\ WF_vars(TraceNext)
TraceMatches == View = Witness[position + 1].view
TraceFinishes == <>(position = Len(Witness) - 1)

=============================================================================
