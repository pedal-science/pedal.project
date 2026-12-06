"""One undo history per rig, on the card (docs/pedal-service.md, "Keeping the rig").

A step holds a delta with both directions, at the level of a node, so a step is small however large the
rig is. `delta` and `apply` are pure. `History` keeps each rig's stacks, and is told about edits as they
land: one gesture, or a run of edits to one control with gaps under 1.5 s, is one step.
"""

import copy
import json
import os
import time

from .resume import write_atomic_plain

MAX_STEPS = 10_000
GAP_S = 1.5


def _by_id(items):
    return {item.get("id"): item for item in items if isinstance(item, dict)}


def _chain_delta(a, b):
    out = {}
    fields = {key: [a.get(key), b.get(key)] for key in set(a) | set(b)
              if key not in ("nodes", "id") and a.get(key) != b.get(key)}
    if fields:
        out["fields"] = fields
    nodes_a, nodes_b = _by_id(a.get("nodes") or ()), _by_id(b.get("nodes") or ())
    nodes = {node: [nodes_a.get(node), nodes_b.get(node)] for node in set(nodes_a) | set(nodes_b)
             if nodes_a.get(node) != nodes_b.get(node)}
    if nodes:
        out["nodes"] = nodes
    order_a, order_b = list(nodes_a), list(nodes_b)
    if order_a != order_b:
        out["order"] = [order_a, order_b]
    return out


def delta(a, b):
    """What takes document `a` to document `b`, and back. Empty when they are the same."""
    out = {}
    fields = {key: [a.get(key), b.get(key)] for key in set(a) | set(b)
              if key != "chains" and a.get(key) != b.get(key)}
    if fields:
        out["fields"] = fields
    chains_a, chains_b = a.get("chains"), b.get("chains")
    if not isinstance(chains_a, list) or not isinstance(chains_b, list):
        if chains_a != chains_b:
            out.setdefault("fields", {})["chains"] = [chains_a, chains_b]
        return out
    by_a, by_b = _by_id(chains_a), _by_id(chains_b)
    chains = {}
    for chain in set(by_a) | set(by_b):
        if chain not in by_a or chain not in by_b:
            chains[chain] = {"whole": [by_a.get(chain), by_b.get(chain)]}
        else:
            one = _chain_delta(by_a[chain], by_b[chain])
            if one:
                chains[chain] = one
    if chains:
        out["chains"] = chains
    if list(by_a) != list(by_b):
        out["order"] = [list(by_a), list(by_b)]
    return out


def _put(target, key, value):
    if value is None:
        target.pop(key, None)
    else:
        target[key] = copy.deepcopy(value)


def _apply_chain(chain, change, side):
    for key, pair in (change.get("fields") or {}).items():
        _put(chain, key, pair[side])
    nodes = _by_id(chain.get("nodes") or ())
    for node, pair in (change.get("nodes") or {}).items():
        if pair[side] is None:
            nodes.pop(node, None)
        else:
            nodes[node] = copy.deepcopy(pair[side])
    order = change["order"][side] if "order" in change else list(nodes)
    chain["nodes"] = [nodes[node] for node in order if node in nodes]
    chain["nodes"] += [nodes[node] for node in nodes if node not in order]


def apply(document, change, forwards=True):
    """`document` with a delta applied. Backwards is what undo does. The input isn't changed."""
    side = 1 if forwards else 0
    out = copy.deepcopy(document)
    for key, pair in (change.get("fields") or {}).items():
        _put(out, key, pair[side])
    if "chains" in change or "order" in change:
        chains = _by_id(out.get("chains") or ())
        for chain, one in (change.get("chains") or {}).items():
            if "whole" in one:
                if one["whole"][side] is None:
                    chains.pop(chain, None)
                else:
                    chains[chain] = copy.deepcopy(one["whole"][side])
            elif chain in chains:
                _apply_chain(chains[chain], one, side)
        order = change["order"][side] if "order" in change else list(chains)
        out["chains"] = [chains[chain] for chain in order if chain in chains]
        out["chains"] += [chains[chain] for chain in chains if chain not in order]
    return out


