"""Convert a PDF into a Markdown file with its tables and images.

Unlike the F3 document view (:mod:`dunders.fm.doc_converter`, markitdown → one
Markdown string), this writes files: ``<name>.md`` plus a ``<stem>_images/``
folder of PNGs linked from it as standalone ``![…](…)`` lines, which the
Markdown viewer draws inline. markitdown cannot place images (it returns one
text blob with no page or position info), so this walks the pages itself with
pdfplumber — already installed by the ``dunders[office]`` extra
(``markitdown[pdf]`` pulls it in, and it requires Pillow and pypdfium2) — and
orders each page's blocks top to bottom:

- **tables** — ruled tables from ``page.find_tables()`` become Markdown tables;
  a page without ruled tables but with column-aligned text (borderless forms)
  goes through markitdown's own word-alignment extractor when it is importable
  (a private helper, so guarded), exactly as the F3 view renders it;
- **images** — each image's box on the page is *rendered* (``crop`` +
  ``to_image``) rather than its raw stream decoded, so filters, masks and odd
  colourspaces need no special handling. Tiny images (rules, bullets) are
  skipped and identical renders (a logo on every page) share one file;
- **text** — lines grouped into paragraphs by vertical gap; a line set
  noticeably larger than the page's body text becomes a heading.

Limits: charts drawn as vector graphics are not images (they are lost, their
labels come out as text); a scanned PDF yields one picture per page and no text.

The conversion is CPU-bound pure Python, so the app runs it in a child process
(``python -m dunders.fm.pdf_to_md``) that Cancel can kill; see
:func:`convert_pdf_subprocess`. The pure helpers (names, tables, paragraphs,
page assembly) need no PDF library and are unit-tested on their own.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from dunders.fm.doc_converter import (
    ChildSpawnError,
    ConvertCancelled,
    ConvertError,
    child_error,
    run_child,
)

try:  # pdfplumber arrives with the `office` extra (markitdown[pdf]).
    import pdfplumber

    PDFPLUMBER_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on the environment
    pdfplumber = None  # type: ignore[assignment]
    PDFPLUMBER_AVAILABLE = False

__all__ = [
    "PDFPLUMBER_AVAILABLE",
    "PdfConvertStats",
    "assemble_blocks",
    "assets_dir_name",
    "check_destination",
    "clamp_bbox",
    "convert_pdf",
    "convert_pdf_subprocess",
    "lines_to_paragraphs",
    "looks_like_card_grid",
    "table_to_markdown",
    "words_fit_cells",
]

#: Images smaller than this (PDF points, either side) are decoration.
MIN_IMAGE_PT = 24
#: Render resolution for extracted images (dpi).
IMAGE_DPI = 150
#: A line opening a list item starts its own paragraph.
_LIST_RE = re.compile(r"^(?:\d{1,3}[.)]|[a-zA-Z][.)]|[•●▪◦‣\-–*])\s+")
_BULLETS = "•●▪◦‣–"

#: A line this much larger than the body text is a heading (## / ###).
_H2_RATIO = 1.45
_H3_RATIO = 1.15


@dataclass
class PdfConvertStats:
    pages: int = 0
    tables: int = 0
    images: int = 0          # distinct image files written
    images_failed: int = 0   # boxes that could not be rendered
    pages_failed: int = 0    # pages skipped because pdfplumber choked on them


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def assets_dir_name(md_name: str) -> str:
    """Folder name for the images of ``md_name``: ``<stem>_images``.

    The stem is made link-safe (the viewer's image-line pattern stops at
    whitespace and ``)``), keeping letters of any script."""
    stem = Path(md_name).stem
    safe = re.sub(r"[^\w.-]+", "_", stem).strip("._") or "document"
    return f"{safe}_images"


def _cell(value: object) -> str:
    text = "" if value is None else str(value)
    text = " ".join(part.strip() for part in text.splitlines() if part.strip())
    return text.replace("|", "\\|")


def table_to_markdown(rows: Sequence[Sequence[object]]) -> str:
    """Rows (first = header) as a GitHub Markdown table; ``""`` if empty.

    ``None`` cells become empty, in-cell line breaks a space, ``|`` is
    escaped, ragged rows are padded, all-empty rows dropped."""
    clean = [[_cell(c) for c in row] for row in rows]
    clean = [row for row in clean if any(row)]
    if not clean:
        return ""
    width = max(len(row) for row in clean)
    clean = [row + [""] * (width - len(row)) for row in clean]
    header, *body = clean
    lines = ["| " + " | ".join(header) + " |",
             "|" + "|".join(["---"] * width) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return "\n".join(lines)


def clamp_bbox(bbox: Sequence[float], bounds: Sequence[float]
               ) -> tuple[float, float, float, float] | None:
    """``(x0, top, x1, bottom)`` clipped to ``bounds`` — the page's own
    ``page.bbox``, which is NOT always ``(0, 0, w, h)`` (a MediaBox like
    ``[100 100 700 900]`` gives ``(100, -100, 700, 700)``). ``None`` if nothing
    is left: pdfplumber's ``crop``/``within_bbox`` refuse boxes off the page."""
    x0, top, x1, bottom = bbox
    bx0, btop, bx1, bbottom = bounds
    x0, top = max(float(bx0), x0), max(float(btop), top)
    x1, bottom = min(float(bx1), x1), min(float(bbottom), bottom)
    if x1 - x0 <= 0 or bottom - top <= 0:
        return None
    return (x0, top, x1, bottom)


