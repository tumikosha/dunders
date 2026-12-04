#!/usr/bin/env python3
"""Capture real `dunders` screens for the README animation.

Runs the actual app headless (Textual's ``run_test``) on a buffer shaped like
the one `cc-edit` hands to `$EDITOR`, drives real keystrokes through the real
editor, and dumps every frame as a grid of coloured segments. The animation
generator then only has to draw what the app actually rendered — no hand-drawn
approximation of Project View, the menu bar or the F-key status line.

    .venv/bin/python docs/assets/capture_cc_frames.py

Writes docs/assets/cc-frames.json (checked in, so the SVG can be rebuilt
without a working install).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from dunders.app import DundersApp

COLS, ROWS = 100, 26

# The editor does not soft-wrap, so a line longer than the viewport scrolls
# the view sideways and the history below is drawn cut off. Both halves of
# the prompt are sized to stay inside it.
PROMPT = "do the same for the markdown viewer — reuse"
TAIL = " _should_use_hex_viewer"
# A second line, typed after Enter: the buffer is a real editor, so the prompt
# that goes back to Claude is not limited to the one line the composer had.
LINE2 = "and keep the CSV branch above it"
MARKER = "════ HISTORY BELOW — everything from this line down is discarded ════"

BUFFER = f"""{PROMPT}

{MARKER}

### assistant
The guard is _should_use_hex_viewer — files over 4 MiB, or that
sniff as binary, go to the mmap-backed viewer.

### user
keep the CSV branch above it so UTF-16 CSVs still tabulate

### assistant
Moved it. `.csv`/`.tsv` are checked before the hex guard now.
"""

# A stand-in project for the tree pane: the real repo would put the developer's
# home directory into a public README, and its dot-directories are noise.
PROJECT_TREE = {
    "dunders": ["app.py", "main.py"],
    "docs": ["ROADMAP.md"],
    "examples": ["hello.py"],
    "skills": ["setup"],
    "tests": ["test_smoke.py"],
    "README.md": None,
    "pyproject.toml": None,
    "CLAUDE.md": None,
}


def make_project(root: Path) -> Path:
    for name, children in PROJECT_TREE.items():
        if children is None:
            (root / name).write_text("\n", encoding="utf-8")
            continue
        (root / name).mkdir(parents=True, exist_ok=True)
        for child in children:
            (root / name / child).write_text("\n", encoding="utf-8")
    return root


def grab(app: DundersApp) -> list[list[list]]:
    """Screen → rows of ``[text, fg, bg, bold]`` segments."""
    rows: list[list[list]] = []
    for strip in app.screen._compositor.render_strips():
        row: list[list] = []
        for seg in strip:
            if not seg.text:
                continue
            style = seg.style
            fg = bg = None
            bold = False
            if style is not None:
                fg = style.color.get_truecolor().hex if style.color else None
                bg = style.bgcolor.get_truecolor().hex if style.bgcolor else None
                bold = bool(style.bold)
            if row and row[-1][1:] == [fg, bg, bold]:
                row[-1][0] += seg.text
            else:
                row.append([seg.text, fg, bg, bold])
        rows.append(row)
    return rows


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="cc-edit-"))
    buf = tmp / "cc-edit-buffer.md"
    buf.write_text(BUFFER, encoding="utf-8")
    project = make_project(Path("/tmp/prj/dunders"))

    frames: list[dict] = []

    def snap(app: DundersApp, hold: float) -> None:
        frames.append({"hold": hold, "rows": grab(app)})

    app = DundersApp(
        launch_mode="editor",
        initial_path=str(buf),
        project_dir=str(project),
    )
    async with app.run_test(size=(COLS, ROWS)) as pilot:
        await pilot.pause()
        await asyncio.sleep(0.8)          # let Project View settle (deferred)
        await pilot.pause()

        snap(app, 2.2)                    # the buffer as cc-edit handed it over
        snap(app, 1.0)                    # (held twice: reading beat)

        await pilot.press("end")
        await pilot.pause()

        step = 3

        async def type_out(text: str) -> None:
            for i in range(step, len(text) + step, step):
                for ch in text[i - step : i]:
                    await pilot.press("space" if ch == " " else ch)
                await pilot.pause()
                snap(app, 0.07)

        await type_out(TAIL)
        snap(app, 0.5)

        await pilot.press("enter")        # the prompt grows a second line
        await pilot.pause()
        snap(app, 0.35)
        await type_out(LINE2)

        await pilot.pause()
        snap(app, 1.6)                    # finished prompt, about to ctrl+x ctrl+e

    out = Path(__file__).with_name("cc-frames.json")
    out.write_text(json.dumps({"cols": COLS, "rows": ROWS, "frames": frames}), encoding="utf-8")
    print(f"{out}  {len(frames)} frames  {out.stat().st_size / 1024:.1f} KiB")


asyncio.run(main())
