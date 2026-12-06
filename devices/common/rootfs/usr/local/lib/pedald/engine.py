"""engine.py — pedald's client for namchaind's control protocol, over TCP.

The service asks the engine what it is doing, loads a rig by name and asks for a library
rescan; this module is how it asks, and nothing else in pedald sees a socket.  TCP rather
than the Unix socket because a Unix-socket reply is one datagram, about 208 KiB on Linux,
and `engine.assets` or `engine.schema` is near 1 MB once the library is real
(docs/daemon.md, "Two transports"; docs/pedal-service.md).

The wire, and why this is shaped the way it is:

- Every message in either direction is a 4-byte little-endian length prefix followed by one
  JSON object; a reply may be up to 16 MiB.  Bytes arrive split or coalesced, so a message
  is reassembled from its prefix and never taken to be one `recv` (docs/daemon.md, "The
  wire, byte for byte").
- A request carries an `id`, which the daemon echoes.  This client has one request in
  flight at a time and refuses a reply that carries any other id.
- On TCP nothing but `engine.hello` is answered before the token has been presented, so a
  connection is authenticated as it is opened and a reconnect presents the token again.  A
  rig change outliving the engine's idle close is therefore a detail, not an outage.
- A refusal (`ok: false`) is the engine's answer rather than a transport failure, and is
  never retried; a connection that is missing, closed or broken is replaced once.

Standard library only, and only what `python3-minimal` has on the Core host: `socket`,
`json`, `struct`, `time`.  Nothing is imported from the rest of pedald.

The token is the caller's business.  `namchaind.json` names `/etc/namchain/token` and the
service reads it; this module opens no file and holds no default secret.

One client belongs to one thread.  The request counter and the receive buffer are shared
state, so two threads on one client would interleave a request with somebody else's reply;
give each thread its own client.  The service is single-threaded by design.
"""

import json
import socket
import struct
import time

#: The protocol this client speaks.  The daemon accepts 1..its own version and answers with
#: the version it speaks (docs/daemon.md, "The control protocol").
PROTOCOL = 2

#: The largest reply this client will reassemble, the daemon's own kMaxReplyBytes.  The
#: prefix is believed only up to this, so a corrupt one cannot make the client allocate
#: without bound; past it the stream is dropped, because a framing error cannot be
#: resynchronised.
MAX_REPLY_BYTES = 16 * 1024 * 1024

_HEADER = struct.Struct("<I")
_CHUNK = 1 << 16


class EngineError(Exception):
    """The engine refused, the reply was malformed, or the engine could not be asked.

    `code` is the daemon's own code (`unknown_method`, `rig_not_found`, `unauthorized`, …)
    when the engine answered, and `engine_unreachable` when it did not — which is the
    distinction a caller acts on.  `message` is the daemon's prose, or ours.
    """

    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