def lines_to_paragraphs(lines: Iterable[dict]) -> list[tuple[float, str]]:
    """Text lines (``text``, ``top``, ``bottom``, optional ``size``) →
    ``[(top, markdown)]`` paragraphs.

    A new paragraph starts where the vertical gap exceeds ~0.8 line heights, or
    where the font size jumps, or where a line opens a list item (``1.``,
    ``a)``, ``•`` — bullets are written as ``-``). A paragraph whose size is well above the body
    size (the median line size) becomes a ``##``/``###`` heading. A line
    ending in a hyphen is joined to the next without a space."""
    lines = [ln for ln in lines if str(ln.get("text", "")).strip()]
    if not lines:
        return []
    sizes = [float(ln["size"]) for ln in lines if ln.get("size")]
    body = statistics.median(sizes) if sizes else 0.0

    out: list[tuple[float, str]] = []
    cur: list[str] = []
    cur_top = 0.0
    cur_size = 0.0
    prev = None

    def flush() -> None:
        if not cur:
            return
        text = ""
        for part in cur:
            if text.endswith("-") and part[:1].islower():
                text = text[:-1] + part
            else:
                text = f"{text} {part}" if text else part
        if text[:1] in _BULLETS and text[1:2].isspace():
            text = "-" + text[1:]
        elif body and cur_size >= body * _H2_RATIO:
            text = "## " + text
        elif body and cur_size >= body * _H3_RATIO:
            text = "### " + text
        out.append((cur_top, text))
        cur.clear()

    for ln in lines:
        text = str(ln["text"]).strip()
        size = float(ln.get("size") or 0.0)
        if prev is not None:
            height = max(float(prev["bottom"]) - float(prev["top"]), 1.0)
            gap = float(ln["top"]) - float(prev["bottom"])
            size_jump = body and abs(size - cur_size) > body * 0.1
            if gap > height * 0.8 or size_jump or _LIST_RE.match(text):
                flush()
        if not cur:
            cur_top, cur_size = float(ln["top"]), size
        cur.append(text)
        prev = ln
    flush()
    return out


def assemble_blocks(blocks: Iterable[tuple[float, str]]) -> str:
    """Page blocks ``[(top, markdown)]`` in reading order, blank-line separated."""
    ordered = sorted(blocks, key=lambda b: b[0])
    return "\n\n".join(text for _, text in ordered if text.strip())


# ---------------------------------------------------------------------------
# pdfplumber-backed conversion
# ---------------------------------------------------------------------------


