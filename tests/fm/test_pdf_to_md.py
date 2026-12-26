"""PDF → Markdown file conversion (tables + images).

The pure helpers run everywhere. The conversion tests need pdfplumber and
Pillow (the ``dunders[office]`` extra) and build their PDF by hand — a heading,
a paragraph, a ruled 3×2 table and an embedded JPEG — so no fixture files or
PDF writer library are involved.
"""

from __future__ import annotations

import io
import threading
from pathlib import Path

import pytest

from dunders.fm.pdf_to_md import (
    assemble_blocks,
    assets_dir_name,
    clamp_bbox,
    lines_to_paragraphs,
    table_to_markdown,
)


# ---- pure helpers ------------------------------------------------------------

class TestNames:
    @pytest.mark.parametrize("name,expected", [
        ("report.md", "report_images"),
        ("My Report (v2).md", "My_Report_v2_images"),
        ("Отчёт 2026.md", "Отчёт_2026_images"),
        ("!!!.md", "document_images"),
    ])
    def test_assets_dir_name_is_link_safe(self, name, expected):
        assert assets_dir_name(name) == expected


class TestTable:
    def test_basic(self):
        md = table_to_markdown([["Name", "Qty"], ["apple", "3"], ["pear", None]])
        assert md.splitlines() == [
            "| Name | Qty |", "|---|---|", "| apple | 3 |", "| pear |  |"]

    def test_pipes_newlines_ragged_and_empty_rows(self):
        md = table_to_markdown([["a|b", "c\nd"], [None, None], ["x"]])
        assert md.splitlines() == ["| a\\|b | c d |", "|---|---|", "| x |  |"]

    def test_empty(self):
        assert table_to_markdown([]) == ""
        assert table_to_markdown([[None, ""]]) == ""


class TestClamp:
    PAGE = (0, 0, 10, 10)

    def test_inside(self):
        assert clamp_bbox((1, 2, 3, 4), self.PAGE) == (1, 2, 3, 4)

    def test_clipped(self):
        assert clamp_bbox((-5, -1, 20, 30), self.PAGE) == (0, 0, 10, 10)

    def test_off_page(self):
        assert clamp_bbox((11, 0, 20, 5), self.PAGE) is None

    def test_offset_page_box(self):
        # MediaBox [100 100 700 900] -> pdfplumber page.bbox (100, -100, 700, 700)
        assert clamp_bbox((50, -150, 200, 20), (100, -100, 700, 700)) == (
            100, -100, 200, 20)


def _ln(text, top, size=10.0, height=12.0):
    return {"text": text, "top": top, "bottom": top + height, "size": size}


class TestParagraphs:
    def test_gap_splits_and_lines_join(self):
        paras = lines_to_paragraphs([
            _ln("first line", 0), _ln("continues", 12),
            _ln("second para", 40),
        ])
        assert [t for _, t in paras] == ["first line continues", "second para"]
        assert paras[1][0] == 40

    def test_hyphenation_joined(self):
        paras = lines_to_paragraphs([_ln("conver-", 0), _ln("sion done", 12)])
        assert paras[0][1] == "conversion done"

    def test_headings_by_size(self):
        paras = lines_to_paragraphs([
            _ln("Big Title", 0, size=20, height=24),
            _ln("Section", 40, size=12.5),
            _ln("body one", 70), _ln("body two", 82), _ln("body three", 94),
        ])
        assert [t for _, t in paras] == [
            "## Big Title", "### Section", "body one body two body three"]

    def test_list_items_split_and_bullets(self):
        paras = lines_to_paragraphs([
            _ln("1. first step", 0), _ln("2. second step", 12),
            _ln("• bullet", 24), _ln("wrapped", 36),
        ])
        assert [t for _, t in paras] == [
            "1. first step", "2. second step", "- bullet wrapped"]

    def test_blank_lines_ignored(self):
        assert lines_to_paragraphs([_ln("   ", 0)]) == []


