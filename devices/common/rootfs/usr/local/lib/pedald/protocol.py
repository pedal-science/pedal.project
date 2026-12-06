"""The Core-host end of the Pico link protocol.

`docs/uart-protocol.md` is the contract, and both ends speak **draft 2** since 2026-10-06,
version 2.1: every string is a `str8` — one length byte, then that many bytes — and a different
major version is refused with `ERROR` rather than half-spoken. Draft 1 (a string ran to the end
of the frame) is what the deployed pair spoke before that, and the wire here and the firmware's
move together; a half-swapped link is a version mismatch, not a garbled rig name.

A frame is

    0xA5 0x5A | type | len | payload | crc_lo | crc_hi

with CRC-16/CCITT-FALSE over `type`, `len` and `payload`, little-endian, and `len` at most
64. `Session` is the whole of the state: it decodes bytes from the link, answers `HELLO`
with `WELCOME` and `STATE`, acknowledges and dedupes `EVENT`s, answers `PING` with `PONG`,
and pings the Pico when the link has been quiet. It never raises on link input: a bad CRC
or a bad length drops the frame, and the decoder rescans from the byte after the first sync
byte so that a corrupted `len` cannot swallow the good frames behind it.

A session is re-established by **any** valid frame, not only by `HELLO`: the Pico, once its
session is up, never sends `HELLO` again, so a Core that dropped its half would otherwise
wait for it for ever while its own `PONG` replies kept the Pico up. See `feed()`.

Only the standard library is used, and only what the Core host's `python3-minimal` ships:
no `termios`, no sockets, no `hmac`. The UART itself (open, `stty`, `select`) belongs to
the caller, which hands `send` one complete frame to write.
"""

import os

# WELCOME's version. The firmware refuses a WELCOME from another major itself, and this end
# refuses a HELLO from one: the two ends move together, so a mismatch has to be loud
# (docs/uart-protocol.md, Session).
VERSION_MAJOR = 2
VERSION_MINOR = 1

# ERROR codes (docs/uart-protocol.md, Messages).
ERR_VERSION = 1

# Draft 2's BATTERY (0x0B) is deliberately absent: it belongs to Phase 4's battery meter, and
# until then both ends ignore an unknown type rather than half-decoding it.
HELLO, WELCOME, EVENT, ACK, STATE, PING, PONG, ERROR, LOG, CFG = range(0x01, 0x0B)

# CFG subcommands (Core -> Pico).
CFG_SLATE_PULSE = 0x01

SYNC = b"\xA5\x5A"
SYNC0 = SYNC[0]
MAX_PAYLOAD = 64

# The firmware copies at most this much of a STATE name (`NAME_MAX`, protocol.c); sending
# more would only be truncated at the other end.
NAME_MAX = 48

# STATE's flag bits (`PROTO_STATE_*` in the firmware; uart-protocol.md U7). Bit 1 is the
# *engine's* mute, not the relay: the relay is the Pico's, and the service only mirrors it.
STATE_AUDIO_READY = 1 << 0
STATE_ENGINE_MUTED = 1 << 1
STATE_HEALTH_MASK = 3 << 2
STATE_HEALTH_OK = 0 << 2
STATE_HEALTH_WARN = 1 << 2
STATE_HEALTH_ERROR = 2 << 2


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF, not reflected, no final xor.

    Check value: b"123456789" is 0x29B1.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def frame(msg_type: int, payload: bytes = b"") -> bytes:
    """One complete frame, sync pair and CRC included.

    The CRC covers `type`, `len` and `payload` (uart-protocol.md, U1). A payload the wire
    cannot carry is a caller's bug, and says so here rather than being dropped silently at
    the far end.
    """
    payload = bytes(payload)
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload of %d bytes exceeds %d" % (len(payload), MAX_PAYLOAD))
    body = bytes((msg_type, len(payload))) + payload
    crc = crc16(body)
    return SYNC + body + bytes((crc & 0xFF, crc >> 8))


def _byte_at(payload: bytes, index: int):
    """The payload's byte at `index`, or None if the frame is shorter than the field."""
    return payload[index] if index < len(payload) else None


def _int8_at(payload: bytes, index: int):
    """A signed byte: STATE's rig_index and bank are int8 and -1 means "none"."""
    value = _byte_at(payload, index)
    return None if value is None else (value - 256 if value > 127 else value)


