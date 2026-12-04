"""Shared terminal-to-SVG machinery for the README animations.

Both demos work on the same data shape the capture scripts write::

    frame = {"hold": seconds, "rows": [row, ...]}
    row   = [segment, ...]
    segment = [text, fg, bg, bold]

``render`` turns a list of frames into one animated SVG driven by CSS keyframes
— what GitHub renders in a README, since it serves the file through an <img>
(scripts stripped, CSS kept). Size is kept down by run-merging: a row that does
not change across N frames is emitted once with a single visibility window
instead of N copies.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

CHAR_W = 8.4
LINE_H = 19.0
FONT_SIZE = 14.0
PAD_X = 14.0
PAD_TOP = 32.0
PAD_BOTTOM = 12.0

BG = "#1c1c1c"          # the app's desktop background; the shell shares it
CHROME = "#111111"
BORDER = "#333333"

FG = "#c6c6c6"
DIM = "#767676"
ACCENT = "#d97757"      # Claude's orange
GREEN = "#5fd75f"
WHITE = "#eeeeee"
HILITE = "#ffd75f"

KEY_BG = "#3a3a3a"      # keycap chip, idle
KEY_ON = "#d97757"      # keycap chip, pressed

Seg = list
Row = list
Frame = dict


def seg(text: str, fg: str | None = FG, bg: str | None = None, bold: bool = False) -> Seg:
    return [text, fg, bg, bold]


def line(*parts: tuple) -> Row:
    """Compose a row from (text, colour[, bold]) pairs."""
    row: Row = []
    for part in parts:
        text, fg = part[0], part[1]
        bold = bool(part[2]) if len(part) > 2 else False
        if text:
            row.append(seg(text, fg, None, bold))
    return row


def keycap(label: str, *, active: bool = False) -> Seg:
    """One key drawn as a chip, so a chord reads as keys rather than prose."""
    return seg(f" {label} ", "#ffffff" if active else "#dadada",
               KEY_ON if active else KEY_BG, True)


def cells(row: Row, width: int) -> list[Seg]:
    out: list[Seg] = []
    for text, fg, bg, bold in row:
        out.extend([ch, fg, bg, bold] for ch in text)
    out.extend([" ", None, None, False] for _ in range(width - len(out)))
    return out[:width]


def merge(cs: list[Seg]) -> Row:
    row: Row = []
    for ch, fg, bg, bold in cs:
        if row and row[-1][1:] == [fg, bg, bold]:
            row[-1][0] += ch
        else:
            row.append([ch, fg, bg, bold])
    return row


def overlay(rows: list[Row], box: list[Row], *, top: int, left: int, cols: int) -> list[Row]:
    """Paint a floating box over a captured screen cell by cell, so the app's own
    output survives everywhere the box does not cover."""
    out = [list(r) for r in rows]
    for i, box_row in enumerate(box):
        r = top + i
        if not 0 <= r < len(out):
            continue
        base = cells(out[r], cols)
        col = left
        for text, fg, bg, bold in box_row:
            for ch in text:
                if 0 <= col < cols:
                    base[col] = [ch, fg, bg, bold]
                col += 1
        out[r] = merge(base)
    return out


def emphasize(rows: list[Row], token: str, colour: str) -> list[Row]:
    """Recolour every occurrence of a token, to point at one word on screen."""
    out: list[Row] = []
    for row in rows:
        new: Row = []
        for text, fg, bg, bold in row:
            while token in text:
                head, _, text = text.partition(token)
                if head:
                    new.append([head, fg, bg, bold])
                new.append([token, colour, bg, True])
            if text:
                new.append([text, fg, bg, bold])
        out.append(new)
    return out


def render(
    frames: list[Frame],
    *,
    cols: int,
    rows: int,
    out: Path,
    title: str = "",
    caption_rows: int = 0,
) -> str:
    """Write the animated SVG. ``caption_rows`` reserves space *below* the
    terminal for annotation lines, so a caption never covers app output."""
    total = sum(f["hold"] for f in frames)
    height_rows = rows + caption_rows

    starts: list[float] = []
    t = 0.0
    for f in frames:
        starts.append(t)
        t += f["hold"]

    runs: list[tuple[int, Row, float, float]] = []
    open_runs: dict[int, tuple[str, Row, int]] = {}
    for idx, frame in enumerate(frames):
        frows = frame["rows"]
        for r in range(height_rows):
            row = frows[r] if r < len(frows) else []
            key = json.dumps(row, separators=(",", ":"))
            prev = open_runs.get(r)
            if prev is not None and prev[0] == key:
                continue
            if prev is not None and prev[1]:
                runs.append((r, prev[1], starts[prev[2]], starts[idx]))
            open_runs[r] = (key, row, idx)
    for r, (_, row, first) in open_runs.items():
        if row:
            runs.append((r, row, starts[first], total))

    keyframes: dict[tuple[str, str], str] = {}
    body: list[str] = []
    for r, row, t0, t1 in runs:
        a = round(t0 / total * 100, 4)
        b = round(t1 / total * 100, 4)
        name = keyframes.setdefault((f"{a:g}", f"{b:g}"), f"k{len(keyframes)}")
        y = PAD_TOP + LINE_H * (r + 1)
        parts: list[str] = []
        col = 0
        for text, fg, bg, bold in row:
            x = PAD_X + col * CHAR_W
            if bg and bg.lower() != BG:
                parts.append(
                    f'<rect x="{x:.1f}" y="{y - LINE_H + 4.5:.1f}" '
                    f'width="{len(text) * CHAR_W:.1f}" height="{LINE_H:.1f}" fill="{bg}"/>'
                )
            weight = ' font-weight="600"' if bold else ""
            parts.append(
                f'<text x="{x:.1f}" y="{y:.1f}" fill="{fg or FG}"{weight}>'
                f"{html.escape(text)}</text>"
            )
            col += len(text)
        body.append(f'<g style="animation-name:{name}">{"".join(parts)}</g>')

    css_frames = []
    for (a, b), name in keyframes.items():
        af, bf = float(a), float(b)
        stops = []
        if af > 0:
            stops.append(f"0%,{af:g}%{{opacity:0}}")
        stops.append(f"{af:g}%,{max(bf - 0.0001, af):g}%{{opacity:1}}")
        if bf < 100:
            stops.append(f"{bf:g}%,100%{{opacity:0}}")
        css_frames.append(f"@keyframes {name}{{{''.join(stops)}}}")

    w = cols * CHAR_W + PAD_X * 2
    term_h = PAD_TOP + LINE_H * rows + PAD_BOTTOM
    h = PAD_TOP + LINE_H * height_rows + PAD_BOTTOM

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" width="{w:.0f}" height="{h:.0f}" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,&quot;DejaVu Sans Mono&quot;,monospace">
<style>
text{{font-size:{FONT_SIZE:g}px;white-space:pre}}
g{{opacity:0;animation-duration:{total:.3f}s;animation-iteration-count:infinite;animation-timing-function:steps(1,end)}}
{chr(10).join(css_frames)}
</style>
<rect width="100%" height="{term_h:.0f}" rx="10" fill="{BG}"/>
<rect width="100%" height="24" rx="10" fill="{CHROME}"/>
<rect y="14" width="100%" height="10" fill="{CHROME}"/>
<line x1="0" y1="24" x2="{w:.0f}" y2="24" stroke="{BORDER}"/>
<circle cx="17" cy="12" r="4.5" fill="#ff5f56"/><circle cx="34" cy="12" r="4.5" fill="#ffbd2e"/><circle cx="51" cy="12" r="4.5" fill="#27c93f"/>
<text x="{w / 2:.0f}" y="16" text-anchor="middle" font-size="11" fill="{DIM}">{html.escape(title)}</text>
{chr(10).join(body)}
</svg>
'''
    out.write_text(svg, encoding="utf-8")
    print(f"{out}  {len(svg) / 1024:.1f} KiB  {len(frames)} frames  {total:.1f}s  {len(runs)} runs")
    return svg