def test_assemble_orders_by_top():
    assert assemble_blocks([(50, "b"), (10, "a"), (30, "  ")]) == "a\n\nb"


# ---- conversion (needs the office extra) -------------------------------------

def _jpeg(w=120, h=80) -> bytes:
    from PIL import Image

    img = Image.new("RGB", (w, h), (200, 30, 30))
    for x in range(w):
        img.putpixel((x, h // 2), (0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_pdf(path: Path, mediabox: tuple[int, int, int, int] = (0, 0, 600, 800)
             ) -> None:
    """One A4-ish page: heading, paragraph, ruled table, a 120x80pt image,
    and a tiny 8x8pt image that must be skipped as decoration."""
    jpeg = _jpeg()
    tiny = _jpeg(8, 8)
    ops = [
        "BT /F1 22 Tf 50 750 Td (Quarterly Report) Tj ET",
        "BT /F1 11 Tf 50 720 Td (Sales went up in every region.) Tj ET",
        "0.5 w",
    ]
    # Table: 3 rows x 2 cols, top-left at (50, 680), cell 120x20.
    x0, y_top, cw, rh = 50, 680, 120, 20
    for r in range(4):
        y = y_top - r * rh
        ops.append(f"{x0} {y} m {x0 + 2 * cw} {y} l S")
    for c in range(3):
        x = x0 + c * cw
        ops.append(f"{x} {y_top} m {x} {y_top - 3 * rh} l S")
    cells = [["Region", "Total"], ["North", "120"], ["South", "95"]]
    for r, row in enumerate(cells):
        for c, txt in enumerate(row):
            ops.append(f"BT /F1 10 Tf {x0 + c * cw + 4} {y_top - (r + 1) * rh + 6} Td ({txt}) Tj ET")
    ops.append("q 120 0 0 80 50 450 cm /Im1 Do Q")
    ops.append("q 8 0 0 8 300 450 cm /Im2 Do Q")
    content = "\n".join(ops).encode()

    objs: list[bytes] = []
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objs.append(
        f"<< /Type /Page /Parent 2 0 R /MediaBox [{' '.join(map(str, mediabox))}] "
        "/Resources << /Font << /F1 4 0 R >> /XObject << /Im1 6 0 R /Im2 7 0 R >> >> "
        "/Contents 5 0 R >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    for data, (w, h) in ((jpeg, (120, 80)), (tiny, (8, 8))):
        objs.append(
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            f"/Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))


@pytest.fixture
def office():
    pytest.importorskip("pdfplumber")
    pytest.importorskip("PIL")


@pytest.mark.usefixtures("office")
class TestConvert:
    def test_tables_images_and_text_in_order(self, tmp_path):
        from dunders.fm.pdf_to_md import convert_pdf

        pdf = tmp_path / "q.pdf"
        make_pdf(pdf)
        out = tmp_path / "out"
        out.mkdir()
        stats = convert_pdf(pdf, out, "q.md")
        md = (out / "q.md").read_text("utf-8")
        assert (stats.pages, stats.tables, stats.images) == (1, 1, 1)
        assert "## Quarterly Report" in md
        assert "| Region | Total |" in md and "| North | 120 |" in md
        img_line = "![page 1 image 1](q_images/p001-01.png)"
        assert img_line in md.splitlines()
        # reading order: heading, paragraph, table, image
        order = [md.index(s) for s in (
            "Quarterly Report", "Sales went up", "| Region", img_line)]
        assert order == sorted(order)
        # table text is not repeated as loose paragraphs
        assert md.count("North") == 1
        png = out / "q_images" / "p001-01.png"
        assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert len(list((out / "q_images").iterdir())) == 1  # tiny one skipped

    def test_viewer_renders_the_images_inline(self, tmp_path):
        from dunders.fm.markdown_viewer import split_markdown_blocks
        from dunders.fm.pdf_to_md import convert_pdf

        pdf = tmp_path / "q.pdf"
        make_pdf(pdf)
        convert_pdf(pdf, tmp_path, "q.md")
        segs = split_markdown_blocks((tmp_path / "q.md").read_text("utf-8"), tmp_path)
        assert [s.kind for s in segs].count("img") == 1

    def test_subprocess_moves_result_into_place(self, tmp_path):
        from dunders.fm.pdf_to_md import convert_pdf_subprocess

        pdf = tmp_path / "q.pdf"
        make_pdf(pdf)
        dest = tmp_path / "doc.md"
        stale = tmp_path / "doc_images"
        stale.mkdir()
        (stale / "p009-01.png").write_bytes(b"old")  # an earlier run's image
        stats = convert_pdf_subprocess(pdf, dest)
        assert stats.images == 1 and dest.is_file()
        assert sorted(p.name for p in stale.iterdir()) == ["p001-01.png"]
        assert not list(tmp_path.glob(".dunders-pdf-*"))  # scratch removed

    def test_cancel_leaves_destination_untouched(self, tmp_path):
        from dunders.fm.doc_converter import ConvertCancelled
        from dunders.fm.pdf_to_md import convert_pdf_subprocess

        pdf = tmp_path / "q.pdf"
        make_pdf(pdf)
        dest = tmp_path / "doc.md"
        dest.write_text("keep")
        ev = threading.Event()
        ev.set()
        with pytest.raises(ConvertCancelled):
            convert_pdf_subprocess(pdf, dest, cancel_event=ev)
        assert dest.read_text() == "keep"
        assert not list(tmp_path.glob(".dunders-pdf-*"))

    def test_broken_pdf_is_a_convert_error(self, tmp_path):
        from dunders.fm.doc_converter import ConvertError
        from dunders.fm.pdf_to_md import convert_pdf_subprocess

        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"not a pdf")
        with pytest.raises(ConvertError):
            convert_pdf_subprocess(bad, tmp_path / "bad.md")
        assert not (tmp_path / "bad.md").exists()


# ---- app wiring ------------------------------------------------------------------

def _app_panels(app):
    from dunders.fm.file_panel import FilePanel
    from dunders.windowing import Desktop, Window

    desktop = app.query_one(Desktop)
    left = desktop.query_one("#panel-left", Window).content
    assert isinstance(left, FilePanel)
    return left


async def test_menu_and_command_registered(tmp_path):
    from dunders.app import DundersApp

    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        cmd = app.command_registry.get("pdf.to_md")
        assert cmd is not None and cmd.label == "Convert PDF to Markdown…"
        file_menu = next(m for m in app.menu_bar.menus if m.label == "File")
        assert "pdf.to_md" in {getattr(i, "command_id", None) for i in file_menu.items}


@pytest.mark.usefixtures("office")
async def test_app_converts_pdf_under_cursor(tmp_path):
    from dunders.app import DundersApp
    from dunders.fm.dialogs import InputDialog

    make_pdf(tmp_path / "q.pdf")
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        left = _app_panels(app)
        left.cursor = next(i for i, e in enumerate(left.entries) if e.name == "q.pdf")
        app.action_pdf_to_markdown()
        await pilot.pause()
        dialog = app.query_one(InputDialog)
        assert dialog._input.value == str(tmp_path / "q.md")
        dialog.post_message(InputDialog.Submitted(dialog, str(tmp_path / "q.md")))
        from dunders.fm.dialogs import ProgressDialog

        # Done = result in place AND the worker's finish closed the modal
        # (leaving run_test earlier lets that finish land on a torn-down app).
        for _ in range(200):
            await pilot.pause(0.05)
            if (tmp_path / "q.md").exists() and not app.query(ProgressDialog):
                break
        assert "| Region | Total |" in (tmp_path / "q.md").read_text("utf-8")
        assert (tmp_path / "q_images" / "p001-01.png").exists()


async def test_app_refuses_non_pdf(tmp_path):
    from dunders.app import DundersApp
    from dunders.fm.dialogs import InputDialog

    (tmp_path / "a.txt").write_text("x")
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        left = _app_panels(app)
        left.cursor = next(i for i, e in enumerate(left.entries) if e.name == "a.txt")
        app.action_pdf_to_markdown()
        await pilot.pause()
        assert not app.query(InputDialog)


class TestTableSanity:
    CELLS = [(0, 0, 50, 10), (50, 0, 100, 10)]

    def _w(self, x0, x1, top=2, bottom=8):
        return {"x0": x0, "x1": x1, "top": top, "bottom": bottom}

    def test_words_inside_cells(self):
        from dunders.fm.pdf_to_md import words_fit_cells

        assert words_fit_cells([self._w(5, 40), self._w(55, 90)], self.CELLS)

    def test_words_cut_by_borders_reject(self):
        from dunders.fm.pdf_to_md import words_fit_cells

        assert not words_fit_cells([self._w(40, 60), self._w(5, 20)], self.CELLS)

    def test_no_words(self):
        from dunders.fm.pdf_to_md import words_fit_cells

        assert not words_fit_cells([], self.CELLS)


class TestCardGrid:
    def test_layout_cards_rejected(self):
        from dunders.fm.pdf_to_md import looks_like_card_grid

        para = "A long paragraph of explanatory prose that fills a layout box " * 2
        assert looks_like_card_grid([[para, None, None], [None, None, para]])

    def test_blank_form_kept(self):
        from dunders.fm.pdf_to_md import looks_like_card_grid

        rows = [["Nr.", "Activ", "Cod", "Sold"], ["1", "Stocuri", "060", None],
                [None, "Numerar", "090", None]]
        assert not looks_like_card_grid(rows)

    def test_dense_table_kept(self):
        from dunders.fm.pdf_to_md import looks_like_card_grid

        assert not looks_like_card_grid([["a", "b"], ["1", "2"]])


class TestDestinationChecks:
    def test_ok(self, tmp_path):
        from dunders.fm.pdf_to_md import check_destination

        assert check_destination(tmp_path / "q.pdf", tmp_path / "q.md") is None
        (tmp_path / "q_images").mkdir()
        (tmp_path / "q_images" / "p001-01.png").write_bytes(b"x")
        assert check_destination(tmp_path / "q.pdf", tmp_path / "q.md") is None

    def test_dest_is_directory(self, tmp_path):
        from dunders.fm.pdf_to_md import check_destination

        (tmp_path / "q.md").mkdir()
        assert "directory" in check_destination(tmp_path / "q.pdf", tmp_path / "q.md")

    def test_foreign_files_in_images_folder(self, tmp_path):
        from dunders.fm.pdf_to_md import check_destination

        (tmp_path / "q_images").mkdir()
        (tmp_path / "q_images" / "precious.txt").write_text("x")
        assert "precious.txt" in check_destination(tmp_path / "q.pdf", tmp_path / "q.md")

    def test_pdf_inside_images_folder(self, tmp_path):
        from dunders.fm.pdf_to_md import check_destination

        folder = tmp_path / "x_images"
        folder.mkdir()
        (folder / "q.pdf").write_bytes(b"%PDF")
        assert "inside" in check_destination(folder / "q.pdf", tmp_path / "x.md")

    def test_images_name_is_a_file_or_link(self, tmp_path):
        from dunders.fm.pdf_to_md import check_destination

        (tmp_path / "q_images").write_text("x")
        assert check_destination(tmp_path / "q.pdf", tmp_path / "q.md")
        (tmp_path / "q_images").unlink()
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "q_images").symlink_to(tmp_path / "elsewhere")
        assert check_destination(tmp_path / "q.pdf", tmp_path / "q.md")


class TestCommitRollback:
    def test_failed_md_replace_restores_old_images(self, tmp_path, monkeypatch):
        from dunders.fm import pdf_to_md

        work = tmp_path / "work"
        (work / "q_images").mkdir(parents=True)
        (work / "q_images" / "p001-01.png").write_bytes(b"new")
        (work / "q.md").write_text("new")
        old = tmp_path / "q_images"
        old.mkdir()
        (old / "p001-01.png").write_bytes(b"old")
        (tmp_path / "q.md").write_text("old")
        real = pdf_to_md.os.replace

        def flaky(a, b):
            if Path(b).name == "q.md":
                raise OSError("disk full")
            return real(a, b)

        monkeypatch.setattr(pdf_to_md.os, "replace", flaky)
        with pytest.raises(OSError):
            pdf_to_md._commit(work, tmp_path / "q.md")
        assert (old / "p001-01.png").read_bytes() == b"old"
        assert (tmp_path / "q.md").read_text() == "old"
        assert (work / "q_images" / "p001-01.png").read_bytes() == b"new"


@pytest.mark.usefixtures("office")
class TestOddPdfs:
    @pytest.mark.parametrize("box", [(100, 100, 700, 900), (0, -200, 600, 600)])
    def test_offset_mediabox(self, tmp_path, box):
        from dunders.fm.pdf_to_md import convert_pdf

        make_pdf(tmp_path / "q.pdf", mediabox=box)
        stats = convert_pdf(tmp_path / "q.pdf", tmp_path, "q.md")
        assert stats.pages_failed == 0
        assert stats.pages == 1

    def test_refused_destination_is_a_convert_error(self, tmp_path):
        from dunders.fm.doc_converter import ConvertError
        from dunders.fm.pdf_to_md import convert_pdf_subprocess

        make_pdf(tmp_path / "q.pdf")
        (tmp_path / "q_images").mkdir()
        (tmp_path / "q_images" / "keep.txt").write_text("x")
        with pytest.raises(ConvertError):
            convert_pdf_subprocess(tmp_path / "q.pdf", tmp_path / "q.md")
        assert (tmp_path / "q_images" / "keep.txt").exists()

    def test_cancel_after_child_finished_does_not_commit(self, tmp_path, monkeypatch):
        from dunders.fm import pdf_to_md
        from dunders.fm.doc_converter import ConvertCancelled

        make_pdf(tmp_path / "q.pdf")
        ev = threading.Event()
        real = pdf_to_md.run_child

        def run_then_cancel(*a, **kw):
            proc = real(*a, **kw)
            ev.set()  # Cancel pressed just after the child exited
            return proc

        monkeypatch.setattr(pdf_to_md, "run_child", run_then_cancel)
        with pytest.raises(ConvertCancelled):
            pdf_to_md.convert_pdf_subprocess(tmp_path / "q.pdf", tmp_path / "q.md",
                                             cancel_event=ev)
        assert not (tmp_path / "q.md").exists()

    def test_in_process_fallback_honours_cancel(self, tmp_path, monkeypatch):
        from dunders.fm import pdf_to_md
        from dunders.fm.doc_converter import ChildSpawnError, ConvertCancelled

        make_pdf(tmp_path / "q.pdf")

        def no_spawn(*a, **kw):
            raise ChildSpawnError("no fork")

        monkeypatch.setattr(pdf_to_md, "run_child", no_spawn)
        stats = pdf_to_md.convert_pdf_subprocess(tmp_path / "q.pdf", tmp_path / "a.md")
        assert stats.tables == 1 and (tmp_path / "a.md").exists()
        ev = threading.Event()
        ev.set()
        with pytest.raises(ConvertCancelled):
            pdf_to_md.convert_pdf_subprocess(tmp_path / "q.pdf", tmp_path / "b.md",
                                             cancel_event=ev)
        assert not (tmp_path / "b.md").exists()

    def test_old_scratch_swept(self, tmp_path):
        import os
        import time

        from dunders.fm.pdf_to_md import convert_pdf_subprocess

        make_pdf(tmp_path / "q.pdf")
        stale = tmp_path / ".dunders-pdf-stale"
        stale.mkdir()
        old = time.time() - 7200
        os.utime(stale, (old, old))
        fresh = tmp_path / ".dunders-pdf-live"
        fresh.mkdir()
        convert_pdf_subprocess(tmp_path / "q.pdf", tmp_path / "q.md")
        assert not stale.exists() and fresh.exists()