class EngineClient:
    """One connection to namchaind's TCP control port, reused for as many calls as asked.

    The connection is authenticated when it is opened, as the daemon requires, and
    `hello()` returns the answer it was authenticated with rather than making a second
    request.  A later `call()` refreshes that answer if it had to replace a dead
    connection.
    """

    def __init__(self, host="127.0.0.1", port=47810, token=None, timeout=5.0, client=None):
        self.client = client    # the name this connection's changes carry in `origin`
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout
        self._sock = None
        self._buf = bytearray()
        self._hello = None
        self._next_id = 1

    # ------------------------------------------------------------------ the protocol

    def call(self, method, **params):
        """Send one request and return the reply body.

        Raises `EngineError` for a refusal, a protocol error or an unreachable engine, and
        nothing else.  `timeout` bounds the whole call: connect, write and read together.
        """
        deadline = time.monotonic() + self.timeout
        request_id, reply = self._exchange(method, params, deadline)
        return self._reply(reply, request_id)

    def hello(self):
        """The engine's account of itself: role, version, protocol, features, transport.

        This is the answer the current connection was authenticated with, so it costs no
        round trip on a client that is already connected; the first call on a fresh client
        opens the connection and asks.
        """
        if self._hello is None:
            try:
                self._connect(time.monotonic() + self.timeout)
            except OSError as exc:
                raise self._unreachable(exc)
        return self._hello

    def status(self):
        """Device state, rig and generation, block timings, health (docs/daemon.md)."""
        return self.call("engine.status")

    def guarded_master_mute(self, muted, *, after=None):
        """Confirm a master mute or restore against the receipt that set it."""
        rig = self.call("rig.get")
        hello = self.hello()
        if "conditional_master_mute" not in hello.get("features", ()):
            raise EngineError("unsupported", "this engine cannot guard a master mute restoration")
        if after is not None and after["engine_run_id"] != hello["engine_run_id"]:
            raise EngineError("stale_run", "the engine restarted after the measurement mute")
        issued = self.call("rig.live.permit", if_load=rig["load_id"], if_seq=rig["seq"], ttl_ms=250)
        if self.hello() != hello:
            raise EngineError("outcome_unknown", "the mute connection changed during admission")
        identity = {"engine_run_id": hello["engine_run_id"], "connection": hello["connection"],
                    "request": self._next_id}
        params = {"mute": muted, "live": {"permit": issued["permit"], "request": identity["request"]}}
        if after is not None:
            params.update(engine_run_id=after["engine_run_id"], if_mute_revision=after["mute_revision"])
        stop = time.monotonic() + 0.35
        try:
            reply_id, frame = self._attempt("engine.mute", params, stop)
            reply = self._reply(frame, reply_id)
        except OSError:
            self.close()
            reply = {"status": "queued"}
        while reply.get("status") == "queued" and time.monotonic() < stop:
            reply = self.live_outcome(identity)
            if reply.get("status") == "queued":
                time.sleep(0.005)
        if reply.get("status") != "applied":
            state = reply.get("status", "unknown")
            raise EngineError("outcome_unknown" if state == "queued" else state,
                              "the renderer did not confirm the master mute")
        return {**reply, "engine_run_id": hello["engine_run_id"]}

    def output_bypass(self, on=None, *, toggle=False, **scope):
        if on is None and not toggle and not scope:
            return self.call("engine.output_bypass")
        params = dict(scope)
        if toggle:
            params["toggle"] = True
        elif on is not None:
            params["on"] = on
        # A lost receipt can leave the route queued. Observe it instead of resending.
        deadline = time.monotonic() + min(self.timeout, 0.25)
        try:
            if "hold" in scope or "release" in scope:
                self._connect(deadline)
                if "output_bypass_hold" not in self._hello.get("features", ()):
                    raise EngineError("unsupported", "this engine does not support momentary output bypass")
            request_id, reply = self._attempt("engine.output_bypass", params, deadline)
        except OSError as exc:
            self.close()
            raise EngineError("outcome_unknown", "could not confirm the output route request") from exc
        return self._reply(reply, request_id)

    def effect_hold(self, **scope):
        deadline = time.monotonic() + min(self.timeout, 0.25)
        try:
            self._connect(deadline)
            if "effect_bypass_hold" not in self._hello.get("features", ()):
                raise EngineError("unsupported", "this engine does not support momentary effect bypass")
            request_id, reply = self._attempt("rig.effect_hold", scope, deadline)
        except OSError as exc:
            self.close()  # a possibly queued hold is cancelled by the renderer on connection loss
            raise EngineError("outcome_unknown", "could not confirm the effect hold request") from exc
        return self._reply(reply, request_id)

    def rig_get(self):
        """The rig the engine is running, as the engine parsed and lowered it."""
        return self.call("rig.get")

    def playback_checkpoint(self):
        """Read a playback document once its published changes have reached the renderer."""
        if "rig_checkpoint" not in self.hello().get("features", []):
            return None
        try:
            return self.call("rig.get", checkpoint=True)
        except EngineError as exc:
            if exc.code == "busy":
                return None
            raise

    def rig_load(self, rig, tag=None, *, edit_recall=None):
        """Load a rig by name, resolved under the daemon's `rigs_root`.

        `lite_first` asks for P8's two-step publish: the document's **Lite** goes first — it
        compiles in about a third of the time, and the owner cannot hear a Lite standing in for a
        Full — and the engine compiles the Full behind it, replays the input into it and crossfades
        it in. It is what stops a press waiting for a Full's compile, so the service asks for it on
        every publish rather than only when it has decided the rig is heavy.

        **Asking unconditionally is safe, and that is the engine's rule rather than this caller's
        belief** (namchain `Daemon::switch_to`, `publish_lite_first`): a rig that is *warm* is
        answered `switched: warm` with `lite_first: false` and no publish at all, because a handover
        is already faster than any Lite compile; a document with nothing to trim is answered
        `full.state: nothing_to_trim`; and a rig the budget would trim anyway gains nothing. Only
        the cold path that has a Full to compile behind a Lite uses it. The reply carries what
        happened (`lite_first`, `lite`, `full`) and `engine.status.cost.lite_first` stays true while
        the Lite is standing in — which is what `engine.lite_pending` reports.
        """
        return self._select("rig.load", edit_recall, rig=rig, lite_first=True, **_tagged(tag))

    def rig_cost(self, rig):
        """What a rig would cost on this device, without playing or compiling it.

        The engine costs the document exactly as a publish would — the same table, the same
        headroom and the same Full→Lite trimming — on a copy it throws away, so a caller
        learns the verdict for a rig nobody has loaded. The reply is
        `{"cost": {...}, "slimmed_models": [...], "missing_assets": [...]}`, and the cost
        object's own words are the engine's (`fits`, `trimmed` or `over`); nothing here
        interprets them. This is the service's only cost model (D9): pedald never reads
        cost.json and never sums a cost itself.
        """
        return self.call("rig.cost", rig=rig)

    def rig_warm(self, rig):
        """Hold a rig ready to switch to: compiled, prewarmed and rendering on another core.

        The reply is the engine's acknowledgement rather than the warmth itself —
        `rig`, `name`, `doc`, `core`, `generation` and a `cost` object like `rig.cost`'s, with
        `state` `warming` until the document has rendered its first block and `warm` after that.
        `engine.status.warm` is the authority for what is warm *now*; this only says the engine
        took it. Warming **displaces** whatever was warm (the engine holds one warm set), and
        `replaced` names the rig that left — which is how the rig a footswitch no longer reaches
        stops being warm, without a second call.

        The refusals a caller acts on: `warm_disabled` (this device configures no `warm_cpus`,
        so warming is off — a configuration, not a fault), `warm_full` (nothing free to warm),
        and the four a publish answers with — `rig_not_found`, `asset_missing`, `over_budget`
        and `compile_failed` — because a rig that could not play could not be switched to either.
        """
        return self.call("rig.warm", rig=rig)

    def rig_cool(self, rig=None):
        """Stop holding a rig warm; with no rig, cool whatever is warm.

        The reply is `cooled`: the rigs that stopped being warm, empty when none were, which is
        the state the caller asked for rather than an error. A *named* rig that is not the warm
        one is refused (`warm_not_ready`) rather than obeyed, so "nothing should be warm" is
        asked with no rig at all — that form is right even when the caller's belief is stale.
        """
        if rig is None:
            return self.call("rig.cool")
        return self.call("rig.cool", rig=rig)

    def rig_switch(self, rig, fallback=True, tag=None, trigger_ns=None, trigger_source=None, *, edit_recall=None):
        """Make a rig audible: a handover when it is warm, a publish when it is not.

        This is what a footswitch press asks for. A warm rig answers `switched` `warm` with
        `handover_blocks` and `fade_ms` and costs no compile; a rig that is not warm is loaded
        and crossfaded exactly as `rig.load` does it — with `fallback`, which is the engine's own
        default, because a press must never end in silence — and answers `switched` `cold` with
        the `reason`. With `fallback` false the engine refuses (`warm_not_ready`) instead of
        loading, for a client that would rather not switch at all.

        One refusal is about the device rather than the rig: `warm_disabled` means this device
        has no `warm_cpus` and the engine's switch is off *entirely* — it will not fall back
        either — so a caller that must make sound asks for `rig_load` on that one code.

        `lite_first` rides along on the same terms as \ref rig_load: a press that cold-loads a rig
        is the case P8 exists for, because it is the press that would otherwise wait for a Full's
        compile. A warm rig ignores it and says so (`switched: warm`, `lite_first: false`) rather
        than obeying it, so asking on every press is safe.
        """
        params = _tagged(tag)
        if trigger_ns is not None:
            params["trigger_ns"] = int(trigger_ns)
        if trigger_source:
            params["trigger_source"] = str(trigger_source)
        return self._select("rig.switch", edit_recall, rig=rig, fallback=bool(fallback), lite_first=True, **params)

    def record_mark(self, label, trigger_ns=None):
        """Record a named trace marker on namchaind while engine.record(trace=True) is running."""
        params = {"action": "mark", "label": str(label)}
        if trigger_ns is not None:
            params["trigger_ns"] = int(trigger_ns)
        return self.call("engine.record", **params)

    def rig_apply(self, document, tag=None, if_seq=None, if_load=None):
        """Publish a whole document. A stale `if_seq` is the refusal `conflict`, and nothing changes."""
        return self.call("rig.apply", document=document, **_tagged(tag, if_seq, if_load))

    def rename_playing(self, name, *, load, seq):
        """Project a library rename onto the playing load without replacing the render plan."""
        if "rig_rename" not in self.hello().get("features", []):
            return None
        params = _tagged("rename", seq, load)
        params["name"] = name
        try:
            request_id, reply = self._attempt("rig.rename", params, time.monotonic() + self.timeout)
        except OSError as exc:
            self.close()
            raise EngineError("outcome_unknown", "could not confirm the playing preset was renamed") from exc
        return self._reply(reply, request_id)

    def start_effect_toggle(self, element, *, load, seq, deadline_ns, remaining):
        params = _tagged("perf:block", seq, load)
        params["element"] = element
        return self._start_document("rig.effect_toggle", params, load, seq, deadline_ns, remaining)

    def start_tuner(self, *, on, muted, load, seq, deadline_ns, remaining):
        params = _tagged("tuner")
        params.update(on=on, muted=muted)
        return self._start_document("engine.tuner", params, load, seq, deadline_ns, remaining)

    def rig_activate(self, document, tag, if_load, *, edit_recall=None):
        """Select a working preset from memory and give it a fresh load, even under the same name."""
        if "rig_apply_activate" not in self.hello().get("features", []):
            raise EngineError("working_load_unavailable", "the current engine cannot select an unsaved preset")
        if not if_load:
            raise EngineError("stale_load", "no observed load for selecting the working preset")
        return self._select("rig.apply", edit_recall, document=document, activate=True,
                            **_tagged(tag, None, if_load))

    def start_selection(self, rig, *, load, seq, deadline_ns, remaining, tag, trigger_ns,
                        trigger_source, document=None, edit_recall=None):
        """Submit one timed activation. Return its identity even if its receipt is lost."""
        params = _tagged(tag, None, load)
        if edit_recall is not None:
            params["edit_recall"] = edit_recall
        if document is None:
            method = "rig.switch"
            params.update(rig=rig, fallback=True, lite_first=True, trigger_source=trigger_source)
            if trigger_ns is not None:
                params["trigger_ns"] = trigger_ns
        else:
            method = "rig.apply"
            params.update(document=document, activate=True, lite_first=True)
        return self._start_document(method, params, load, seq, deadline_ns, remaining)

    def start_history(self, document, *, load, seq, deadline_ns, remaining, head, direction):
        params = _tagged(direction, seq, load)
        params["document"] = document
        return self._start_document("rig.apply", params, load, seq, deadline_ns, remaining,
                                    history={"head": head, "direction": direction})

    def _start_document(self, method, params, load, seq, deadline_ns, remaining, *, history=None):
        stop = time.monotonic() + min(remaining, 0.04)
        scope = {"if_load": load, "if_seq": seq, "ttl_ms": max(1, min(1000, int(remaining * 1000)))}
        try:
            self._connect(stop)
            permit_id, permit = self._attempt("rig.live.permit", scope, stop)
            try:
                permit = self._reply(permit, permit_id)["permit"]
            except EngineError as exc:
                if exc.code != "conflict" or history is not None:
                    raise
                # Expression or an edit may have advanced the revision of the same outgoing load.
                read_id, snapshot = self._attempt("rig.get", {}, stop)
                snapshot = self._reply(snapshot, read_id)
                if snapshot["load_id"] != load:
                    raise EngineError("stale_load", "the playing preset changed") from exc
                scope["if_seq"] = snapshot["seq"]
                permit_id, permit = self._attempt("rig.live.permit", scope, stop)
                permit = self._reply(permit, permit_id)["permit"]
        except OSError as exc:
            self.close()
            raise self._unreachable(exc) from exc
        identity = {"engine_run_id": self._hello["engine_run_id"],
                    "connection": self._hello["connection"], "request": self._next_id}
        params["live"] = {"request": identity["request"], "permit": permit, "deadline_ns": deadline_ns}
        if history is not None:
            params["live"]["history"] = history
        try:
            request_id, reply = self._attempt(method, params, stop)
            self._reply(reply, request_id)
        except OSError:
            self.close()
        except EngineError as exc:
            if exc.code != "protocol_error":
                raise
        return identity

    def selection_outcome(self, identity, *, cancel=False):
        return self.live_outcome(identity, method="rig.live.cancel_selection" if cancel else "rig.live.outcomes")

    def live_outcome(self, identity, *, method="rig.live.outcomes"):
        try:
            request_id, reply = self._attempt(method, identity, time.monotonic() + 0.025)
        except OSError as exc:
            self.close()
            raise self._unreachable(exc) from exc
        return self._reply(reply, request_id)

    def _select(self, method, edit_recall, **params):
        if edit_recall is None:
            return self.call(method, **params)
        params["edit_recall"] = edit_recall
        # Losing the response can leave the preset selected. Repeating the request could create a
        # second load, so let the follower read the result rather than submitting the intent again.
        try:
            request_id, reply = self._attempt(method, params, time.monotonic() + self.timeout)
        except OSError as exc:
            self.close()
            raise EngineError("outcome_unknown", "could not confirm which preset was selected") from exc
        return self._reply(reply, request_id)

    def rig_patch(self, ops, chain=None, tag=None, if_seq=None, if_load=None):
        """Change the running document, all or nothing (docs/transitions.md)."""
        params = _tagged(tag, if_seq, if_load)
        if chain is not None:
            params["chain"] = chain
        return self.call("rig.patch", ops=ops, **params)

    def physical_params(self, ops, chain, if_load):
        """Publish mapped UART samples for one chain using local renderer priority when available."""
        if "live_params" not in self.hello().get("features", []):
            return self.rig_patch(ops, chain=chain, tag="perf:param", if_load=if_load)
        for op in ops:
            params = _tagged("perf:param", None, if_load)
            if chain is not None:
                params["chain"] = chain
            params.update(ops=[op], live={"request": self._next_id, "physical": True})
            try:
                request_id, reply = self._attempt("rig.patch", params, time.monotonic() + self.timeout)
            except OSError as exc:
                # A lost receipt can leave a queued edit. Never resubmit it on another connection.
                raise self._unreachable(exc) from exc
            self._reply(reply, request_id)

    def read_frame(self, wait):
        """The next message on this connection, whichever it is: a subscriber's way of reading. A
        `TimeoutError` loses nothing, since what has arrived of a message stays in the buffer."""
        return self._read_reply(time.monotonic() + wait)

    def assets(self, refresh=False):
        """The model and impulse-response library; `refresh` rescans the roots first."""
        return self.call("engine.assets", refresh=bool(refresh))

    def close(self):
        """Drop the connection if there is one.  The client is usable again afterwards."""
        self._disconnect()

    # ------------------------------------------------------------------ the wire

    def _request(self, method, params):
        """One request as a frame, with the id its reply will be matched by."""
        request = dict(params)
        request["method"] = method
        request["id"] = str(self._next_id)
        self._next_id += 1
        try:
            body = json.dumps(request, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            # A parameter that cannot be JSON is the caller's bug, not the engine's answer.
            raise EngineError("bad_request", "%s: %s" % (method, exc))
        return request["id"], _HEADER.pack(len(body)) + body

    def _exchange(self, method, params, deadline):
        """Put one request on a live, authenticated connection and read its reply.

        A connection that is missing, closed or broken is replaced once.  A refusal from
        the engine is not a failure and never reaches here — `_reply` raises it after the
        exchange has succeeded — so it is not retried.
        """
        try:
            return self._attempt(method, params, deadline)
        except OSError:
            self._disconnect()              # the connection died; the retry opens another
        try:
            return self._attempt(method, params, deadline)
        except OSError as exc:
            raise self._unreachable(exc)

    def _attempt(self, method, params, deadline):
        """One connect, one request, one reply.  Transport failures come out as OSError."""
        self._connect(deadline)
        request_id, frame = self._request(method, params)
        self._send(frame, deadline)
        return request_id, self._read_reply(deadline)

    def _connect(self, deadline):
        """Open and authenticate the connection if there is none.

        On TCP an unauthenticated connection may say only `engine.hello`, so this is not
        optional politeness: a reconnect that skipped it would be transparent in name only.
        The hello is built here, after the connection exists, so the ids the daemon sees
        follow the order they were sent in.
        """
        if self._sock is not None:
            return
        sock = socket.create_connection((self.host, self.port), self._left(deadline))
        # One small request per call, and the reply to it is what a knob stream waits on:
        # Nagle would hold the request for the previous reply's ack.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        try:
            params = {"protocol": PROTOCOL}
            if self.token is not None:
                params["token"] = self.token
            if self.client is not None:
                params["client"] = {"name": self.client}
            request_id, frame = self._request("engine.hello", params)
            self._send(frame, deadline)
            self._hello = self._reply(self._read_reply(deadline), request_id)
        except (EngineError, OSError):
            # An unauthenticated or broken connection is no use to anyone, so leave none.
            self._disconnect()
            raise

    def _send(self, frame, deadline):
        self._sock.settimeout(self._left(deadline))
        self._sock.sendall(frame)

    def _read_reply(self, deadline):
        """One framed reply, reassembled from the prefix however it was delivered."""
        while len(self._buf) < _HEADER.size:
            self._fill(deadline)
        (length,) = _HEADER.unpack_from(self._buf)
        if length > MAX_REPLY_BYTES:
            self._protocol_error("a reply of %d bytes is past the %d-byte limit"
                                 % (length, MAX_REPLY_BYTES))
        while len(self._buf) < _HEADER.size + length:
            self._fill(deadline)
        body = bytes(self._buf[_HEADER.size:_HEADER.size + length])
        del self._buf[:_HEADER.size + length]
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            self._protocol_error("the reply is not JSON: %s" % exc)

    def _fill(self, deadline):
        """More bytes into the buffer, or a transport failure if the stream has ended."""
        self._sock.settimeout(self._left(deadline))
        chunk = self._sock.recv(_CHUNK)
        if not chunk:
            # EOF: the peer closed.  A socket error rather than a protocol error, because
            # reconnecting is exactly what resolves it.
            raise ConnectionResetError("the engine closed the connection")
        self._buf += chunk

    def _reply(self, reply, request_id):
        """The body of the reply to this call, or the error it carries.

        A refusal leaves the connection alone — the daemon keeps it open, and so do we.  A
        protocol error does not: a stream that misdescribed itself is not worth the next
        request, and a fresh connection re-establishes what it should be.
        """
        if not isinstance(reply, dict):
            self._protocol_error("the reply is not a JSON object")
        if str(reply.get("id")) != request_id:
            self._protocol_error("the reply carries id %r, not %r" % (reply.get("id"), request_id))
        if reply.get("ok") is True:
            return reply
        error = reply.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            raise EngineError(error["code"], str(error.get("message", "")))
        self._protocol_error("the reply is neither ok nor an error object")

    def _protocol_error(self, message):
        """Refuse, and drop the connection the message came from.  Never returns."""
        self._disconnect()
        raise EngineError("protocol_error", message)

    def _disconnect(self):
        sock, self._sock = self._sock, None
        self._buf.clear()
        self._hello = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _unreachable(self, exc):
        """A transport failure as the error a caller can act on; drops the connection."""
        self._disconnect()
        return EngineError("engine_unreachable", _reason(exc, self.host, self.port))

    @staticmethod
    def _left(deadline):
        """What is left of this call's timeout, as the next socket timeout."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the call timed out")
        return left


def _tagged(tag=None, if_seq=None, if_load=None):
    params = {}
    if tag is not None:
        params["tag"] = tag
    if if_seq is not None:
        params["if_seq"] = if_seq
    if if_load is not None:
        params["if_load"] = if_load
    return params


def _reason(exc, host, port):
    """What went wrong, and to what: the message a caller sees for an unreachable engine."""
    if isinstance(exc, TimeoutError):
        return "%s:%d did not answer in time" % (host, port)
    return "%s:%d: %s" % (host, port, exc)
