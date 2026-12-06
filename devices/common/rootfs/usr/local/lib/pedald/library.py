"""The rig library: the documents under `rigs_root`, read and written for the HTTP API.

docs/pedal-service.md, "The upload API": a rig is `rigs/<name>.json`, its name is its file's and
its document's `name`, names are unique, and `last` and `last.prev` belong to resume. Writes are
staged as a dot-file in the same directory (the engine's scan and this listing both skip
dot-names, so a half-written rig is invisible), fsynced, renamed into place, and the directory
fsynced: a power cut costs the write, never a good file.

This module only touches files. What a change means for the bank, the verdicts and the map is the
daemon's business, on its own loop: every write here returns, and the HTTP route then tells the
loop what changed.

The live preset and its undo history are committed through a redo record before publishing the
two existing file formats. Startup can finish a publication interrupted by power loss.
"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import threading
import uuid

from .history import MAX_STEPS
from .resume import PRESET_ID_KEY, valid_preset_id, without_preset_identity, write_atomic_plain

RESERVED = ("last", "last.prev")
MAX_NAME = 200


class LibraryError(Exception):
    """A request the library refuses, with the HTTP status that says why."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def first_absolute_path(document):
    """The first absolute path a document's nodes name, or None.

    The engine refuses these from a network client in what it is sent (namchain `first_absolute_path`:
    a model or IR parameter names a file it will open), but a rig stored here reaches it later as a
    file, which is the operator's trust level. So the rule is applied here too, on the same terms: any
    string a node holds. `meta` is visual data that nothing opens.
    """
    def walk(value):
        if isinstance(value, str):
            return value if len(value) > 1 and value.startswith("/") else None
        if isinstance(value, list):
            for item in value:
                found = walk(item)
                if found:
                    return found
        if isinstance(value, dict):
            for key, item in value.items():
                found = None if key == "meta" else walk(item)
                if found:
                    return found
        return None

    chains = document.get("chains")
    graphs = chains if isinstance(chains, list) else [document]
    for graph in graphs:
        found = walk(graph.get("nodes")) if isinstance(graph, dict) else None
        if found:
            return found
    return None


def check_name(name):
    """The name rules (pedal-service.md, "The upload API"), for a rig: a single component."""
    if not isinstance(name, str) or not name:
        raise LibraryError(400, "a rig needs a name")
    if len(name) > MAX_NAME:
        raise LibraryError(400, f"a rig name is at most {MAX_NAME} characters")
    if name in RESERVED:
        raise LibraryError(400, f"'{name}' is reserved for resume")
    if name.startswith(".") or name in ("..",):
        raise LibraryError(400, "a rig name may not start with '.'")
    if "/" in name or "\\" in name:
        raise LibraryError(400, "a rig name may not contain '/' or '\\'")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        raise LibraryError(400, "a rig name may not contain control characters")
    return name


