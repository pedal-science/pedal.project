#!/usr/bin/env python3
"""Draw the footswitch animation: one press, one handover, and the rig warmed behind it.

    python3 docs/diagrams/footswitch-switch.py preview   # six stills, to check the layout
    python3 docs/diagrams/footswitch-switch.py gif       # the looping GIF

`footswitch-switch.html` beside it is the interactive cut: 20 s a press instead of 4.6 s, with
play/pause, beat stepping and a scrubber. It is the reference for the drawing and the wording; this
script keeps the faster GIF, which a README can embed where script will not run.

The facts the picture is built on, and where each comes from:

* A press is a CC over the Pico link, mapped by pedald to `rig_up`/`rig_down`, and the rig it lands
  on is the one the footswitches reach next, in the direction last stepped (D10 as amended; pedald
  `mapping.py`).
* pedald makes it audible with `rig.switch`, which hands a warm document over instead of loading
  one: a block or two of setup plus a 5 ms fade (namchain `docs/warm-set.md`). Measured on vip at
  `handover_blocks: 3` (4 ms) plus the fade — see
  `pedal.project/bench-results/2026-10-09-core-rules-vip/README.md`.
* A warm document is compiled, its models loaded and its IRs prepared ahead of time, and it renders
  the **same input** as the audible one, on a warm core (namchain `docs/daemon.md`, "The warm set").
  The switch itself compiles and allocates nothing.
* A warm switch swaps ownership: the rig that was audible becomes the warm document. pedald then
  warms the *new* neighbour, and warming displaces what was warm (pedald `daemon.py`, `Warm`).
* The same NAM file in two documents is **two instances**: each node builds its own `nam::DSP` from
  the file (`src/nodes/builtin.cpp`), and each document's instance is fed its own chain's input.
  So a model that is not first in the chain hears different audio in each rig, and its state cannot
  be carried across — which is what warming is for. First in the chain, both hear the guitar.

The numbers on screen are the measured ones (9 ms against a 50 ms budget); the animation slows
everything after the press so the work is visible, and says so.
"""
import math
import os
import subprocess
import sys

W, H = 1280, 800
FPS = 10
GIF_W, GIF_H = 1120, 700
CYCLE = 4.6
CYCLES = 3

INK = "#1b1e22"
MUTED = "#666b73"
FAINT = "#8a8f97"
RULE = "#e3dfd5"
BG = "#fdfdfb"
PLAY = "#2b5c8c"
PLAY_BG = "#eef3f9"
WARM = "#a2601c"
WARM_BG = "#fbf4e9"
OK = "#2f6d4f"
OK_BG = "#eef5ef"
WHITE = "#ffffff"

SANS = "Helvetica Neue, Helvetica, Arial, sans-serif"
MONO = "Menlo, 'DejaVu Sans Mono', monospace"

# The three rigs, in bank order. `blocks` is the chain as the engine renders it; `model` marks the
# NAM model that all three share, and `input` is what that model hears in this rig (the point of
# the picture: the same file, a different signal into it).
RIGS = [
    {"name": "Lead",
     "file": "lead",
     "blocks": [("Drive", "effect"), ("Plexi", "model"), ("Cab A", "ir")],
     "input": "the Drive"},
    {"name": "Ambient Wash",
     "file": "ambient-wash",
     "blocks": [("Plexi", "model"), ("Delay", "effect"), ("Reverb", "effect")],
     "input": "the guitar"},
    {"name": "Crunch Lead",
     "file": "crunch-lead",
     "blocks": [("Boost", "effect"), ("Plexi", "model"), ("Cab B", "ir")],
     "input": "the Boost"},
]


# ---------------------------------------------------------------- small helpers

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def smooth(x):
    x = clamp(x)
    return x * x * (3 - 2 * x)


def T(x, y, s, size=11, fill=INK, weight=400, anchor="start", mono=False, ls=None, opacity=None):
    a = f' font-family="{MONO}"' if mono else f' font-family="{SANS}"'
    b = f' letter-spacing="{ls}"' if ls is not None else ""
    c = f' opacity="{opacity:.3f}"' if opacity is not None else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" '
            f'font-weight="{weight}" text-anchor="{anchor}"{a}{b}{c}>{esc(s)}</text>')


