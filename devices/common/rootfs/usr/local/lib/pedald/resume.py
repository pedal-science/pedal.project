"""An independent playback checkpoint and its engine-readable boot projection."""

from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import queue
import shutil
import subprocess
import threading

from .engine import EngineError


def write_atomic(path, text):
    """Temp file, fsync, rename, fsync the directory — a power cut costs the write, not the file."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if os.path.exists(path):
        shutil.copy2(path, os.path.join(directory, "last.prev.json"))
    os.replace(tmp, path)
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic_plain(path, text):
    """`write_atomic` without the resume-only step of keeping the previous file as last.prev."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


PRESET_ID_KEY = "_pedald_preset_id"


def without_preset_identity(document):
    """The library's identity belongs to the preset file, outside the playable document."""
    meta = document.get("meta") if isinstance(document, dict) else None
    if not isinstance(meta, dict) or PRESET_ID_KEY not in meta:
        return document
    result, meta = dict(document), dict(meta)
    del meta[PRESET_ID_KEY]
    if meta:
        result["meta"] = meta
    else:
        del result["meta"]
    return result


def valid_preset_id(identity):
    return (isinstance(identity, str) and len(identity) == 32
            and all(char in "0123456789abcdef" for char in identity))


def strip_ephemeral(document):
    """`document` without the nodes a client mounted around a view of its own.

    The tuner is a UI element, not a block (namchain docs/tuner.md): while its view is up a client
    puts one `nc.tuner` after each chain's input, marked `meta.ephemeral`, and that node's output is
    silence -- which is how a pedal tuner mutes the rig. Saving that document as it stands would
    bring the pedal back from a power cycle *muted*, playing a node nobody can see in any editor.

    So the resume record is the document the player left, without them. The wiring is healed the way
    the client mounted it: each consumer of an ephemeral node is repointed at whatever fed it, and
    the node goes with its own wires. A return value of `document` itself when there was nothing to
    do keeps the caller's "did it change" comparison honest.
    """
    def strip_graph(graph):
        nodes = graph.get("nodes")
        connections = graph.get("connections")
        if not isinstance(nodes, list) or not isinstance(connections, list):
            return graph, False
        ephemeral = {n.get("id") for n in nodes
                     if isinstance(n, dict) and isinstance(n.get("meta"), dict)
                     and n["meta"].get("ephemeral")}
        ephemeral.discard(None)
        if not ephemeral:
            return graph, False
        source, source_port, healed = {}, {}, []
        for c in connections:
            if not isinstance(c, dict):
                continue
            if c.get("to") in ephemeral and c["to"] not in source:
                source[c["to"]] = c.get("from")
                source_port[c["to"]] = c.get("from_port", 0)
        for c in connections:
            if not isinstance(c, dict):
                continue
            if c.get("to") in ephemeral:
                continue
            if c.get("from") in ephemeral:
                origin = c["from"]
                if origin not in source:
                    continue
                c = dict(c)
                c["from"] = source[origin]
                if source_port[origin] != 0 or "from_port" in c:
                    c["from_port"] = source_port[origin]
            healed.append(c)
        out = dict(graph)
        out["nodes"] = [n for n in nodes
                        if not (isinstance(n, dict) and n.get("id") in ephemeral)]
        out["connections"] = healed
        return out, True

    document = without_preset_identity(document)
    chains = document.get("chains")
    if not isinstance(chains, list):
        out, changed = strip_graph(document)
        return out if changed else document
    stripped, changed = [], False
    for chain in chains:
        if isinstance(chain, dict):
            chain, one = strip_graph(chain)
            changed = changed or one
        stripped.append(chain)
    if not changed:
        return document
    out = dict(document)
    out["chains"] = stripped
    return out


def canonical(document):
    """A stable rendering, so 'did the document change' is a string compare."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def checksum(document):
    return hashlib.sha256(canonical(document).encode("utf-8")).hexdigest()


def _read(path, log):
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
        return document if isinstance(document, dict) else None
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        log(f"could not read {path}: {exc}")
        return None


def _rig_document(document):
    return isinstance(document, dict) and (isinstance(document.get("chains"), list)
                                           or isinstance(document.get("nodes"), list))


def _verify_record(record):
    if record is None or record.get("format") != 2:
        return False
    document, overlay = record.get("document"), record.get("overlay")
    if not _rig_document(document) or not isinstance(overlay, list):
        return False
    if (document.get("name") != record.get("rig") or not isinstance(record.get("rig"), str)
            or type(record.get("seq")) is not int or not isinstance(record.get("load_id"), str)
            or type(record.get("provenance_complete")) is not bool):
        return False
    if not all(isinstance(row, list) and len(row) == 4 and all(isinstance(x, str) for x in row)
               and row[3] in ("perf", "foreign", "unverified") for row in overlay):
        return False
    return checksum({key: value for key, value in record.items() if key != "checksum"}) == record.get("checksum")


@dataclass(frozen=True)
class PlaybackSource:
    """The follower's load and revision, with the provenance observed for that revision."""

    name: str | None
    load_id: str | None
    seq: int
    overlay: tuple
    classified: bool = True


