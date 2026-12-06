"""pedald — the pedal service (docs/pedal-service.md).

One process beside `namchaind`, on the housekeeping cores: the Pico link, resume, the bank and
the map, and `/status`. It is the pedal's control plane and nothing else — never ALSA, the
codec, I2C or a render buffer (D4), and never in the audio path, so the engine keeps playing
when this is down. ljoss keeps its own connection to the engine (D2); this is a second client,
not a gateway.

The loop is one thread, which is all the job needs: a 115200-baud link, an engine status every
second, and a STATE-frame timer. It waits in one `select` on the link and a wake pipe. Anything that
must not wait on a client — the HTTP server, the resume read — is either cheap or on its own thread,
and an HTTP route that needs the engine hands the call to the loop (`on_loop`).
"""
import argparse
import concurrent.futures
import copy
import json
import os
import queue
import select
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field

from . import config as config_mod
from . import identity as identity_mod
from . import catalogue as catalogue_mod
from . import edit_feed as edit_mod
from . import events as events_mod
from . import files as files_mod
from . import history as history_mod
from . import library as library_mod
from . import running as running_mod
from . import mapping as mapping_mod
from . import protocol
from . import resume as resume_mod
from . import sse
from .engine import EngineClient, EngineError
from .httpd import File, Server, Stream
from .link import Link, monotonic_raw_ns
from .output_bypass import OFFER_NS, OutputBypass
from .preset_writer import PresetRevision, PresetWriter

VERSION = "pedald 0.1"
#: The version of what views read from this service (docs/pedal-service.md).
API = 2
STATUS_POLL_S = 1.0
STATE_S = 1.0
#: The most an idle loop waits while the link is open, as it always has: the session's clock.
LINK_WAIT_S = 0.05
#: How long an HTTP route waits for the loop to do something for it. Longer than one engine call
#: (5 s), which is the longest the loop is ever away.
ON_LOOP_WAIT_S = 10.0
#: How long after the last edit the rig is written ("Keeping the rig").
AUTOSAVE_AFTER_S = 1.0
#: How often a CC mapped to a parameter reaches the engine, the newest value winning.
PARAM_INTERVAL_S = 0.01
SELECTION_WINDOW_NS = 250_000_000
SELECTION_POLL_S = 0.015
SELECTION_OUTCOME_GRACE_S = 0.1
SELECTION_OFFER_INTERVAL_S = 0.095
MAX_BANK_RIGS = 8

#: `source` on a Pico event (docs/uart-protocol.md), as a view is told it.
SOURCES = {0: "unknown", 1: "footswitch", 2: "midi", 3: "panel", 4: "service"}
#: The footswitches are CCs (`mapping.DEFAULT_CC`), and the player knows them by number.
FOOTSWITCH_FIRST_CC = 80

#: How long a bank rig's verdict is trusted before the engine is asked again.
#:
#: The engine's `engine.status` is polled at 1 Hz, but a rig's cost must not be: the table only
#: changes when the engine is reloaded (SIGHUP) and a rig only when the library is rescanned, so
#: asking about every rig every second would be 60 times the traffic for news that arrives
#: hourly. A verdict is therefore cached and invalidated by everything that can move it — see
#: `RigCost`: startup, a bank (library) change, an engine reconnect, and this interval as the
#: backstop for a change nobody told us about (a hand-edited cost.json and a SIGHUP the service
#: did not hear, a rescan driven straight at the engine by ljoss or `namchainctl`).
COST_POLL_S = 60.0

#: How long after a warm request the engine's own account of the warm set is believed over ours.
#:
#: `engine.status.warm` is the authority for what is warm, but a status read *before* a `rig.warm`
#: reached the engine would not mention the rig that was asked for, and believing it would ask the
#: engine to compile that rig a second time. A warm is installed by the engine's warm thread rather
#: than by the call that asked for it, so two status polls is longer than that takes to show up.
WARM_ADOPT_S = 2 * STATUS_POLL_S

#: How long a warm that failed is left alone before it is tried again — a rig the engine will not
#: compile, an engine that has gone away. A failure is never a failure of the *switch* (a press is
#: answered by the engine, cold if it must be), so this only bounds how often the service asks; a
#: different neighbour, or the engine coming back, is a different question and is asked at once.
WARM_RETRY_S = COST_POLL_S

#: One engine call, then report: the cost object is per rig, and the bank is `banks`, not `costs`.
#: Everything here is for display, so a second key that says nothing new is a second key to keep
#: true; ljoss reads `verdict` to decide whether a rig may be activated.
_VERDICT_KEYS = ("verdict", "cost", "headroom", "trimmed", "over")


def playable_verdict(cost):
    """Whether a rig the engine has costed may play, from the engine's own verdict.

    One rule, and only the engine gets to make it: `over` means it costs more than the table's
    headroom with every trimmable model already trimmed, so the engine would refuse to publish
    it (D9 — pedald does not re-derive this from the numbers, and never sums a cost itself).
    Anything else the engine says is playable, `trimmed` (D6) included: a rig on its Lite
    submodel is a different-sounding rig, not an unusable one, and the player is shown it.
    """
    if not isinstance(cost, dict):
        # No verdict yet — the rig has not been costed, or the engine refused to answer for it.
        # It is usable: the engine still refuses to publish what it cannot play, so a rig nobody
        # has asked about is not the service's to refuse (docs/pedal-service.md).
        return True
    return cost.get("verdict") != "over"


def _verdict(cost):
    """The engine's cost object as something small enough to cache and to put in `/status`.

    The five fields a panel needs, and nothing else: `nodes` is a per-node array — tens of
    entries for a real rig — and a bank of a hundred of them is a megabyte on a 1 Hz route,
    for numbers only a diagnostic wants. `None` for anything that is not a cost object, which
    includes the empty object this module caches for a reply that carried no usable cost:
    "asked, nothing to show", told apart from "not asked yet" by being present in the map.
    """
    if not isinstance(cost, dict):
        return None
    verdict = {key: cost.get(key) for key in _VERDICT_KEYS}
    if all(value is None for value in verdict.values()):
        # A reply that carried no cost object at all: "asked, and there was nothing to show",
        # which is not a verdict and must not read as one.
        return None
    return verdict


class LoopUnavailable(Exception):
    """The service could not finish the request within the caller's wait."""

    def response(self):
        return 503, {"error": str(self), "outcome": "not_started"}


class LoopOutcomeUnknown(LoopUnavailable):
    """The loop had already started the request when the caller's wait ended."""

    def response(self):
        return 504, {"error": str(self), "outcome": "unknown"}


def cause_label(kind, a, b, source):
    """What a trigger is called on a screen: "footswitch 2", "MIDI CC 11"."""
    if kind == "cc":
        if source == "footswitch":
            return f"footswitch {int(a) - FOOTSWITCH_FIRST_CC + 1}"
        return f"MIDI CC {a}" if source == "midi" else f"CC {a}"
    if kind == "pc":
        return f"MIDI PC {a}" if source == "midi" else f"PC {a}"
    return kind.replace("_", " ")


def flags_from(status, engine_down):
    """The STATE flags: audio ready, the engine's mute, and health (docs/pedal-service.md,
    R5 — `audible_generation > 0`, not `== generation`, or the flag flickers through every
    crossfade)."""
    if engine_down:
        return protocol.STATE_HEALTH_ERROR
    running = status.get("state") == "running" and (status.get("audible_generation") or 0) > 0
    flags = protocol.STATE_AUDIO_READY if running else 0
    if status.get("mute"):
        flags |= protocol.STATE_ENGINE_MUTED
    health = {"ok": protocol.STATE_HEALTH_OK, "warn": protocol.STATE_HEALTH_WARN,
              "error": protocol.STATE_HEALTH_ERROR}.get(status.get("health"), protocol.STATE_HEALTH_ERROR)
    return flags | health


class RigCost:
    """What every rig in the bank costs, as the engine tells it (D9, P5).

    The service owns the bank, so it owns the question "which of these can play" — but not the
    answer. It asks with `rig.cost`, one rig at a time, and keeps the reply; it never reads the
    cost table, never sums a cost and never invents a verdict, because a second cost model is
    exactly what D9 rules out. The verdicts are handed to the mapping (which skips an unusable
    rig when stepping) and to `/status` (which shows them).

    **What invalidates a verdict**, and this is the whole reason there is a cache here:

    - **The engine's cost table changes when the engine reloads it** — a SIGHUP, or a restart.
      A restart is seen as a reconnect; a SIGHUP is not seen at all, which is what the
      `COST_POLL_S` backstop below is for.
    - **A rig changes when the library is rescanned** (`engine.assets {"refresh": true}`): a
      rescan is how a new rig, an edited rig or a deleted model appears. The service's own
      `/library/refresh` (v3) is where `forget()` will be called; a rescan driven straight at
      the engine by ljoss or `namchainctl` is caught by `note_rigs` (a name that appears or
      goes) and by the backstop.
    - **Startup:** nothing is known, and everything is asked for.
    - **An engine reconnect:** a new process may have loaded a different table, so the whole
      map is dropped and rebuilt (`forget()`, from the daemon's poll).
    - **Failing to answer for a rig** — a refusal or an unreachable engine leaves `None`, not a
      stale verdict: an engine that cannot describe a rig cannot say it is still playable.
    - **`COST_POLL_S`, per rig** — the backstop for a change nobody told us about (a
      hand-edited `cost.json` and a SIGHUP the service never heard of), and the reason a
      verdict is never older than that by much.

    A `None` value means "no verdict for this rig": the engine refused to answer, or answered
    something without a usable cost. That is not a failure of the service — one rig it cannot
    describe must not stop the sweep of the others — and it is cached so the same rig is asked
    once per round rather than every tick. A rig with no entry at all has not been asked yet,
    and that is a different thing: see `playable_verdict`.

    The sweep asks about two rigs per tick rather than all of them in a row, so a bank of a
    hundred rigs costs the engine a hundred small reads spread through the poll loop instead
    of one long stall in it. `forget()` puts every rig back in front of the sweep.
    """

    def __init__(self, engine, poll_s=COST_POLL_S, log=None):
        self.engine = engine
        self.poll_s = poll_s
        self.log = log or (lambda _message: None)
        self.verdicts = {}              # rig name -> the five fields, or None
        self.asked_at = {}              # rig name -> when the engine was asked
        # The clock the verdict's age is measured against: the ask time, or `0.0` for a rig that
        # has been asked for again but not yet reached (a startup, a `forget()`, a new rig). It
        # mirrors `asked_at` but says "due now" instead of "asked then", which is what stops a
        # rig asked a moment ago from being asked again just because the bank was re-marked.
        self._asked_at = {}
        self.rigs = []
        self.failed = None              # a failure already logged, so it is logged once
        self._sweep_index = 0

    # ------------------------------------------------------------------ what the others read
    def verdict(self, name):
        return self.verdicts.get(name)

    def status(self):
        """The verdicts for `/status`: a shallow copy, so the HTTP thread reads a dict the loop
        is not inserting into, and only the rigs currently in the library."""
        return {name: self.verdicts.get(name) for name in self.rigs}

    def invalidate(self, name):
        """One rig's document changed (a save through the library API): its verdict is stale,
        and it goes to the front of the sweep. The others keep theirs."""
        self.verdicts.pop(name, None)
        self.asked_at.pop(name, None)
        self._asked_at[name] = 0.0

    def forget(self):
        """Drop every verdict: the table, the bank or the engine has changed (see the class).

        Every rig in the library is marked never-asked, so each is due at the next tick in
        library order — the whole bank, in front of the sweep, in one call.
        """
        self.verdicts.clear()
        self.asked_at.clear()
        self._asked_at = {name: 0.0 for name in self.rigs}
        self._sweep_index = 0
        self.failed = None

    def lost(self):
        """The engine will not answer at all: no verdict is true any more, so keep none.

        This is `forget()` and the same first-in-line mark, and the reasons differ, so the two
        are named apart. A verdict is only ever the engine's word about a rig; with the engine
        gone there is no word, and `/status` must say "no verdict" rather than show a cost from
        a process that may not be running. The sweep does not need the mark — nothing is asked
        while the engine is unreachable — but the next poll after it comes back does.
        """
        self.forget()

    def note_rigs(self, names, now):
        """The library's rigs, from the caller's one listing of it. A change forgets everything.

        The rigs are what the daemon already had to list to build the bank, so nothing here
        scans a directory and nothing calls `engine.assets`: the engine scans, the service
        reads what it is given. A removed rig drops its verdict; a rig that has appeared is
        marked never-asked, and it is due at the next tick (a rig the file of which was
        *edited* keeps its verdict until the backstop, because nothing in a directory listing
        says a file changed — that is what `forget()` is for, and what the backstop covers).
        """
        names = sorted(names)
        if names != self.rigs:
            gone = [name for name in self.rigs if name not in names]
            self.rigs = names
            for name in gone:
                self.verdicts.pop(name, None)
                self.asked_at.pop(name, None)
                self._asked_at.pop(name, None)
            self._sweep_index = 0
            self.failed = None
        return self.rigs

    # ------------------------------------------------------------------ the sweep
    def poll(self, now):
        """Ask the engine about the rigs that need it, a couple a tick. Never raises."""
        if not self.rigs:
            return 0
        asked = 0
        for name in self._due(now):
            self._ask(name, now)
            asked += 1
            if asked >= 2:
                break
        return asked

    def _due(self, now):
        """The rigs this pass should ask about, in priority order, each at most once per pass.

        Two ways to be due, and both are needed:

        - **Never asked** — a startup, a rig that has appeared, a bank whose verdicts were
          dropped. The whole bank goes in front of the sweep at once, and it is asked for in
          library order over the next few ticks.
        - **Asked, and `COST_POLL_S` old** — the backstop for a verdict that nothing has
          invalidated. The age is measured against `self._asked_at`: the clock of the last
          `forget()` for a rig that has not been asked since, and the ask time otherwise.
          Anchoring there rather than on `now` is what lets a re-ask pass finish — the bank is
          asked in order over several ticks, so measured against `now` the rigs before the
          cursor would go stale again while the later ones were being asked, and the pass
          would never reach them. A rig that failed once waits with the rest rather than being
          retried every tick; a sweep that meets an unreachable engine leaves the rest of the
          bank alone, so one engine failure is one log line per retry, not one per rig.

        The pass always goes round the whole bank, not just far enough for the caller's two:
        the cursor is where the last pass left it, so the bank is covered in order over a few
        ticks rather than the first two names being asked for ever.
        """
        for _ in range(len(self.rigs)):
            name = self.rigs[self._sweep_index % len(self.rigs)]
            self._sweep_index += 1
            if name not in self.asked_at:
                yield name            # never asked (a startup, a bank change): due at once
                continue
            if now - self._asked_at.get(name, 0.0) >= self.poll_s:
                yield name

    def _ask(self, name, now):
        """One `rig.cost`, and the verdict to cache for it. Never raises.

        A refusal or a broken connection is the engine's answer about *this rig*: the verdict is
        cleared (a stale one would be worse than none — the rig may have become unusable), the
        fact is logged once until the engine answers again, and the sweep carries on. An engine
        that is down is not a service failure (docs/pedal-service.md, "Failure modes"): the rigs
        it could not be asked about stay usable until it can say otherwise.
        """
        self.asked_at[name] = now
        self._asked_at[name] = now
        try:
            reply = self.engine.rig_cost(name + ".json")
        except EngineError as exc:
            self.verdicts[name] = None
            if self.failed != exc.code:
                self.failed = exc.code
                self.log(f"rig.cost {name}: {exc.code}: {exc.message}; no verdict for it")
            return None
        self.failed = None
        cost = reply.get("cost") if isinstance(reply, dict) else None
        verdict = _verdict(cost)
        self.verdicts[name] = verdict
        return verdict

    def tick(self, now):
        """Every `STATUS_POLL_S`, from the daemon's loop: sweep, then hand the verdicts to the
        mapping, which is the only other thing that reads them."""
        self.poll(now)
        return self.verdicts


def _warm_entry_name(entry):
    """A warm document's rig as *this* service names it: the stem of the rig file.

    Not the engine's `name`, which is the document's own name and need not be the file's: the
    pedal's `last.json` holds a document called `soak-three-chains`, and ljoss names the documents
    it writes. The service and its bank know a rig by its path under `rigs_root` (`<stem>.json`),
    which is also what it warms by, so the path is what is compared. A document published from a
    client with no file behind it has only a name, and that is better than nothing.
    """
    path = entry.get("rig")
    if isinstance(path, str) and path.endswith(".json"):
        return os.path.basename(path)[:-len(".json")]
    name = entry.get("name")
    return name if isinstance(name, str) and name else None


