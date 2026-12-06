"""Follow the checked D17 projections through the real scenario viewer."""

import functools
import http.server
import json
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

SCENARIOS = Path(__file__).resolve().parents[4] / "scenarios"

def audio_label(value, delay=None):
    label = {0: "Silence", 9: "Dry input"}.get(value, f"Gain {value}")
    return label if delay is None else f"{label} · Vocal delay {delay}"


class ScenarioViewer(unittest.TestCase):
    def test_catalogue_steps_and_queued_audio(self):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=SCENARIOS)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.visit(server.server_port)
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def visit(self, port):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1024, "height": 740})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{port}/")
            expect(page.locator("#case")).to_be_enabled()
            page.get_by_role("button", name="Next", exact=True).click()
            expect(page.locator("#actor")).to_have_text("ljoss · Tick 0")
            page.get_by_role("button", name="Previous").click()
            expect(page.get_by_role("button", name="Previous")).to_be_disabled()
            expect(page.locator("#played-audio")).to_be_hidden()

            for case_id in json.loads((SCENARIOS / "catalogue.json").read_text()):
                case = json.loads((SCENARIOS / "cases" / f"{case_id}.json").read_text())
                page.locator("#case").select_option(case_id)
                expect(page.locator("#goal")).to_have_text(case["goal"])
                state = {}
                played = []
                for index, step in enumerate(case["steps"]):
                    if step["event"] == "tick" and state["queued"]:
                        delay = state["audibleDelay"] if "voiceReady" in state else None
                        played = [audio_label(state["audible"], delay), *played][:2]
                    state.update(step["state"])
                    page.locator("#steps button").nth(index).click()
                    expect(page.locator("#note")).to_have_text(step["note"])
                    expect(page.locator("#applied")).to_have_text(str(state["applied"]))
                    expect(page.locator("#saved-undo")).to_have_text(str(state["savedUndo"]))
                    if step["event"] == "refuseLegacyEvent":
                        expect(page.locator("#request")).to_have_text("Legacy HTTP request refused")
                    if step["event"] == "refuseLegacyRigWrite":
                        expect(page.locator("#request")).to_have_text("Legacy engine write refused")
                    if "delay" in state:
                        label = "Vocal delay" if "voiceReady" in state else "Delay"
                        expect(page.locator("#render-delay")).to_have_text(f"{state['delay']} samples")
                        expect(page.locator("#audible-delay")).to_have_text(f"{state['audibleDelay']} samples")
                        expect(page.locator("#saved-delay")).to_have_text(f"{state['savedDelay']} samples")
                        expect(page.locator("#ljoss-gain")).to_contain_text(f"{label} {state['observedDelay']}")
                        expect(page.locator("#rigpa-gain")).to_contain_text(f"{label} {state['localDelay']}")
                    if state.get("voiceReady") is False:
                        expect(page.locator("#voice-target-state")).to_be_visible()
                    else:
                        expect(page.locator("#voice-target-state")).to_be_hidden()
                    if state["checkpoint"]:
                        expect(page.locator("#checkpoint")).to_have_text(str(state["checkpoint"]))
                    if state["storage"] == "interrupted":
                        expect(page.locator("#storage")).to_have_text("Save failed · retry pending")
                    if state.get("preparation") not in (None, "idle"):
                        expect(page.locator("#preparation")).to_have_text({
                            "compiling": "Compiling on a worker", "ready": "Candidate ready",
                            "staged": "Waiting for a render boundary", "installed": "Adopted",
                            "discarded": "Candidate discarded",
                        }[state["preparation"]])
                    if "recall" in state:
                        expect(page.locator("#recall")).to_have_text({
                            "idle": "Ready to request", "pending": "Refused · preset catching up", "applied": "Selected"
                        }[state["recall"]])
                        expect(page.locator("#recall-working")).to_have_text(str(state["recallWorking"]))
                        expect(page.locator("#recall-saved")).to_have_text(str(state["recallSaved"]))
                    if "bankPosition" in state:
                        expect(page.locator("#bank-position")).to_have_text(
                            f"{state['bankRig']} · Slot {state['bankPosition'] + 1} · Bank revision {state['bankRevision']}")
                    if "libraryWrite" in state:
                        labels = {"idle": "Pending", "writing": "Writing", "committed": "Committed",
                                  "stale": "Preset changed"}
                        expect(page.locator("#library-write")).to_have_text(labels[state["libraryWrite"]])
                        expect(page.locator("#library-bank")).to_have_text(labels[state["libraryBank"]])
                    if "libraryRevision" in state:
                        expect(page.locator("#library-revision")).to_have_text(str(state["libraryRevision"]))
                        expect(page.locator("#requested-library-revision")).to_have_text(
                            str(state["requestedLibraryRevision"] or "None"))
                    if "historyHead" in state:
                        labels = {"idle": "None", "sent": "Pending", "adopted": "Adopted by renderer",
                                  "applied": "Confirmed", "stale": "History changed",
                                  "busy": "Another step pending", "expired": "Expired"}
                        expect(page.locator("#history-head")).to_have_text(str(state["historyHead"]))
                        expect(page.locator("#history-first")).to_have_text(labels[state["historyFirst"]])
                        expect(page.locator("#history-second")).to_have_text(labels[state["historySecond"]])
                        expect(page.locator("#history-consumer")).to_have_text(
                            "Running" if state["historyConsumer"] else "Stopped")
                    if "outputHold" in state:
                        labels = {"idle": "Released", "pending": "Press pending", "held": "Held", "expired": "Expired"}
                        expect(page.locator("#input-session")).to_have_text(str(state["inputSession"]))
                        expect(page.locator("#output-hold")).to_have_text(labels[state["outputHold"]])
                        expect(page.locator("#stale-release")).to_have_text("Ignored" if state["staleRelease"] else "None")
                    if "effectHold" in state:
                        labels = {"idle": "Released", "released": "Released", "queued": "Press pending",
                                  "held": "Held", "stale": "Target changed", "expired": "Expired"}
                        expect(page.locator("#effect-hold")).to_have_text(labels[state["effectHold"]])
                        expect(page.locator("#effect-hold-load")).to_have_text(str(state["effectHoldLoad"] or "None"))
                        expect(page.locator("#old-effect-release")).to_have_text(
                            "Ignored" if state["oldEffectIgnored"] else "None")
                    if "expression" in state:
                        expect(page.locator("#live-expression")).to_have_text(str(state["expression"]))
                        expect(page.locator("#working-expression")).to_have_text(str(state["workingExpression"]))
                        expect(page.locator("#saved-expression")).to_have_text(str(state["savedExpression"]))
                    if "consumer" in state:
                        expect(page.locator("#consumer")).to_have_text("Running" if state["consumer"] else "Stopped")
                        if state["classified"]:
                            suffix = " · acknowledgement pending" if state["retained"] else ""
                            expect(page.locator("#retention")).to_have_text(f"Unresolved · recorded{suffix}")
                        elif state["acknowledged"]:
                            expect(page.locator("#retention")).to_have_text("Acknowledged")
                        elif state["retained"] and state["covered"]:
                            expect(page.locator("#retention")).to_have_text("Saved · acknowledgement pending")
                        elif state["retained"]:
                            expect(page.locator("#retention")).to_have_text("Retained by engine")
                        else:
                            expect(page.locator("#retention-state")).to_be_hidden()
                    expect(page.locator("#active-rig")).to_have_text(f"{state['rig']} · Load {state['load']}")
                    expect(page.locator("#ljoss-rig")).to_have_text(state["observedRig"])
                    if "bypassReady" in state:
                        expect(page.locator("#ljoss-bypass-control")).to_have_text(
                            "Dry bypass available" if state["bypassReady"] else "Bypass control paused")
                    expect(page.locator("#rigpa-rig")).to_have_text(f"rigpa · {state['localRig']}")
                    delay = state["audibleDelay"] if "voiceReady" in state else None
                    expect(page.locator("#audible-block")).to_have_text(audio_label(state["audible"], delay))
                    delays = state.get("queuedDelay", [None] * len(state["queued"]))
                    expect(page.locator("#queued-blocks .audio-block")).to_have_text(
                        [audio_label(value, delay) for value, delay in zip(state["queued"], delays)])
                    expect(page.locator("#played-blocks .audio-block")).to_have_text(played)
                    if "renderOutput" in case["events"]:
                        expect(page.locator("#output-route")).to_have_text("Dry" if state["dry"] else "Rig")
                        expect(page.locator("#effect-bypass")).to_have_text(
                            "Bypassed" if state["effectBypass"] else "Enabled")
                    if "muted" in state:
                        expect(page.locator("#mute-state")).to_have_text("Muted" if state["muted"] else "Audible")
                        if state["observedMuted"]:
                            expect(page.locator("#ljoss-gain")).to_contain_text("Muted")
                    if "benchRestore" in state:
                        expect(page.locator("#bench-restore")).to_have_text({
                            "idle": "Idle", "queued": "Awaiting renderer", "applied": "Restored",
                            "conflict": "Refused · Newer mute", "superseded": "Superseded by panic",
                        }[state["benchRestore"]])
                    if "tunerOn" in state:
                        expect(page.locator("#tuner-state")).to_have_text(
                            "Open pending" if state.get("tunerOpening") else
                            "Off · Opening cancelled" if state.get("tunerOpenCancelled") else
                            "On · Tuner mute" if state["tunerOn"] else "Off")
                    expect(page.locator("#link")).to_have_text(
                        "Live" if state["link"] == "live" else "Control paused"
                    )
                expect(page.get_by_role("button", name="Next", exact=True)).to_be_disabled()
                page.get_by_role("button", name="Reset").click()
                expect(page.get_by_role("button", name="Previous")).to_be_disabled()
            self.assertEqual(errors, [])
            browser.close()


if __name__ == "__main__":
    unittest.main()