def R(x, y, w, h, rx=8, fill=WHITE, stroke=None, sw=1, dash=None, opacity=None):
    s = f' stroke="{stroke}" stroke-width="{sw}"' if stroke else ""
    d = f' stroke-dasharray="{dash}"' if dash else ""
    o = f' opacity="{opacity:.3f}"' if opacity is not None else ""
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" '
            f'fill="{fill}"{s}{d}{o}/>')


def pill(x, y, w, h, label, fill, textfill, size=9.0, weight=700):
    return (R(x, y, w, h, rx=h / 2, fill=fill) +
            T(x + w / 2, y + h / 2 + size * 0.36, label, size, textfill, weight, "middle"))


def arrow(x1, y1, x2, y2, color=MUTED, w=1.4, dash=None):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    ang = math.atan2(y2 - y1, x2 - x1)
    hx, hy = x2 - 6 * math.cos(ang), y2 - 6 * math.sin(ang)
    head = (f'<polygon points="{x2:.1f},{y2:.1f} '
            f'{hx + 3.2 * math.sin(ang):.1f},{hy - 3.2 * math.cos(ang):.1f} '
            f'{hx - 3.2 * math.sin(ang):.1f},{hy + 3.2 * math.cos(ang):.1f}" fill="{color}"/>')
    return (f'<path d="M {x1:.1f} {y1:.1f} L {hx:.1f} {hy:.1f}" stroke="{color}" '
            f'stroke-width="{w}" fill="none"{d}/>' + head)


def bar(x, y, w, h, pct, color, bg="#efece3"):
    pct = clamp(pct)
    out = R(x, y, w, h, rx=h / 2, fill=bg)
    if pct > 0:
        out += R(x, y, max(h, w * pct), h, rx=h / 2, fill=color)
    return out


# ---------------------------------------------------------------- the stages