def _form_extractor() -> Callable | None:
    """markitdown's borderless-table extractor, if this markitdown has it."""
    try:
        from markitdown.converters._pdf_converter import (  # type: ignore[import-not-found]
            _extract_form_content_from_words,
        )
    except Exception:
        return None
    return _extract_form_content_from_words


def words_fit_cells(words: Iterable[dict], cells: Sequence[Sequence[float]],
                    *, tolerance: float = 1.0, max_straddle: float = 0.1) -> bool:
    """True when the words sit inside table cells rather than across them.

    Ruled-table detection also fires on decorative boxes and rules of a
    designed layout, which then slice words mid-way (``сь в | ылож``). A real
    table's words each fit one cell; if more than ``max_straddle`` of them
    cross a cell border the "table" is layout, and its text is kept as prose."""
    words = list(words)
    if not words:
        return False
    straddle = 0
    for w in words:
        cx = (w["x0"] + w["x1"]) / 2
        cy = (w["top"] + w["bottom"]) / 2
        home = next((c for c in cells
                     if c[0] <= cx <= c[2] and c[1] <= cy <= c[3]), None)
        if home is None or (w["x0"] < home[0] - tolerance
                            or w["x1"] > home[2] + tolerance):
            straddle += 1
    return straddle <= max_straddle * len(words)


def looks_like_card_grid(rows: Sequence[Sequence[object]]) -> bool:
    """Boxed text blocks of a designed layout, not a table: most cells are
    empty and the filled ones hold whole paragraphs. (A blank form has many
    empty cells too, but short labels in the filled ones.)"""
    cells = [_cell(c) for row in rows for c in row]
    filled = [c for c in cells if c]
    if not cells or not filled:
        return True
    empty_ratio = 1 - len(filled) / len(cells)
    mean_len = sum(len(c) for c in filled) / len(filled)
    return empty_ratio > 0.4 and mean_len > 50


def _is_real_table(page, tb) -> bool:
    rows = tb.extract()
    if len(rows) < 2 or max((len(r) for r in rows), default=0) < 2:
        return False
    box = clamp_bbox(tb.bbox, page.bbox)
    if box is None:
        return False
    if looks_like_card_grid(rows):
        return False
    words = page.within_bbox(box).extract_words()
    return words_fit_cells(words, tb.cells)


def _text_lines(page) -> list[dict]:
    lines = []
    for ln in page.extract_text_lines(return_chars=True):
        chars = ln.get("chars") or []
        size = statistics.median(c["size"] for c in chars) if chars else 0.0
        lines.append({"text": ln["text"], "top": ln["top"],
                      "bottom": ln["bottom"], "size": size})
    return lines


def _convert_page(page, idx: int, stats: PdfConvertStats, assets: str,
                  assets_path: Path, seen: dict[str, str],
                  form_extract: Callable | None, images: bool) -> str:
    """One page's Markdown: tables, paragraphs and images ordered by ``top``."""
    blocks: list[tuple[float, str]] = []
    tables = [tb for tb in page.find_tables() if _is_real_table(page, tb)]
    if tables:
        rest = page
        for tb in tables:
            md = table_to_markdown(tb.extract())
            if md:
                blocks.append((tb.bbox[1], md))
                stats.tables += 1
            box = clamp_bbox(tb.bbox, page.bbox)
            if box is not None:
                rest = rest.outside_bbox(box, strict=False)
        blocks += lines_to_paragraphs(_text_lines(rest))
    else:
        form = None
        if form_extract is not None:
            try:
                form = form_extract(page)
            except Exception:
                form = None
        if form is not None:
            # One block for the whole page: keep it above the images.
            if form.strip():
                blocks.append((-1.0e9, form.strip()))
                stats.tables += form.count("\n|---") or 0
        else:
            blocks += lines_to_paragraphs(_text_lines(page))
    if images:
        for k, im in enumerate(page.images, start=1):
            box = clamp_bbox((im["x0"], im["top"], im["x1"], im["bottom"]), page.bbox)
            if box is None or (box[2] - box[0] < MIN_IMAGE_PT
                               or box[3] - box[1] < MIN_IMAGE_PT):
                continue
            try:
                buf = io.BytesIO()
                page.crop(box).to_image(resolution=IMAGE_DPI).original.save(
                    buf, format="PNG")
                data = buf.getvalue()
            except Exception:
                stats.images_failed += 1
                continue
            digest = hashlib.sha1(data).hexdigest()
            fname = seen.get(digest)
            if fname is None:
                fname = f"p{idx:03}-{k:02}.png"
                assets_path.mkdir(exist_ok=True)
                (assets_path / fname).write_bytes(data)
                seen[digest] = fname
                stats.images += 1
            blocks.append((box[1], f"![page {idx} image {k}]({assets}/{fname})"))
    return assemble_blocks(blocks)