class WarmSet:
    """The warm set: the rig the footswitches reach next, held warm by the engine (P5, D4, D9, D10).

    A switch is instant because the rig it lands on is already rendering: the engine compiles a
    document, pins a thread to an inactive core and hands it over when the press comes, and the
    press costs a crossfade instead of a compile (namchain `docs/warm-set.md`). Which rig that is
    is D9's split — the engine owns the mechanism, the service owns the bank — and the answer is
    D10's, as amended: **the rigs the footswitches reach next**, one rig, in the direction the
    player last stepped (`Mapping.neighbour`). Nothing else is warmed: a jump outside the
    neighbours is a catch-up (P8), and filling the inactive cores with more of the bank is
    optimisation, after the pedal is gig-ready.

    The whole policy is four rules, and each is here because the alternative is wrong:

    - **Warm the neighbour** when it is not the rig we believe is warm. Warming *displaces* what
      was warm — the engine's own default, and its reply names what left in `replaced` — so a rig
      that has stopped being a neighbour leaves the warm set by being replaced. Nothing calls
      `rig.cool` for it: a cool naming a rig that is no longer warm is refused
      (`warm_not_ready`), and cooling first would empty the set between two presses for no gain.
    - **Empty the set when nothing is next** — `rig.cool` with no rig, which is exact whatever we
      believe (it cools what is warm and says what that was). Nothing is next when a press would
      land on the rig already playing: a bank with one usable rig in it, or a bank whose other
      rigs the engine refuses.
    - **The engine's word beats ours.** `engine.status.warm` is read on every poll and, once it is
      old enough to include our own last request (`WARM_ADOPT_S`), what it says is warm is what we
      believe. That is how a *warm switch* is followed: it swaps the two documents, so the rig the
      press landed on becomes audible and the rig it left becomes warm — not the rig that was
      asked for. Nothing is mirrored into `/status`; the engine's own object goes there, and this
      is only what the next decision is made from.
    - **Never raise, and never ask every second.** Warming is an optimisation: a refusal or an
      unreachable engine logs once, leaves the switch path exactly as it was, and is tried again
      when the neighbour changes, when the engine comes back, or after `WARM_RETRY_S`. Every
      attempt is a compile on the engine's control thread, which is why "once a tick" is too
      often. `warm_disabled` is not even a failure: a device with no `warm_cpus` has warming
      off, which is a configuration — it is logged once and nothing is asked again until the
      engine comes back as a different process, the only thing that can change it.
    - **What the audible rig can afford is the engine's judgement, not ours** (2026-10-09). A warm
      document costs the rig the player is hearing real time — shared L3 and DRAM — which T5
      measured, and the engine charges it (`cost * coexistence`, D3) and refuses a `rig.warm` that
      would push the audible rig over the headroom (`over_budget`). The service does not
      pre-empt that with a cost model of its own (D9): it asks, and a refusal is the same kind of
      answer as `warm_disabled` — logged once, retried on the same terms, with the switch path
      unchanged. `report()` is what makes the state of that decision legible, so a panel can say
      "no neighbour warm: the rig playing is too heavy" rather than showing nothing.
    """

    def __init__(self, engine, log=None, adopt_s=WARM_ADOPT_S, retry_s=WARM_RETRY_S):
        self.engine = engine
        self.log = log or (lambda _message: None)
        self.adopt_s = adopt_s
        self.retry_s = retry_s
        self.rig = None         # the rig we believe the engine holds warm, without ".json"
        self.wanted = None      # the rig the next press reaches, as of the last tick
        self.disabled = False   # the engine says this device has no warm cores
        self.failed = None      # the code last logged, so it is logged once per kind
        self.failed_rig = None  # what that failure was about, so a new rig is tried at once
        self.asked_at = None    # when a `rig.warm` last succeeded, or None
        self.retry_at = 0.0     # a failed warm is not asked for again before this

    def lost(self):
        """The engine has gone, or come back: nothing we believed about its warm set survives.

        A new process starts with an empty warm set and may be configured differently — warm
        cores where there were none, or the other way round — so the belief, the disabled flag
        and the failure all go, and the next tick asks again.
        """
        self.rig = None
        self.wanted = None
        self.disabled = False
        self.failed = None
        self.failed_rig = None
        self.asked_at = None
        self.retry_at = 0.0

    def tick(self, mapping, now, status=None, holding=None):
        """One pass: point the engine's warm set at the rig a press would reach next.

        `status` is an `engine.status` report the caller has just read, and it is the authority
        for what is warm. `holding` is for the one moment the caller knows the answer without
        asking: a *warm* switch hands the document over, so the engine now holds the rig the
        press left, not the one it landed on. Saying so is what stops that rig — the neighbour
        again, in a bank of two — from being compiled a second time. Never raises.
        """
        if self.disabled:
            return
        if holding is not None:
            self.rig = holding           # newer than any status the caller is holding
        elif status is not None:
            self._adopt(status, now)
        wanted = self._next(mapping)
        self.wanted = wanted
        if wanted == self.rig:
            return
        if wanted is None:
            if self.rig is not None:
                self._cool(now)
            return
        if wanted != self.failed_rig or now >= self.retry_at:
            self._warm(wanted, now)

    # ------------------------------------------------------------------ what a reader sees
    def report(self, now=None):
        """The decision as a small object, for `/status`: wanted, held, and why not.

        `state` is one word for what is happening to the warm set, and the point of having one is
        that "nothing is warm" and "nothing *can* be warm" look different to a player:

          `off`      this device has no warm cores (`warm_disabled`);
          `idle`     nothing is one press away, so nothing should be warm;
          `held`     the rig the next press reaches is warm;
          `pending`  asked for and not yet adopted — the engine's warm thread has not reported it;
          `refused`  the engine said no, and `reason` is its code (`over_budget` is the coexistence
                     charge: the rig playing is too heavy to keep a neighbour beside it).
        """
        wanted = self.wanted
        if self.disabled:
            state, reason = "off", self.failed
        elif self.failed is not None and self.failed_rig == wanted:
            state, reason = "refused", self.failed
        elif wanted is None:
            state, reason = "idle", None
        elif self.rig == wanted:
            state, reason = "held", None
        else:
            state, reason = "pending", None
        report = {"state": state, "wanted": wanted, "held": self.rig, "reason": reason}
        if state == "refused" and now is not None and self.retry_at > now:
            report["retry_in_s"] = round(self.retry_at - now, 1)
        return report

    # ------------------------------------------------------------------ the decision
    def _next(self, mapping):
        """The rig the next press reaches, or None: `mapping.neighbour`, not a second order.

        Nothing is next when that is the rig already playing (a bank with one usable rig in it):
        the engine would be asked to hold the document it is rendering.
        """
        wanted = mapping.neighbour()
        return None if wanted == mapping.current_name() else wanted

    def _adopt(self, status, now):
        """What the engine says is warm, once the answer can be about now. See the class."""
        warm = status.get("warm") if isinstance(status, dict) else None
        if not isinstance(warm, dict) or not warm.get("enabled"):
            return
        if self.asked_at is not None and now - self.asked_at < self.adopt_s:
            return          # a status read before our own warm: it cannot know about it yet
        names = [_warm_entry_name(entry) for entry in warm.get("set", [])
                 if isinstance(entry, dict) and not entry.get("audible")]
        names = [name for name in names if name]
        if names and self.rig not in names:
            # What we believed is not warm any more — a handover moved it, or somebody else
            # warmed over it — and this slice holds one warm rig, so the engine's one is ours.
            self.rig = names[0]
        elif not names:
            self.rig = None

    # ------------------------------------------------------------------ the calls
    def _warm(self, name, now):
        """One `rig.warm`, and the belief to keep for it. Never raises."""
        rig = name if name.endswith(".json") else f"{name}.json"
        try:
            reply = self.engine.rig_warm(rig)
        except EngineError as exc:
            if exc.code == "warm_disabled":
                # This device has no warm cores. Not a failure and not a switch: log it once and
                # stop asking, because only a new engine process can change it (`lost`).
                self.disabled = True
                self.log(f"rig.warm {rig}: warming is off on this device ({exc.message})")
                return
            self.failed_rig = name
            self.retry_at = now + self.retry_s
            if self.failed != exc.code:
                self.failed = exc.code
                self.log(f"rig.warm {rig} refused: {exc.code}: {exc.message}; "
                         f"a switch to it is a cold one")
            return
        self.failed = None
        self.failed_rig = None
        self.rig = name
        self.asked_at = now
        replaced = reply.get("replaced") if isinstance(reply, dict) else None
        self.log(f"warming {rig}" + (f", replacing {replaced}" if replaced else ""))

    def _cool(self, now):
        """`rig.cool` with no rig: nothing is one press away any more. Never raises."""
        try:
            reply = self.engine.rig_cool()
        except EngineError as exc:
            self.failed_rig = None
            self.retry_at = now + self.retry_s
            if self.failed != exc.code:
                self.failed = exc.code
                self.log(f"rig.cool refused: {exc.code}: {exc.message}")
            return
        self.failed = None
        self.failed_rig = None
        self.rig = None
        self.asked_at = None
        cooled = reply.get("cooled") if isinstance(reply, dict) else None
        if cooled:
            self.log("cooled %s: no rig is one press away" % ", ".join(str(rig) for rig in cooled))


def _needs_measuring(issues):
    """The rows this device has no measured cost for, from the engine's own issues.

    `cost_unknown` is per node -- one warning for each node charged the unknown cost (D8) -- and a
    rig can name the same row several times (two amps of one family, a rig played twice in a bank).
    What P4 measures is a *row*, so this deduplicates by row and keeps the first reference as the
    thing to hand the bench, with a count so a reader can tell "one node" from "the whole pedal".
    """
    rows = {}
    for issue in issues or []:
        if not isinstance(issue, dict) or issue.get("code") != "cost_unknown":
            continue
        row = issue.get("row") or "unknown"
        entry = rows.setdefault(row, {"row": row, "count": 0, "reference": None, "chain": None,
                                      "node": None})
        entry["count"] += 1
        if entry["reference"] is None and issue.get("reference"):
            entry["reference"] = issue["reference"]
            entry["chain"] = issue.get("chain")
            entry["node"] = issue.get("node")
    return [rows[row] for row in sorted(rows)]


@dataclass
class PendingSelection:
    identity: dict
    position: tuple
    playing: str | None
    cause: dict
    action: dict
    poll_at: float
    forget_at: float
    result: concurrent.futures.Future | None = None
    outgoing_load: str | None = None


@dataclass
class SelectionOffer:
    context: tuple
    deadline_ns: int
    requests: set = field(default_factory=set)


@dataclass
class PendingHistory:
    identity: dict
    rig: str
    result: concurrent.futures.Future
    poll_at: float
    forget_at: float
    adopted: bool = False


@dataclass
class PendingEffectToggle:
    identity: dict
    cause: dict
    action: dict
    poll_at: float
    forget_at: float


@dataclass(frozen=True)
class EffectPress:
    input_key: tuple
    token: str
    load: str
    element: str


@dataclass
class LibraryChange:
    kind: str
    name: str
    to: str | None = None
    source: str | None = None
    client: str | None = None
    select: bool = False
    selection_scope: dict | None = None
    expected: tuple | None = None
    offer: SelectionOffer | None = None
    refusal: dict | None = None
    neighbour: str | None = None
    document: dict | None = None
    revision: str | None = None
    running_source: tuple | None = None
    uncertain: bool = False
    reply: concurrent.futures.Future = field(default_factory=concurrent.futures.Future)
    playback: concurrent.futures.Future = field(default_factory=concurrent.futures.Future)

    @property
    def names(self):
        return {name.casefold() for name in (self.name, self.to) if name is not None}