class History:
    def __init__(self, root, log=None, clock=time.monotonic, wall=time.time):
        self.root = root
        self.log = log or (lambda _message: None)
        self.clock = clock
        self.wall = wall
        self.rig = None
        self.undo_steps = []         # oldest first
        self.redo_steps = []         # the next redo last
        self.edit_position = None   # covered outcome position in this preset, scoped to one engine run
        self.legacy_sequence = None  # newer edits from paths that have yet to join the feed
        self.revision = 0
        self._open = None            # the step still growing: {before, gesture, keys, last}

    def _path(self, rig):
        return os.path.join(self.root, rig + ".json")

    # ------------------------------------------------------------------ which rig
    def use(self, rig, snapshot=None):
        """Follow a rig's working history when available, or read its committed history."""
        if rig == self.rig:
            return
        self.rig, self.undo_steps, self.redo_steps, self._open = rig, [], [], None
        self.edit_position = None
        self.legacy_sequence = None
        self.revision = 0
        if not rig:
            return
        try:
            if snapshot is None:
                with open(self._path(rig), encoding="utf-8") as handle:
                    snapshot = json.load(handle)
            undo = snapshot.get("undo") or []
            redo = snapshot.get("redo") or []
            if not isinstance(undo, list) or not isinstance(redo, list):
                raise ValueError("undo and redo must be lists")
            self.redo_steps = redo[-MAX_STEPS:]
            remaining = MAX_STEPS - len(self.redo_steps)
            self.undo_steps = undo[-remaining:] if remaining else []
            revision = snapshot.get("revision")
            if type(revision) is int and revision >= 0:
                self.revision = revision
            covered = snapshot.get("edit_position")
            if (isinstance(covered, dict) and isinstance(covered.get("engine_run_id"), str)
                    and isinstance(covered.get("preset_id"), str)
                    and type(covered.get("position")) is int and covered["position"] > 0):
                self.edit_position = covered.copy()
            sequence = snapshot.get("legacy_sequence")
            if (isinstance(sequence, list) and len(sequence) == 2 and isinstance(sequence[0], str)
                    and type(sequence[1]) is int):
                self.legacy_sequence = sequence.copy()
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as exc:
            self.log(f"ignoring the history of '{rig}': {exc}")

    # ------------------------------------------------------------------ edits
    def note(self, before, after, keys, client, gesture=None):
        """An edit landed: `before` and `after` are the stored document either side of it."""
        now = self.clock()
        step = self._open
        if step is not None and gesture is not None and step["gesture"] == gesture:
            same = True
        elif step is not None and gesture is None and step["gesture"] is None:
            same = keys and step["keys"] == set(keys) and now - step["last"] < GAP_S
        else:
            same = False
        if not same:
            self.close(before)
            self._open = {"before": before, "gesture": gesture, "keys": set(keys), "client": client, "last": now}
            self.redo_steps = []
        self._open["last"] = now
        self._open["after"] = after
        self.revision += 1

    def note_retained(self, before, after, keys, client, gesture):
        """Continue a durable gesture if the next exact sample arrives after a save or restart."""
        if (self._open is None and self.undo_steps and not self.redo_steps
                and self.undo_steps[-1].get("retained_gesture") == gesture):
            step = self.undo_steps.pop()
            before = apply(before, step["delta"], forwards=False)
        self.note(before, after, keys, client, gesture)

    def _step(self, step):
        change = delta(step["before"], step["after"])
        if not change:
            return None
        saved = {"at": round(self.wall(), 3), "client": step["client"],
                 "keys": [list(key) for key in sorted(step["keys"])], "delta": change}
        if isinstance(step["gesture"], list):
            saved["retained_gesture"] = step["gesture"]
        return saved

    def close(self, _stored=None):
        """End the growing step, so the next edit starts another and it can be undone."""
        step, self._open = self._open, None
        if step is None:
            return
        saved = self._step(step)
        if saved is None:
            return
        self.undo_steps.append(saved)
        del self.undo_steps[:-MAX_STEPS]

    # ------------------------------------------------------------------ undo and redo
    def preview(self, stored, forwards):
        """Find the requested document without closing a gesture or moving the history cursor."""
        steps = self.redo_steps if forwards else self.undo_steps
        step = self._step(self._open) if not forwards and self._open is not None else None
        if step is None and steps:
            step = steps[-1]
        return apply(stored, step["delta"], forwards=forwards) if step else None

    def undo(self, stored):
        """The stored document one step back, or None. The step moves to redo once it has landed."""
        self.close()
        if not self.undo_steps:
            return None
        return apply(stored, self.undo_steps[-1]["delta"], forwards=False)

    def undone(self):
        self.redo_steps.append(self.undo_steps.pop())
        self.revision += 1

    def redo(self, stored):
        self.close()
        if not self.redo_steps:
            return None
        return apply(stored, self.redo_steps[-1]["delta"], forwards=True)

    def redone(self):
        self.undo_steps.append(self.redo_steps.pop())
        self.revision += 1

    def counts(self):
        return {"undo": min(MAX_STEPS, len(self.undo_steps) + (1 if self._open else 0)),
                "redo": len(self.redo_steps)}

    def listing(self):
        def row(step):
            return {"at": step.get("at"), "client": step.get("client"), "keys": step.get("keys")}
        current = self.snapshot()
        return {"rig": self.rig, "undo": [row(s) for s in reversed(current["undo"])],
                "redo": [row(s) for s in reversed(current["redo"])]}

    # ------------------------------------------------------------------ the card
    def snapshot(self):
        """Capture both stacks, including the growing step, without closing the gesture."""
        steps = self.undo_steps[-MAX_STEPS:]
        if self._open is not None:
            saved = self._step(self._open)
            if saved is not None:
                steps.append(saved)
        snapshot = {"undo": steps[-MAX_STEPS:], "redo": self.redo_steps[:]}
        if self.revision:
            snapshot["revision"] = self.revision
        if self.edit_position is not None:
            snapshot["edit_position"] = self.edit_position.copy()
        if self.legacy_sequence is not None:
            snapshot["legacy_sequence"] = self.legacy_sequence.copy()
        return snapshot

    def save(self):
        """Write this rig's history, including the step still growing, which stays open."""
        if self.rig:
            write_atomic_plain(self._path(self.rig), json.dumps(self.snapshot(), ensure_ascii=False))

    def renamed(self, old, new):
        """Follow the name already committed by the library."""
        if self.rig == old:
            self.rig = new

    def deleted(self, rig):
        if self.rig == rig:
            self.use(None)
