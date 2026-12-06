const byId = id => document.getElementById(id);
const setText = (id, text) => { byId(id).textContent = text; };
const requestText = {
  idle: "",
  sent: "Gain 6 requested",
  admitted: "Gain 6 pending renderer",
  applied: "Edit applied on pedal",
  expired: "Edit expired",
  superseded: "Expression took over",
  unavailable: "A target could not take the edit",
  stale: "Edit targeted an earlier load",
};
const storageText = {
  journal: "Recovery record ready",
  preset: "Writing undo history",
  history: "Confirming the pair",
  interrupted: "Save failed · retry pending",
};
const preparationText = {
  idle: "",
  compiling: "Compiling on a worker",
  ready: "Candidate ready",
  staged: "Waiting for a render boundary",
  installed: "Adopted",
  discarded: "Candidate discarded",
};
let active;
let frames;
let index = 0;
let loading = 0;

async function readJson(path) {
  const reply = await fetch(path);
  if (!reply.ok) throw new Error(`Could not load ${path} (${reply.status})`);
  return reply.json();
}

function block(value, delay) {
  const shape = document.createElement("div");
  shape.className = "audio-block";
  const wave = document.createElement("canvas");
  wave.width = 180;
  wave.height = 52;
  wave.setAttribute("aria-hidden", "true");
  const ctx = wave.getContext("2d");
  ctx.beginPath();
  ctx.strokeStyle = "#244138";
  ctx.lineWidth = 2;
  const amplitude = value === 0 ? 0 : 8 + value * 2;
  for (let x = 0; x <= wave.width; x += 1) {
    const y = 26 + ((x % 18) / 9 - 1) * amplitude;
    if (x === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  ctx.stroke();
  const label = document.createElement("span");
  label.textContent = value === 0 ? "Silence" : value === 9 ? "Dry input" : `Gain ${value}`;
  if (delay !== undefined) label.textContent += ` · Vocal delay ${delay}`;
  shape.append(wave, label);
  return shape;
}

function render(stepIndex) {
  index = Math.max(0, Math.min(stepIndex, frames.length - 1));
  const state = frames[index];
  const event = active.steps[index];
  for (const device of document.querySelectorAll("[data-device]")) {
    device.classList.toggle("active", device.dataset.device === event.actor);
  }
  const batch = state.delay !== undefined;
  const crossChain = state.voiceReady !== undefined;
  const delayLabel = crossChain ? "Vocal delay" : "Delay";
  const gainLabel = crossChain ? "Guitar gain" : "Gain";
  setText("rigpa-gain", `${gainLabel} ${state.observedLocal}${batch ? ` · ${delayLabel} ${state.localDelay}` : ""}${state.localDry ? " · Dry" : ""}${state.localMuted ? " · Muted" : ""}`);
  setText("rigpa-rig", `rigpa · ${state.localRig}`);
  setText("ljoss-rig", state.observedRig);
  byId("switch-up").dataset.pressed = String(event.event === "switchRig" && state.load === 2);
  byId("switch-down").dataset.pressed = String(event.event === "toggleOutput" || (event.event === "switchRig" && state.load === 3));
  setText("ljoss-gain", `${state.link === "live" ? "Confirmed" : "Last known"} ${gainLabel.toLowerCase()} ${state.observed}${batch ? ` · ${delayLabel} ${state.observedDelay}` : ""}${state.observedDry ? " · Dry" : ""}${state.observedMuted ? " · Muted" : ""}`);
  byId("ljoss-bypass-control").hidden = state.bypassReady === undefined;
  setText("ljoss-bypass-control", state.bypassReady ? "Dry bypass available" : "Bypass control paused");
  setText("link", state.link === "live" ? "Live" : "Control paused");
  byId("link").dataset.paused = String(state.link !== "live");
  const batchStatus = {sent: "Guitar and vocal edit requested", admitted: "Guitar and vocal edit pending renderer"};
  const documentStatus = {sent: "Graph edit requested", admitted: "Graph edit pending"};
  const selectionStatus = {sent: "Preset requested", admitted: "Preset selection pending",
    applied: "Preset selected on pedal", expired: "Preset selection expired", superseded: "Preset selection cancelled"};
  setText("request", (state.legacyRigWriteRefused && state.request === "idle" && "Legacy engine write refused")
    || (state.legacyRefused && state.request === "idle" && "Legacy HTTP request refused")
    || (active.events.includes("adoptSelection") && selectionStatus[state.request])
    || (state.preparation !== undefined && documentStatus[state.request])
    || (crossChain && batchStatus[state.request]) || requestText[state.request]);
  byId("preparation-state").hidden = !state.preparation || state.preparation === "idle";
  setText("preparation", preparationText[state.preparation] ?? "");
  byId("bank-state").hidden = state.bankPosition === undefined;
  if (state.bankPosition !== undefined) {
    setText("bank-position", `${state.bankRig} · Slot ${state.bankPosition + 1} · Bank revision ${state.bankRevision}`);
  }
  byId("library-write-state").hidden = state.libraryWrite === undefined;
  if (state.libraryWrite !== undefined) {
    const libraryLabels = {idle: "Pending", writing: "Writing", committed: "Committed", stale: "Preset changed"};
    setText("library-write", libraryLabels[state.libraryWrite]);
    setText("library-bank", libraryLabels[state.libraryBank]);
  }
  byId("library-revision-state").hidden = state.libraryRevision === undefined;
  if (state.libraryRevision !== undefined) {
    setText("library-revision", state.libraryRevision);
    setText("requested-library-revision", state.requestedLibraryRevision || "None");
  }
  byId("history-state").hidden = state.historyHead === undefined;
  byId("output-hold-state").hidden = state.outputHold === undefined;
  byId("effect-hold-state").hidden = state.effectHold === undefined;
  if (state.effectHold !== undefined) {
    const labels = {idle: "Released", released: "Released", queued: "Press pending", held: "Held",
      stale: "Target changed", expired: "Expired"};
    setText("effect-hold", labels[state.effectHold]);
    setText("effect-hold-load", state.effectHoldLoad || "None");
    setText("old-effect-release", state.oldEffectIgnored ? "Ignored" : "None");
  }
  if (state.outputHold !== undefined) {
    setText("input-session", state.inputSession);
    setText("output-hold", {idle: "Released", pending: "Press pending", held: "Held", expired: "Expired"}[state.outputHold]);
    setText("stale-release", state.staleRelease ? "Ignored" : "None");
  }
  if (state.historyHead !== undefined) {
    const labels = {idle: "None", sent: "Pending", adopted: "Adopted by renderer",
      applied: "Confirmed", stale: "History changed", busy: "Another step pending", expired: "Expired"};
    setText("history-head", state.historyHead);
    setText("history-first", labels[state.historyFirst]);
    setText("history-second", labels[state.historySecond]);
    setText("history-consumer", state.historyConsumer ? "Running" : "Stopped");
  }
  byId("expression-state").hidden = state.expression === undefined;
  if (state.expression !== undefined) {
    setText("live-expression", state.expression);
    setText("working-expression", state.workingExpression);
    setText("saved-expression", state.savedExpression);
  }
  const expression = state.expression ?? (state.physical === "idle" ? undefined : 2);
  setText("expression", expression === undefined ? "Expression" : `Expression · ${expression}`);
  setText("applied", state.applied);
  setText("active-rig", `${state.rig} · Load ${state.load}`);
  setText("working", state.working);
  setText("saved", state.saved);
  setText("saved-undo", state.savedUndo);
  byId("route-state").hidden = !active.events.includes("renderOutput");
  setText("output-route", state.dry ? "Dry" : "Rig");
  setText("mute-state", state.muted ? "Muted" : "Audible");
  document.getElementById("mute-row").hidden = state.muted === undefined;
  document.getElementById("bench-restore-row").hidden = state.benchRestore === undefined;
  setText("bench-restore", {idle: "Idle", queued: "Awaiting renderer", applied: "Restored",
    conflict: "Refused · Newer mute", superseded: "Superseded by panic"}[state.benchRestore] ?? "");
  setText("tuner-state", state.tunerOpening ? "Open pending" :
    state.tunerOpenCancelled ? "Off · Opening cancelled" : state.tunerOn ? "On · Tuner mute" : "Off");
  document.getElementById("tuner-row").hidden = state.tunerOn === undefined;
  setText("effect-bypass", state.effectBypass ? "Bypassed" : "Enabled");
  byId("checkpoint-state").hidden = state.checkpoint === 0;
  setText("checkpoint", state.checkpoint);
  byId("storage-state").hidden = state.storage === "idle";
  setText("storage", storageText[state.storage] ?? "");
  byId("consumer-state").hidden = state.consumer === undefined;
  byId("retention-state").hidden = !state.retained && !state.acknowledged;
  setText("consumer", state.consumer ? "Running" : "Stopped");
  const retention = state.classified ? "Unresolved · recorded" : state.covered ? "Saved" : "Retained by engine";
  setText("retention", state.acknowledged && !state.classified ? "Acknowledged"
    : state.retained && (state.covered || state.classified) ? `${retention} · acknowledgement pending` : retention);
  byId("recall-state").hidden = state.recall === undefined;
  if (state.recall !== undefined) {
    setText("recall", {idle: "Ready to request", pending: "Refused · preset catching up", applied: "Selected"}[state.recall]);
    setText("recall-working", state.recallWorking);
    setText("recall-saved", state.recallSaved);
  }
  byId("batch-state").hidden = !batch;
  byId("voice-target-state").hidden = state.voiceReady !== false;
  if (batch) {
    setText("render-delay", `${state.delay} samples`);
    setText("audible-delay", `${state.audibleDelay} samples`);
    setText("saved-delay", `${state.savedDelay} samples`);
  }

  byId("audible-block").replaceChildren(block(state.audible, crossChain ? state.audibleDelay : undefined));
  byId("played-audio").hidden = !state.playedHistory.length;
  byId("played-blocks").replaceChildren(...state.playedHistory.map(({value, delay}) => block(value, delay)));
  const queued = byId("queued-blocks");
  queued.replaceChildren(...state.queued.map((value, i) => block(value, state.queuedDelay?.[i])));
  if (!state.queued.length) {
    const empty = document.createElement("span");
    empty.className = "no-blocks";
    empty.textContent = "Queue empty";
    queued.append(empty);
  }

  setText("actor", `${event.actor} · Tick ${state.tick}`);
  setText("note", event.note);
  byId("previous").disabled = byId("reset").disabled = index === 0;
  byId("next").disabled = index === frames.length - 1;
  for (const [i, button] of Array.from(byId("steps").querySelectorAll("button")).entries()) {
    if (i === index) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
  }
  const timeline = byId("steps");
  const current = timeline.querySelector('[aria-current="step"]').getBoundingClientRect();
  const track = timeline.getBoundingClientRect();
  if (current.left < track.left) timeline.scrollLeft += current.left - track.left;
  else if (current.right > track.right) timeline.scrollLeft += current.right - track.right;
}

function loadScenario(caseData) {
  active = caseData;
  let state = {};
  frames = active.steps.map(step => {
    let playedHistory = state.playedHistory ?? [];
    if (step.event === "tick" && state.queued.length) {
      const previous = {value: state.audible, delay: state.voiceReady === undefined ? undefined : state.audibleDelay};
      playedHistory = [previous, ...playedHistory].slice(0, 2);
    }
    state = {...state, ...step.state, playedHistory};
    return state;
  });
  setText("goal", active.goal);
  byId("steps").replaceChildren(...active.steps.map((step, i) => {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `${i + 1} · ${step.actor}`;
    button.addEventListener("click", () => render(i));
    row.append(button);
    return row;
  }));
  byId("error").hidden = true;
  byId("scenario").hidden = false;
  render(0);
}

function showError(error) {
  setText("error", `${error.message}. Serve this directory over HTTP to open the viewer.`);
  byId("error").hidden = false;
}

async function selectScenario(id) {
  const ticket = ++loading;
  byId("scenario").hidden = true;
  try {
    const caseData = await readJson(`cases/${id}.json`);
    if (ticket === loading) loadScenario(caseData);
  } catch (error) {
    if (ticket === loading) showError(error);
  }
}

byId("previous").addEventListener("click", () => render(index - 1));
byId("next").addEventListener("click", () => render(index + 1));
byId("reset").addEventListener("click", () => render(0));
byId("case").addEventListener("change", event => selectScenario(event.target.value));

try {
  const ids = await readJson("catalogue.json");
  const cases = [];
  for (let offset = 0; offset < ids.length; offset += 4) {
    const batch = ids.slice(offset, offset + 4);
    cases.push(...await Promise.all(batch.map(id => readJson(`cases/${id}.json`))));
  }
  const selector = byId("case");
  selector.replaceChildren(...cases.map(item => new Option(item.title, item.id)));
  selector.disabled = false;
  loadScenario(cases[0]);
} catch (error) {
  showError(error);
}
