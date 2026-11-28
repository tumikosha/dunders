"""Exclude-mask history: persisted in config.json, offered in a drop-down."""

from textual.app import App, ComposeResult

from dunders.config.user_config import (
    EXCLUDE_HISTORY_CAP, get_exclude_history, remember_exclude,
)
from dunders.fm.dialogs import _exclude_history_input
from dunders.fm.exclude import DEFAULT_EXCLUDE
from dunders.fm.history_input import HistoryInput


def test_remember_moves_to_top_dedups_and_caps():
    assert get_exclude_history() == []
    remember_exclude("a")
    remember_exclude("b")
    remember_exclude("a")
    assert get_exclude_history() == ["a", "b"]
    remember_exclude("   ")                 # blank is not recorded
    assert get_exclude_history() == ["a", "b"]
    for i in range(EXCLUDE_HISTORY_CAP + 5):
        remember_exclude(f"m{i}")
    assert len(get_exclude_history()) == EXCLUDE_HISTORY_CAP


async def test_field_prefills_last_mask_and_always_offers_default():
    # Input() needs an active app, as it always has inside a dialog.
    async with App().run_test():
        box = _exclude_history_input(DEFAULT_EXCLUDE, "x")
        assert box.input.value == DEFAULT_EXCLUDE
        assert box.choices == [DEFAULT_EXCLUDE]
        remember_exclude("node_modules;*.pyc")
        box = _exclude_history_input(DEFAULT_EXCLUDE, "x")
        assert box.input.value == "node_modules;*.pyc"
        assert box.choices == ["node_modules;*.pyc", DEFAULT_EXCLUDE]


class _Host(App):
    def compose(self) -> ComposeResult:
        yield HistoryInput(value="one", choices=["one", "two", "three"], id="hi")


async def test_down_opens_list_and_enter_picks():
    app = _Host()
    async with app.run_test() as pilot:
        hi = app.query_one(HistoryInput)
        hi.input.focus()
        await pilot.press("down")
        await pilot.pause()
        assert hi.is_open
        await pilot.press("down", "enter")
        await pilot.pause()
        assert not hi.is_open
        assert hi.input.value == "two"
        assert app.focused is hi.input


async def test_escape_closes_list_without_changing_value():
    app = _Host()
    async with app.run_test() as pilot:
        hi = app.query_one(HistoryInput)
        hi.input.focus()
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("down", "escape")
        await pilot.pause()
        assert not hi.is_open
        assert hi.input.value == "one"
        assert app.focused is hi.input