def _truncate_utf8(text: str, limit: int) -> bytes:
    """`text` as UTF-8, at most `limit` bytes, never splitting a character."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return data
    # The cut can leave an incomplete sequence at the end; errors="ignore" drops it.
    return data[:limit].decode("utf-8", "ignore").encode("utf-8")


def str8(text: str, limit: int) -> bytes:
    """A string as the wire carries it: one length byte, then at most `limit` bytes of UTF-8.

    Every string in draft 2 is one of these, so any message can grow a field at its end and a
    receiver ignores what it does not know (`uart-protocol.md`, U2).
    """
    data = _truncate_utf8(text, min(int(limit), 255))
    return bytes((len(data),)) + data


def str8_at(payload: bytes, index: int):
    """The `str8` starting at `index`, or None if the payload ends before the string does."""
    length = _byte_at(payload, index)
    if length is None:
        return None
    data = payload[index + 1:index + 1 + length]
    if len(data) < length:
        return None
    return data.decode("utf-8", "replace")


class Session:
    """One run of the link, from the first `HELLO` to the silence that ends it.

    `send` is called with one complete frame and must put those bytes on the UART. Time
    comes from `tick()`; `feed()` has no clock of its own and stamps what it decodes with
    the time last given to `tick()` (or to `__init__`).
    """

    def __init__(self, send, *, service_version="pedald 0.1", heartbeat_ms=250,
                 link_down_ms=1000, now_ms=0):
        self._send = send
        self._service_version = service_version
        self._heartbeat_ms = int(heartbeat_ms)
        self._link_down_ms = int(link_down_ms)
        self._now_ms = int(now_ms)
        self._last_rx_ms = self._now_ms
        self._last_tx_ms = self._now_ms
        self._up = False
        self._generation = 0
        self._input_nonce = 0
        self._ping_nonce = 0
        # The seq of the last EVENT applied in this session. One EVENT is in flight at a
        # time, so a retransmit of that one is the only duplicate that can arrive; keeping
        # the last seq rather than a set stops an 8-bit seq that wraps from being mistaken
        # for a duplicate (uart-protocol.md, Reliability).
        self._last_event_seq = None
        self._rx = bytearray()
        # The current STATE, remembered for the resend that follows a re-established
        # session. The default is "nothing to say": no flags, no rig.
        self._state = (0, -1, -1, 0, "")
        # Counters, as the firmware keeps them: what the service's health line reports.
        self.frames_ok = 0
        self.frames_bad = 0

    # ------------------------------------------------------------------ state
    @property
    def session_up(self) -> bool:
        return self._up

    @property
    def input_session(self):
        return self._generation if self._up else None

    # ------------------------------------------------------------------ input
    def feed(self, data: bytes) -> list[dict]:
        """Decode what arrived, act on it, and report it. Never raises on link input.

        Each decoded frame yields one dict: `{"type": ..., ...}` with the frame's fields,
        e.g. `{"type": EVENT, "seq": 3, "source": 1, "kind": 0x10, "a": 80, "b": 127}` or
        `{"type": PONG, "nonce": 7}`. A repeated EVENT is acknowledged again but reported
        only once; an unknown type is ignored.
        """
        out = []
        for msg_type, payload in self._decode(bytes(data)):
            self.frames_ok += 1
            # Any valid frame is proof of life, whatever its type (Session, step 3).
            self._last_rx_ms = self._now_ms
            # ... and if we think the session is down, it is also proof that the Pico thinks
            # otherwise. That asymmetry is not hypothetical: once its own session is up, the
            # firmware never sends HELLO again — it holds the session open with PINGs (250 ms)
            # and answers ours — so a Core that ever drops its half waits for a HELLO that
            # cannot come, while its PONG replies keep the Pico up for ever. Measured on the
            # bench, 2026-10-04: the Pico read session=1 and `pong` lines while /status read
            # session false, with no way back. Re-WELCOME instead; the firmware's WELCOME
            # handler is idempotent. HELLO is the one exception: it is the handshake itself,
            # and `_handle` answers it — or refuses its version — rather than auto-starting.
            if not self._up and msg_type != HELLO:
                self._start_session()
            out.extend(self._handle(msg_type, payload))
        return out

    def _decode(self, data: bytes):
        """Frames out of the byte stream, mirroring the firmware's parser and its resync."""
        self._rx += data
        frames = []
        while True:
            start = self._rx.find(SYNC)
            if start < 0:
                # A sync byte at the very end may be the first half of a pair split across
                # feeds; anything before it can never start a frame.
                if self._rx and self._rx[-1] == SYNC0:
                    del self._rx[:-1]
                else:
                    del self._rx[:]
                break
            if start:
                del self._rx[:start]
            if len(self._rx) < 4:
                break

            length = self._rx[3]
            if length > MAX_PAYLOAD:
                # Rescan from the byte after the first sync byte, so the good frames
                # behind a corrupted length still arrive (Framing; U3).
                self.frames_bad += 1
                del self._rx[0]
                continue

            total = 4 + length + 2
            if len(self._rx) < total:
                break
            want = self._rx[4 + length] | (self._rx[5 + length] << 8)
            if crc16(self._rx[2:4 + length]) == want:
                frames.append((self._rx[2], bytes(self._rx[4:4 + length])))
                del self._rx[:total]
            else:
                self.frames_bad += 1
                del self._rx[0]
        return frames

    def _handle(self, msg_type: int, payload: bytes) -> list[dict]:
        """Act on one valid frame and decode it for the caller."""
        if msg_type == HELLO:
            if _byte_at(payload, 0) != VERSION_MAJOR:
                return self._refuse_version(payload)
            # A HELLO is the Pico (re)starting the handshake: at boot, then once a second while
            # it has no session — and never again once it is up. Answer every one of them.
            # WELCOME is idempotent at the far end, and a Core that answered only the first
            # could wait for ever after a Pico reboot, because the HELLOs themselves keep this
            # end's link timer alive (Session).
            self._start_session()
            return [self._hello(payload)]

        if msg_type == EVENT:
            return self._event(payload)

        if msg_type == PING:
            nonce = payload[:1]
            if nonce:
                self._write(frame(PONG, nonce))
            return [{"type": PING, "nonce": nonce[0] if nonce else None}]

        if msg_type == PONG:
            return [{"type": PONG, "nonce": _byte_at(payload, 0)}]

        if msg_type == ACK:
            return [{"type": ACK, "seq": _byte_at(payload, 0)}]

        if msg_type == WELCOME:
            return [{
                "type": WELCOME,
                "major": _byte_at(payload, 0),
                "minor": _byte_at(payload, 1),
                "heartbeat_ms": (payload[2] | (payload[3] << 8)) if len(payload) >= 4 else None,
                "service": str8_at(payload, 4),
            }]

        if msg_type == STATE:
            return [{
                "type": STATE,
                "flags": _byte_at(payload, 0),
                "rig_index": _int8_at(payload, 1),
                "bank": _int8_at(payload, 2),
                "bank_size": _byte_at(payload, 3),
                "name": str8_at(payload, 4),
            }]

        if msg_type == ERROR:
            return [{
                "type": ERROR,
                "code": _byte_at(payload, 0),
                "text": str8_at(payload, 1),
            }]

        if msg_type in (LOG, CFG):
            return [{"type": msg_type}]

        # An unknown type is ignored: a newer minor may add one, and a payload may grow
        # extra bytes at its end.
        return []

    @staticmethod
    def _hello(payload: bytes) -> dict:
        return {
            "type": HELLO,
            "major": _byte_at(payload, 0),
            "minor": _byte_at(payload, 1),
            "caps": (payload[2] | (payload[3] << 8)) if len(payload) >= 4 else None,
            "fw": str8_at(payload, 4),
        }

    def _event(self, payload: bytes) -> list[dict]:
        if len(payload) < 5:
            return []
        scoped = len(payload) >= 19
        if scoped and int.from_bytes(payload[11:19], "little") != self._input_nonce:
            return []  # bytes from the previous handshake cannot be acknowledged as new input
        seq = _byte_at(payload, 0)
        if seq is not None:
            # A repeat is acknowledged again: the Pico is retrying because it never saw
            # the first ACK, and saying so again is what stops the retry.
            self.send_ack(seq)
        if seq is None or seq == self._last_event_seq:
            return []
        self._last_event_seq = seq
        event = {
            "type": EVENT,
            "seq": seq,
            "input_session": self.input_session,
            "source": _byte_at(payload, 1),
            "kind": _byte_at(payload, 2),
            "a": _byte_at(payload, 3),
            "b": _byte_at(payload, 4),
        }
        if scoped:
            event["scoped_input"] = True
        if len(payload) >= 11 and payload[5:7] == b"\xff\xff":
            event["edge_age_us"] = int.from_bytes(payload[7:11], "little")
        elif len(payload) >= 7:
            event["edge_age_us"] = payload[5] | (payload[6] << 8)
        return [event]

    # ------------------------------------------------------------------ session
    def _start_session(self):
        """WELCOME, then the current STATE, then the link is up (Session, steps 2 and 3)."""
        self._up = True
        self._generation += 1
        self._input_nonce = int.from_bytes(os.urandom(8), "little") or 1
        # The dedupe belongs to the session: a Pico that reboots starts its seq again.
        self._last_event_seq = None
        self._last_tx_ms = self._now_ms
        self._write(frame(WELCOME, bytes((VERSION_MAJOR, VERSION_MINOR,
                                          self._heartbeat_ms & 0xFF, self._heartbeat_ms >> 8))
                          + str8(self._service_version, MAX_PAYLOAD - 13) + self._input_nonce.to_bytes(8, "little")))
        self._emit_state()

    def _refuse_version(self, payload: bytes) -> list:
        """ERROR and no session: a different major is a protocol error (Session).

        The link stays usable for the next HELLO — a Pico hunting for a service sends one a
        second — but nothing else is answered, so a half-swapped pair goes quiet and shows a
        fault instead of trading frames one end cannot read.
        """
        theirs = "%s.%s" % (_byte_at(payload, 0), _byte_at(payload, 1))
        text = "service speaks %d.%d, Pico %s" % (VERSION_MAJOR, VERSION_MINOR, theirs)
        self._drop_session()
        self._write(frame(ERROR, bytes((ERR_VERSION,)) + str8(text, MAX_PAYLOAD - 2)))
        return [dict(self._hello(payload), refused=True)]

    def _drop_session(self):
        """Back to waiting for a HELLO. An EVENT still in the Pico's hand is its to drop."""
        self._up = False
        self._last_event_seq = None

    def disconnect(self):
        self._drop_session()
        self._rx.clear()

    def tick(self, now_ms: int) -> None:
        """Take the time: end a silent session, and ping the Pico on a quiet link."""
        self._now_ms = int(now_ms)
        if not self._up:
            return

        # Slower than link_down_ms is a dead link. The firmware tests for strictly more
        # than it; ending a millisecond earlier costs nothing and reads as "link_down_ms
        # of silence".
        if self._now_ms - self._last_rx_ms >= self._link_down_ms:
            self._drop_session()
            return

        if self._heartbeat_ms > 0 and self._now_ms - self._last_tx_ms >= self._heartbeat_ms:
            self._ping_nonce = (self._ping_nonce + 1) & 0xFF
            self.send_ping(self._ping_nonce)

    # ------------------------------------------------------------------ output
    def send_state(self, *, flags: int, rig_index: int, bank: int, bank_size: int,
                   name: str) -> None:
        """Put the current STATE on the wire, and remember it for the next session."""
        self._state = (int(flags), int(rig_index), int(bank), int(bank_size), str(name))
        self._emit_state()

    def send_ack(self, seq: int) -> None:
        self._write(frame(ACK, bytes((int(seq) & 0xFF,))))

    def send_ping(self, nonce: int) -> None:
        self._write(frame(PING, bytes((int(nonce) & 0xFF,))))

    def send_cfg(self, subcmd: int, data: bytes = b"") -> None:
        self._write(frame(CFG, bytes((int(subcmd) & 0xFF,)) + bytes(data)))

    def send_slate_pulse(self, duration_ms: int = 20) -> bool:
        """Flash the Pico optical Sync LED for `duration_ms` (1..255) when a session is up."""
        if not self._up:
            return False
        dur = max(1, min(255, int(duration_ms)))
        self.send_cfg(CFG_SLATE_PULSE, bytes((dur,)))
        return True

    def _emit_state(self):
        """Draft 2 STATE: flags, rig_index i8, bank i8, bank_size, then the name as a `str8`."""
        flags, rig_index, bank, bank_size, name = self._state
        payload = bytes((flags & 0xFF, rig_index & 0xFF, bank & 0xFF, bank_size & 0xFF))
        self._write(frame(STATE, payload + str8(name, NAME_MAX)))

    def _write(self, data: bytes):
        self._send(data)
        # The heartbeat is measured from the last frame out, as the firmware measures it:
        # a busy link needs no PING on top of it.
        self._last_tx_ms = self._now_ms
