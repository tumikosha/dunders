#!/usr/bin/env python3
"""Build docs/assets/cc-edit-demo.svg — the README animation for the Claude Code
integration (`ctrl+x ctrl+e` → `__` with the session transcript).

The middle act is *not* drawn by hand: it replays real screens captured from the
running app by ``capture_cc_frames.py`` (Project View, menu bar, F-key status
line, cursor and all). Only the two Claude Code acts around it are composed
here, since that terminal is not ours to screenshot.

Output is one animated SVG driven by CSS keyframes — what GitHub renders in a
README, since it serves the file through an <img> (scripts stripped, CSS kept).
Size is kept down by run-merging: a row that does not change across N frames is
emitted once with a single visibility window instead of N copies.

    python3 docs/assets/make_cc_demo.py
"""

from __future__ import annotations

import json
from pathlib import Path

from termsvg import (
    ACCENT,
    DIM,
    FG,
    GREEN,
    HILITE,
    WHITE,
    Frame,
    Row,
    emphasize,
    keycap,
    line,
    render,
    seg,
)
from termsvg import overlay as _overlay

HERE = Path(__file__).resolve().parent
CAPTURE = json.loads((HERE / "cc-frames.json").read_text(encoding="utf-8"))

COLS: int = CAPTURE["cols"]
ROWS: int = CAPTURE["rows"]

def screen(rows: list[Row]) -> list[Row]:
    out = [list(r) for r in rows[:ROWS]]
    out += [[] for _ in range(ROWS - len(out))]
    return out


def chord(active: int = 0) -> list:
    """The chord as two chips; ``active`` 1 lights Ctrl+X, 2 lights Ctrl+E."""
    return [keycap("Ctrl+X", active=active == 1),
            seg("  ", None),
            keycap("Ctrl+E", active=active == 2)]


def overlay(rows: list[Row], box: list[Row], *, top: int, left: int) -> list[Row]:
    return _overlay(rows, box, top=top, left=left, cols=COLS)


BG = "#1c1c1c"          # badge fill: the desktop colour, so it reads as floating
HL_BG = "#24331a"       # the prompt that just came back from the editor


# ---------------------------------------------------------------------------
# Acts 1 and 3 — the Claude Code session around the editor
# ---------------------------------------------------------------------------

BOX_W = COLS - 6
BOX_TOP = " ╭" + "─" * BOX_W + "╮"
BOX_BOT = " ╰" + "─" * BOX_W + "╯"
INNER = BOX_W - 3

PROMPT = "do the same for the markdown viewer — reuse"
TAIL = " _should_use_hex_viewer"
LINE2 = "and keep the CSV branch above it"

BACKDROP = [
    [],
    line(("  ● ", ACCENT), ("Done — every bundled theme covers all 56 roles now.", FG)),
    [],
    line(("  ● ", ACCENT), ("Added test_theme_256_safe.py so a missing role fails loudly.", FG)),
    [],
    line(("        ⋯ context compacted · 2 h · 340 messages ⋯", DIM)),
    [],
]


def act_typing(typed: str, *, hint: bool = False, keys: int | None = None) -> list[Row]:
    body = (typed + "▌").ljust(INNER)[:INNER]
    rows = list(BACKDROP) + [
        line((BOX_TOP, DIM)),
        line((" │ ", DIM), ("> ", ACCENT), (body, WHITE), ("│", DIM)),
        line((BOX_BOT, DIM)),
    ]
    if hint:
        rows += [[], line(("   …what was that hex-viewer guard called? "
                           "scrolled out of context 40 minutes ago.", DIM))]
    if keys is not None:
        rows += [[], [seg("   press  ", DIM), *chord(keys),
                      seg("   to open this prompt in __", DIM)]]
    return screen(rows)


def act_returned(*, glow: bool = False, caption: bool = False) -> list[Row]:
    """Back in the composer: the edited prompt has returned — two lines of it,
    with the transcript left behind in the editor."""
    bg = HL_BG if glow else None

    def row(gutter: str, text: str) -> Row:
        # The highlight hugs the text rather than the whole line, so the block
        # reads as "this came back from the editor", not as a selected row.
        return [seg(" │ ", DIM), seg(gutter, ACCENT), seg(f"{text} ", WHITE, bg, True),
                seg(" " * (INNER - len(text) - 1), None), seg("│", DIM)]

    rows = list(BACKDROP) + [
        line((BOX_TOP, DIM)),
        row("> ", PROMPT + TAIL),
        row("  ", LINE2),
        line((BOX_BOT, DIM)),
    ]
    if caption:
        rows += [[], line(("   ✓ ", GREEN, True),
                          ("back from __ — two lines returned, transcript stripped", DIM))]
    return screen(rows)


