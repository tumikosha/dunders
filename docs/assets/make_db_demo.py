#!/usr/bin/env python3
"""Build docs/assets/db-copy-demo.svg — the README animation for "everything is
a panel": a file is copied out of a .zip straight into a database.

Every screen here is a real one, captured from the running app by
``capture_db_frames.py``; this script only sets the pace and writes one
annotation line under the terminal per beat (outside the window, so it never
covers app output).

    python3 docs/assets/make_db_demo.py
"""

from __future__ import annotations

import json
from pathlib import Path

from termsvg import ACCENT, DIM, Row, line, render

HERE = Path(__file__).resolve().parent
CAPTURE = json.loads((HERE / "db-frames.json").read_text(encoding="utf-8"))

COLS: int = CAPTURE["cols"]
ROWS: int = CAPTURE["rows"]

# One caption per captured beat, keyed by the note the capture recorded.
CAPTIONS = {
    "local dir": "two panels, one local directory — the classic starting point",
    "inside the zip": "left panel steps INTO export-2026-08.zip: an archive is just a directory",
    "db panel": "right panel is a database — tables are directories, with Rows and Cols",
    "source selected": "customers.jsonl inside the archive, ready to copy",
    "copy dialog": "F5 — the ordinary copy key; the target after !/ is the table name, editable",
    "copying": "the copy engine streams JSONL into INSERTs — no export step, no extra tool",
    "table created": "the table is there: 5 rows, 4 columns, straight out of the zip",
    "records as files": "Enter on a table — every record is a .json file you can view, edit, copy",
    "sql console": "F3 on a table opens the SQL console, prefilled",
    "query result": "Ctrl+R runs it — paged results, editable cells",
}


def caption(note: str) -> list[Row]:
    text = CAPTIONS.get(note, "")
    if not text:
        return [[], []]
    return [[], line(("  ▸ ", ACCENT), (text, DIM))]


frames = []
for frame in CAPTURE["frames"]:
    rows = list(frame["rows"])
    rows += caption(frame["note"])
    frames.append({"hold": frame["hold"], "rows": rows})

# Hold the last beat a touch longer: it is the frame the reader stops on.
frames[-1]["hold"] = max(frames[-1]["hold"], 3.4)

render(
    frames,
    cols=COLS,
    rows=ROWS,
    caption_rows=2,
    title="dunders — zip ▸ database",
    out=HERE / "db-copy-demo.svg",
)