class Resume:
    def __init__(self, engine, rigs_root, *, name="last.json",
                 default_rig="/etc/pedal/default-rig.json", settle_s=2.0,
                 max_age_s=5.0, state_root="/var/lib/pedal/state", owner="pedal", log=None):
        self.engine = engine
        self.rigs_root = rigs_root
        self.path = os.path.join(rigs_root, name)
        self.default_rig = default_rig
        self.settle_ms = settle_s * 1000
        self.max_age_ms = max_age_s * 1000
        self.state_root = state_root
        self.record_path = os.path.join(state_root, "resume.json")
        self.owner = owner
        self.log = log or (lambda _msg: None)
        self.observed = None
        self.quiet_since = None
        self.dirty_since = None
        self.saved = None
        self.future = None
        self._requests = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, name="pedald-checkpoint", daemon=True)

    @contextmanager
    def _writing(self):
        os.makedirs(self.state_root, exist_ok=True)
        with open(os.path.join(self.state_root, ".resume.lock"), "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def read(self):
        """Return the coherent document and provenance. Read the older pair for migration."""
        record = _read(self.record_path, self.log)
        if _verify_record(record):
            return record["document"], record, "checkpoint"
        last = _read(self.path, self.log)
        if record is None and not os.path.exists(self.record_path):
            return last, None, "legacy"
        if (record and "format" not in record and _rig_document(last)
                and record.get("hash") == checksum(last)):
            return last, record, "legacy"
        return last, record, "stored_preset"

    def _own(self, path):
        """Give the service's user the directories it writes when seeding as root."""
        if os.geteuid() != 0:
            return
        try:
            subprocess.run(["chown", "-R", f"{self.owner}:{self.owner}", path],
                           check=True, capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            self.log(f"could not chown {path} to {self.owner}: {exc}")

    def seed(self, stored=None):
        """Regenerate the startup rig from a checkpoint, or fall back to a stored rig."""
        os.makedirs(self.rigs_root, exist_ok=True)
        os.makedirs(self.state_root, exist_ok=True)
        self._own(self.rigs_root)
        self._own(self.state_root)
        with self._writing():
            document, record, mode = self.read()
            if mode == "stored_preset" or not _rig_document(document):
                name = (record or {}).get("rig") or (document or {}).get("name")
                document = stored(name) if stored else None
                if not _rig_document(document):
                    document = _read(self.default_rig, self.log)
                if not _rig_document(document):
                    self.log("no valid playback checkpoint or stored preset to seed")
                    return 1
                document = without_preset_identity(document)
                mode = "stored_preset"
            self._project(document, record.get("preset_id") if mode == "checkpoint" else None)
        self.log(f"prepared {self.path} from {mode}")
        return 0

    def _project(self, document, preset_id=None):
        if valid_preset_id(preset_id):
            document = dict(document, meta={**(document.get("meta") or {}), PRESET_ID_KEY: preset_id})
        if _read(self.path, self.log) != document:
            write_atomic(self.path, json.dumps(document, indent=2) + "\n")

    def start(self):
        self._thread.start()

    def stop(self):
        self._requests.put(None)
        self._thread.join(timeout=2.0)
        if self._thread.is_alive():
            self.log("playback checkpoint worker did not finish before shutdown")

    def tick(self, now_ms, source):
        """Schedule at most one capture, with a maximum wait even while the input keeps moving."""
        if self.future is not None and self.future.done():
            result = self.future.result()
            if result is not None:
                self.saved, capture_at = result
                self.dirty_since = capture_at
            self.future = None
        if source is None or not source.name:
            return
        if source != self.observed:
            self.observed = source
            self.quiet_since = now_ms
        if source == self.saved:
            self.dirty_since = None
            return
        if self.dirty_since is None:
            self.dirty_since = now_ms
        due = now_ms - self.dirty_since >= self.max_age_ms
        quiet = now_ms - self.quiet_since >= self.settle_ms
        if self.future is None and (quiet or due):
            self.future = Future()
            self._requests.put((self.future, source, now_ms, due))

    def _run(self):
        try:
            while (request := self._requests.get()) is not None:
                future, source, now_ms, due = request
                try:
                    saved = self._capture(source, due)
                except (EngineError, OSError, ValueError) as exc:
                    self.log(f"could not checkpoint playback: {exc}")
                    saved = False
                future.set_result((source, now_ms) if saved else None)
        finally:
            self.engine.close()

    def _capture(self, source, due):
        reply = self.engine.playback_checkpoint()
        if reply is None:
            return False
        document = reply.get("document")
        if not _rig_document(document):
            return False
        document = strip_ephemeral(document)
        name, seq, load_id = document.get("name"), reply.get("seq"), reply.get("load_id")
        if not isinstance(name, str) or not name or not isinstance(seq, int) or not isinstance(load_id, str):
            return False
        exact = (name, seq, load_id) == (source.name, source.seq, source.load_id)
        if not exact and not due:
            return False
        # Only the matching revision can borrow provenance from the follower. At the maximum
        # interval keep the newer sound, with unclassified differences protected on restart.
        record = {"format": 2, "rig": name, "seq": seq, "load_id": load_id, "document": document,
                  "overlay": list(source.overlay) if exact else [],
                  "provenance_complete": exact and source.classified}
        scope = (reply.get("edit_feed") or {}).get("preset_id", "")
        preset_id = scope.partition(":")[0]
        if valid_preset_id(preset_id):
            record["preset_id"] = preset_id
        record["checksum"] = checksum(record)
        with self._writing():
            if _read(self.record_path, self.log) != record:
                write_atomic_plain(self.record_path, json.dumps(record, ensure_ascii=False) + "\n")
            self._project(document, record.get("preset_id"))
        return True