def cycle_state(t):
    """Which cycle we are in, and how far through it (0..1)."""
    i = int(t // CYCLE) % CYCLES
    return i, (t % CYCLE) / CYCLE


def stage_of(f):
    if f < 0.05:
        return "PRESS"
    if f < 0.13:
        return "HANDOVER"
    if f < 0.22:
        return "AUDIBLE"
    if f < 0.74:
        return "WARMING"
    return "READY"


def work_progress(f):
    """0..1 across the warming span, and which phase that is."""
    w = clamp((f - 0.22) / (0.74 - 0.22))
    edges = [0.10, 0.40, 0.58, 0.72, 1.01]
    names = ["read", "compile", "load models", "prepare IRs", "prime"]
    for k, e in enumerate(edges):
        if w < e:
            return w, k, names[k]
    return w, 4, names[4]


# ---------------------------------------------------------------- the chain strip

BLOCK_W, BLOCK_H, GAP = 148, 54, 26
BLOCKS_X = 380


def block_x(index):
    return BLOCKS_X + index * (BLOCK_W + GAP)


def strip(rig, y0, dim=0.0, highlight=1.0, tags=None):
    """One rig's document: its name, its chain, and what the shared model hears."""
    out = [T(BLOCKS_X, y0 + 13, rig["name"], 13, INK, 700, opacity=highlight)]
    for i, (name, kind) in enumerate(rig["blocks"]):
        x = block_x(i)
        shared = kind == "model"
        fill = WHITE if not shared else "#fffaf2"
        stroke = WARM if shared else "#e0dcd2"
        out.append(R(x, y0 + 22, BLOCK_W, BLOCK_H, 9, fill, stroke, 1.4 if shared else 1.0,
                     opacity=highlight))
        if shared:
            out.append(R(x - 4, y0 + 18, BLOCK_W + 8, BLOCK_H + 8, 11, "none", WARM, 1, "3 3",
                         opacity=highlight))
            out.append(T(x + BLOCK_W - 8, y0 + 38, "same file", 7.5, WARM, 700, "end",
                         opacity=highlight))
        out.append(T(x + 10, y0 + 46, name, 12, INK, 650, opacity=highlight))
        out.append(T(x + 10, y0 + 64, kind, 8.5, FAINT, opacity=highlight))
        if i < 2:
            out.append(f'<path d="M {x + BLOCK_W + 5:.1f} {y0 + 49:.1f} L {x + BLOCK_W + GAP - 7:.1f} '
                       f'{y0 + 49:.1f}" stroke="{FAINT}" stroke-width="1.2" '
                       f'opacity="{highlight:.3f}"/>')
            out.append(f'<polygon points="{x + BLOCK_W + GAP - 5:.1f},{y0 + 49:.1f} '
                       f'{x + BLOCK_W + GAP - 11:.1f},{y0 + 46:.1f} '
                       f'{x + BLOCK_W + GAP - 11:.1f},{y0 + 52:.1f}" fill="{FAINT}" '
                       f'opacity="{highlight:.3f}"/>')
    shared_i = next(n for n, (_, kind) in enumerate(rig["blocks"]) if kind == "model")
    if rig["input"] == "the guitar":
        note = "in: the guitar — first in the chain"
    else:
        note = f'in: {rig["input"]} — not first'
    out.append(T(block_x(shared_i), y0 + 96, note, 9, WARM, 600, opacity=highlight))
    return "".join(out)


# ---------------------------------------------------------------- the frame

def frame(t):
    i, f = cycle_state(t)
    stage = stage_of(f)
    playing_i = i
    warm_i = (i + 1) % CYCLES
    next_i = (i + 2) % CYCLES

    switched = f >= 0.09
    if switched:
        playing_i, warm_i = warm_i, playing_i      # the handover has happened
    playing = RIGS[playing_i]
    warm_before = RIGS[(i + 1) % CYCLES]
    last_rig = RIGS[i]

    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d" '
         'font-family="%s">' % (W, H, W, H, SANS),
         R(0, 0, W, H, rx=0, fill=BG)]

    # ---------------- header
    o.append(T(28, 40, "One press: a handover, then the next rig warmed", 19, INK, 700))
    chip_fill = {"PRESS": "#efece3", "HANDOVER": PLAY,
                 "AUDIBLE": PLAY, "WARMING": WARM, "READY": WARM}[stage]
    chip_text = WHITE if stage in ("HANDOVER", "AUDIBLE", "WARMING", "READY") else MUTED
    label = {"PRESS": "press", "HANDOVER": "handover",
             "AUDIBLE": "audible", "WARMING": "warming", "READY": "warm"}[stage]
    o.append(pill(1060, 22, 92, 22, label, chip_fill, chip_text, 9.5))

    ms = 0.0
    if stage == "HANDOVER":
        ms = 9.0 * smooth((f - 0.05) / 0.08)
    elif stage in ("AUDIBLE", "WARMING", "READY"):
        ms = 9.0
    o.append(T(1252, 38, f"t = {ms:4.1f} ms", 11,
               INK if stage in ("HANDOVER", "AUDIBLE") else MUTED, 600, "end", mono=True))
    o.append(T(1252, 20, "press → sound", 8.5, FAINT, 400, "end"))

    # ---------------- the bank
    bank_y = 64
    for k, rig in enumerate(RIGS):
        x = 28 + k * 204
        if k == playing_i:
            fill, stroke, ink, badge = PLAY_BG, PLAY, PLAY, "playing"
        elif k == (next_i if switched else warm_i):
            if stage in ("PRESS", "READY"):
                badge = "next · warm"
            elif stage == "WARMING":
                badge = "next · warming"
            else:
                badge = "next"
            fill, stroke, ink = WARM_BG, WARM, WARM
        else:
            fill, stroke, ink, badge = WHITE, RULE, MUTED, None
        o.append(R(x, bank_y, 190, 46, 9, fill, stroke, 1.2))
        o.append(T(x + 12, bank_y + 28, rig["name"], 11.5, ink, 650))
        if badge:
            o.append(T(x + 178, bank_y + 29, badge, 8.5, ink, 700, "end"))
    o.append(T(660, bank_y + 18, "bank 1 · 3 rigs · the footswitches walk it in order", 9.5, FAINT))
    o.append(T(660, bank_y + 36, "direction: up — the last step — so the neighbour is the next rig above", 9.5, FAINT))

    # ---------------- pedald
    px, py, pw, ph = 28, 132, 300, 480
    o.append(R(px, py, pw, ph, 12, "#f7f5ef"))
    o.append(T(px + 16, py + 26, "pedald", 12, INK, 700))
    o.append(T(px + 16, py + 43, "the bank's owner", 9.5, FAINT))

    sw_on = stage == "PRESS"
    o.append(R(px + 16, py + 52, 62, 26, 7, PLAY if sw_on else WHITE,
               PLAY if sw_on else RULE, 1.3))
    o.append(T(px + 47, py + 69, "FS 1", 9.5, WHITE if sw_on else MUTED, 700, "middle"))
    o.append(T(px + 88, py + 69, "cc 81 → rig_up" if sw_on else "the footswitch",
               9.5, INK if sw_on else FAINT))

    # The log keeps scrolling across the loop seam: the previous cycle's lines are still on
    # screen when the next press arrives, so the seam is an event, not a reset.
    def log_lines(ci, upto):
        wi, ni = (ci + 1) % CYCLES, (ci + 2) % CYCLES
        entries = [
            (0.012, "cc 81 · rig_up"),
            (0.035, f"neighbour → {RIGS[wi]['name']}"),
            (0.060, f"rig.switch {RIGS[wi]['name']}"),
            (0.145, f"running · {RIGS[wi]['name']}"),
            (0.230, f"rig.warm {RIGS[ni]['name']}"),
            (0.600, "warm set: displaced the last rig"),
            (0.780, "warm · behind 0 blocks"),
        ]
        return [text for at, text in entries if at <= upto]

    log = (log_lines((i - 1) % CYCLES, 1.0) if f < 0.78 else []) + log_lines(i, f)
    if not log:
        log = log_lines((i - 1) % CYCLES, 1.0)

    ly = py + 96
    for n, line in enumerate(log[-7:]):
        fresh = n == len(log[-7:]) - 1 and f >= 0.012
        o.append(T(px + 16, ly + n * 19, line, 9.5, INK if fresh else MUTED, 500 if fresh else 400,
                   mono=True))

    o.append(T(px + 16, py + ph - 44, "One press is one step;", 9.5, MUTED))
    o.append(T(px + 16, py + ph - 30, "the engine is told which rig,", 9.5, MUTED))
    o.append(T(px + 16, py + ph - 16, "never how to build it.", 9.5, MUTED))

    # ---------------- namchaind
    nx, ny, nw, nh = 344, 132, 556, 480
    o.append(R(nx, ny, nw, nh, 12, "#f7f5ef"))
    o.append(T(nx + 16, ny + 26, "namchaind", 12, INK, 700))
    o.append(T(nx + 16, ny + 43, "one document per thread · one warm core", 9.5, FAINT))

    # lane cards
    A = (nx + 14, ny + 54, nw - 28, 190)
    Bc = (nx + 14, ny + 252, nw - 28, 190)
    for (lx, ly2, lw, lh), who, core, colour, bg in (
            (A, "ACTIVE", "core 3", PLAY, PLAY_BG),
            (Bc, "WARM", "core 1", WARM, WARM_BG)):
        o.append(R(lx, ly2, lw, lh, 10, bg, None))
        o.append(T(lx + 14, ly2 + 20, who, 9, colour, 800, ls=1.2))
        o.append(T(lx + 66, ly2 + 20, "· " + core, 9, FAINT))

    # active lane status
    if stage == "HANDOVER":
        o.append(T(A[0] + A[2] - 14, A[1] + 20,
                   "handover: 3 blocks + 5 ms fade" if not switched else "the fade is closing",
                   9, PLAY, 600, "end"))
        o.append(T(A[0] + 14, A[1] + 176,
                   "still the outgoing document — nothing is compiled" if not switched else
                   "the device thread has it: no parse, no load, no allocation", 9, FAINT))
    elif stage == "AUDIBLE":
        o.append(T(A[0] + A[2] - 14, A[1] + 20, f"audible at {ms:.0f} ms · budget 50 ms", 9, PLAY, 600, "end"))
        o.append(T(A[0] + 14, A[1] + 176,
                   f"sound on {playing['name']} — the handover swapped the two documents", 9, FAINT))
    elif stage == "WARMING":
        o.append(T(A[0] + A[2] - 14, A[1] + 20, "cost 0.41 (+ the warm rig's share)",
                   9, PLAY, 600, "end"))
        o.append(T(A[0] + 14, A[1] + 176, "unchanged by the warming: it is another core's work",
                   9, FAINT))
    elif stage == "READY":
        o.append(T(A[0] + A[2] - 14, A[1] + 20, "cost 0.41 · headroom 0.80", 9, PLAY, 600, "end"))
        o.append(T(A[0] + 14, A[1] + 176,
                   "compiled, its models loaded, rendering what you hear", 9, FAINT))
    else:  # PRESS
        o.append(T(A[0] + A[2] - 14, A[1] + 20, "cost 0.41 · headroom 0.80", 9, PLAY, 600, "end"))
        o.append(T(A[0] + 14, A[1] + 176,
                   "compiled, its models loaded, rendering what you hear", 9, FAINT))

    # The documents themselves. A warm switch swaps which thread owns which, so the two strips
    # exchange places at the moment of the switch; at 5 ms nobody sees the fade, so it is a cut
    # with a flash rather than a slide.
    o.append(strip(RIGS[playing_i], A[1] + 38))

    if stage == "PRESS":
        o.append(strip(RIGS[warm_i], Bc[1] + 38))
        o.append(T(Bc[0] + Bc[2] - 14, Bc[1] + 20, "behind 0 blocks", 9, WARM, 600, "end"))
        o.append(T(Bc[0] + 14, Bc[1] + 176,
                   "rendering the same input, ready for the next press", 9, FAINT))
    elif stage == "HANDOVER":
        o.append(strip(RIGS[warm_i], Bc[1] + 38))
        o.append(T(Bc[0] + Bc[2] - 14, Bc[1] + 20,
                   "the rig taking over" if not switched else "now the warm document",
                   9, WARM, 600, "end"))
        o.append(T(Bc[0] + 14, Bc[1] + 176,
                   "handing its document to the device thread" if not switched else
                   f"{last_rig['name']} is warm again — the rig the press left", 9, FAINT))
        if switched:
            flash = 1.0 - clamp((f - 0.09) / 0.03)
            if flash > 0:
                o.append(R(A[0], A[1], A[2], A[3], 10, WHITE, opacity=0.40 * flash))
                o.append(R(Bc[0], Bc[1], Bc[2], Bc[3], 10, WHITE, opacity=0.40 * flash))
    elif stage == "AUDIBLE":
        o.append(T(Bc[0] + Bc[2] - 14, Bc[1] + 20, "behind 1 block", 9, WARM, 600, "end"))
        o.append(strip(last_rig, Bc[1] + 38, highlight=0.9))
        o.append(T(Bc[0] + 14, Bc[1] + 176,
                   "warm, and about to be displaced by the new neighbour", 9, FAINT))
    elif stage == "WARMING":
        w, phase, _ = work_progress(f)
        target = RIGS[next_i]
        primed = phase >= 4
        o.append(T(Bc[0] + Bc[2] - 14, Bc[1] + 20, f"{int(w * 100):3d} %", 10, WARM, 700, "end",
                   mono=True))
        if primed:
            o.append(strip(target, Bc[1] + 38))
            sweep = (w - 0.72) / 0.28
            hx = BLOCKS_X + clamp(sweep) * (3 * BLOCK_W + 2 * GAP)
            o.append(f'<rect x="{hx - 26:.1f}" y="{Bc[1] + 56:.1f}" width="52" '
                     f'height="{BLOCK_H + 10}" rx="8" fill="{WARM}" opacity="0.12"/>')
            o.append(T(Bc[0] + 14, Bc[1] + 150,
                       "priming: rendering the live input, so the state is this rig’s own", 9, WARM))
        else:
            o.append(T(Bc[0] + 14, Bc[1] + 44, f"building {target['name']}", 13, INK, 700))
            phases = ["read", "compile", "load models", "prepare IRs", "prime"]
            cx = Bc[0] + 14
            for k, name in enumerate(phases):
                on = k <= phase
                now = k == phase
                fill = WARM if now else (OK_BG if on else WHITE)
                stroke = WARM if now else (OK if on else RULE)
                ink = WHITE if now else (OK if on else FAINT)
                o.append(pill(cx, Bc[1] + 58, 92, 18, name, fill, ink, 8.2, 700))
                cx += 100
            o.append(bar(Bc[0] + 14, Bc[1] + 86, Bc[2] - 28, 10, w, WARM))
            lines = {
                0: f"reading rigs/{target['file']}.json",
                1: "compiling: the graph, its macros and its buffers",
                2: "loading Plexi — a second instance of the same file",
                3: "preparing Cab B: the IR's taps",
            }
            o.append(T(Bc[0] + 14, Bc[1] + 116, lines[phase], 9.5, INK, 500))
            if phase >= 2:
                o.append(T(Bc[0] + 14, Bc[1] + 134,
                           "the audible Plexi keeps playing: two instances, two states", 9, WARM))
        if primed:
            o.append(T(Bc[0] + 14, Bc[1] + 176,
                       f"installed · {last_rig['name']} has left the warm set", 9, FAINT))
        else:
            o.append(T(Bc[0] + 14, Bc[1] + 176,
                       f"{last_rig['name']} is still warm — it leaves when the new one is installed",
                       9, FAINT))
    else:  # READY
        o.append(T(Bc[0] + Bc[2] - 14, Bc[1] + 20, "warm · behind 0 blocks", 9, WARM, 600, "end"))
        o.append(strip(RIGS[next_i], Bc[1] + 38))
        o.append(T(Bc[0] + 14, Bc[1] + 176,
                   "the next press is another handover; without this it would be a cold load",
                   9, FAINT))

    # ---------------- what is happening
    ex, ey, ew, eh = 916, 132, 336, 480
    o.append(R(ex, ey, ew, eh, 12, "#f7f5ef"))
    o.append(T(ex + 16, ey + 26, "what is happening", 12, INK, 700))

    copy = {
        "PRESS": ["The Pico sends cc 81. pedald's map turns it",
                  "into rig_up, and the rig one press away is",
                  "Ambient Wash.",
                  "",
                  "Nothing is built: it is already warm."],
        "HANDOVER": ["The engine hands the warm document to the",
                     "device thread: a block or two of setup, then",
                     "a 5 ms fade between two documents that are",
                     "both already correct.",
                     "",
                     "No parse, no load, no allocation."],
        "AUDIBLE": ["Sound on the new rig, 9 ms after the press,",
                    "against a 50 ms budget.",
                    "",
                    "The rig you left is warm now: the switch",
                    "swapped which thread owns which document."],
        "WARMING": ["The next rig is built ahead of time: parsed,",
                    "compiled, its models loaded — the Plexi is",
                    "read again, a second instance — its IRs",
                    "prepared, then it renders the live input.",
                    "",
                    "This is the work a switch does not do."],
        "READY": ["Two documents are ready: the one you hear and",
                  "the next one, rendering beside it on the warm",
                  "core. Both hear the same input; each has its",
                  "own models.",
                  "",
                  "The Plexi is the same file in both — and in",
                  "both it sits somewhere else in the chain."],
    }[stage]
    for n, line in enumerate(copy):
        o.append(T(ex + 16, ey + 56 + n * 18, line, 9.5, MUTED if line else FAINT))

    # ---------------- timelines
    ty = 632
    o.append(T(28, ty + 12, "press → audible", 10, INK, 700))
    o.append(T(28, ty + 27, "D10's budget: 50 ms", 9, FAINT))
    o.append(bar(150, ty + 4, 420, 14, ms / 50.0, PLAY))
    for x_ms, lab in ((0, "0"), (9, "9"), (50, "50 ms")):
        x = 150 + 420 * x_ms / 50.0
        o.append(f'<path d="M {x:.1f} {ty + 2:.1f} L {x:.1f} {ty + 20:.1f}" stroke="{FAINT}" '
                 f'stroke-width="0.8" opacity="0.6"/>')
        o.append(T(x, ty + 34, lab, 8, FAINT, 400, "middle"))
    o.append(T(150, ty + 50, "measured on vip: 3 handover blocks (4 ms) + the 5 ms fade", 8.5, FAINT))

    o.append(T(660, ty + 12, "warming", 10, INK, 700))
    o.append(T(660, ty + 27, "after the switch; off the critical path", 9, FAINT))
    if stage == "PRESS":
        w = 1.0
        wnote = "the neighbour is warm: the next press is a handover"
    elif stage == "HANDOVER":
        w = 1.0 if not switched else 1.0 - smooth((f - 0.09) / 0.04)
        wnote = ("the neighbour is warm: the next press is a handover" if not switched else
                 "the rig you left is warm; the new neighbour is not — yet")
    elif stage == "AUDIBLE":
        w = 0.0
        wnote = "the rig you left is warm; the new neighbour is not — yet"
    elif stage == "WARMING":
        w, _, _ = work_progress(f)
        wnote = "a press before it finishes is a cold switch: a load and a crossfade"
    else:
        w = 1.0
        wnote = "warm — the next press is another handover"
    o.append(bar(790, ty + 4, 462, 14, w, WARM))
    for k in range(1, 5):
        x = 790 + 462 * [0.10, 0.40, 0.58, 0.72][k - 1]
        o.append(f'<path d="M {x:.1f} {ty + 2:.1f} L {x:.1f} {ty + 20:.1f}" stroke="{RULE}" '
                 f'stroke-width="1"/>')
    o.append(T(790, ty + 50, wnote, 8.5, FAINT))

    # ---------------- footer
    fy = 706
    o.append(f'<line x1="28" y1="{fy}" x2="1252" y2="{fy}" stroke="{RULE}" stroke-width="1"/>')
    o.append(T(28, fy + 20,
               "Plexi is one file in all three rigs. Every document builds its own instance of it: "
               "a NAM model carries state, and the state belongs to the signal it heard.",
               9.5, MUTED))
    o.append(T(28, fy + 38,
               "In Ambient Wash the Plexi is first, so it hears the guitar. In Lead and Crunch Lead it "
               "follows a Drive or a Boost — the same weights, a different input, a different state.",
               9.5, MUTED))
    o.append(T(28, fy + 56,
               "That is why the new instance is primed by rendering rather than copied across: first "
               "in both chains it would hear the guitar either way, and the state would be the same.",
               9.5, FAINT))

    o.append("</svg>")
    return "".join(o)


