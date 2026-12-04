#!/usr/bin/env python3
"""Capture real `dunders` screens for the second README animation: copying a
file out of a .zip straight into a database panel.

Same approach as capture_cc_frames.py — the real app, headless, real keystrokes,
screens dumped as coloured cells. Nothing here is drawn by hand.

    .venv/bin/python docs/assets/capture_db_frames.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

from dunders.app import DundersApp
from dunders.core.vfs import VfsPath

COLS, ROWS = 100, 26
DEMO = Path("/tmp/prj/shop")

CUSTOMERS = [
    {"id": 1, "name": "Ada Lovelace", "city": "London", "orders": 12},
    {"id": 2, "name": "Grace Hopper", "city": "New York", "orders": 7},
    {"id": 3, "name": "Alan Turing", "city": "Manchester", "orders": 3},
    {"id": 4, "name": "Karen Spärck Jones", "city": "Huddersfield", "orders": 21},
    {"id": 5, "name": "Barbara Liskov", "city": "Los Angeles", "orders": 9},
]


def make_demo() -> tuple[Path, Path]:
    shutil.rmtree(DEMO, ignore_errors=True)
    DEMO.mkdir(parents=True)

    payload = "\n".join(json.dumps(row) for row in CUSTOMERS) + "\n"
    archive = DEMO / "export-2026-08.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("customers.jsonl", payload)
        z.writestr("README.txt", "nightly export\n")

    db = DEMO / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT, price REAL)")
    con.executemany("INSERT INTO products VALUES (?, ?, ?)",
                    [(1, "TV-100", 499.0), (2, "KB-24", 79.5), (3, "MS-9", 25.0)])
    con.commit()
    con.close()
    return archive, db


def grab(app: DundersApp) -> list[list[list]]:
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
    archive, db = make_demo()
    frames: list[dict] = []

    def snap(app: DundersApp, hold: float, note: str = "") -> None:
        frames.append({"hold": hold, "rows": grab(app), "note": note})

    app = DundersApp(launch_mode="fm", initial_path=str(DEMO))
    async with app.run_test(size=(COLS, ROWS)) as pilot:
        await pilot.pause()
        await asyncio.sleep(0.6)
        await pilot.pause()
        snap(app, 1.4, "local dir")

        from textual.widgets import Static  # noqa: F401 - keep imports local
        left = app.desktop.query_one("#panel-left").content
        right = app.desktop.query_one("#panel-right").content
        left._change_cwd_loc(VfsPath(scheme="zip", root=str(archive)))
        await pilot.pause()
        await asyncio.sleep(0.4)
        await pilot.pause()
        snap(app, 1.8, "inside the zip")

        provider = app._vfs_registry.for_scheme("db")
        loc = provider.resolve_target(f"sqlite:///{db}", base=VfsPath.local(DEMO))
        right._change_cwd_loc(loc)
        await pilot.pause()
        await asyncio.sleep(0.4)
        await pilot.pause()
        snap(app, 2.0, "db panel")

        app._focus_panel("panel-left")
        await pilot.pause()
        await pilot.press("down")          # off "..", onto customers.jsonl
        await pilot.pause()
        snap(app, 1.2, "source selected")

        await pilot.press("f5")            # the ordinary copy key
        await pilot.pause()
        await asyncio.sleep(0.3)
        await pilot.pause()
        snap(app, 2.6, "copy dialog")

        await pilot.press("enter")
        await pilot.pause()
        await asyncio.sleep(0.3)
        await pilot.pause()
        snap(app, 0.9, "copying")

        for _ in range(40):                # wait for the import worker
            await asyncio.sleep(0.15)
            await pilot.pause()
            names = [e.name for e in right.entries] if hasattr(right, "entries") else []
            if any("customers" in n for n in names):
                break
        await asyncio.sleep(0.4)
        await pilot.pause()
        snap(app, 2.4, "table created")

        app._focus_panel("panel-right")
        await pilot.pause()
        await pilot.press("home")          # the refresh left the cursor on products
        await pilot.pause()
        await pilot.press("enter")         # a table is a directory…
        await asyncio.sleep(0.5)
        await pilot.pause()
        snap(app, 2.6, "records as files")

        right._change_cwd_loc(loc)         # back to the table list
        await asyncio.sleep(0.4)
        await pilot.pause()

        await pilot.press("f3")            # …and F3 on it opens the SQL console
        await asyncio.sleep(0.6)
        await pilot.pause()
        snap(app, 2.0, "sql console")

        await pilot.press("ctrl+r")        # run it
        for _ in range(40):
            await asyncio.sleep(0.15)
            await pilot.pause()
            text = "".join(
                seg.text for strip in app.screen._compositor.render_strips() for seg in strip
            )
            if "Ada Lovelace" in text:
                break
        await asyncio.sleep(0.3)
        await pilot.pause()
        snap(app, 3.2, "query result")

    out = Path(__file__).with_name("db-frames.json")
    out.write_text(json.dumps({"cols": COLS, "rows": ROWS, "frames": frames}), encoding="utf-8")
    for f in frames:
        print(f"--- {f['note']} ---")
        for r, row in enumerate(f["rows"]):
            print(f"{r:2}", "".join(s[0] for s in row).rstrip()[:100])


asyncio.run(main())
