"""Read the engine's exact preset edits without waiting on the pedal control loop."""

from dataclasses import dataclass
import copy
import json
import math
import os
import queue
import threading

from .engine import EngineClient, EngineError
from .history import History
from .library import LibraryError
from .resume import PRESET_ID_KEY, strip_ephemeral, write_atomic_plain
from .running import _document_form, compare, edit_basis, nodes_of, same_target, same_value, values_of


@dataclass(frozen=True)
class EditPage:
    run: str
    through: int
    records: list
    bases: dict


def preset_scope(record):
    identity, _, basis = (record.get("preset_id") or "").partition(":")
    return identity, basis


def covers(position, run, identity, through):
    if (not isinstance(position, dict) or position.get("engine_run_id") != run
            or position.get("preset_id") != identity or type(position.get("position")) is not int):
        return False
    positions = position.get("positions")
    return through in positions if isinstance(positions, list) else through == position["position"]


@dataclass
class WorkingPreset:
    name: str
    version: int
    document: dict
    history: History
    active: bool
    keys: set
    graph_basis: str
    baseline: int | None = None
    load_id: str | None = None
    seq: int = -1
    structural: bool = False

    def apply(self, run, record, identity, basis):
        """Fold the verified effect into the stored document, leaving the playing view alone."""
        seq = record.get("seq")
        if covers(self.history.edit_position, run, identity, record["position"]):
            self.load_id = record["load_id"]
            if type(seq) is int:
                self.seq = max(self.seq, seq)
            return None
        if type(seq) is not int:
            return "the engine could not associate the edit with a document revision"
        barrier = self.history.legacy_sequence
        if barrier is not None and barrier[0] == run and barrier[1] >= seq:
            return "a later edit arrived outside the retained feed"
        prior = self.history.edit_position or {}
        graph_position = record.get("graph_position", 0)
        if graph_position:
            if (prior.get("engine_run_id"), prior.get("preset_id"), prior.get("graph_position")) != (
                    run, identity, graph_position):
                return "the structural basis of the edit could not be recovered"
        elif self.graph_basis != basis:
            return "the current graph differs from the bound graph"
        before = self.document
        history_move = None
        if "document_edit" in record:
            origin = record["origin"]
            history_move = origin.get("history")
            if history_move is not None:
                if history_move["head"] != self.history.revision:
                    return "the original undo or redo head could not be recovered"
                forwards = history_move["direction"] == "redo"
                after = self.history.preview(before, forwards)
                effect = record["document_edit"]
                if (after is None or edit_basis(effect["before"]) != self.graph_basis
                        or edit_basis(after) != edit_basis(effect["after"])):
                    return "the adopted undo or redo did not match its working preset"
                self.history.close()
                (self.history.redone if forwards else self.history.undone)()
            else:
                after = self._apply_document(record["document_edit"])
            if after is None:
                return "the recorded document edit does not match the working preset"
            keys, structural = compare(before, after)
            gesture = [run, record["connection"], "document", record["request"]]
            graph_position = record["position"]
            self.structural = True
            self.graph_basis = edit_basis(after)
        else:
            changes = record.get("changes") or [record.get("change")]
            if not all(isinstance(change, dict) and change.get("seq") == seq for change in changes):
                return "the engine did not report a complete edit"
            after, keys = self._apply_values(changes)
            if after is None:
                return "a recorded target cannot be identified in the preset"
            structural = False
            origin = changes[0]["origin"]
            gesture = [run, record["connection"], origin["gesture"]]
        if history_move is not None or structural or (keys and after != before):
            if history_move is None:
                self.history.note_retained(before, after, keys, origin.get("client"), gesture)
            self.document = after
        self.keys.update(keys)
        positions = []
        if prior.get("engine_run_id") == run and prior.get("preset_id") == identity:
            positions = prior.get("positions")
            if not isinstance(positions, list):
                positions = [prior["position"]]
        position = record["position"]
        self.history.edit_position = {"engine_run_id": run, "preset_id": identity, "position": position,
                                      "positions": [*positions[-63:], position]}
        if graph_position:
            self.history.edit_position["graph_position"] = graph_position
        self.load_id, self.seq = record["load_id"], seq
        return None

    def _apply_values(self, changes):
        after = copy.deepcopy(self.document)
        nodes = nodes_of(after)
        keys = set()
        for change in changes:
            where = (change["chain"], change["node"])
            node = nodes.get(where)
            value = change["value"]
            if (node is None or node.get("type") != change.get("node_type")
                    or type(value) not in (int, float) or not math.isfinite(value)):
                return None, set()
            param = change["param"]
            node[param] = value
            keys.add((*where, param))
            if (peer := change.get("remove_param")) is not None:
                node.pop(peer, None)
                keys.add((*where, peer))
        return after, keys

    def _apply_document(self, effect):
        played_before, played_after = effect.get("before"), effect.get("after")
        if not isinstance(played_before, dict) or not isinstance(played_after, dict):
            return None
        played_before = strip_ephemeral(played_before)
        if edit_basis(played_before) != self.graph_basis:
            return None
        after = copy.deepcopy(strip_ephemeral(played_after))
        after["name"] = self.name
        old, working = nodes_of(played_before), nodes_of(self.document)
        for target, node in nodes_of(after).items():
            previous, stored = old.get(target), working.get(target)
            if previous is None or stored is None or not same_target(previous, node):
                continue
            # A client editing the graph may echo playing values. Carry over the preset
            # value when the edit left that control alone, including a missing default.
            for param in values_of(previous).keys() | values_of(stored).keys() | values_of(node).keys():
                if same_value(previous.get(param), node.get(param)):
                    if param in stored:
                        node[param] = copy.deepcopy(stored[param])
                    else:
                        node.pop(param, None)
        return after