# ---------------------------------------------------------------- rendering

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "footswitch-switch.gif")


def render(svg_text, path, size=None):
    cmd = ["rsvg-convert", "-o", path]
    if size:
        cmd += ["-w", str(size[0]), "-h", str(size[1])]
    cmd.append("-")
    proc = subprocess.run(cmd, input=svg_text.encode(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise SystemExit(proc.stderr.decode())


def preview():
    os.makedirs("/tmp/fs-preview", exist_ok=True)
    picks = [0.4, 1.6, 2.2, 2.6, 3.4, 4.4]
    for n, t in enumerate(picks):
        render(frame(t), f"/tmp/fs-preview/{n}-{t:.1f}s.png")
    print("/tmp/fs-preview")


def gif():
    from PIL import Image
    frames_dir = "/tmp/fs-frames"
    os.makedirs(frames_dir, exist_ok=True)
    for name in os.listdir(frames_dir):
        os.unlink(os.path.join(frames_dir, name))
    total = int(CYCLE * CYCLES * FPS)
    for n in range(total):
        render(frame(n / FPS), os.path.join(frames_dir, f"{n:04d}.png"), (GIF_W, GIF_H))
        if n % 30 == 0:
            print(f"  {n}/{total}", flush=True)
    imgs = [Image.open(os.path.join(frames_dir, f)).convert("RGB")
            for f in sorted(os.listdir(frames_dir))]
    ref = imgs[len(imgs) // 3].quantize(colors=200, method=Image.Quantize.MEDIANCUT,
                                       dither=Image.Dither.NONE)
    pal = [im.quantize(palette=ref, dither=Image.Dither.NONE) for im in imgs]
    pal[0].save(OUT, save_all=True, append_images=pal[1:], duration=int(1000 / FPS),
                loop=0, optimize=True, disposal=2)
    print(f"{OUT}  {os.path.getsize(OUT) // 1024} KiB  {len(pal)} frames")


if __name__ == "__main__":
    {"preview": preview, "gif": gif}.get(sys.argv[1] if len(sys.argv) > 1 else "preview",
                                        preview)()