def act_sent(*, reply: int = 0, caption: bool = False) -> list[Row]:
    rows = list(BACKDROP) + [
        line(("  > ", GREEN), (PROMPT + TAIL, WHITE)),
        line(("    ", GREEN), (LINE2, WHITE)),
        [],
    ]
    if reply >= 1:
        rows.append(line(("  ● ", ACCENT),
                         ("Right — that guard runs before the `.md` branch, so a huge", FG)))
    if reply >= 2:
        rows.append(line(("    markdown file lands in the lazy tier instead of hex.", FG)))
    if reply >= 3:
        rows.append(line(("    Patching _open_editor_window now.", FG)))
    if caption:
        rows += [[], line(("   ✓ ", GREEN, True),
                          ("the transcript never left the editor — Claude got the prompt only",
                           DIM))]
    return screen(rows)


# The badge fired over the editor at quit time. The chord that closes the buffer
# is the same one that opened it, which is the whole trick and easy to miss.
BADGE_W = 48


def badge(active: int) -> list[Row]:
    inner = BADGE_W - 2
    caps = chord(active)
    used = sum(len(t) for t, *_ in caps)
    return [
        [seg("╭" + "─" * inner + "╮", DIM, BG)],
        [seg("│", DIM, BG), seg("  press again  ", FG, BG), *caps,
         seg(" " * (inner - 15 - used), None, BG), seg("│", DIM, BG)],
        [seg("│", DIM, BG),
         seg("  the same chord that opened it: saves the".ljust(inner), DIM, BG),
         seg("│", DIM, BG)],
        [seg("│", DIM, BG),
         seg("  prompt, drops everything below the sentinel".ljust(inner), DIM, BG),
         seg("│", DIM, BG)],
        [seg("╰" + "─" * inner + "╯", DIM, BG)],
    ]


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------

frames: list[Frame] = []


def add(hold: float, rows: list[Row]) -> None:
    frames.append({"hold": hold, "rows": rows})


# 1 — the prompt stalls in the composer, the chord opens the editor
add(1.0, act_typing(""))
for i in range(3, len(PROMPT) + 3, 3):
    add(0.055, act_typing(PROMPT[:i]))
add(1.5, act_typing(PROMPT, hint=True))
add(0.9, act_typing(PROMPT, hint=True, keys=0))
add(0.5, act_typing(PROMPT, hint=True, keys=1))
add(0.7, act_typing(PROMPT, hint=True, keys=2))

# 2 — the real app: transcript below the sentinel, prompt finished in the editor
captured = CAPTURE["frames"]
add(captured[0]["hold"], captured[0]["rows"])
for _ in range(2):                       # the name blinks where the answer sits
    add(0.45, emphasize(captured[0]["rows"], "_should_use_hex_viewer", HILITE))
    add(0.45, captured[0]["rows"])
for frame in captured[1:]:
    add(frame["hold"], frame["rows"])

# …and the same chord again, called out over the finished buffer
final = captured[-1]["rows"]
BADGE_AT = {"top": ROWS - 11, "left": COLS - BADGE_W - 4}
add(0.8, overlay(final, badge(0), **BADGE_AT))
add(0.6, overlay(final, badge(1), **BADGE_AT))
add(0.9, overlay(final, badge(2), **BADGE_AT))

# 3 — back in the composer with the edited prompt, then sent
for _ in range(2):
    add(0.5, act_returned(glow=True))
    add(0.35, act_returned())
add(2.0, act_returned(glow=True, caption=True))
add(0.8, act_sent())
add(0.45, act_sent(reply=1))
add(0.45, act_sent(reply=2))
add(1.0, act_sent(reply=3))
add(3.0, act_sent(reply=3, caption=True))

TOTAL = sum(f["hold"] for f in frames)


render(
    frames,
    cols=COLS,
    rows=ROWS,
    title="claude",
    out=HERE / "cc-edit-demo.svg",
)