class EditFeed:
    """Keep one page outstanding. The loop releases it after the preset writer confirms durability."""

    def __init__(self, cfg, token, library, wake, log):
        self.engine = EngineClient(cfg.engine_host, cfg.engine_port, token, timeout=0.5, client="pedald-edits")
        self.library, self.wake, self.log = library, wake, log
        self.path = os.path.join(cfg.state_root, "unresolved-edits.json")
        self.pages = queue.SimpleQueue()
        self.decisions = queue.SimpleQueue()
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="pedald-edits", daemon=True)
            self.thread.start()

    def stop(self):
        if self.thread is not None:
            self.stopping.set()
            self.changed.set()
            self.thread.join(2)

    def finish(self, page, unresolved):
        """None requests a fresh baseline. Otherwise the engine may release this page."""
        self.decisions.put((page, unresolved))
        self.changed.set()

    def _bind(self):
        try:
            snapshot = self.engine.playback_checkpoint()
            if snapshot is None:
                return
            scope = snapshot.get("edit_feed") or {}
            document = snapshot.get("document") or {}
            name = document.get("name")
            if not name or not scope or scope.get("preset_id"):
                return
            identity, preset = self.library.identify(name)
        except LibraryError as exc:
            if exc.status != 404:
                raise
            return
        played = strip_ephemeral(document)
        baseline = _document_form(strip_ephemeral(preset))
        basis = edit_basis(baseline)
        if edit_basis(played) != basis:
            return
        # A loaded managed file carries the library identity. An old startup file needs an exact
        # baseline match before it can be bound. In-flight edits and temporary values do not prove it.
        raw_meta = document.get("meta") or {}
        loaded_identity = raw_meta.get(PRESET_ID_KEY) if snapshot.get("source") == "file" else None
        if loaded_identity and loaded_identity != identity:
            return
        from_file = loaded_identity == identity
        if not from_file and compare(played, baseline) != (set(), False):
            return
        self.engine.call("rig.edit.bind", engine_run_id=scope["engine_run_id"],
                         if_load=snapshot["load_id"], seq=snapshot["seq"], preset_id=f"{identity}:{basis}")

    def _read(self, run):
        reply = self.engine.call("rig.edit.read", engine_run_id=run)
        records = reply["records"]
        if not records:
            return None
        bases = {identity: self.library.replay_base(identity) for identity in
                 {preset_scope(record)[0] for record in records} if identity}
        return EditPage(run, reply["through"], records, bases)

    def _classify(self, page, unresolved):
        if not unresolved:
            return
        # Keep the latest unresolved outcomes visible across restart. Rewriting the same scope is
        # idempotent if the acknowledgement is lost. The feed holds at most 64 outcomes at once.
        try:
            with open(self.path, encoding="utf-8") as handle:
                previous = json.load(handle)
        except FileNotFoundError:
            previous = []
        if (not isinstance(previous, list) or any(not isinstance(row, dict)
                or not isinstance(row.get("engine_run_id"), str) or type(row.get("position")) is not int
                for row in previous)):
            raise OSError("invalid unresolved edit recovery record")
        rows = {(item["engine_run_id"], item["position"]): item for item in previous}
        for row in unresolved:
            rows[page.run, row["position"]] = dict(row, engine_run_id=page.run)
        write_atomic_plain(self.path, json.dumps(list(rows.values())[-64:]))

    def _run(self):
        outstanding = None
        decision = None
        last_error = None
        try:
            while not self.stopping.is_set():
                self.changed.clear()
                interval = 0.2
                try:
                    hello = self.engine.hello()
                    if "edit_feed" not in hello.get("features", []):
                        # Let authentication refresh if a compatible engine starts later.
                        self.engine.close()
                        self.changed.wait(1)
                        continue
                    run = hello["engine_run_id"]
                    if outstanding is not None and decision is None:
                        try:
                            decision = self.decisions.get_nowait()
                        except queue.Empty:
                            pass
                    if decision is not None:
                        page, unresolved = decision
                        if page is outstanding and unresolved is not None:
                            self._classify(page, unresolved)
                            if page.run == run:
                                self.engine.call("rig.edit.ack", engine_run_id=run, through=page.through)
                        outstanding = decision = None
                    if outstanding is None:
                        outstanding = self._read(run)
                        if outstanding is not None:
                            self.pages.put(outstanding)
                            self.wake()
                    try:
                        self._bind()
                    except EngineError as exc:
                        if exc.code not in ("stale_load", "conflict", "busy"):
                            raise
                    last_error = None
                except (EngineError, LibraryError, OSError, ValueError) as exc:
                    if str(exc) != last_error:
                        self.log(f"edit recovery is waiting: {exc}")
                    last_error = str(exc)
                    self.engine.close()
                    interval = 0.5
                self.changed.wait(interval)
        finally:
            self.engine.close()
