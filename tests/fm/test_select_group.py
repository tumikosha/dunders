"""mc-style Select group (+), Unselect group (-), Invert selection (*)."""

from dunders.app import DundersApp
from dunders.fm.dialogs import InputDialog
from dunders.fm.file_panel import FilePanel


def _seed(d):
    for n in ("a.py", "B.PY", "c.txt", "d.log"):
        (d / n).write_text("x")
    (d / "pkg").mkdir()


def _names(panel: FilePanel) -> set[str]:
    return {e.name for e in panel.entries if e.loc in panel.selection}


async def _panel(app, pilot) -> FilePanel:
    await pilot.pause()
    await pilot.pause()
    panel = app._active_panel()
    panel.focus()
    await pilot.pause()
    return panel


async def test_select_by_mask_files_case_insensitive_and_exceptions(tmp_path):
    _seed(tmp_path)
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test(size=(100, 30)) as pilot:
        panel = await _panel(app, pilot)
        assert panel.select_by_mask("*.py") == 2
        assert _names(panel) == {"a.py", "B.PY"}
        panel.select_by_mask("*.py", select=False)
        assert _names(panel) == set()
        # "*" is files only; "-" excepts; "*/" picks folders.
        panel.select_by_mask("*;-*.log")
        assert _names(panel) == {"a.py", "B.PY", "c.txt"}
        panel.select_by_mask("*/")
        assert "pkg" in _names(panel)
        panel.clear_selection()
        panel.select_by_mask("*.txt")
        panel.invert_selection()
        assert _names(panel) == {"a.py", "B.PY", "d.log"}


async def test_plus_key_prompts_and_selects(tmp_path):
    _seed(tmp_path)
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test(size=(100, 30)) as pilot:
        panel = await _panel(app, pilot)
        await pilot.press("plus")
        await pilot.pause()
        dialog = app.query_one(InputDialog)
        assert dialog._input.value == "*"
        dialog._input.value = "*.txt"
        await pilot.press("enter")
        await pilot.pause()
        assert _names(panel) == {"c.txt"}
        assert not app.query(InputDialog)
        assert app.command_line._input.value == ""
        panel.focus()
        await pilot.pause()
        await pilot.press("asterisk")
        await pilot.pause()
        assert _names(panel) == {"a.py", "B.PY", "d.log"}


async def test_plus_goes_to_command_line_when_it_has_text(tmp_path):
    _seed(tmp_path)
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test(size=(100, 30)) as pilot:
        panel = await _panel(app, pilot)
        app.command_line._input.value = "echo 1"
        panel.focus()
        await pilot.pause()
        await pilot.press("plus")
        await pilot.pause()
        assert not app.query(InputDialog)
        assert app.command_line._input.value == "echo 1+"