def convert_pdf(
    src: Path,
    out_dir: Path,
    md_name: str,
    *,
    images: bool = True,
    on_page: Callable[[int, int], None] | None = None,
) -> PdfConvertStats:
    """Convert ``src`` into ``out_dir/md_name`` (+ ``out_dir/<stem>_images/``).

    Raises :class:`ConvertError` when pdfplumber is missing or the PDF cannot
    be opened. An image that fails to render is counted and skipped."""
    if not PDFPLUMBER_AVAILABLE:
        raise ConvertError("pdfplumber is not installed (pip install dunders[office])")
    stats = PdfConvertStats()
    assets = assets_dir_name(md_name)
    assets_path = out_dir / assets
    seen: dict[str, str] = {}  # render hash -> file name
    form_extract = _form_extractor()
    pages_md: list[str] = []
    try:
        pdf = pdfplumber.open(src)
        pages = pdf.pages  # lazy in some readers (e.g. a wrong password)
    except Exception as exc:
        raise ConvertError(f"cannot open {src.name}: {exc}") from exc
    with pdf:
        total = len(pages)
        for idx, page in enumerate(pages, start=1):
            try:
                page_md = _convert_page(page, idx, stats, assets, assets_path,
                                        seen, form_extract, images)
            except Exception as exc:
                # One odd page must not cost the whole document.
                stats.pages_failed += 1
                page_md = f"*[page {idx} could not be converted: {exc}]*"
            finally:
                page.close()  # free pdfplumber's per-page caches
            if page_md:
                pages_md.append(page_md)
            stats.pages = idx
            if on_page is not None:
                on_page(idx, total)
    (out_dir / md_name).write_text("\n\n".join(pages_md) + "\n", encoding="utf-8")
    return stats


_OUR_IMAGE = re.compile(r"^p\d{3}-\d{2}\.png$")
_SCRATCH_MAX_AGE = 3600.0  # seconds before a leftover scratch dir is swept


def check_destination(src: Path, dest_md: Path) -> str | None:
    """Why ``dest_md`` (and its images folder) can't be written, or ``None``.

    The images folder is replaced wholesale, so it must hold nothing but
    images this converter wrote earlier — never the PDF itself, never the
    user's other files (``a b.md`` and ``a_b.md`` share ``a_b_images``)."""
    if dest_md.is_dir():
        return f"{dest_md.name} is a directory"
    if not dest_md.parent.is_dir():
        return f"no such directory: {dest_md.parent}"
    assets = dest_md.parent / assets_dir_name(dest_md.name)
    if assets.is_symlink() or (assets.exists() and not assets.is_dir()):
        return f"{assets.name} exists and is not a folder"
    if assets.is_dir():
        try:
            if Path(src).resolve().is_relative_to(assets.resolve()):
                return f"the PDF is inside {assets.name}/"
            foreign = [p.name for p in assets.iterdir() if not _OUR_IMAGE.match(p.name)]
        except OSError as exc:
            return str(exc)
        if foreign:
            return (f"{assets.name}/ holds other files ({foreign[0]}"
                    f"{', …' if len(foreign) > 1 else ''})")
    return None


def _sweep_scratch(parent: Path) -> None:
    """Remove scratch dirs a killed run left beside the destination."""
    now = time.time()
    for old in parent.glob(".dunders-pdf-*"):
        try:
            if old.is_dir() and now - old.stat().st_mtime > _SCRATCH_MAX_AGE:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass


