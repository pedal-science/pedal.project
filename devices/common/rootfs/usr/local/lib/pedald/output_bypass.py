"""The pedal-wide playback route and revision-scoped offers for remote changes."""

import secrets

from .link import monotonic_raw_ns


OFFER_NS = 500_000_000
OBSERVATION_NS = 1_500_000_000
MAX_OFFERS = 32


class OutputBypass:
    def __init__(self):
        self.observed = None
        self.observed_at = 0
        self.offers = {}

    def observe(self, state, *, authoritative=False):
        if not isinstance(state, dict) or not isinstance(state.get("engine_run_id"), str):
            if authoritative:
                self.lose()
            return
        before = self.observed
        if before is None and not authoritative:
            return
        if before:
            if before["engine_run_id"] != state["engine_run_id"]:
                if not authoritative:
                    return
                self.offers.clear()
            elif (state["revision"], state["resolved_revision"]) < (before["revision"], before["resolved_revision"]):
                return
        self.observed = state
        self.observed_at = monotonic_raw_ns()

    def lose(self):
        self.observed = None
        self.observed_at = 0
        self.offers.clear()

    def public(self):
        return dict(self.observed or {"requested": None, "active": None, "render_route": "unknown"})

    def offer(self):
        state = self.public()
        now = monotonic_raw_ns()
        if (now - self.observed_at >= OBSERVATION_NS or state.get("render_route") == "unknown"
                or state["revision"] != state["resolved_revision"]):
            return state
        if len(self.offers) >= MAX_OFFERS:
            self.offers.pop(next(iter(self.offers)))
        permit = secrets.token_urlsafe(18)
        self.offers[permit] = (now + OFFER_NS, state["engine_run_id"], state["revision"])
        return {**state, "permit": permit}

    def claim(self, permit):
        scope = self.offers.pop(permit, None)
        if scope is None or scope[0] <= monotonic_raw_ns():
            return None
        return dict(zip(("deadline_ns", "engine_run_id", "if_revision"), scope))
