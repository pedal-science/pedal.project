"""Publish captured preset and history revisions away from the control loop."""

from dataclasses import dataclass
import json
import queue
import threading
import time

from .library import LibraryError


@dataclass(frozen=True)
class PresetRevision:
    name: str
    version: int
    load_id: str | None
    seq: int
    document: dict
    history: dict
    preset_id: str | None = None
    baseline: int | None = None

    def event(self):
        return {"rig": self.name, "load_id": self.load_id, "seq": self.seq}


@dataclass
class _Write:
    revision: PresetRevision
    retry_at: float = 0.0
    delay: float = 0.25
    error: str | None = None


class PresetWriter:
    """Keep the latest unsaved revision per preset and retry failures with bounded backoff."""

    def __init__(self, library, wake, log):
        self.library = library
        self.wake = wake
        self.log = log
        self.results = queue.SimpleQueue()
        self._condition = threading.Condition()
        self._pending = {}
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="pedald-presets", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        with self._condition:
            self._stopping = True
            self._condition.notify()
        self._thread.join(timeout=2)
        if self._thread.is_alive():
            self.log("preset writer did not finish before shutdown")

    def submit(self, revision):
        with self._condition:
            self._pending[revision.name] = _Write(revision)
            self._condition.notify()

    def pending(self, name):
        with self._condition:
            write = self._pending.get(name)
            if write is None or write.revision.version != self.library.version(name):
                return None, None
            return write.revision, write.error

    def _next(self):
        with self._condition:
            while True:
                if not self._pending:
                    if self._stopping:
                        return None
                    self._condition.wait()
                    continue
                write = min(self._pending.values(), key=lambda work: work.retry_at)
                wait = write.retry_at - time.monotonic()
                if self._stopping or wait <= 0:
                    return write
                self._condition.wait(wait)

    def _run(self):
        while (write := self._next()) is not None:
            revision = write.revision
            error = None
            try:
                body = json.dumps(revision.document, ensure_ascii=False).encode("utf-8")
                scope = {"preset_id": revision.preset_id} if revision.preset_id is not None else {}
                if revision.baseline is not None:
                    scope["baseline"] = revision.baseline
                saved = self.library.commit_preset(revision.name, body, revision.history, revision.version, **scope)
            except (OSError, LibraryError) as exc:
                saved, error = False, str(exc)

            with self._condition:
                if self._pending.get(revision.name) is not write:
                    # A newer capture already replaced this work.
                    continue
                if error is None or self._stopping:
                    del self._pending[revision.name]
                else:
                    write.retry_at = time.monotonic() + write.delay
                    write.delay = min(5.0, write.delay * 2)
                if saved or (error is not None and write.error != error):
                    self.results.put(("saved" if saved else "save_failed", revision, error))
                    self.wake()
                elif error is None and revision.preset_id is not None:
                    self.results.put(("stale", revision, None))
                    self.wake()
                write.error = error