class RigLibrary:
    def __init__(self, root, max_bytes=1 << 20, log=None, *, state_root=None):
        self.root = root
        self.state_root = state_root
        self.max_bytes = max_bytes
        self.log = log or (lambda _message: None)
        # One write at a time: a rename that checks for a clash and then renames must not
        # interleave with a put of the same name from another connection.
        self._lock = threading.Lock()
        self._versions = {}
        self.revision = 0
        self._commits = {}

    def version(self, name):
        """Library changes that invalidate a previously captured autosave for this name."""
        return self._versions.get(name.casefold(), 0)

    def _changed(self, name):
        self._versions[name.casefold()] = self.version(name) + 1
        self.revision += 1

    @contextmanager
    def _writing(self):
        with self._lock:
            if self.state_root is None:
                yield
                return
            os.makedirs(self.state_root, exist_ok=True)
            # The engine's startup seed can run while pedald is still following an old run.
            with open(os.path.join(self.state_root, ".preset.lock"), "a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield

    # ------------------------------------------------------------------ reading
    def names(self):
        """Every rig, sorted, without the resume files and anything staged."""
        try:
            entries = os.listdir(self.root)
        except OSError:
            return []
        return sorted(e[:-5] for e in entries
                      if e.endswith(".json") and not e.startswith(".") and e[:-5] not in RESERVED)

    def listing(self):
        rigs = []
        for name in self.names():
            try:
                st = os.stat(self._path(name))
            except OSError:
                continue
            rigs.append({"name": name, "modified": round(st.st_mtime, 3), "size": st.st_size,
                         "revision": self._revision(name, st)})
        return rigs

    @staticmethod
    def _revision(name, st):
        # Atomic replacements change the file generation even for identical JSON. ctime also
        # catches in-place changes and inode reuse, without hashing every preset on a listing.
        generation = (name, st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
        return hashlib.sha256(repr(generation).encode("utf-8")).hexdigest()

    def check_revision(self, name, expected):
        if expected is None:
            return
        try:
            current = self._revision(name, os.stat(self._path(name))) if self.find(name) == name else None
        except FileNotFoundError:
            current = None
        if expected != current:
            raise LibraryError(412, "This preset changed. Review the current library before trying again.")

    def _read_snapshot(self, name):
        check_name(name)
        try:
            with open(self._path(name), "rb") as handle:
                data = handle.read()
                revision = self._revision(name, os.fstat(handle.fileno()))
        except FileNotFoundError:
            raise LibraryError(404, f"no rig named '{name}'") from None
        except OSError as exc:
            raise LibraryError(500, f"cannot read '{name}': {exc.strerror}") from exc
        try:
            return json.loads(data), revision
        except ValueError as exc:
            raise LibraryError(500, f"'{name}' is not valid JSON: {exc}") from exc

    def _read(self, name):
        return self._read_snapshot(name)[0]

    def get(self, name, *, if_revision=None):
        if if_revision is None:
            return self.get_with_revision(name)[0]
        with self._writing():
            self._recover_name(name)
            self.check_revision(name, if_revision)
            return self.get_with_revision(name)[0]

    def get_with_revision(self, name):
        document, revision = self._read_snapshot(name)
        return without_preset_identity(document), revision

    def identify(self, name):
        """Return the durable identity and public document, migrating an existing preset on demand."""
        with self._writing():
            self._recover_name(name)
            document = self._read(name)
            if not isinstance(document, dict) or not isinstance(document.get("meta", {}), dict):
                raise LibraryError(500, f"'{name}' is not a rig document")
            identity = self._identity(document)
            if not valid_preset_id(identity):
                identity = uuid.uuid4().hex
                document.setdefault("meta", {})[PRESET_ID_KEY] = identity
                self._write(name, document)
            else:
                # Also covers a migration whose previous directory sync returned an error.
                self._sync_directory()
            return identity, without_preset_identity(document)

    @staticmethod
    def _identity(document):
        meta = document.get("meta") if isinstance(document, dict) else None
        return meta.get(PRESET_ID_KEY) if isinstance(meta, dict) else None

    def resolve_identity(self, identity):
        """Find the current name of an identified preset. An ambiguous identity is unresolved."""
        if not valid_preset_id(identity):
            return None
        with self._writing():
            match = None
            for name in self.names():
                try:
                    document = self._read(name)
                except LibraryError as exc:
                    if exc.status == 404:
                        continue
                    raise
                if self._identity(document) == identity:
                    if match is not None:
                        return None
                    match = name
            return match

    def replay_base(self, identity):
        """Read a coherent durable baseline, rechecking the identity after a rename or replacement."""
        name = self.resolve_identity(identity)
        if name is None:
            return None
        with self._writing():
            self._recover_name(name)
            try:
                document = self._read(name)
            except LibraryError as exc:
                if exc.status == 404:
                    return None
                raise
            if self._identity(document) != identity:
                return None
            history = self._read_history(name) or {"undo": [], "redo": []}
            return name, self.version(name), self._commits.get(name, 0), without_preset_identity(document), history

    def find(self, name):
        """The library's spelling of `name`, ignoring case, or None. Two rigs whose names differ
        only in case would be one file on a case-insensitive filesystem (the Mac's), so the
        library treats them as one name everywhere."""
        folded = name.casefold()
        for existing in self.names():
            if existing.casefold() == folded:
                return existing
        return None

    # ------------------------------------------------------------------ writing
    def _parse(self, name, body):
        check_name(name)
        if len(body) > self.max_bytes:
            raise LibraryError(413, f"a rig is at most {self.max_bytes} bytes")
        try:
            document = json.loads(body)
        except ValueError as exc:
            raise LibraryError(400, f"the body is not JSON: {exc}") from exc
        if not isinstance(document, dict):
            raise LibraryError(400, "a rig document is a JSON object")
        document = without_preset_identity(document)
        if "chains" not in document and "nodes" not in document:
            raise LibraryError(400, "a rig document has 'chains' (or a bare graph's 'nodes')")
        absolute = first_absolute_path(document)
        if absolute:
            raise LibraryError(400, f"a rig may not name the absolute path '{absolute}': name files "
                                    "relative to the library")
        given = document.get("name")
        if given is None:
            document["name"] = name
        elif given != name:
            raise LibraryError(400, f"the document is named '{given}', not '{name}'")
        return document

    def put(self, name, body, *, if_revision=None, if_absent=False):
        """Store a document under `name`, replacing one of that name. Returns whether it did."""
        document = self._parse(name, body)
        with self._writing():
            self._recover_name(name)
            existing = self.find(name)
            if if_absent and existing is not None:
                raise LibraryError(412, "This preset already exists. Review the current library before trying again.")
            if existing is not None and existing != name:
                raise LibraryError(409, f"the library already has '{existing}'")
            self.check_revision(name, if_revision)
            self._changed(name)
            if isinstance(document.get("meta", {}), dict):
                document.setdefault("meta", {})[PRESET_ID_KEY] = uuid.uuid4().hex
            if self.state_root is not None and os.path.isfile(self._history_path(name)):
                self._commit_pair(name, document, {"undo": [], "redo": []})
            else:
                self._write(name, document)
        return existing is not None

    def delete(self, name, *, if_revision=None):
        check_name(name)
        with self._writing():
            self._recover_name(name)
            self.check_revision(name, if_revision)
            path = self._path(name)
            try:
                os.unlink(path)
            except FileNotFoundError:
                raise LibraryError(404, f"no rig named '{name}'") from None
            self._changed(name)
            self._sync_directory()
            self._remove_history(name)

    def rename(self, name, to, *, if_revision=None):
        """Rename a rig: its file and its document's `name`. The new file is written in full
        before the old one goes, so a power cut leaves one of them, never neither."""
        check_name(name)
        check_name(to)
        with self._writing():
            existing = self.find(to)
            if existing is not None and existing != name:
                raise LibraryError(409, f"the library already has '{existing}'")
            self._recover_name(name)
            self._recover_name(to)
            self.check_revision(name, if_revision)
            document = self._read(name)
            self._changed(name)
            if to.casefold() != name.casefold():
                self._changed(to)
            if isinstance(document, dict):
                document["name"] = to
            history = self._read_history(name)
            if to.casefold() == name.casefold():
                # Only the case changes: on a case-insensitive filesystem (the Mac's) the new
                # path *is* the old file, so writing it and unlinking the old would delete the
                # rig. Rewrite it in place, then rename it to its new spelling.
                self._write(name, document)
                os.rename(self._path(name), self._path(to))
                self._sync_directory()
                if history is not None:
                    os.replace(self._history_path(name), self._history_path(to))
                    self._sync_directory(os.path.dirname(self._history_path(to)))
            else:
                if history is not None:
                    self._commit_pair(to, document, history)
                else:
                    self._write(to, document)
                    self._remove_history(to)
                os.unlink(self._path(name))
                self._sync_directory()
                self._remove_history(name)

    # ------------------------------------------------------------------ preset plus undo
    def _commit_directory(self):
        return os.path.join(self.state_root, "preset-commits")

    def _commit_path(self, name):
        key = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()
        return os.path.join(self._commit_directory(), key + ".json")

    def _write_history(self, name, history):
        path = self._history_path(name)
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        self._sync_directory(self.state_root)
        write_atomic_plain(path, json.dumps(history, ensure_ascii=False))

    def _history_path(self, name):
        return os.path.join(self.state_root, "history", name + ".json")

    def _read_history(self, name):
        if self.state_root is None:
            return None
        try:
            with open(self._history_path(name), encoding="utf-8") as handle:
                history = json.load(handle)
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise OSError(f"invalid preset history for '{name}': {exc}") from exc
        if (not isinstance(history, dict) or not isinstance(history.get("undo"), list)
                or not isinstance(history.get("redo"), list)):
            raise OSError(f"invalid preset history for '{name}'")
        return history

    def _remove_history(self, name):
        if self.state_root is None:
            return
        path = self._history_path(name)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        self._sync_directory(os.path.dirname(path))

    def _commit_pair(self, name, document, history):
        directory = self._commit_directory()
        os.makedirs(directory, exist_ok=True)
        self._sync_directory(self.state_root)
        path = self._commit_path(name)
        record = {"format": 1, "preset": document, "history": history}
        write_atomic_plain(path, json.dumps(record, ensure_ascii=False))
        self._publish_preset(path, name, document, history)

    def commit_preset(self, name, body, history, version, *, preset_id=None, baseline=None):
        """Return true after both projections are durable, or false for a stale library version."""
        document = self._parse(name, body)
        with self._writing():
            if self.version(name) != version or not os.path.isfile(self._path(name)):
                return False
            recovered = self._recover_name(name)
            identity = self._identity(self._read(name))
            if preset_id is not None and identity != preset_id:
                return False
            if valid_preset_id(identity) and isinstance(document.get("meta", {}), dict):
                document.setdefault("meta", {})[PRESET_ID_KEY] = identity
            record = {"format": 1, "preset": document, "history": history}
            if recovered == record:
                return True
            if baseline is not None and self._commits.get(name, 0) != baseline:
                return False
            self._commit_pair(name, document, history)
            return True

    def _publish_preset(self, path, name, document, history):
        self._write(name, document)
        self._write_history(name, history)
        self._commits[name] = self._commits.get(name, 0) + 1
        os.unlink(path)
        self._sync_directory(self._commit_directory())

    def _recover_name(self, name):
        if self.state_root is not None:
            return self._recover_preset(self._commit_path(name))

    def _recover_preset(self, path):
        try:
            with open(path, encoding="utf-8") as handle:
                record = json.load(handle)
        except FileNotFoundError:
            return
        except ValueError as exc:
            raise OSError(f"invalid preset commit {path}: {exc}") from exc
        try:
            document = record["preset"]
            name = check_name(document["name"])
            history = record["history"]
            undo, redo = history["undo"], history["redo"]
            if (record["format"] != 1 or self._commit_path(name) != path
                    or not isinstance(undo, list) or not isinstance(redo, list)
                    or len(undo) + len(redo) > MAX_STEPS):
                raise ValueError("unexpected preset commit format")
        except (KeyError, TypeError, ValueError, LibraryError) as exc:
            raise OSError(f"invalid preset commit {path}: {exc}") from exc
        # A previous attempt may have failed while syncing the record's directory.
        self._sync_directory(self._commit_directory())
        self._publish_preset(path, name, document, history)
        self.log(f"recovered the preset and undo history of '{name}'")
        return record

    def recover(self):
        """Finish interrupted commits before the service starts following the engine."""
        with self._writing():
            directory = self._commit_directory()
            try:
                entries = os.listdir(directory)
            except FileNotFoundError:
                return
            for entry in sorted(entries):
                if entry.endswith(".json"):
                    try:
                        self._recover_preset(os.path.join(directory, entry))
                    except OSError as exc:
                        self.log(f"could not recover preset commit: {exc}")

    # ------------------------------------------------------------------ files
    def _path(self, name):
        path = os.path.join(self.root, name + ".json")
        # check_name already rules out separators; this is the belt to its braces.
        if os.path.dirname(os.path.abspath(path)) != os.path.abspath(self.root):
            raise LibraryError(400, "a rig name names a file in the library")
        return path

    def _write(self, name, document):
        os.makedirs(self.root, exist_ok=True)
        path = self._path(name)
        staged = os.path.join(self.root, f".{name}.json.part")
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        with open(staged, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
        self._sync_directory()

    def _sync_directory(self, path=None):
        fd = os.open(self.root if path is None else path, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def rename_in_bank(bank, old, new):
    """`bank.json`'s banks with one rig renamed (or removed, when `new` is None)."""
    banks = bank.get("banks") if isinstance(bank, dict) else None
    if not isinstance(banks, list):
        return bank, False
    changed = False
    out = []
    for bank_entry in banks:
        # A bank is a list of rigs, or an object holding one (mapping.Mapping reads both).
        named = isinstance(bank_entry, dict) and isinstance(bank_entry.get("rigs"), list)
        entries = bank_entry["rigs"] if named else bank_entry
        if not isinstance(entries, list):
            out.append(entries)
            continue
        kept = []
        for entry in entries:
            if entry == old:
                changed = True
                if new is not None:
                    kept.append(new)
            else:
                kept.append(entry)
        if kept or not entries:
            out.append(dict(bank_entry, rigs=kept) if named else kept)
        else:
            changed = True  # a bank that held only the deleted rig goes with it
    result = dict(bank)
    result["banks"] = out
    return result, changed
