"""``HistoryInput`` — a single-line ``Input`` with a drop-down of past values.

Textual has no editable combo box, so this composes one: the ``Input`` stays
the place you type, a ``▼`` chip beside it (or Down / Alt+Down inside the
input) opens an ``OptionList`` of remembered values floating over the dialog,
and picking one fills the input. The list is an overlay (``overlay: screen``,
``layer: overlay``) so it never grows the fixed-height modal — the same trick
Textual's own ``SelectOverlay`` uses (see docs/textual-ui-cookbook.md,
"Select / combo").

The widget is storage-agnostic: the caller passes the choices and decides
when to persist (see :mod:`dunders.config.user_config` for the exclude-mask
history the copy and pack dialogs share).
"""

from __future__ import annotations

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option


__all__ = ["HistoryInput"]


class _DropChip(Static):
    """The clickable ``▼`` that toggles the history list."""

    def __init__(self, owner: "HistoryInput") -> None:
        super().__init__("▼", classes="hi-chip")
        self.tooltip = "History (Down)"
        self._owner = owner

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self._owner.toggle_list()


class HistoryInput(Vertical):
    """``Input`` plus a pick-list of ``choices``; ``.input`` is the field."""

    DEFAULT_CSS = """
    HistoryInput {
        height: auto;
        margin: 0 1;
    }
    HistoryInput > Horizontal {
        height: 1;
    }
    HistoryInput Input {
        width: 1fr;
    }
    HistoryInput Static.hi-chip {
        width: 3;
        height: 1;
        content-align: center middle;
        background: $panel;
        color: $text;
    }
    HistoryInput Static.hi-chip:hover {
        background: $accent;
    }
    HistoryInput OptionList {
        display: none;
        overlay: screen;
        constrain: none inside;
        layer: overlay;
        /* An overlay is placed at its parent's origin (margins are ignored);
           shift it below the input row so the field stays visible. */
        offset-y: 1;
        width: 1fr;
        height: auto;
        max-height: 8;
        border: none;
        padding: 0;
        background: $panel;
    }
    HistoryInput OptionList:focus {
        border: none;
    }
    HistoryInput.-open OptionList {
        display: block;
    }
    """

    def __init__(self, *, value: str = "", choices: list[str] | tuple[str, ...] = (),
                 placeholder: str = "", input_id: str | None = None,
                 id: str | None = None) -> None:
        super().__init__(id=id)
        self.input = Input(value=value, placeholder=placeholder, id=input_id)
        self._choices = self._clean(choices)
        self._list = OptionList(*self._options())

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield self.input
            yield _DropChip(self)
        yield self._list

    # -- choices --------------------------------------------------------

    @property
    def choices(self) -> list[str]:
        return list(self._choices)

    @staticmethod
    def _clean(choices: list[str] | tuple[str, ...]) -> list[str]:
        """Blank entries and duplicates dropped, order kept."""
        seen: set[str] = set()
        out: list[str] = []
        for c in choices:
            if c and c.strip() and c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def _options(self) -> list[Option]:
        # Option text is not markup: a mask like ``[-]x`` must show verbatim.
        return [Option(Text(c)) for c in self._choices]

    def set_choices(self, choices: list[str] | tuple[str, ...]) -> None:
        """Replace the offered values."""
        self._choices = self._clean(choices)
        self._list.clear_options()
        self._list.add_options(self._options())

    # -- open / close ---------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self.has_class("-open")

    def open_list(self) -> None:
        if not self._choices:
            return
        self.add_class("-open")
        try:
            idx = self._choices.index(self.input.value)
        except ValueError:
            idx = 0
        self._list.highlighted = idx
        self._list.focus()

    def close_list(self, *, refocus: bool = True) -> None:
        if not self.is_open:
            return
        self.remove_class("-open")
        if refocus:
            self.input.focus()

    def toggle_list(self) -> None:
        if self.is_open:
            self.close_list()
        else:
            self.open_list()

    # -- events ---------------------------------------------------------

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        idx = event.option_index
        if 0 <= idx < len(self._choices):
            self.input.value = self._choices[idx]
            self.input.cursor_position = len(self.input.value)
        self.close_list()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        # Clicking or tabbing away from the open list closes it without
        # stealing focus back from wherever it went.
        if event.widget is self._list:
            self.close_list(refocus=False)

    def on_key(self, event: events.Key) -> None:
        key = event.key
        if self.is_open:
            if key == "escape":
                event.stop()
                event.prevent_default()
                self.close_list()
            elif len(key) == 1 or key in ("tab", "shift+tab"):
                # Keep the dialog's letter hotkeys (c = Cancel, …) and its Tab
                # chain from firing while the list has focus.
                event.stop()
                event.prevent_default()
                if key in ("tab", "shift+tab"):
                    self.close_list()
            return
        if key in ("down", "alt+down") and self.app.focused is self.input:
            event.stop()
            event.prevent_default()
            self.open_list()