def _commit(work: Path, dest_md: Path) -> None:
    """Move the finished result from ``work`` into place.

    The old images folder is first renamed into ``work`` (not deleted), so a
    failure at any step can be rolled back; it is discarded together with
    ``work`` only after the new ``.md`` is in place."""
    assets = assets_dir_name(dest_md.name)
    final_assets = dest_md.parent / assets
    new_assets = work / assets
    parked = work / ".old-assets"
    moved_old = moved_new = False
    try:
        if final_assets.is_dir():
            os.replace(final_assets, parked)
            moved_old = True
        if new_assets.is_dir():
            os.replace(new_assets, final_assets)
            moved_new = True
        os.replace(work / dest_md.name, dest_md)
    except BaseException:
        if moved_new:
            os.replace(final_assets, new_assets)
        if moved_old:
            os.replace(parked, final_assets)
        raise


def convert_pdf_subprocess(
    src: Path,
    dest_md: Path,
    *,
    cancel_event: threading.Event | None = None,
    on_tick: Callable[[], None] | None = None,
) -> PdfConvertStats:
    """Convert ``src`` to ``dest_md`` (+ its images folder) in a child process.

    The child writes into a scratch folder next to ``dest_md``; only a
    successful run is moved into place, replacing an existing ``dest_md`` and
    images folder (the caller confirms that first). Cancel kills the child and
    leaves the destination untouched (:class:`ConvertCancelled`)."""
    if not PDFPLUMBER_AVAILABLE:
        raise ConvertError("pdfplumber is not installed (pip install dunders[office])")
    dest_md = Path(dest_md)
    problem = check_destination(src, dest_md)
    if problem:
        raise ConvertError(problem)
    _sweep_scratch(dest_md.parent)
    work = Path(tempfile.mkdtemp(prefix=".dunders-pdf-", dir=dest_md.parent))
    try:
        err_path = work / ".err.txt"
        stats_path = work / ".stats.json"
        cmd = [sys.executable, "-m", "dunders.fm.pdf_to_md",
               str(src), str(work), dest_md.name, str(stats_path)]
        try:
            proc = run_child(cmd, err_path=err_path, name=src.name,
                             cancel_event=cancel_event, on_tick=on_tick)
        except ChildSpawnError:
            # No child possible (frozen interpreter…): convert in-process,
            # checking Cancel between pages.
            def _between_pages(_i: int, _n: int) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise ConvertCancelled(f"conversion of {src.name} cancelled")
                if on_tick is not None:
                    on_tick()

            stats = convert_pdf(src, work, dest_md.name, on_page=_between_pages)
        else:
            if proc.returncode != 0:
                raise ConvertError(child_error(proc, err_path))
            try:
                stats = PdfConvertStats(**json.loads(stats_path.read_text("utf-8")))
            except (OSError, ValueError, TypeError) as exc:
                raise ConvertError(f"conversion produced no result: {exc}") from exc
        # Last chance for a Cancel pressed after the child finished: past this
        # point the destination changes and the user must hear about it.
        if cancel_event is not None and cancel_event.is_set():
            raise ConvertCancelled(f"conversion of {src.name} cancelled")
        _commit(work, dest_md)
        return stats
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _main(argv: list[str]) -> int:
    """Child entry: ``python -m dunders.fm.pdf_to_md SRC OUT_DIR NAME.md STATS``."""
    if len(argv) != 4:
        print("usage: python -m dunders.fm.pdf_to_md SRC OUT_DIR NAME.md STATS",
              file=sys.stderr)
        return 2
    src, out_dir, name, stats_path = Path(argv[0]), Path(argv[1]), argv[2], Path(argv[3])
    try:
        stats = convert_pdf(src, out_dir, name)
    except ConvertError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    stats_path.write_text(json.dumps(asdict(stats)), encoding="utf-8")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a child process
    raise SystemExit(_main(sys.argv[1:]))