class Service:
    # What the loop has and a service under test may not: no ring means nothing to tell, and no loop
    # thread means `on_loop` runs the call where it is.
    hub = None
    loop_thread = None
    _wake_w = None
    selection = None
    output_hold = None
    effect_press = None
    effect_toggle_pending = None
    tuner_state = None
    effect_hold_observed = None
    selection_projection = None
    bank_revision = None
    bank_sync_unknown = False
    timed_selection = False
    timed_history = False
    timed_effect_toggle = False
    history_pending = None
    history_epoch = None
    library_write = None
    #: How many times the loop has gone round, for /status: it is how a spin shows.
    loop_passes = 0

    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.started = time.monotonic()
        self.running = True
        self.engine_down = False
        self.status = {}
        self.status_at = 0.0
        self.pico = {}
        self.bypass = False
        self.output_bypass = OutputBypass()
        self.tuner = False
        self.state_key = None
        self.state_at = 0.0
        self.positions_at = 0.0
        self.bank_at = 0.0               # when the library was last listed (relist_rigs)
        self.bank_revision = uuid.uuid4().hex
        self.history_epoch = uuid.uuid4().hex
        self.selection_offers = {}
        self.selection_offer_at = 0.0
        self.identity = identity_mod.Identity(cfg.state_root, log)
        self.hub = sse.EventHub()
        self.work = queue.Queue(maxsize=cfg.max_connections)
        self.engine_protocol = None
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self.published = {"running": None, "engine": None, "bank": None}

        try:
            token = cfg.token()
        except config_mod.ConfigError as exc:
            # The link still comes up without a token (HELLO/WELCOME, PING/PONG, STATE), but
            # nothing can be asked of the engine and every HTTP request is refused, which is
            # the right way round for a missing credential.
            log(f"no token: {exc}; the engine and /status are closed until it is readable")
            token = None
        self.token = token
        self.engine = EngineClient(host=cfg.engine_host, port=cfg.engine_port,
                                   token=token, timeout=5.0, client="pedald")
        self.link = Link(cfg.uart_device, cfg.uart_baud, log=log)
        self.session = protocol.Session(self.link.send, service_version=VERSION)
        self.link.attach(self.session)

        rigs = self._rig_names()
        bank = mapping_mod.load_json(os.path.join(cfg.state_root, "bank.json"), log)
        midi_map = mapping_mod.load_json(os.path.join(cfg.state_root, "midi-map.json"), log)
        self.mapping = mapping_mod.Mapping(rigs, bank=bank, midi_map=midi_map, log=log)
        # The bank's verdicts, from the engine (D9). The mapping is handed the same dict, not a
        # copy: what the service learns about a rig is what a press acts on. The pool is filled
        # by the poll loop, which is also where an engine restart drops it.
        self.cost = RigCost(self.engine, poll_s=COST_POLL_S, log=log)
        self.cost.note_rigs(rigs, time.monotonic())
        self.mapping.verdicts = self.cost.verdicts
        # The ready set, asked of the engine (D9, D10): the rig one press away is held compiled and
        # rendering on an inactive core, so a press is a handover rather than a compile (P5's warm
        # half). A device with no warm cores says so once and the press path is what it always was.
        self.warm = WarmSet(self.engine, log=log)
        # The rig library's HTTP side (v3): the routes write files on the server's threads and
        # queue what changed; the loop (apply_library_changes) is what moves the bank and the
        # verdicts, so neither is ever touched from two threads.
        self.library = library_mod.RigLibrary(cfg.rigs_root, cfg.max_rig_bytes, log=log, state_root=cfg.state_root)
        self.preset_writer = PresetWriter(self.library, self.wake, log)
        self.edit_feed = edit_mod.EditFeed(cfg, token, self.library, self.wake, log)
        self.edit_page = None
        self.edit_waiting = {}
        self.edit_unresolved = []
        self.library_changes = queue.SimpleQueue()
        self.files = files_mod.Files({"models": cfg.models_root, "irs": cfg.irs_root},
                                     {"models": cfg.max_model_bytes, "irs": cfg.max_ir_bytes},
                                     os.path.join(cfg.cache_root, "hashes.json"), log=log,
                                     publish=self.publish)
        self.catalogue = catalogue_mod.Catalogue(log=log)
        checkpoint_engine = EngineClient(host=cfg.engine_host, port=cfg.engine_port, token=token,
                                         timeout=1.0, client="pedald-checkpoint")
        self.resume = resume_mod.Resume(checkpoint_engine, cfg.rigs_root, state_root=cfg.state_root, log=log)
        # The rig: what is playing, what is stored, and the performance between them ("Keeping the rig").
        self.rig_state = running_mod.Running(self.stored_document)
        self.history = history_mod.History(os.path.join(cfg.state_root, "history"), log=log)
        self.follower = events_mod.Follower(cfg.engine_host, cfg.engine_port, token, wake=self.wake, log=log)
        self.followed = False            # whether the engine's rig has been looked at since starting
        self.save_due = None             # when the edited rig is written
        self.preset_version = 0          # library version observed when following the preset
        self.params_pending = {}         # (load, chain, node, param) -> (value, from_uart)
        self.params_sent_at = 0.0
        self.http = Server(cfg.http_host, cfg.http_port, token,
                           {"/status": self.handle_status,
                            # The compatibility HTTP route accepts one event in the same shape the
                            # link carries (`{"kind": 1, "a": 0, "b": 0}`), handed to the same
                            # `on_event` the UART reader calls. It is how a press is driven without
                            # the hardware -- T7's service half and T8's storm are measured through
                            # it -- and how a UI asks for a step (`kind` 1/2 are rig down/up), which
                            # is exactly what a footswitch is. Nothing here is a second mapping: the
                            # tables decide what an event means, whoever sent it.
                            "POST /event": self.handle_event,
                            "POST /shoot/slate": self.handle_shoot_slate,
                            "GET /pedal": self.handle_pedal,
                            "PUT /pedal": self.handle_pedal,
                            "GET /events": self.handle_events,
                            "GET /catalogue": self.handle_catalogue,
                            "GET /library/models": self.handle_listing,
                            "GET /library/irs": self.handle_listing,
                            "/library/models/*": self.handle_file,
                            "/library/irs/*": self.handle_file,
                            "POST /library/refresh": self.handle_refresh,
                            "GET /running": self.handle_running,
                            "PUT /running": self.handle_running,
                            "GET /bypass": self.handle_bypass,
                            "PUT /bypass": self.handle_bypass,
                            "GET /tuner": self.handle_tuner,
                            "PUT /tuner": self.handle_tuner,
                            "POST /undo": self.handle_undo,
                            "POST /redo": self.handle_undo,
                            "GET /history": self.handle_history,
                            "GET /bank": self.handle_bank,
                            "PUT /bank": self.handle_bank,
                            "GET /library/rigs": self.handle_rigs,
                            "POST /library/rigs": self.handle_new_rig,
                            "/library/rigs/*": self.handle_rig}, log=log,
                           # The transport cap has to be the largest upload the API allows, or
                           # a model or IR would be 413 before its route saw it (v3).
                           max_body=cfg.max_ir_bytes, max_buffered_body=cfg.max_rig_bytes,
                           max_connections=cfg.max_connections, max_streams=cfg.max_event_streams)

    # ------------------------------------------------------------------ the loop's door
    def wake(self):
        """Bring the loop out of its `select`. Safe from any thread and from a signal handler."""
        if self._wake_w is None:
            return
        try:
            os.write(self._wake_w, b"x")
        except (BlockingIOError, OSError):
            pass                              # a full pipe will wake it just as well

    def on_loop(self, call, wait=ON_LOOP_WAIT_S):
        """Run `call` on the loop and return what it returns, or raise what it raises.

        The engine client belongs to one thread (engine.py), so this is how an HTTP route asks it
        something. Queued work expires at its deadline. Work already started can outlast the
        caller's wait, in which case the caller has no confirmed outcome.
        """
        if self.loop_thread is None or threading.current_thread() is self.loop_thread:
            return call()
        if not self.running:
            raise LoopUnavailable("the service is stopping")
        result = concurrent.futures.Future()
        deadline = time.monotonic() + wait
        try:
            self.work.put_nowait((call, deadline, result))
        except queue.Full:
            raise LoopUnavailable("the service's work queue is full") from None
        self.wake()
        done, _ = concurrent.futures.wait((result,), timeout=max(0, deadline - time.monotonic()))
        if done or result.done():
            return result.result()
        if result.cancel():
            raise LoopUnavailable("the request expired before it started")
        if result.done():
            return result.result()
        raise LoopOutcomeUnknown("the request has started and its outcome is unknown")

    def run_work(self):
        """What the HTTP threads have handed over. On the loop."""
        while True:
            try:
                call, deadline, result = self.work.get_nowait()
            except queue.Empty:
                return
            if not result.set_running_or_notify_cancel():
                continue
            if time.monotonic() >= deadline:
                result.set_exception(LoopUnavailable("the request expired before it started"))
                continue
            try:
                value = call()
            except Exception as exc:        # the asker's to deal with: it re-raises on its own thread
                result.set_exception(exc)
            else:
                result.set_result(value)

    def refuse_work(self):
        """The loop is finished: nobody waiting should wait for it to say so."""
        while True:
            try:
                _, _, result = self.work.get_nowait()
            except queue.Empty:
                return
            if result.set_running_or_notify_cancel():
                result.set_exception(LoopUnavailable("the service is stopping"))

    def next_wait(self, now):
        """How long the loop may sleep. A closed link has no clock to keep, so it sleeps until the
        next thing is due: this is what stopped the loop spinning on a host with no UART."""
        if self.selection is not None:
            return max(0.0, min(PARAM_INTERVAL_S, self.selection.poll_at - now))
        if self.params_pending:
            return PARAM_INTERVAL_S
        due = [LINK_WAIT_S] if self.link.open else [self.status_at + STATUS_POLL_S - now, self.link.retry_in(now)]
        if self.positions_at and not self.link.open:
            due.append(self.positions_at + 2.0 - now)
        if self.timed_selection:
            due.append(self.selection_offer_at - now)
        if self.history_pending is not None:
            due.append(self.history_pending.poll_at - now)
        if self.effect_toggle_pending is not None:
            due.append(self.effect_toggle_pending.poll_at - now)
        if self.save_due is not None:
            due.append(self.save_due - now)
        return max(0.0, min(due))

    # ------------------------------------------------------------------ what views are told
    def publish(self, kind, data):
        if self.hub is not None:
            self.hub.publish(kind, data)

    def effect_hold_now(self, load):
        effect = self.effect_hold_observed
        return effect if effect and not self.engine_down and load == effect.get("load_id") else None

    def _running_now(self):
        status = self.status if isinstance(self.status, dict) else {}
        current = self.mapping.current_name()
        following = self.mapping.neighbour()
        state = self.rig_state
        rig, load = status.get("rig_name") or current, state.load_id
        if self.selection is not None:
            load = self.selection.outgoing_load
        elif self.selection_projection is not None:
            selected, adopted_load, outgoing_load = self.selection_projection
            if rig == selected and load == outgoing_load:
                load = adopted_load
        matching_document = load == state.load_id
        return {"rig": rig,
                "bank": self.mapping.bank, "position": self.mapping.rig,
                "bank_size": len(self.mapping.current_bank()),
                "selection_pending": self.selection is not None,
                "next": None if following == current else following,
                "bypass": self.bypass,
                "output_bypass": self.output_bypass.public(),
                "effect_hold": self.effect_hold_now(load),
                "tuner": self.tuner,
                "modified": state.modified if matching_document else None,
                "recovery": state.recovery if matching_document else None,
                "load_id": load,
                "performance": state.performance() if matching_document else []}

    def _engine_now(self):
        status = self.status if isinstance(self.status, dict) else {}
        return {"reachable": not self.engine_down, "state": status.get("state"),
                "health": status.get("health"), "mute": status.get("mute"),
                "protocol": self.engine_protocol}

    def publish_changes(self):
        """Tell views what has changed since they were last told. On the loop, cheap, and safe to
        call often: nothing goes out unless a value differs."""
        if self.hub is None:
            return
        for kind, value in (("running", self._running_now()), ("engine", self._engine_now()),
                            ("bank", self.bank_public())):
            if value != self.published[kind]:
                self.published[kind] = value
                self.publish(kind, value)
                if kind == "bank" and self.timed_selection:
                    self.selection_offer_at = 0.0

    def pedal_public(self):
        return {"id": self.identity.id, "name": self.identity.name, "api": API,
                "require_guarded_http": self.cfg.require_guarded_http}

    def hello(self):
        """What a client should hold on connecting. Read on its own thread, from what the loop has
        already published, so a client connecting never asks the engine anything."""
        return dict(self.published, pedal=self.pedal_public(), tuner=self.tuner)

    # ------------------------------------------------------------------ helpers
    def _rig_names(self):
        try:
            names = os.listdir(self.cfg.rigs_root)
        except OSError:
            return []
        return sorted(n[:-5] for n in names
                      if n.endswith(".json") and n not in ("last.json", "last.prev.json"))

    def _save_position(self):
        path = os.path.join(self.cfg.state_root, "bank.json")
        try:
            resume_mod.write_atomic_plain(path, json.dumps(self.mapping.position_state(), indent=2) + "\n")
        except OSError as exc:
            self.log(f"could not save {path}: {exc}")

    # ------------------------------------------------------------------ link
    def on_message(self, message):
        kind = message.get("type")
        if kind == protocol.HELLO:
            self.pico = {"fw": message.get("fw"), "major": message.get("major"),
                         "minor": message.get("minor"), "caps": message.get("caps")}
            if message.get("refused"):
                # The major differs: `protocol.Session` sent ERROR and holds no session, so the
                # pedal stays where it is until the two ends match (docs/uart-protocol.md).
                self.log(f"Pico speaks protocol {self.pico['major']}.{self.pico['minor']}, this "
                         f"service speaks {protocol.VERSION_MAJOR}.{protocol.VERSION_MINOR}: "
                         f"refused with ERROR, no session")
            else:
                self.log(f"Pico says hello: fw {self.pico['fw']!r}, protocol "
                         f"{self.pico['major']}.{self.pico['minor']}, caps 0x{self.pico['caps']:04x}")
            self.state_key = None                       # one STATE per session
        elif kind == protocol.EVENT:
            self.on_event(message)

    def on_event(self, event, client=None, via=None):
        """One event, from the link or a route: what it means, doing it, and telling views. On the
        loop. Returns the result a view is told, or None if the event means nothing."""
        kind = {0x01: "rig_up", 0x02: "rig_down", 0x03: "rig_select", 0x04: "bank_up",
                0x05: "bank_down", 0x06: "bank_select", 0x07: "bypass_set",
                0x08: "bypass_toggle", 0x10: "cc", 0x11: "pc", 0x12: "expression"}.get(event.get("kind"))
        if kind is None:
            self.log(f"event {event.get('kind')}: unknown kind, ignored")
            return None
        a, b = event.get("a", 0), event.get("b", 0)
        edge_age_us = event.get("edge_age_us")
        age_suffix = f" edge_age_us={edge_age_us}" if isinstance(edge_age_us, int) else ""
        self.log(f"event {kind} a={a} b={b} source={event.get('source')} seq={event.get('seq')}{age_suffix}")
        trigger_source = via or SOURCES.get(event.get("source"), "unknown")
        if isinstance(event.get("rx_ns"), int):
            age_ns = max(0, int(edge_age_us)) * 1000 if isinstance(edge_age_us, int) else 0
            trigger_ns = max(0, event["rx_ns"] - age_ns)
        elif isinstance(event.get("trigger_ns"), int):
            trigger_ns = event["trigger_ns"]
        else:
            trigger_ns = monotonic_raw_ns()
        held_key = (event.get("input_session"), event.get("source"), a)
        effect_element = None
        output_momentary = False
        if kind == "cc":
            effect_element = self.mapping.effect_hold_target(a)
            output_momentary = self.mapping.is_output_hold(a)
            # A release follows its original mapping even if configuration changed while held.
            if self.output_hold is not None and self.output_hold[0] == held_key:
                output_momentary, effect_element = True, None
            elif self.effect_press is not None and self.effect_press.input_key == held_key:
                output_momentary, effect_element = False, self.effect_press.element
        if (output_momentary or effect_element) and (int(b) < 64 or not self.tuner):
            result = (self.output_hold_edge(event, trigger_ns, via) if output_momentary
                      else self.effect_hold_edge(event, trigger_ns, via, effect_element))
            if result is not None:
                cause = {"source": trigger_source, "kind": kind, "a": a, "b": b,
                         "label": cause_label(kind, a, b, trigger_source)}
                self.publish("action", {"cause": cause, "action": {
                    "action": "output_hold" if output_momentary else "effect_hold",
                    "element": effect_element, "held": int(b) >= 64},
                                        "result": result})
            return result
        # While the tuner is up, a switch's press
        # leaves it and does nothing else. The release that ends the hold is not a press: the
        # Pico sends only 0 for it. A parameter CC is a sweep, not a switch.
        if self.tuner and (kind == "pc" or (kind == "cc" and int(b) >= 64)) \
                and (via == "http" or event.get("source") == 1):
            cause = {"source": trigger_source, "kind": kind, "a": a, "b": b,
                     "label": cause_label(kind, a, b, trigger_source)}
            if client:
                cause["client"] = client
            if self.tuner_state is None:
                self.set_tuner(False, cause=cause)
                result = {"ok": True, "tuner": False}
            elif via == "http":
                result = {"ok": False, "code": "unsupported", "reason": "Use guarded tuner control."}
            else:
                result = self.leave_tuner(trigger_ns)
            self.publish("action", {"cause": cause, "action": {"action": "tuner", "on": False},
                                    "result": result})
            return result
        selection_before = self.mapping.bank, self.mapping.rig, self.mapping.direction
        action = self.mapping.action(kind, a, b)
        cause = {"source": trigger_source, "kind": kind, "a": a, "b": b,
                 "label": cause_label(kind, a, b, trigger_source)}
        if client:
            cause["client"] = client
        if action is None:
            result = {"ok": False, "reason": "no rig can play here"}
            if self.selection is not None:
                self.mapping.bank, self.mapping.rig, self.mapping.direction = selection_before
        elif action["action"] == "bypass":
            if via == "http":
                result = {"ok": False, "code": "bypass_permit_required", "reason": "use PUT /bypass"}
            else:
                result = self.set_output_bypass(action.get("on"))
        elif action["action"] == "load":
            tag = f"load:{trigger_source}"
            if self.selection is not None:
                self.mapping.bank, self.mapping.rig, self.mapping.direction = selection_before
                result = {"ok": False, "code": "selection_pending",
                          "message": "the preceding selection is awaiting confirmation"}
            elif via is None and self.timed_selection:
                position = self.mapping.bank, self.mapping.rig, self.mapping.direction
                self.mapping.bank, self.mapping.rig, self.mapping.direction = selection_before
                result = self.start_selection(action, position, cause, tag, trigger_ns + SELECTION_WINDOW_NS,
                                              trigger_ns=trigger_ns)
                if result.get("status") == "queued":
                    return result
            else:
                result = self.load_rig(action["rig"], tag, trigger_ns=trigger_ns,
                                       trigger_source=trigger_source) or {"ok": True, "rig": action["rig"]}
                if not result.get("ok"):
                    self.mapping.bank, self.mapping.rig, self.mapping.direction = selection_before
        elif action["action"] == "block":
            if via is None and self.timed_effect_toggle:
                result = self.start_effect_toggle(action, cause, trigger_ns + SELECTION_WINDOW_NS)
            else:
                result = self.toggle_block(action["element"])
        elif action["action"] == "param":
            result = self.drive_param(action, from_uart=via is None)
        else:
            result = {"ok": True}
        if self.mapping.is_trigger(kind, a, b):
            self.publish("action", {"cause": cause, "action": action, "result": result})
            if self.hub is not None and action and action["action"] == "load" and result.get("ok"):
                # The mapping has moved and the last status is up to a second old. Views are told the
                # position and the rig together, so ask now rather than say one without the other.
                self.poll_engine(time.monotonic(), refresh=False)
            self.publish_changes()
            return result
        return None

    def momentary_input(self, event, via):
        cc, source, epoch = event.get("a"), event.get("source"), event.get("input_session")
        if via is not None or not event.get("scoped_input") or epoch is None or epoch != self.session.input_session:
            raise EngineError("stale_input", "this hold needs a current UART input")
        if source not in (1, 2, 3) or (source == 1 and cc == FOOTSWITCH_FIRST_CC):
            raise EngineError("unavailable", "this input does not report a momentary edge")
        return epoch, source, cc

    def output_hold_edge(self, event, trigger_ns, via):
        """A press owns one temporary route. A release can only end that physical press."""
        try:
            key = self.momentary_input(event, via)
        except EngineError as exc:
            return {"ok": False, "code": exc.code, "reason": exc.message}
        down = event["b"] >= 64
        if not down:
            if self.output_hold is not None and self.output_hold[0] == key:
                return self.release_output_hold()
            return None
        if self.output_hold is not None:
            if self.output_hold[0] == key:
                return None  # a repeated high MIDI CC is still the same hold
            return {"ok": False, "code": "busy", "reason": "another switch holds the output route"}
        state = self.output_bypass.public()
        if "engine_run_id" not in state or state["render_route"] == "unknown":
            return {"ok": False, "code": "unavailable", "reason": "the output route is unknown"}
        token = uuid.uuid4().hex
        result = self.set_output_bypass(None, hold=token, engine_run_id=state["engine_run_id"],
                                        if_revision=state["revision"], deadline_ns=trigger_ns + SELECTION_WINDOW_NS)
        if result.get("ok"):
            self.output_hold = (key, token)
        return result

    def release_output_hold(self):
        _, token = self.output_hold
        self.output_hold = None
        result = self.set_output_bypass(None, release=token)
        if not result.get("ok") and result.get("code") != "stale_hold":
            self.engine.close()  # the renderer releases a hold when its owner connection closes
        return result

    def expire_input_holds(self):
        if self.output_hold is not None and self.output_hold[0][0] != self.session.input_session:
            self.release_output_hold()
        if self.effect_press is not None and self.effect_press.input_key[0] != self.session.input_session:
            self.release_effect_hold()

    def effect_hold_edge(self, event, trigger_ns, via, element):
        try:
            key = self.momentary_input(event, via)
            if event["b"] < 64:
                if self.effect_press is not None and self.effect_press.input_key == key:
                    return self.release_effect_hold()
                return None
            if self.effect_press is not None:
                if self.effect_press.input_key == key:
                    return None
                raise EngineError("busy", "another effect is held")
            state = self.rig_state
            if not state.load_id or type(state.seq) is not int:
                raise EngineError("stale_target", "the playing preset is unknown")
            token = uuid.uuid4().hex
            reply = self.engine.effect_hold(hold=token, if_load=state.load_id, if_seq=state.seq, element=element,
                                            deadline_ns=trigger_ns + SELECTION_WINDOW_NS)
            self.effect_press = EffectPress(key, token, state.load_id, element)
            return {"ok": True, **reply["effect_hold"]}
        except EngineError as exc:
            return {"ok": False, "code": exc.code, "reason": exc.message}

    def release_effect_hold(self):
        press, self.effect_press = self.effect_press, None
        try:
            reply = self.engine.effect_hold(release=press.token, if_load=press.load)
            return {"ok": True, **reply["effect_hold"]}
        except EngineError as exc:
            if exc.code != "stale_hold":
                self.engine.close()
            return {"ok": False, "code": exc.code, "reason": exc.message}

    def set_tuner(self, on, cause=None):
        """Enter or leave the tuner. Its view can mount a meter and mute the rig."""
        on = bool(on)
        if on == self.tuner:
            return
        self.tuner = on
        self.state_key = None
        event = dict(self.tuner_state) if self.tuner_state is not None else {"on": on}
        if cause:
            event["cause"] = cause
        self.log(f"tuner {'on' if on else 'off'}" + (f" ({cause.get('source')})" if cause else ""))
        self.publish("tuner", event)
        self.publish_changes()

    def observe_tuner(self, state, *, authoritative=False):
        if state is None:
            if authoritative and self.tuner_state is not None:
                self.tuner_state = None
                self.set_tuner(False)
            return
        previous = self.tuner_state
        run = self.output_bypass.public().get("engine_run_id")
        if run is None or state.get("engine_run_id") != run:
            return
        if previous and previous.get("engine_run_id") == run and state["revision"] < previous["revision"]:
            return
        self.tuner_state = state
        changed = state["on"] != self.tuner
        self.set_tuner(state["on"])
        if not changed and previous != state:
            self.publish("tuner", state)

    def leave_tuner(self, trigger_ns):
        deadline = trigger_ns + SELECTION_WINDOW_NS
        remaining = (deadline - monotonic_raw_ns()) / 1e9
        if remaining <= 0:
            return {"ok": False, "code": "expired", "reason": "The tuner switch report is too old."}
        state = self.rig_state
        if state.load_id is None:
            return {"ok": False, "code": "stale_load", "reason": "The playing pedal is unknown."}
        try:
            self.engine.start_tuner(on=False, muted=self.tuner_state["muted"], load=state.load_id,
                                    seq=state.seq, deadline_ns=deadline, remaining=remaining)
        except EngineError as exc:
            return {"ok": False, "code": exc.code, "reason": exc.message}
        return {"ok": True, "status": "queued"}

    def observe_output_bypass(self, state, *, authoritative=False):
        self.output_bypass.observe(state, authoritative=authoritative)
        self.bypass = self.output_bypass.public()["active"] is True

    def observe_effect_hold(self, state, *, authoritative=False):
        if authoritative:
            self.effect_hold_observed = state
            return
        if not state:
            return
        run = self.output_bypass.public().get("engine_run_id")
        if run is None or state.get("load_id", "").rpartition(":")[0] != run:
            return
        outcomes = {"queued": 0, "held": 1, "releasing": 2, "released": 3, "stale_target": 3, "expired": 3}
        before = self.effect_hold_observed
        if before and (state["serial"], outcomes[state["status"]]) < (before["serial"], outcomes[before["status"]]):
            return
        self.effect_hold_observed = state

    def set_output_bypass(self, on, **scope):
        try:
            latch_toggle = on is None and "hold" not in scope and "release" not in scope
            state = self.engine.output_bypass(on, toggle=latch_toggle, **scope)
        except EngineError as exc:
            return {"ok": False, "code": exc.code, "reason": exc.message}
        self.observe_output_bypass(state, authoritative=True)
        self.state_key = None
        self.publish_changes()
        return {"ok": True, **self.output_bypass.public()}

    def start_selection(self, action, position, cause, tag, deadline, *, trigger_ns=None, result=None):
        name = action["rig"]
        if self.library_write and name.casefold() in self.library_write.names:
            return {"ok": False, "code": "library_busy", "rig": name,
                    "message": "this preset is being changed"}
        remaining = (deadline - monotonic_raw_ns()) / 1e9
        if remaining <= 0:
            return {"ok": False, "code": "expired", "rig": name, "message": "the selection trigger is too old"}
        state = self.rig_state
        if state.load_id is None or type(state.seq) is not int:
            return {"ok": False, "code": "stale_load", "rig": name, "message": "the playing load is unknown"}
        playing = self.status.get("rig_name")
        if playing != state.name:
            return {"ok": False, "code": "stale_load", "rig": name,
                    "message": "the playing load is awaiting reconciliation"}
        try:
            working, guard = self.selection_candidate(name)
            remaining = (deadline - monotonic_raw_ns()) / 1e9
            if remaining <= 0:
                raise EngineError("expired", "the selection trigger is too old")
            identity = self.engine.start_selection(
                f"{name}.json", load=state.load_id, seq=state.seq, deadline_ns=deadline, remaining=remaining,
                tag=tag, trigger_ns=trigger_ns, trigger_source=cause["source"],
                document=working.document if working is not None else None, **guard)
        except EngineError as exc:
            if exc.code == "edit_recovery_pending":
                self.edit_feed.changed.set()
            return {"ok": False, "code": exc.code, "rig": name, "message": exc.message}
        now = time.monotonic()
        self.selection = PendingSelection(identity, position, playing, cause, action, now,
                                          now + max(0, (deadline - monotonic_raw_ns()) / 1e9)
                                          + SELECTION_OUTCOME_GRACE_S, result, state.load_id)
        return {"ok": True, "status": "queued", "rig": name}

    def settle_selection(self, now, *, cancel=False):
        """Observe the renderer or cancel a pending activation before changing bank context."""
        selection = self.selection
        if selection is None:
            return True
        if not cancel and now < selection.poll_at:
            return False
        try:
            reply = self.engine.selection_outcome(selection.identity, cancel=cancel)
        except EngineError as exc:
            if exc.code != "stale_run" and (cancel or now < selection.forget_at):
                selection.poll_at = time.monotonic() + SELECTION_POLL_S
                return False
            reply = {"status": "outcome_unknown", "message": exc.message}
        if reply["status"] == "queued":
            selection.poll_at = time.monotonic() + SELECTION_POLL_S
            return False
        self.selection = None
        name = selection.action["rig"]
        if reply["status"] == "applied":
            self.mapping.bank, self.mapping.rig, self.mapping.direction = selection.position
            self.status = dict(self.status, rig_name=name)
            self.selection_projection = (name, reply["load_id"], selection.outgoing_load)
            result = self.selected(f"{name}.json", selection.playing, reply)
            result.update(load_id=reply["load_id"], seq=reply["seq"])
        else:
            result = {"ok": False, "rig": name, "code": reply["status"],
                      "message": reply.get("message", reply["status"])}
            if reply["status"] == "edit_recovery_pending":
                self.edit_feed.changed.set()
        self.publish("action", {"cause": selection.cause, "action": selection.action, "result": result})
        if selection.result is not None:
            selection.result.set_result(result)
        if reply["status"] in ("applied", "outcome_unknown"):
            self.poll_engine(now, refresh=False)
        else:
            self.publish_changes()
        return True

    def selection_context(self):
        return (self.rig_state.load_id, self.bank_revision, self.mapping.bank, self.mapping.rig,
                self.library.revision)

    def publish_selection_offer(self, now):
        if not self.timed_selection or now < self.selection_offer_at:
            return
        self.selection_offer_at = now + SELECTION_OFFER_INTERVAL_S
        raw_now = monotonic_raw_ns()
        self.selection_offers = {token: offer for token, offer in self.selection_offers.items()
                                 if raw_now < offer.deadline_ns}
        state = self.rig_state
        if (self.selection is not None or self.engine_down or not state.load_id
                or state.name != self.status.get("rig_name") or not self.library_changes.empty()):
            return
        token = uuid.uuid4().hex
        self.selection_offers[token] = SelectionOffer(self.selection_context(), raw_now + SELECTION_WINDOW_NS)
        self.publish("selection", {"permit": token, "load_id": state.load_id, "bank_revision": self.bank_revision,
                                   "ttl_ms": SELECTION_WINDOW_NS // 1_000_000})

    def selection_candidate(self, name):
        if "edit_recall" not in (hello := self.engine.hello() or {}).get("features", []):
            return self.preset_writer.pending(name)[0], {}
        # Take any page already delivered, without waiting for the reader or writer.
        self.follow_retained_edits(publish_state=False)
        working, _ = self.preset_writer.pending(name)
        run = hello["engine_run_id"]
        recall = {"engine_run_id": run, "identity_key": resume_mod.PRESET_ID_KEY}
        position = working.history.get("edit_position") if working is not None else None
        if position and position["engine_run_id"] == run:
            identity = position["preset_id"]
            scope = f"{identity}:{running_mod.edit_basis(working.document)}"
            recall.update(working_scope=scope, through=position["position"])
        return working, {"edit_recall": recall}

    def load_rig(self, name, tag="load", trigger_ns=None, trigger_source=None):
        """Make a rig audible, with `rig.switch`: a handover if the engine holds it warm, a
        publish if it does not.

        This is where every path that changes the playing rig ends: the mapping resolves a
        trigger — a footswitch `cc`, a MIDI `pc`, a bank move — to the rig it lands on, and this
        makes that rig audible with the engine's switch, which is the call that cannot end in
        silence. With its own `fallback` a rig that is not warm is loaded and crossfaded exactly
        as `rig.load` does it, so the service does not choose between a handover and a load; it
        asks for a switch and the reply says which it got (`switched`, and `reason` when cold).

        One device has no switch to ask for: with no `warm_cpus` the engine answers
        `warm_disabled` and refuses even the cold path, so there the load *is* the switch and the
        service asks for it by name. That is the only case in which this calls `rig.load`.

        The belt to the mapping's braces: the mapping walks past an unusable rig when stepping,
        but a `rig_select`, a bank move and a map entry naming a rig outright can each land on
        one too, so the refusal is repeated here — where every path to the engine goes through —
        rather than trusted to each caller. A rig with no verdict is loaded: only the engine may
        refuse a rig, and it refuses the publish if it cannot play it.
        """
        rig = name if name.endswith(".json") else f"{name}.json"
        name = rig[:-len(".json")]
        if self.library_write and name.casefold() in self.library_write.names:
            return {"ok": False, "rig": name, "code": "library_busy", "message": "this preset is being changed"}
        state = self.rig_state
        if state.name == name and self.save_due is not None:
            self.save_now()
        verdict = self.cost.verdict(name)
        if not playable_verdict(verdict):
            why = verdict.get("verdict") or "unusable"
            self.log(f"not loading {rig}: the engine says {why} (cost {verdict.get('cost')} "
                     f"against a headroom of {verdict.get('headroom')})")
            return {"ok": False, "rig": rig[:-len(".json")], "code": why,
                    "message": f"the engine says {why}"}
        # What the engine is playing before this switch, which is also what a warm switch leaves
        # in the warm set (its reply does not say, and the warm set would compile it again).
        playing = self.status.get("rig_name") if isinstance(self.status, dict) else None
        guard = {}
        try:
            # An engine can still hold edits from the previous service process, before this
            # instance has finished subscribing or started its reader.
            working, guard = self.selection_candidate(name)
            switch_kwargs = {"tag": tag}
            if trigger_ns is not None:
                switch_kwargs["trigger_ns"] = trigger_ns
            if trigger_source:
                switch_kwargs["trigger_source"] = trigger_source
            if working is None:
                reply = self.engine.rig_switch(rig, **switch_kwargs, **guard)
            else:
                self.engine.rig_activate(working.document, tag=tag, if_load=state.load_id, **guard)
                reply = {"switched": "cold", "reason": "working preset"}
        except EngineError as exc:
            if exc.code != "warm_disabled":
                if exc.code == "edit_recovery_pending":
                    self.edit_feed.changed.set()
                self.log(f"rig.switch {rig} refused: {exc.code}: {exc.message}")
                return {"ok": False, "rig": rig[:-len(".json")], "code": exc.code, "message": exc.message}
            try:
                self.engine.rig_load(rig, tag=tag, **guard)
            except EngineError as exc:
                if exc.code == "edit_recovery_pending":
                    self.edit_feed.changed.set()
                self.log(f"rig.load {rig} refused: {exc.code}: {exc.message}")
                return {"ok": False, "rig": rig[:-len(".json")], "code": exc.code, "message": exc.message}
            self.log(f"loading {rig}: warming is off on this device, so there is no switch")
            reply = None
        return self.selected(rig, playing, reply)

    def selected(self, rig, playing, reply):
        if reply is not None:
            how = reply.get("switched") if isinstance(reply, dict) else None
            reason = reply.get("reason") if isinstance(reply, dict) else None
            # `warm` is the handover P6 exists for; `cold` is a load, and its reason says which
            # kind ("nothing is warm", "that rig is not the warm one"). Both are successes.
            self.log(f"switched to {rig} ({how or 'unknown'}"
                     + (f": {reason}" if reason else "") + ")")
        self._save_position()
        self.state_key = None
        # The rig a press reaches next has moved with the position, so the warm set follows now
        # rather than at the next poll. A warm switch swapped the two documents, so the engine
        # holds the rig this press left — said here, so it is not asked for again.
        holding = playing if reply is not None and reply.get("switched") == "warm" else None
        self.warm.tick(self.mapping, time.monotonic(), holding=holding)
        result = {"ok": True, "rig": rig[:-len(".json")], "how": "cold"}
        if isinstance(reply, dict):
            result["how"] = reply.get("switched") or "cold"
            if reply.get("reason"):
                result["reason"] = reply["reason"]
        return result

    # ------------------------------------------------------------------ engine
    def poll_engine(self, now, refresh=True):
        """One `engine.status`, and what follows from it. `refresh=False` is for the tests and
        for anything that wants to see the state a poll left without the sweep running on.

        The status poll is also where the engine's coming and going is noticed, and a cost
        verdict is the engine's word about a rig: with the engine gone there is no word, so the
        verdicts are dropped on the way down and asked for again on the way up. A new engine
        process may have loaded a different cost table, so nothing from before it is kept.
        """
        self.status_at = now
        try:
            # engine.status answers {"ok": true, "status": {...}} — the report is nested, unlike
            # rig.get, which puts `document` at the top level.
            self.status = self.engine.status().get("status") or {}
        except EngineError as exc:
            # In this order: `lost()` clears the fault the verdicts are gated on, so - it must
            # come before the log line that reads it.
            self.cost.lost()
            self.warm.lost()
            self.output_bypass.lose()
            self.bypass = False
            if not self.engine_down:
                self.log(f"engine status failed: {exc.code}: {exc.message}; "
                         f"the bank's verdicts are dropped until it answers again")
            self.engine_down = True
            self.publish_changes()
            return
        if self.engine_down:
            # It was down and it is not now: a new process may have loaded a different cost
            # table, so no verdict from before it is worth keeping (`RigCost`).
            self.cost.forget()
            self.warm.lost()
            self.log("engine recovered: the bank's verdicts are being asked for again")
        recovered = self.engine_down
        self.engine_down = False
        self.observe_output_bypass(self.status.get("output_bypass"), authoritative=True)
        self.observe_effect_hold(self.status.get("effect_hold"), authoritative=True)
        self.observe_tuner(self.status.get("tuner"), authoritative=True)
        self.follow_scan(recovered)
        name = self.status.get("rig_name") or ""
        if name and self.selection is None:
            previous_index = self.mapping.rig
            self.mapping.note_rig(name)
            if previous_index != self.mapping.rig:
                self.positions_at = now
        # Cost the bank through the engine (P5, D9). Not every second: `RigCost` says what
        # actually invalidates a verdict, and sweeps only the rigs that need asking.
        if refresh:
            self.relist_rigs(now)
            self.cost.tick(now)
            # And point the warm set at the rig a press reaches next (P5's warm half, D10). Here
            # rather than on its own timer, because the status read just above is what says what
            # the engine holds warm — a poll is when the service learns it, and the policy is
            # written so that asking about the same rig twice costs nothing.
            self.warm.tick(self.mapping, now, self.status)
        state = self.rig_state
        source = resume_mod.PlaybackSource(state.name, state.load_id, state.seq,
                                          tuple((*key, why) for key, why in sorted(state.overlay.items())),
                                          classified=(state.recovery != "unverified"
                                                      and running_mod.UNVERIFIED not in state.overlay.values()))
        self.resume.tick(int(now * 1000), source)
        if self.hub is not None:
            try:
                # The answer this connection was authenticated with, so no round trip.
                hello = self.engine.hello() or {}
                self.engine_protocol = hello.get("protocol")
                features = hello.get("features", [])
                self.timed_selection = "live_selection" in features
                self.timed_history = "live_history" in features and self.cfg.autosave
                self.timed_effect_toggle = "live_effect_toggle" in features
            except EngineError:
                pass
        self.publish_changes()

    def relist_rigs(self, now, names=None):
        """Notice a rig that has appeared or gone, at most once every `COST_POLL_S`.

        `rigs_root` is a directory the operator and (from v3) the upload API write to, and the
        engine's rescan is not something the service is told about. A listing is cheap and the
        service's own rule is that nothing watches the directories and nothing scans on a timer
        (docs/pedal-service.md, "Storage") — so this is not a watch and not a timer: it is the
        same listing the service already does at startup, repeated slowly, and `note_rigs` does
        nothing at all unless the set of names has changed. A rig whose *contents* changed keeps
        its verdict until `forget()` or the verdict's own age says otherwise.
        """
        if now - self.bank_at < COST_POLL_S:
            return
        self.bank_at = now
        before = list(self.cost.rigs)
        self.cost.note_rigs(self._rig_names() if names is None else names, now)
        if self.cost.rigs != before:
            self.log(f"the library changed: {len(before)} rigs, now {len(self.cost.rigs)}")

    def maybe_send_state(self, now):
        if not self.session.session_up:
            return
        name = self.status.get("rig_name") or self.mapping.current_name() or ""
        bank = self.mapping.current_bank()
        key = (flags_from(self.status, self.engine_down), self.mapping.index_of(name),
               self.mapping.bank, len(bank), name)
        if key == self.state_key and now - self.state_at < STATE_S:
            return
        self.session.send_state(flags=key[0], rig_index=key[1], bank=key[2],
                                bank_size=key[3], name=name)
        self.state_key, self.state_at = key, now

    # ------------------------------------------------------------------ http
    def link_status(self, now):
        """What the link is doing, with the timestamps a rate needs.

        A counter without a clock is not a rate: `frames_ok: 27,523` cannot say whether the link
        is alive, and `24 a second` can. `last_rx_s_ago` is the useful form for a human and for
        pedal-diag, which turns it into "nothing has arrived for 40 seconds" when it should.
        """
        def age(at):
            return None if at is None else round(now - at, 3)

        return {
            "device": self.cfg.uart_device, "baud": self.cfg.uart_baud,
            "protocol": "%d.%d" % (protocol.VERSION_MAJOR, protocol.VERSION_MINOR),
            "open": self.link.open, "session": self.session.session_up,
            "frames_ok": self.session.frames_ok,
            "frames_bad": self.session.frames_bad,
            "bytes_in": self.link.bytes_in, "bytes_out": self.link.bytes_out,
            "drops": self.link.drops,
            "last_rx_s_ago": age(self.link.last_rx_at),
            "last_tx_s_ago": age(self.link.last_tx_at),
            "open_s": age(self.link.opened_at),
            "pico": self.pico,
        }

    def handle_status(self, request):
        bank = self.mapping.current_bank()
        status = self.status if isinstance(self.status, dict) else {}
        body = {
            "service": {"version": VERSION, "uptime_s": round(time.monotonic() - self.started, 1),
                        "pid": os.getpid()},
            "engine": {
                "reachable": not self.engine_down,
                "state": status.get("state"), "health": status.get("health"),
                "device": status.get("device"), "rig": status.get("rig"),
                "rig_name": status.get("rig_name"), "rig_source": status.get("rig_source"),
                "generation": status.get("generation"),
                "audible_generation": status.get("audible_generation"),
                "params_applied": status.get("params_applied"),
                "params_stale": status.get("params_stale"),
                "xruns": status.get("xruns"), "guard_trips": status.get("guard_trips"),
                "issues": status.get("issues", []),
                # The engine's own warm-set object (P5's warm half), passed through as it
                # stands: it is the authority for what is warm, its `set` is per document, and a
                # summary here would be a second thing to keep true. Absent on a device with no
                # warm cores, which is how the engine says warming is off.
                "warm": status.get("warm"),
                # What the service decided to do about it (2026-10-09): the engine's object above
                # says what *is* warm, this says what the policy wanted and why it is not there --
                # `refused` with a reason is how "the rig playing is too heavy to keep a neighbour"
                # reaches a panel instead of looking like nothing happened.
                "warm_decision": self.warm.report(now=time.monotonic()),
                # P4's worklist (2026-10-09): the units the engine is charging `unknown` because this
                # device's table has no measured row for them, aggregated by row. The engine already
                # says so per node (`issues`, code `cost_unknown`); what a panel and a measurement
                # want is the list, deduplicated, with one reference to feed the bench. P4 is what
                # acts on it -- measure the row on an inactive core and merge the fragment -- and this
                # is the half the service owns: knowing, and saying.
                "needs_measuring": _needs_measuring(status.get("issues", [])),
                # P8 (2026-10-09): the rig playing is Lite *on purpose* -- it was published that way
                # so it could start now, with the Full being compiled behind it -- rather than because
                # the budget made it. D6 requires that to be visible, and a panel reads this rather
                # than the engine's cost object: "coming up to full", not "trimmed to fit".
                "lite_pending": bool((status.get("cost") or {}).get("lite_first")),
            },
            "link": self.link_status(time.monotonic()),
            "bank": {"banks": self.mapping.banks, "bank": self.mapping.bank,
                     "position": self.mapping.rig, "current": self.mapping.current_name(),
                     "size": len(bank),
                     # The bank's verdicts, as name -> {"verdict", "cost", "headroom",
                     # "trimmed", "over"}, or null for a rig the engine has not answered for.
                     # `verdict_max_age_s` is how long one of those verdicts is trusted before
                     # it is asked for again, so a reader can tell "no verdict" from "stale".
                     # A map beside `banks` rather than a field inside its entries: `banks` is
                     # the list the Pico's STATE and the mapping already speak, and a panel or
                     # a client wants the verdicts for the whole library, including a rig the
                     # current bank window does not show. The engine's `nodes` array is
                     # deliberately not here — it is tens of entries per rig, and this route is
                     # polled (see `_verdict`).
                     "verdicts": self.cost.status(),
                     "verdict_max_age_s": COST_POLL_S},
            "bypass": self.bypass,
            "output_bypass": self.output_bypass.public(),
            "tuner": self.tuner,
            "http": self.http.stats(),
            "library": self.files.counts(),
            "loop_passes": self.loop_passes,
        }
        return 200, body

    # ------------------------------------------------------------------ an event, from anywhere
    def handle_event(self, request):
        """`POST /event`: one event in the link's own shape, answered by the mapping.

        The body is `{"kind": N, "a": A, "b": B}` — the fields the UART reader puts in an event,
        with `kind` as the number the protocol numbers it (`docs/uart-protocol.md`). It goes
        straight to `on_event`, where the same mapping tables decide the action. Mapped parameter
        samples from UART get physical takeover priority.

        The call to the engine happens on the loop (`on_loop`), and the reply carries what happened.
        A `Pedal-Client` header names who asked, in the `action` event views are told.

        In compatibility mode the bench and older clients can send the same rig-step shape as a
        footswitch (D2). The route requires authentication and a valid event body.
        """
        if self.cfg.require_guarded_http:
            return 409, {"code": "unsupported", "error": "The legacy event API is disabled. Use guarded control."}
        try:
            event = json.loads(request.body or b"{}")
        except (ValueError, AttributeError):
            return 400, {"error": "the body is {\"kind\": N, \"a\": A, \"b\": B}"}
        if not isinstance(event, dict) or not isinstance(event.get("kind"), int):
            return 400, {"error": "the body is {\"kind\": N, \"a\": A, \"b\": B}"}
        client = request.headers.get("pedal-client")
        try:
            result = self.on_loop(lambda: self.on_event(event, client=client, via="http"))
        except LoopUnavailable as exc:
            return exc.response()
        return 200, {"ok": True, "kind": event["kind"], "result": result}

    def handle_shoot_slate(self, request):
        """`POST /shoot/slate`: flash the Pico Sync LED and mark namchaind's trace together."""
        try:
            body = json.loads(request.body or b"{}")
        except (ValueError, AttributeError):
            return 400, {"error": "the body must be a JSON object"}
        if not isinstance(body, dict):
            return 400, {"error": "the body must be a JSON object"}
        label = body.get("label", "slate")
        if not isinstance(label, str) or not label.strip():
            return 400, {"error": "'label' must be a non-empty string"}
        duration_ms = body.get("duration_ms", 20)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or not (1 <= duration_ms <= 255):
            return 400, {"error": "'duration_ms' must be an integer in 1..255"}

        def fire():
            t_ns = monotonic_raw_ns()
            pico_sent = self.session.send_slate_pulse(duration_ms)
            try:
                mark = self.engine.record_mark(label, trigger_ns=t_ns)
            except EngineError as exc:
                mark = {"ok": False, "code": exc.code, "message": exc.message}
            return t_ns, pico_sent, mark

        try:
            t_ns, pico_sent, mark = self.on_loop(fire)
        except LoopUnavailable as exc:
            return exc.response()
        return 200, {"ok": True, "label": label, "t_ns": t_ns, "duration_ms": duration_ms,
                     "pico_sent": pico_sent, "mark": mark}

    # ------------------------------------------------------------------ playback route and tuner
    def handle_bypass(self, request):
        try:
            if request.method == "GET":
                return 200, self.on_loop(self.output_bypass.offer)
            payload = json.loads(request.body or b"{}")
            on, permit = payload.get("on"), payload.get("permit")
            if not isinstance(on, bool) or not isinstance(permit, str):
                return 400, {"error": "expected a boolean 'on' and a bypass permit"}

            def write():
                scope = self.output_bypass.claim(permit)
                if scope is None:
                    return 409, {"ok": False, "code": "expired"}
                result = self.set_output_bypass(on, **scope)
                cause = {"source": "app", "kind": "bypass_set", "label": "bypass"}
                client = request.headers.get("pedal-client")
                if client:
                    cause["client"] = client
                self.publish("action", {"cause": cause, "action": {"action": "bypass", "on": on}, "result": result})
                return (202 if result["ok"] else 409), result

            return self.on_loop(write, wait=OFFER_NS / 1e9)
        except (ValueError, AttributeError):
            return 400, {"error": "expected a boolean 'on' and a bypass permit"}
        except EngineError as exc:
            return 503, {"error": exc.message, "code": exc.code}
        except LoopUnavailable as exc:
            return exc.response()

    def handle_tuner(self, request):
        """`GET /tuner` and `PUT /tuner`: the shared tuner view.

        The view that mounts the tuner node is a client, not the service; this is the service's
        half of the state, so every view agrees. `PUT {"on": bool}` is what
        rigpa sends when the tuner view opens or closes, and what a bench test can send. The
        tuner event goes to every view, including the client that asked; a client that is
        already where it asked to be ignores it.
        """
        if request.method != "PUT":
            if self.tuner_state is not None:
                return 200, {**self.tuner_state, "stale": self.engine_down}
            return 200, {"on": self.tuner}
        if self.cfg.require_guarded_http or self.tuner_state is not None:
            return 409, {"code": "unsupported", "error": "The pedal tuner requires a guarded engine request."}
        try:
            on = json.loads(request.body or b"{}").get("on")
        except (ValueError, AttributeError):
            return 400, {"error": "the body is {\"on\": true|false}"}
        if not isinstance(on, bool):
            return 400, {"error": "the body is {\"on\": true|false}"}
        client = request.headers.get("pedal-client")
        cause = {"source": "http", "kind": "tuner", "a": 1 if on else 0, "b": 0, "label": "tuner"}
        if client:
            cause["client"] = client
        try:
            self.on_loop(lambda: self.set_tuner(on, cause=cause))
        except LoopUnavailable as exc:
            return exc.response()
        return 200, {"on": self.tuner}

    # ------------------------------------------------------------------ who this is, and what changed
    def handle_pedal(self, request):
        if request.method == "PUT":
            try:
                name = json.loads(request.body or b"{}").get("name")
            except (ValueError, AttributeError):
                return 400, {"error": "the body is {\"name\": \"<new name>\"}"}
            try:
                self.identity.rename(name)
            except identity_mod.IdentityError as exc:
                return 400, {"error": str(exc)}
            except OSError as exc:
                return 500, {"error": f"could not save the name: {exc.strerror}"}
            self.log(f"this pedal is now called '{self.identity.name}'")
            self.publish("pedal", self.pedal_public())
        return 200, {**self.pedal_public(), "service": VERSION,
                     "engine": {"port": self.cfg.engine_port, "protocol": self.engine_protocol},
                     "http": {"port": self.http.port}}

    def handle_events(self, request):
        return 200, Stream(sse.stream(self.hub, request.headers.get("last-event-id"), self.hello))

    # ------------------------------------------------------------------ keeping the rig
    def stored_document(self, name):
        """A library rig's document, or None. `Running` asks, and it never raises."""
        try:
            return self.library.get(name)
        except library_mod.LibraryError:
            return None

    def follow_engine(self, now):
        """What the follower has brought. On the loop."""
        while True:
            try:
                kind, value = self.follower.queue.get_nowait()
            except queue.Empty:
                break
            if kind == "frame":
                if value.get("event") == "engine.state":
                    self.observe_output_bypass(value.get("output_bypass"))
                    self.observe_effect_hold(value.get("effect_hold"))
                    self.observe_tuner(value.get("tuner"))
                    continue
                if value.get("event") == "engine.tuner":
                    self.observe_tuner(value.get("tuner"))
                    continue
                if "edit_position" in value or (
                        value.get("event") == "rig.params" and any("edit_position" in param
                                                                  for param in value.get("values") or ())):
                    self.edit_feed.changed.set()
                # A rig going means its last edit has to be saved now, while it can still be named.
                if value.get("event") == "rig.replaced" and (value.get("why") in running_mod.LOADS
                                                              or value.get("name") != self.rig_state.name):
                    self.save_now()
                self.note_change(self.rig_state.on_frame(value), now)
            else:
                self.catch_up(now)
        self.publish_changes()

    def catch_up(self, now):
        """On connecting, or after events were missed: the engine's document, to compare."""
        try:
            reply = self.engine.rig_get()
        except EngineError as exc:
            self.log(f"could not read the engine's rig: {exc.code}: {exc.message}")
            return
        if reply.get("edit_feed"):
            self.edit_feed.start()
        document = reply.get("document")
        if not isinstance(document, dict):
            return
        name = document.get("name")
        if not self.followed:
            self.followed = True
            self.note_change(self.first_look(document, name, reply.get("seq"), reply.get("load_id"),
                                             reply.get("rig")), now)
        else:
            self.save_now()
            self.note_change(self.rig_state.catch_up(document, name, reply.get("seq"), reply.get("load_id")), now)
        if type(position := (reply.get("edit_feed") or {}).get("load_position")) is int:
            self.rig_state.retained_seen = max(self.rig_state.retained_seen, position)

    def first_look(self, document, name, seq, load_id=None, path=None):
        last, record, mode = self.resume.read()
        boot_projection = isinstance(path, str) and os.path.basename(path) == "last.json"
        same_revision = (record is not None and load_id is not None
                         and (record.get("load_id"), record.get("seq")) == (load_id, seq))
        trusted = record if mode in ("checkpoint", "legacy") and (boot_projection or same_revision) else None
        if not boot_projection and not same_revision:
            mode = None
        change = self.rig_state.start(document, name, seq, self.stored_document(name) if name else None,
                                      last, trusted, load_id=load_id, mode=mode)
        self.log(f"following '{name}' from seq {seq}: recovery {self.rig_state.recovery}")
        return change

    def note_change(self, change, now):
        name = self.rig_state.name if self.rig_state.in_library else None
        if name is not None and (change.kind == "load" or self.history.rig != name):
            self.preset_version = self.library.version(name)
        if change.kind == "load":
            self.history.close()
        if self.history.rig != name:
            pending, _ = self.preset_writer.pending(name)
            self.history.use(name, pending.history if pending is not None else None)
            self.publish_history()
        if change.kind == "edit":
            self.fence_legacy_edit()
            self.history.note(change.before, copy.deepcopy(self.rig_state.stored), change.keys,
                              change.client, change.gesture)
            self.save_due = now + AUTOSAVE_AFTER_S
            self.publish_history()

    def fence_legacy_edit(self):
        """An older retained record cannot overwrite an edit already made by another path."""
        state = self.rig_state
        if self.edit_feed.thread is not None and state.load_id:
            self.history.legacy_sequence = [state.load_id.partition(":")[0], state.seq]

    def follow_retained_edits(self, *, publish_state=True):
        if self.edit_page is not None:
            return
        try:
            self.edit_page = page = self.edit_feed.pages.get_nowait()
        except queue.Empty:
            return
        work = {}
        history_result = None
        pending = self.history_pending
        state = self.rig_state
        for record in page.records:
            identity, basis = edit_mod.preset_scope(record)
            base = page.bases.get(identity)
            if not self.cfg.autosave:
                self.classify_retained(record, "preset autosave is disabled")
                continue
            if base is None:
                self.classify_retained(record, "the preset identity is missing, deleted, or ambiguous")
                continue
            name, version, baseline, document, snapshot = base
            if self.library.version(name) != version:
                self.retry_edit_page()
                return
            if edit_mod.covers(snapshot.get("edit_position"), page.run, identity, record["position"]):
                continue  # already durable, even when an earlier acknowledgement was lost
            if identity not in work:
                active = (state.in_library and state.name == name and state.stored is not None
                          and self.preset_version == version and self.history.rig == name)
                history = history_mod.History(self.history.root, log=self.log)
                if active:
                    document, snapshot = state.stored, self.history.snapshot()
                    baseline = None
                else:
                    pending, _ = self.preset_writer.pending(name)
                    if pending is not None:
                        document, snapshot = pending.document, pending.history
                        baseline = pending.baseline
                history.use(name, snapshot)
                document = running_mod._document_form(document)
                work[identity] = edit_mod.WorkingPreset(name, version, document, history, active, set(),
                                                       running_mod.edit_basis(document), baseline)
            result = work[identity].apply(page.run, record, identity, basis)
            if result is not None:
                self.classify_retained(record, result)
            if (pending is not None and (page.run, record["connection"], record["request"]) ==
                    (pending.identity["engine_run_id"], pending.identity["connection"], pending.identity["request"])):
                history_result = (record, identity, result)

        for identity, revision in work.items():
            if revision.load_id is None:
                continue
            snapshot = revision.history.snapshot()
            if revision.active:
                state.take_retained_preset(revision.document, revision.keys, revision.structural)
                self.history = revision.history
                self.save_due = None
                self.publish_history()
            self.edit_waiting[identity] = snapshot["edit_position"]["position"]
            self.preset_writer.submit(PresetRevision(revision.name, revision.version, revision.load_id,
                                                    revision.seq, revision.document, snapshot, identity,
                                                    baseline=revision.baseline))
        self.finish_edit_page()
        if history_result is not None:
            record, identity, error = history_result
            if error is not None:
                self.finish_history_step(504, {"code": "history_recovery_required", "error": error})
            else:
                revision = work[identity]
                self.finish_history_step(200, {"status": "applied", "rig": revision.name, "seq": record["seq"],
                                               "load_id": record["load_id"], "persistence": "pending",
                                               **revision.history.counts()})
        if publish_state:
            self.publish_changes()

    def classify_retained(self, record, reason):
        self.edit_unresolved.append({"position": record["position"], "rig": record.get("rig"),
                                     "load_id": record.get("load_id"), "request": record["request"],
                                     "connection": record["connection"], "reason": reason})

    def retry_edit_page(self):
        self.edit_feed.finish(self.edit_page, None)
        self.edit_page, self.edit_waiting, self.edit_unresolved = None, {}, []

    def finish_edit_page(self):
        if self.edit_page is None or self.edit_waiting:
            return
        state = self.rig_state
        for record in self.edit_page.records:
            if record["load_id"] == state.load_id:
                state.retained_covered = max(state.retained_covered, record["position"])
        for row in self.edit_unresolved:
            if row["rig"] == state.name:
                state.recovery = "unverified"
            self.publish("edit_recovery", row)
        self.edit_feed.finish(self.edit_page, self.edit_unresolved)
        self.edit_page, self.edit_unresolved = None, []

    def save_now(self):
        """Hand the latest working revision and matching history to the storage worker."""
        dirty = self.save_due is not None
        self.save_due = None
        state = self.rig_state
        if not dirty or not self.cfg.autosave or not state.savable():
            return
        position = self.history.edit_position
        self.preset_writer.submit(PresetRevision(state.name, self.preset_version, state.load_id, state.seq,
                                                copy.deepcopy(state.stored), self.history.snapshot(),
                                                position.get("preset_id") if position else None))

    def publish_preset_writes(self):
        while True:
            try:
                kind, revision, error = self.preset_writer.results.get_nowait()
            except queue.Empty:
                return
            through = self.edit_waiting.get(revision.preset_id)
            if through is not None and self.edit_page is not None:
                if kind == "stale" or revision.version != self.library.version(revision.name):
                    self.retry_edit_page()
                elif kind == "saved" and edit_mod.covers(revision.history.get("edit_position"),
                                                         self.edit_page.run, revision.preset_id, through):
                    del self.edit_waiting[revision.preset_id]
                    self.finish_edit_page()
            if kind == "stale":
                continue
            if revision.version != self.library.version(revision.name):
                continue
            payload = revision.event()
            if kind == "saved":
                self.cost.invalidate(revision.name)
                self.log(f"saved rig '{revision.name}'")
            else:
                self.log(f"could not save '{revision.name}': {error}; will retry while running")
                payload["error"] = "preset and undo history could not be committed"
            self.publish(kind, payload)

    def start_effect_toggle(self, action, cause, deadline_ns):
        if self.effect_toggle_pending is not None:
            self.poll_effect_toggle(time.monotonic())
        if self.effect_toggle_pending is not None:
            return {"ok": False, "code": "busy", "reason": "the previous effect switch is awaiting confirmation"}
        element = action["element"]
        state = self.rig_state
        if state.load_id is None or type(state.seq) is not int:
            return {"ok": False, "code": "stale_load", "reason": "the playing load is unknown"}
        remaining = (deadline_ns - monotonic_raw_ns()) / 1e9
        if remaining <= 0:
            return {"ok": False, "code": "expired", "reason": "the physical switch report is too old"}
        try:
            identity = self.engine.start_effect_toggle(element, load=state.load_id, seq=state.seq,
                                                       deadline_ns=deadline_ns, remaining=remaining)
        except EngineError as exc:
            return {"ok": False, "code": exc.code, "reason": exc.message}
        now = time.monotonic()
        self.effect_toggle_pending = PendingEffectToggle(identity, cause, action, now,
                                                         now + remaining + SELECTION_OUTCOME_GRACE_S)
        return {"ok": True, "status": "queued", "element": element}

    def poll_effect_toggle(self, now):
        pending = self.effect_toggle_pending
        if pending is None or now < pending.poll_at:
            return
        pending.poll_at = min(pending.forget_at, now + SELECTION_POLL_S)
        try:
            result = self.engine.live_outcome(pending.identity)
        except EngineError as exc:
            if exc.code != "stale_run" and now < pending.forget_at:
                return
            result = {"status": "outcome_unknown", "message": "could not confirm the effect switch"}
        if result["status"] == "queued":
            if now < pending.forget_at:
                return
            result = {"status": "outcome_unknown", "message": "could not confirm the effect switch"}
        self.effect_toggle_pending = None
        self.publish("action", {"cause": pending.cause, "action": pending.action,
                                "result": {**result, "ok": result["status"] == "applied"}})

    # Compatibility for an older engine or the legacy HTTP injection route.
    def toggle_block(self, element):
        state = self.rig_state
        if state.document is None:
            return {"ok": False, "reason": "the engine's rig isn't known yet"}
        by_chain = {}
        for (chain, node), value in running_mod.nodes_of(state.document).items():
            if value.get("element") == element:
                by_chain.setdefault(chain, []).append(value)
        if not by_chain:
            self.log(f"map names block '{element}', which this rig doesn't have")
            return {"ok": False, "reason": f"this rig has no block '{element}'"}
        on = not all(node.get("bypass") for nodes in by_chain.values() for node in nodes)
        try:
            for chain, nodes in by_chain.items():
                self.engine.rig_patch([{"op": "bypass", "node": node["id"], "bypass": on} for node in nodes],
                                      chain=chain or None, tag="perf:block", if_load=state.load_id)
        except EngineError as exc:
            self.log(f"could not toggle block '{element}': {exc.code}: {exc.message}")
            return {"ok": False, "reason": exc.message}
        return {"ok": True, "element": element, "bypass": on}

    def drive_param(self, action, from_uart=False):
        """Coalesce pending CC values for their target and load."""
        state = self.rig_state
        node_id = f"{action.get('element')}-{action.get('slot')}"
        nodes = running_mod.nodes_of(state.document) if state.document else {}
        where = next((w for w in nodes if w[1] == node_id), None)
        if where is None:
            return {"ok": False, "reason": f"this rig has no node '{node_id}'"}
        schema = self.catalogue.param(nodes[where].get("type"), action.get("param"))
        if schema is None or not schema.get("rampable"):
            self.log(f"map drives {node_id}.{action.get('param')}, which can't be ramped")
            return {"ok": False, "reason": f"'{action.get('param')}' can't be ramped"}
        low, high = schema.get("min"), schema.get("max")
        if low is None or high is None:
            return {"ok": False, "reason": f"'{action.get('param')}' has no range"}
        amount = max(0, min(127, int(action["value"]))) / 127
        value = low * (high / low) ** amount if schema.get("scale") == "log" and low > 0 else low + (high - low) * amount
        key = (state.load_id, where[0], where[1], action["param"])
        if from_uart or not self.params_pending.get(key, (None, False))[1]:
            self.params_pending[key] = (value, from_uart)
        return {"ok": True}

    def send_params(self, now):
        if not self.params_pending:
            return
        send_http = now - self.params_sent_at >= PARAM_INTERVAL_S
        by_chain = {}
        load_id = self.rig_state.load_id
        for key, (value, from_uart) in list(self.params_pending.items()):
            target_load, chain, node, param = key
            if target_load != load_id:
                del self.params_pending[key]
                continue
            if from_uart or send_http:
                del self.params_pending[key]
                by_chain.setdefault((from_uart, chain), []).append(
                    {"op": "set_param", "node": node, "param": param, "value": value})
        if any(not from_uart for from_uart, _ in by_chain):
            self.params_sent_at = now
        for (from_uart, chain), ops in sorted(by_chain.items(), key=lambda item: not item[0][0]):
            try:
                if from_uart:
                    self.engine.physical_params(ops, chain=chain or None, if_load=load_id)
                else:
                    self.engine.rig_patch(ops, chain=chain or None, tag="perf:param", if_load=load_id)
            except EngineError as exc:
                self.log(f"could not drive a parameter: {exc.code}: {exc.message}")

    # ------------------------------------------------------------------ the rig's routes
    def running_public(self):
        state = self.rig_state
        pending, error = self.preset_writer.pending(state.name)
        return dict({"rig": state.name, "in_library": state.in_library, "modified": state.modified,
                     "performance": state.performance(), "seq": state.seq, "load_id": state.load_id,
                     "effect_hold": self.effect_hold_now(state.load_id),
                     "recovery": state.recovery,
                     "selection_pending": self.selection is not None,
                     "save_pending": self.cfg.autosave and (self.save_due is not None or pending is not None
                                                            or state.retained_seen > state.retained_covered),
                     "save_failed": error is not None},
                    **self.history_feedback())

    def history_head(self):
        return f"{self.history_epoch}:{self.preset_version}:{self.history.revision}"

    def history_feedback(self):
        state = self.rig_state
        return {"rig": state.name, "load_id": state.load_id, "seq": state.seq,
                "history_head": self.history_head(), "history_pending": self.history_pending is not None,
                **self.history.counts()}

    def publish_history(self):
        self.publish("history", self.history_feedback())

    def handle_running(self, request):
        if request.method == "GET":
            return 200, self.on_loop(self.running_public)
        try:
            body = json.loads(request.body or b"{}")
            rig = body.get("rig")
        except (ValueError, AttributeError):
            return 400, {"error": 'the body is {"rig": "<name>"}'}
        client = request.headers.get("pedal-client")
        try:
            if "permit" in body:
                permit, load, intent = body.get("permit"), body.get("if_load"), body.get("intent")
                if not all(isinstance(value, str) and 0 < len(value) <= 128 for value in (rig, permit, load, intent)):
                    return 400, {"error": "expected a rig name, permit, if_load and intent"}
                result = concurrent.futures.Future()
                status, reply = self.on_loop(lambda: self.play_timed(rig, client, permit, load, intent, result),
                                             wait=SELECTION_WINDOW_NS / 1e9)
                if status != 202:
                    return status, reply
                try:
                    reply = result.result(timeout=SELECTION_WINDOW_NS / 1e9 + SELECTION_OUTCOME_GRACE_S + 0.05)
                except concurrent.futures.TimeoutError:
                    return 504, {"code": "outcome_unknown", "error": "could not confirm the selection"}
                if reply.get("ok"):
                    return 200, reply
                return 409, {**reply, "error": reply["message"]}
            if self.cfg.require_guarded_http:
                return 409, {"code": "unsupported", "error": "Selection requires a current permit and load."}
            return self.on_loop(lambda: self.play(rig, client))
        except LoopUnavailable as exc:
            return exc.response()

    def play_timed(self, rig, client, token, load, intent, result):
        offer, refused = self.claim_selection_offer(token, load, intent)
        if refused:
            return 409, {**refused, "error": refused["message"]}
        if self.selection is not None:
            return 409, {"code": "selection_pending", "error": "awaiting the preceding selection"}
        if rig not in self.library.names():
            return 404, {"error": f"no rig named '{rig}'"}
        reply = self.select_named(rig, client, offer.deadline_ns, result)
        if not reply.get("ok"):
            return 409, {**reply, "error": reply["message"]}
        return 202, reply

    def claim_selection_offer(self, token, load, intent):
        offer = self.selection_offers.get(token)
        if not self.timed_selection or offer is None or monotonic_raw_ns() >= offer.deadline_ns:
            return None, {"code": "expired", "message": "the selection permit has expired"}
        if load != offer.context[0] or offer.context != self.selection_context() or not self.library_changes.empty():
            return None, {"code": "stale_selection", "message": "the preset selection context changed"}
        if intent in offer.requests:
            return None, {"code": "duplicate_intent", "message": "the selection request was already received"}
        if len(offer.requests) >= 16:
            return None, {"code": "selection_busy", "message": "too many requests for this selection permit"}
        offer.requests.add(intent)
        return offer, None

    def select_named(self, rig, client, deadline, result, *, tag="load:app"):
        candidate = copy.copy(self.mapping)
        action = candidate._by_name(rig)
        if action is None:
            return {"ok": False, "code": "preset_unusable", "message": f"'{rig}' can't play"}
        position = candidate.bank, candidate.rig, candidate.direction
        cause = {"source": "app", "kind": "rig_select", "label": "app"}
        if client:
            cause["client"] = client
        return self.start_selection(action, position, cause, tag, deadline, result=result)

    def play(self, rig, client=None):
        """An app picking a rig: the footswitch's path, with the cause "app"."""
        if self.selection is not None:
            return 409, {"error": "awaiting the preceding selection", "code": "selection_pending"}
        if not isinstance(rig, str) or rig not in self.library.names():
            return 404, {"error": f"no rig named '{rig}'"}
        if not playable_verdict(self.cost.verdict(rig)):
            return 409, {"error": f"the engine says this rig is over what it can play"}
        selection_before = self.mapping.bank, self.mapping.rig
        action = self.mapping._by_name(rig)
        if action is None:
            return 409, {"error": f"'{rig}' can't play"}
        result = self.load_rig(rig, "load:app") or {"ok": True, "rig": rig}
        if not result.get("ok"):
            self.mapping.bank, self.mapping.rig = selection_before
        cause = {"source": "app", "kind": "rig_select", "label": "app"}
        if client:
            cause["client"] = client
        self.publish("action", {"cause": cause, "action": action, "result": result})
        self.poll_engine(time.monotonic(), refresh=False)
        self.publish_changes()
        if result.get("code") in ("edit_recovery_pending", "outcome_unknown"):
            return 409, {**result, "error": result["message"]}
        return (200 if result.get("ok") else 409), result

    def handle_undo(self, request):
        forwards = request.path == "/redo"
        try:
            body = json.loads(request.body or b"{}")
            if_load, if_seq = body.get("if_load"), body.get("if_seq")
        except (ValueError, AttributeError):
            return 400, {"error": "expected an object with optional if_load and if_seq"}
        if ((if_load is not None and not isinstance(if_load, str))
                or (if_seq is not None and (type(if_seq) is not int or if_seq < 0))):
            return 400, {"error": "expected a load ID string and a nonnegative sequence"}
        try:
            if "if_history" in body or "permit" in body:
                head, permit, intent = body.get("if_history"), body.get("permit"), body.get("intent")
                if (type(if_seq) is not int or not all(isinstance(value, str) and 0 < len(value) <= 128
                        for value in (if_load, head, permit, intent))):
                    return 400, {"error": "expected if_load, if_seq, if_history, permit and intent"}
                result = concurrent.futures.Future()
                status, reply = self.on_loop(
                    lambda: self.start_history(forwards, if_load, if_seq, head, permit, intent, result),
                    wait=SELECTION_WINDOW_NS / 1e9)
                if status != 202:
                    return status, reply
                try:
                    return result.result(timeout=1.1)
                except concurrent.futures.TimeoutError:
                    return 504, {"code": "outcome_unknown", "error": "could not confirm the history step"}
            if self.cfg.require_guarded_http:
                return 409, {"code": "unsupported", "error": "Undo and redo require a current history head and permit."}
            return self.on_loop(lambda: self.step_history(forwards, if_load, if_seq))
        except LoopUnavailable as exc:
            return exc.response()

    def start_history(self, forwards, load, seq, head, permit, intent, result):
        state = self.rig_state
        if not self.timed_history:
            return 409, {"code": "unavailable", "error": "timed history is unavailable"}
        if load != state.load_id:
            return 409, {"code": "stale_load", "error": "the target rig load is no longer current"}
        if head != self.history_head() or seq != state.seq:
            return 409, {"code": "stale_history", "error": "the history or playing revision changed"}
        if self.history_pending is not None or self.selection is not None:
            return 409, {"code": "busy", "error": "awaiting the pending live change"}
        if not state.in_library or state.stored is None or self.history.rig != state.name:
            return 409, {"code": "unavailable", "error": "the playing preset's history is unavailable"}
        if self.library_write is not None and state.name.casefold() in self.library_write.names:
            return 409, {"code": "library_busy", "error": "this preset is being changed"}
        if (self.edit_page is not None or state.retained_seen > state.retained_covered
                or state.recovery == "unverified"):
            return 409, {"code": "busy", "error": "the edit history is catching up"}
        offer, refused = self.claim_selection_offer(permit, load, intent)
        if refused:
            return 409, {"code": refused["code"], "error": refused["message"]}
        target = self.history.preview(state.stored, forwards)
        direction = "redo" if forwards else "undo"
        if target is None:
            return 409, {"code": "empty_history", "error": f"nothing to {direction}"}
        document = state.with_overlay(target)
        remaining = (offer.deadline_ns - monotonic_raw_ns()) / 1e9
        if remaining <= 0:
            return 409, {"code": "expired", "error": "the history permit has expired"}
        try:
            identity = self.engine.start_history(document, load=load, seq=seq, deadline_ns=offer.deadline_ns,
                                                 remaining=remaining, head=self.history.revision, direction=direction)
        except EngineError as exc:
            return 409, {"code": exc.code, "error": exc.message}
        now = time.monotonic()
        self.history_pending = PendingHistory(identity, state.name, result, now, now + remaining + 0.7)
        self.publish_history()
        return 202, {"status": "queued"}

    def poll_history_step(self, now):
        pending = self.history_pending
        if pending is None or now < pending.poll_at:
            return
        if now >= pending.forget_at:
            self.finish_history_step(504, {"code": "outcome_unknown", "error": "could not confirm the history step"})
            return
        if pending.adopted:
            pending.poll_at = pending.forget_at
            return
        pending.poll_at = time.monotonic() + SELECTION_POLL_S
        try:
            reply = self.engine.live_outcome(pending.identity)
        except EngineError as exc:
            if exc.code == "stale_run":
                self.finish_history_step(504, {"code": "outcome_unknown", "error": exc.message})
            return
        outcome = reply["status"]
        if outcome == "applied":
            pending.adopted = True
            self.edit_feed.changed.set()
        elif outcome != "queued":
            self.finish_history_step(409, {"code": outcome, "error": reply.get("message", outcome)})

    def finish_history_step(self, status, reply):
        pending, self.history_pending = self.history_pending, None
        self.publish_history()
        pending.result.set_result((status, reply))

    def step_history(self, forwards, if_load=None, if_seq=None):
        state = self.rig_state
        if self.history_pending is not None:
            return 409, {"code": "busy", "error": "awaiting the pending history step"}
        if if_load is not None and if_load != state.load_id:
            return 409, {"error": "the target rig load is no longer current", "code": "stale_load"}
        if if_seq is not None and if_seq != state.seq:
            return 409, {"error": "the target revision is no longer current", "code": "conflict"}
        if state.retained_seen > state.retained_covered:
            position = self.history.edit_position or {}
            if not edit_mod.covers(position, state.load_id.partition(":")[0],
                                   position.get("preset_id"), state.retained_seen):
                return 409, {"error": "the edit history is catching up", "code": "busy"}
        if not state.in_library or state.document is None:
            return 409, {"error": "the running rig isn't in the library"}
        self.history.use(state.name)
        target = self.history.redo(state.stored) if forwards else self.history.undo(state.stored)
        if target is None:
            return 409, {"error": f"nothing to {'redo' if forwards else 'undo'}"}
        document = state.with_overlay(target)
        try:
            reply = self.engine.rig_apply(document, tag="redo" if forwards else "undo",
                                          if_seq=state.seq, if_load=state.load_id)
        except EngineError as exc:
            status = 409 if exc.code in ("conflict", "stale_load", "busy") else 500
            return status, {"error": exc.message, "code": exc.code}
        (self.history.redone if forwards else self.history.undone)()
        state.document = document
        state.take_retained_preset(target, set(), structural=True)
        if isinstance(reply.get("seq"), int):
            state.seq = reply["seq"]
        self.fence_legacy_edit()
        self.save_due = time.monotonic()
        self.save_now()
        self.publish_history()
        self.publish_changes()
        return 200, dict({"rig": state.name, "seq": state.seq, "load_id": state.load_id}, **self.history.counts())

    def handle_history(self, request):
        return 200, self.on_loop(lambda: {**self.history_feedback(), **self.history.listing()})

    def handle_bank(self, request):
        if request.method == "GET":
            return 200, self.on_loop(self.bank_public)
        try:
            body = json.loads(request.body or b"{}")
            banks, revision = body.get("banks"), body.get("if_bank_revision")
        except (ValueError, AttributeError):
            return 400, {"error": 'the body is {"banks": [[...], ...]}'}
        if revision is not None and not isinstance(revision, str):
            return 400, {"error": "if_bank_revision must be a string"}
        if revision is None and self.cfg.require_guarded_http:
            return 409, {"code": "unsupported", "error": "Changing banks requires the current bank revision."}
        try:
            return self.on_loop(lambda: self.set_banks(banks, revision))
        except LoopUnavailable as exc:
            return exc.response()

    def bank_public(self):
        return {**self.mapping.position_state(), "revision": self.bank_revision}

    def set_banks(self, banks, revision=None):
        if self.library_write is not None:
            return 409, {"error": "the library is being changed", "code": "library_busy"}
        if revision is not None and revision != self.bank_revision:
            return 409, {"error": "the banks have changed", "code": "stale_bank"}
        names = self.library.names()
        if not isinstance(banks, list) or not banks:
            return 400, {"error": "there has to be a bank"}
        for bank in banks:
            if not isinstance(bank, list) or not bank:
                return 400, {"error": "no bank may be empty"}
            if len(bank) > MAX_BANK_RIGS:
                return 400, {"error": f"a bank holds at most {MAX_BANK_RIGS} rigs"}
            for rig in bank:
                if rig not in names:
                    return 400, {"error": f"no rig named '{rig}'"}
        if banks == self.mapping.banks and not self.bank_sync_unknown:
            return 200, self.bank_public()
        if not self.settle_selection(time.monotonic(), cancel=True):
            return 409, {"error": "awaiting the selection outcome before reordering", "code": "selection_pending"}
        try:
            self.write_banks(banks)
        except OSError:
            if self.bank_sync_unknown and banks == self.mapping.banks:
                return 500, {**self.bank_public(), "error": "the bank order changed but durability is unknown",
                             "code": "bank_storage_unknown"}
            return 500, {"error": "could not commit the bank order", "code": "bank_storage_failed"}
        return 200, self.bank_public()

    def write_banks(self, banks):
        """New banks, with the position following the rig that's playing."""
        current = self.status.get("rig_name") or self.mapping.current_name()
        start_bank = next((i for i, bank in enumerate(banks) if current in bank), 0)
        document = {"bank": start_bank, "rig": banks[start_bank].index(current) if current in banks[start_bank] else -1,
                    "banks": banks}
        path = os.path.join(self.cfg.state_root, "bank.json")
        try:
            resume_mod.write_atomic_plain(path, json.dumps(document, indent=2) + "\n")
        except OSError as exc:
            self.log(f"could not save the banks: {exc}")
            # The file may already have been replaced before its directory sync failed.
            if mapping_mod.load_json(path, self.log) == document:
                self.bank_sync_unknown = True
                self.remake_mapping(document, current, time.monotonic())
                self.publish_changes()
            raise
        self.bank_sync_unknown = False
        self.remake_mapping(document, current, time.monotonic())
        self.publish_changes()

    def remake_mapping(self, bank, current, now):
        rigs = self._rig_names()
        direction = self.mapping.direction
        previous_banks = self.mapping.banks
        self.mapping = mapping_mod.Mapping(rigs, bank=bank, midi_map=self.mapping.map, log=self.log)
        if self.mapping.banks != previous_banks:
            self.bank_revision = uuid.uuid4().hex
        self.mapping.direction = direction
        if current in rigs:
            self.mapping.note_rig(current)
        self.cost.note_rigs(rigs, now)
        self.mapping.verdicts = self.cost.verdicts
        self.bank_at = now

    def handle_new_rig(self, request):
        try:
            body = json.loads(request.body or b"{}")
            name, source = body.get("name"), body.get("from")
        except (ValueError, AttributeError):
            return 400, {"error": 'the body is {"name": ..., "from": null|<rig>|":running", "document"?, "load"?}'}
        load, selection = body.get("load", False), body.get("selection")
        if type(load) is not bool or ("selection" in body and not isinstance(selection, dict)):
            return 400, {"error": "expected a boolean load and a selection object"}
        document, revision = body.get("document"), body.get("from_revision")
        running_source = None
        try:
            if source not in (None, ":running"):
                library_mod.check_name(source)
            if "from_revision" in body:
                self.validate_preset_revision(revision)
                if source in (None, ":running") or document is not None:
                    raise library_mod.LibraryError(400, "from_revision requires a named library source")
            if "if_source_load" in body or "if_source_seq" in body:
                load_id, seq = body.get("if_source_load"), body.get("if_source_seq")
                if (source != ":running" or document is not None or not isinstance(load_id, str)
                        or not 0 < len(load_id) <= 128 or type(seq) is not int or seq < 0):
                    raise library_mod.LibraryError(400, "a running source requires its load and sequence")
                running_source = (load_id, seq)
        except library_mod.LibraryError as exc:
            return exc.status, {"error": exc.message}
        if self.cfg.require_guarded_http and document is None:
            if source == ":running" and running_source is None:
                return 409, {"code": "unsupported", "error": "Copying the playing preset requires its load and sequence."}
            if source not in (None, ":running") and revision is None:
                return 409, {"code": "unsupported", "error": "Copying a stored preset requires its library revision."}
        change = LibraryChange("create", name, source=source, client=request.headers.get("pedal-client"),
                               select=load, selection_scope=selection, document=document, revision=revision,
                               running_source=running_source)

        def write():
            existing = self.library.find(name)
            if existing is not None:
                raise library_mod.LibraryError(409, f"the library already has '{existing}'")
            document = change.document
            if document is None:
                if source == ":running":
                    raise library_mod.LibraryError(409, "the engine's rig isn't known yet")
                elif source is None:
                    document = empty_rig()
                else:
                    document = self.library.get(source, if_revision=revision)
            if not isinstance(document, dict):
                raise library_mod.LibraryError(400, "a rig document is a JSON object")
            document["name"] = name
            self.library.put(name, json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8"),
                             if_absent=True)

        return self.write_library(change, write, 201, {"name": name})

    def placed(self, name):
        """The banks with a new rig in place: right after the running rig if its bank has room, otherwise
        at the end of the last bank, starting a new bank if needed (D17)."""
        banks = [list(bank) for bank in self.mapping.banks if bank]
        if name in (rig for bank in banks for rig in bank):
            return banks
        current = self.mapping.current_name()
        for bank in banks:
            if current in bank and len(bank) < MAX_BANK_RIGS:
                bank.insert(bank.index(current) + 1, name)
                return banks
        if banks and len(banks[-1]) < MAX_BANK_RIGS:
            banks[-1].append(name)
        else:
            banks.append([name])
        return banks

    # ------------------------------------------------------------------ the catalogue and the files
    def follow_scan(self, recovered=False):
        """On the loop, after a status: take the engine's scan when it has moved, whoever moved it,
        and judge the templates when this may be an engine they haven't been judged against. A new
        process starts its scans from 1, so a number going down says the same as a recovery."""
        assets = self.status.get("assets") if isinstance(self.status, dict) else None
        number = assets.get("scan") if isinstance(assets, dict) else None
        held = self.files.scan_number
        restarted = recovered or (number is not None and held is not None and number < held)
        try:
            if restarted or not self.catalogue.checked:
                self.catalogue.check(self.engine.call("engine.schema"))
            if restarted or held is None or (number is not None and number != held):
                self.take_scan(self.engine.assets())
        except EngineError as exc:
            self.log(f"could not read the engine's library: {exc.code}: {exc.message}")

    def take_scan(self, reply):
        """A scan from the engine. A rescan may change what a rig costs (`RigCost`)."""
        changed = reply.get("scan") != self.files.scan_number
        self.files.set_scan(reply)
        if changed:
            self.cost.forget()
            self.publish("library", {"library": "files", "change": "scan", "scan": reply.get("scan"),
                                     "models": len(reply.get("models") or ()),
                                     "irs": len(reply.get("irs") or ())})
        return reply

    def rescan(self):
        """Have the engine rescan, from an HTTP thread. The engine's scan is the library's list."""
        return self.on_loop(lambda: self.take_scan(self.engine.assets(refresh=True)))

    def handle_catalogue(self, request):
        return 200, self.catalogue.answer()

    def handle_refresh(self, request):
        try:
            reply = self.rescan()
        except (EngineError, LoopUnavailable) as exc:
            return 503, {"error": f"the engine couldn't rescan: {exc}"}
        return 200, {"scan": reply.get("scan"), "files_parsed": reply.get("files_parsed"),
                     "models": len(reply.get("models") or ()), "irs": len(reply.get("irs") or ())}

    def handle_listing(self, request):
        kind = request.path[len("/library/"):]
        listing = self.files.listing(kind)
        if listing is None:
            try:
                self.on_loop(lambda: self.take_scan(self.engine.assets()))
            except (EngineError, LoopUnavailable) as exc:
                return 503, {"error": f"the engine hasn't listed the library: {exc}"}
            listing = self.files.listing(kind)
        return 200, listing

    def handle_file(self, request):
        kind = request.path.split("/")[2]
        relative = _unquote_path(request.path[len(f"/library/{kind}/"):])
        try:
            if request.method in ("GET", "HEAD"):
                path, sha256 = self.files.locate(kind, relative)
                tag = f'"{sha256}"'
                if request.headers.get("if-none-match") == tag:
                    return 304, None, {"ETag": tag}
                return 200, File(path, headers={"ETag": tag})
            if request.method == "PUT":
                return self.put_file(kind, relative, request)
            return 405, {"error": f"{request.method} is not something a file allows"}
        except files_mod.Refusal as exc:
            return exc.status, {"error": exc.message}

    def put_file(self, kind, relative, request):
        if request.headers.get("if-none-match") != "*":
            return 428, {"error": "an upload says If-None-Match: *, because a file is never replaced"}
        stored = self.files.store(kind, relative, request.stream, request.stream.remaining)
        self.log(f"library: stored {kind}/{relative} ({stored['size']} bytes)")
        self.publish("library", {"library": kind, "change": "added", "id": stored["id"],
                                 "relative": relative, "sha256": stored["sha256"]})
        try:
            stored["scan"] = self.rescan().get("scan")
        except (EngineError, LoopUnavailable) as exc:
            # The file is stored, and the engine finds it at its next scan.
            self.log(f"library: no rescan after {relative}: {exc}")
            stored["scan"] = None
        return 201, stored

    # ------------------------------------------------------------------ the rig library (v3)
    def running_rig(self, status=None):
        """The library rig the engine is running, by name, or None.

        The engine names its rig by path: a library rig's own file after a `rig.load`, but
        `last.json` after a boot resumed it, and then the document's name is the link — the same
        rule the bank's position uses ("Resume", Position). A document the library doesn't have
        (an app applied it) is None.
        """
        status = self.status if status is None else status
        if not isinstance(status, dict):
            return None
        names = self.library.names()
        path = status.get("rig") or ""
        directory, base = os.path.split(path)
        if (base.endswith(".json") and os.path.abspath(directory) == os.path.abspath(self.cfg.rigs_root)
                and base[:-5] in names):
            return base[:-5]
        name = status.get("rig_name")
        return name if name in names else None

    def handle_rigs(self, request):
        return 200, {"rigs": self.library.listing(), "running": self.running_rig()}

    @staticmethod
    def validate_preset_revision(revision):
        if (not isinstance(revision, str) or len(revision) != 64
                or any(char not in "0123456789abcdef" for char in revision)):
            raise library_mod.LibraryError(400, "expected a preset revision from the library")
        return revision

    def handle_rig(self, request):
        rest = request.path[len("/library/rigs/"):]
        action = None
        if rest.endswith("/rename"):
            rest, action = rest[:-len("/rename")], "rename"
        name = _unquote_path(rest)
        try:
            if action == "rename":
                if request.method != "POST":
                    return 405, {"error": "rename is a POST"}
                try:
                    body = json.loads(request.body or b"{}")
                    to = body.get("to")
                except (ValueError, AttributeError):
                    return 400, {"error": "the body is {\"to\": \"<new name>\"}"}
                library_mod.check_name(to)
                revision = self.validate_preset_revision(body["if_revision"]) if "if_revision" in body else None
                if revision is None and self.cfg.require_guarded_http:
                    return 409, {"code": "unsupported", "error": "Renaming requires the current preset revision."}
                change = LibraryChange("rename", name, to=to, revision=revision)
                return self.write_library(change, lambda: self.library.rename(name, to, if_revision=revision),
                                          200, {"name": to})
            if request.method in ("GET", "HEAD"):
                document, revision = self.library.get_with_revision(name)
                return 200, document, {"ETag": f'"{revision}"'}
            if request.method == "PUT":
                tag = request.headers.get("if-match")
                absent = request.headers.get("if-none-match")
                if absent is not None and (absent != "*" or tag is not None):
                    return 400, {"error": "Use one quoted If-Match revision or If-None-Match: *."}
                if tag is None and absent is None and self.cfg.require_guarded_http:
                    return 409, {"code": "unsupported", "error": "Import requires If-Match or If-None-Match: *."}
                revision = None
                if tag is not None:
                    if not (tag.startswith('"') and tag.endswith('"')):
                        raise library_mod.LibraryError(400, "If-Match requires one quoted preset revision")
                    revision = self.validate_preset_revision(tag[1:-1])
                return self.write_library(LibraryChange("put", name, revision=revision),
                                          lambda: self.library.put(name, request.body, if_revision=revision,
                                                                   if_absent=absent is not None),
                                          201, {"name": name})
            if request.method == "DELETE":
                try:
                    body = json.loads(request.body or b"{}")
                    scope = body.get("selection")
                except (ValueError, AttributeError):
                    return 400, {"error": "expected a selection object"}
                if "selection" in body and not isinstance(scope, dict):
                    return 400, {"error": "expected a selection object"}
                revision = self.validate_preset_revision(body["if_revision"]) if "if_revision" in body else None
                if revision is None and self.cfg.require_guarded_http:
                    return 409, {"code": "unsupported", "error": "Deleting requires the current preset revision."}
                change = LibraryChange("delete", name, client=request.headers.get("pedal-client"),
                                       selection_scope=scope, revision=revision)
                return self.write_library(change, lambda: self.library.delete(name, if_revision=revision),
                                          200, {"name": name, "deleted": True})
            return 405, {"error": f"{request.method} is not a rig operation"}
        except library_mod.LibraryError as exc:
            return exc.status, {"error": exc.message}
        except OSError as exc:
            self.log(f"could not update the rig library: {exc}")
            return 500, {"error": "could not write the rig library"}

    def reserve_library_change(self, change):
        if self.library_write is not None:
            return 409, {"code": "library_busy", "error": "the library is being changed"}
        if self.history_pending is not None and self.history_pending.rig.casefold() in change.names:
            return 409, {"code": "busy", "error": "awaiting this preset's history step"}
        if change.running_source is not None:
            state = self.rig_state
            if change.running_source != (state.load_id, state.seq):
                return 412, {"error": "The playing preset changed. Review the current rig before trying again."}
            if (self.history_pending is not None or self.selection is not None
                    or state.retained_seen > state.retained_covered
                    or state.recovery == "unverified"):
                return 409, {"code": "busy", "error": "the playing preset's stored edits are catching up"}
        pending = self.selection
        if pending is not None and pending.action["rig"].casefold() in change.names:
            if change.revision is not None or not self.settle_selection(time.monotonic(), cancel=True):
                return 409, {"code": "selection_pending", "error": "awaiting the preset's selection outcome"}
        if change.kind == "delete" and self.rig_state.name == change.name:
            change.select = True
            following = self.mapping.neighbour()
            change.neighbour = following if following != change.name else None
        if change.kind == "create" and change.document is None and change.source == ":running":
            change.document = copy.deepcopy(self.rig_state.stored)
        change.expected = self.selection_context()[:4]
        if change.select and change.selection_scope is not None:
            scope = change.selection_scope
            token, load, intent = scope.get("permit"), scope.get("if_load"), scope.get("intent")
            if all(isinstance(value, str) and 0 < len(value) <= 128 for value in (token, load, intent)):
                change.offer, change.refusal = self.claim_selection_offer(token, load, intent)
            else:
                change.refusal = {"code": "selection_unavailable", "message": "no confirmed selection permit"}
        self.library_write = change
        return None

    def write_library(self, change, write, status, response):
        """Reserve names on the control loop, then let the HTTP worker do the file I/O."""
        try:
            library_mod.check_name(change.name)
            self.library.check_revision(change.source if change.kind == "create" else change.name, change.revision)
            refused = self.on_loop(lambda: self.reserve_library_change(change))
            if refused is not None:
                return refused
            try:
                written = write()
            except library_mod.LibraryError:
                self.on_loop(lambda: setattr(self, "library_write", None))
                raise
            except OSError as exc:
                self.log(f"could not finish the library write for '{change.name}': {exc}")
                change.uncertain = True
                status, response = 500, {"error": "could not confirm the library write"}
            except Exception:
                self.on_loop(lambda: setattr(self, "library_write", None))
                raise
            else:
                if change.kind == "put":
                    response["replaced"] = written
            self.library_changes.put(change)
            self.wake()
            if self.loop_thread is None:
                self.apply_library_changes(time.monotonic())
            response.update(change.reply.result(timeout=ON_LOOP_WAIT_S))
            if response.get("selection", {}).get("status") == "queued":
                try:
                    applied = change.playback.result(timeout=SELECTION_WINDOW_NS / 1e9 + SELECTION_OUTCOME_GRACE_S + 0.05)
                    response["selection"] = self.compound_selection_result(applied)
                except concurrent.futures.TimeoutError:
                    response["selection"] = {"status": "unknown", "code": "outcome_unknown",
                                             "message": "could not confirm the selection"}
            return status, response
        except library_mod.LibraryError as exc:
            return exc.status, {"error": exc.message}
        except LoopUnavailable as exc:
            return exc.response()
        except concurrent.futures.TimeoutError:
            return 504, {**response, "library": {"status": "unknown"},
                         "error": "could not confirm the library operation"}

    def rig_followed_library(self, kind, name, to):
        """What a rename, a delete or someone's `PUT` means for the rig that's playing and its history."""
        state = self.rig_state
        if kind == "rename":
            self.history.renamed(name, to)
            if state.name == name:
                try:
                    reply = self.engine.rename_playing(to, load=state.load_id, seq=state.seq)
                    if reply is None:
                        renamed = {**state.document, "name": to}
                        reply = self.engine.rig_apply(renamed, tag="rename", if_seq=state.seq,
                                                     if_load=state.load_id)
                    if isinstance(reply.get("seq"), int):
                        state.rename(to)
                        self.preset_version = self.library.version(to)
                        state.seq = reply["seq"]
                        state.load_id = reply.get("load_id")
                        self.status = dict(self.status, rig_name=to)
                except EngineError as exc:
                    self.log(f"could not rename the running document: {exc.code}: {exc.message}")
                    state.in_library = False
                    self.save_due = None
                    return {"ok": False, "code": exc.code, "message": exc.message}
        elif kind == "delete":
            self.history.deleted(name)
            if state.name == name:
                state.in_library = False
                self.save_due = None
        elif kind == "put" and state.name == name:
            document = self.stored_document(name)
            if document is not None:
                state.take_stored(document)
                self.preset_version = self.library.version(name)
                self.save_due = None
                self.history.use(None)
                self.history.use(name)
        return None

    def apply_library_changes(self, now):
        """Reconcile a completed file operation with the bank and renderer on the loop."""
        if self.library_changes.empty() or not self.settle_selection(now, cancel=True):
            return
        change = self.library_changes.get_nowait()
        kind, name, to = change.kind, change.name, change.to
        context_moved = self.selection_context()[:4] != change.expected
        bank = self.project_library_bank(change, now)
        self.library_write = None
        outcome = {"library": {"status": "unknown" if change.uncertain else "committed"}, "bank": bank}
        if not change.uncertain:
            rename_error = self.rig_followed_library(kind, name, to)
            if change.select:
                outcome["selection"] = self.finish_library_selection(change, bank, context_moved)
            elif rename_error:
                outcome["selection"] = self.compound_selection_result(rename_error)
        elif change.select:
            outcome["selection"] = {"status": "skipped", "code": "library_storage_unknown"}
        self.cost.invalidate(to or name)
        event = {"library": "rigs", "change": "put" if kind == "create" else kind, "name": name}
        if kind == "rename":
            event["to"] = to
        self.publish("library", event)
        self.selection_offer_at = 0.0
        self.publish_changes()
        change.reply.set_result(outcome)

    def project_library_bank(self, change, now):
        kind, name, to = change.kind, change.name, change.to
        path = os.path.join(self.cfg.state_root, "bank.json")
        bank = mapping_mod.load_json(path, self.log)
        current = self.status.get("rig_name") or self.mapping.current_name()
        if change.uncertain:
            self.remake_mapping(bank, current, now)
            return {"status": "unchanged"}
        if kind == "create":
            placed = self.placed(name)
            try:
                self.write_banks(placed)
            except OSError:
                unknown = self.bank_sync_unknown and placed == self.mapping.banks
                # A valid file exists even when its explicit bank placement failed.
                self.remake_mapping(self.mapping.position_state(), current, now)
                return {"status": "unknown" if unknown else "failed"}
            return {"status": "committed"}
        if kind == "rename" and current == name:
            current = to
        changed = False
        if kind in ("rename", "delete") and bank:
            bank, changed = library_mod.rename_in_bank(bank, name, to)
        before = self.bank_revision
        self.remake_mapping(bank, current, now)
        if changed:
            try:
                resume_mod.write_atomic_plain(path, json.dumps(self.mapping.position_state(), indent=2) + "\n")
            except OSError as exc:
                self.log(f"could not save {path}: {exc}")
                return {"status": "unknown" if mapping_mod.load_json(path, self.log) == self.mapping.position_state()
                        else "failed"}
        return {"status": "committed" if changed else "derived" if before != self.bank_revision else "unchanged"}

    def finish_library_selection(self, change, bank, context_moved):
        target = change.neighbour if change.kind == "delete" else change.name
        if bank["status"] in ("failed", "unknown"):
            return {"status": "skipped", "code": f"bank_storage_{bank['status']}"}
        if change.refusal:
            return self.compound_selection_result(change.refusal)
        if context_moved:
            return {"status": "refused", "code": "stale_selection", "message": "the playing selection changed"}
        if target is None:
            return {"status": "unchanged", "code": "no_playable_neighbour"}
        if change.offer is None:
            if self.cfg.require_guarded_http:
                return {"status": "refused", "code": "unsupported", "message": "Selection requires a current permit and load."}
            # Compatibility for clients that predate scoped compound operations.
            _, result = self.play(target, change.client)
            return self.compound_selection_result(result)
        tag = "load:deleted" if change.kind == "delete" else "load:app"
        reply = self.select_named(target, change.client, change.offer.deadline_ns, change.playback, tag=tag)
        return self.compound_selection_result(reply)

    @staticmethod
    def compound_selection_result(result):
        if result.get("ok"):
            return {**result, "status": result.get("status", "applied")}
        code = result.get("code", "selection_refused")
        return {**result, "status": "unknown" if code == "outcome_unknown" else "refused",
                "code": code, "message": result.get("message") or result.get("error") or code}

    # ------------------------------------------------------------------ loop
    def stop(self, *_args):
        self.running = False
        self.wake()

    def wait(self, timeout):
        """Sleep until the link or the wake pipe has something, or `timeout`."""
        ready = [self._wake_r]
        if self.link.fd is not None:
            ready.append(self.link.fd)
        try:
            readable, _, _ = select.select(ready, [], [], timeout)
        except OSError:
            return                            # the port went: the link's own poll finds out
        if self._wake_r in readable:
            try:
                os.read(self._wake_r, 4096)
            except OSError:
                pass

    def run(self):
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self.stop)
            signal.signal(signal.SIGINT, self.stop)
        self.loop_thread = threading.current_thread()
        try:
            self.library.recover()
        except OSError as exc:
            self.log(f"preset recovery storage unavailable: {exc}")
        self.preset_writer.start()
        self.resume.start()
        self.link.open_port()
        self.publish_changes()             # so a client connecting at once has something to hold
        self.files.start()
        self.follower.start()
        self.http.start()
        self.log(f"{VERSION} up: link {self.cfg.uart_device}, http on "
                 f"{self.cfg.http_host}:{self.cfg.http_port}, pedal {self.identity.id}")
        self.poll_engine(time.monotonic())
        while self.running:
            self.wait(self.next_wait(time.monotonic()))
            self.loop_passes += 1
            now = time.monotonic()
            # The clock first: a frame is stamped with the session's idea of now, and one stamped
            # before the first tick looks ancient to the tick after it, which ends the session.
            self.session.tick(int(now * 1000))
            self.link.poll(0)
            self.expire_input_holds()
            for message in self.link.take_messages():
                self.on_message(message)
            self.send_params(now)
            self.settle_selection(now)
            self.run_work()
            self.apply_library_changes(now)
            self.follow_engine(now)
            self.follow_retained_edits()
            self.poll_history_step(time.monotonic())
            self.poll_effect_toggle(time.monotonic())
            self.publish_preset_writes()
            self.send_params(now)
            if self.save_due is not None and now >= self.save_due:
                self.save_now()
            if self.selection is None and now - self.status_at >= STATUS_POLL_S:
                self.poll_engine(now)
            self.publish_selection_offer(time.monotonic())
            if self.positions_at and now - self.positions_at > 2.0:
                self._save_position()
                self.positions_at = 0.0
            self.maybe_send_state(now)
        self.log("stopping")
        if self.output_hold is not None:
            self.release_output_hold()
        if self.effect_press is not None:
            self.release_effect_hold()
        if self.history_pending is not None:
            self.finish_history_step(504, {"code": "outcome_unknown", "error": "the service is stopping"})
        self.save_now()
        self.refuse_work()
        self.preset_writer.stop()
        self.resume.stop()
        self.publish_preset_writes()
        self.hub.close()
        self.http.stop()
        self.follower.stop()
        self.edit_feed.stop()
        self.files.stop()
        self.link.close()
        self.engine.close()
        return 0


def empty_rig():
    """A rig with nothing in it yet: the guitar's input to the output."""
    return {"chains": [{"id": str(uuid.uuid4()).upper(), "name": "Guitar", "input_channel": 0, "output_channel": 0,
                        "nodes": [{"id": "in", "element": "in", "type": "nc.input"},
                                  {"id": "out", "element": "out", "type": "nc.output"}],
                        "connections": [{"from": "in", "from_port": 0, "to": "out", "to_port": 0}]}]}


def _unquote_path(text):
    """Percent-decoding for a path component (UTF-8); unlike a query, `+` is itself."""
    if "%" not in text:
        return text
    out = bytearray()
    i = 0
    while i < len(text):
        if text[i] == "%" and i + 2 < len(text) and _is_hex(text[i + 1:i + 3]):
            out.append(int(text[i + 1:i + 3], 16))
            i += 3
        else:
            out.extend(text[i].encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace")


def _is_hex(pair):
    return len(pair) == 2 and all(c in "0123456789abcdefABCDEF" for c in pair)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pedald", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("run", "seed"))
    parser.add_argument("--config", default="/etc/pedal/pedald.json")
    parser.add_argument("--engine-config", default="/etc/namchain/namchaind.json")
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args(argv)

    def log(message):
        print(f"pedald: {message}", flush=True)

    try:
        cfg = config_mod.Config.load(args.config, args.engine_config)
    except config_mod.ConfigError as exc:
        print(f"pedald: {exc}", file=sys.stderr, flush=True)
        return 2

    if args.command == "seed":
        # Seed needs no engine: it creates the tree, copies the default rig if there is none, and
        # gives the pedal its id. Root runs this, so the id's file is handed to the service's user.
        resume = resume_mod.Resume(None, cfg.rigs_root, state_root=cfg.state_root, log=log)
        library = library_mod.RigLibrary(cfg.rigs_root, cfg.max_rig_bytes, log=log, state_root=cfg.state_root)
        library.recover()

        def stored(name):
            for candidate in (name, *library.names()):
                try:
                    document = library.get(candidate)
                except library_mod.LibraryError:
                    continue
                if isinstance(document, dict) and ("chains" in document or "nodes" in document):
                    return document
            return None

        code = resume.seed(stored)
        identity_mod.Identity(cfg.state_root, log)
        resume._own(cfg.state_root)
        # The service is the only writer of the models and the IRs, and it can't make its cache
        # itself: /var/lib/pedal is root's.
        for path in (cfg.models_root, cfg.irs_root, cfg.cache_root):
            os.makedirs(path, exist_ok=True)
            resume._own(path)
        return code
    return Service(cfg, log).run()
