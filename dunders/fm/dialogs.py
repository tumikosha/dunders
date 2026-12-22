"""Modal dialog content classes used by Phase 3 file operations.

Each dialog is a WindowContent that renders a small panel and posts a
Result message when the user makes a decision. The host app is responsible
for putting the dialog inside a ModalWindow (e.g. via show_modal) and for
closing the window after Result is received.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import TYPE_CHECKING

from rich.segment import Segment
from rich.style import Style as RichStyle
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.coordinate import Coordinate
from textual.message import Message
from textual.strip import Strip
from textual import events
from textual.widget import Widget
from textual.widgets import DataTable, Input, Static

from dunders.fm.actions import SKIP_SAME_SIZE, CopyStatus
from dunders.fm.exclude import (
    DEFAULT_EXCLUDE, DEFAULT_PACK_EXCLUDE, parse_exclude_masks,
)
from dunders.config.user_config import get_exclude_history, remember_exclude
from dunders.fm.file_entry import format_size
from dunders.fm.history_input import HistoryInput
from dunders.windowing.content import WindowContent
from dunders.windowing.helpers import ModalWindow
from dunders.windowing.palette import Palette
from dunders.windowing.window import Window

if TYPE_CHECKING:
    from dunders.fm.find_file import FindOptions
    from dunders.fm.folder_stats import FolderStats


__all__ = [
    "AddBookmarkDialog",
    "BookmarksDialog",
    "ChangeAttributesDialog",
    "ConfirmDialog",
    "CopyMoveDialog",
    "DEFAULT_EXCLUDE_MASKS",
    "DockerRunDialog",
    "FindFileDialog",
    "InputDialog",
    "NewFileDialog",
    "PackDialog",
    "ProgressDialog",
    "ShadowButton",
]


class ShadowButton(Widget):
    """A single-row button — `  <label>  ` with a bright background.

    Click on the face, or Enter/Space when focused, posts
    :class:`ShadowButton.Pressed`. (The name is historical: it used to draw
    a Turbo Vision drop shadow, since dropped for a flat look.)
    """

    DEFAULT_CSS = """
    ShadowButton {
        width: auto;
        height: 1;
        margin: 0 1 0 0;
    }
    """

    can_focus = True

    BINDINGS = [
        Binding("enter", "press", show=False),
        Binding("space", "press", show=False),
    ]

    class Pressed(Message):
        def __init__(self, button: "ShadowButton") -> None:
            self.button = button
            super().__init__()

    def __init__(
        self,
        label: str,
        *,
        id: str | None = None,
        face_bg: str = "rgb(0,160,176)",
        face_fg: str = "rgb(255,255,255)",
        hotkey: str | None = None,
    ) -> None:
        super().__init__(id=id)
        self.label = label
        self._face_bg = face_bg
        self._face_fg = face_fg
        # Hotkey letter (case-insensitive). If set, render_line underlines
        # the first matching character in the label so users see which
        # key activates the button. The dialog hosting the button is
        # responsible for binding that letter to the action — the button
        # itself does NOT register a binding (it would only fire when the
        # button is focused, which defeats the point of a hotkey).
        self.hotkey = hotkey.lower() if hotkey else None

    @property
    def _face(self) -> str:
        return f"  {self.label}  "

    def _hotkey_index(self) -> int:
        """Index of the hotkey character inside `_face`, or -1."""
        if not self.hotkey:
            return -1
        face_lower = self._face.lower()
        return face_lower.find(self.hotkey)

    def get_content_width(self, container, viewport) -> int:
        return len(self._face)

    def get_content_height(self, container, viewport, width) -> int:
        return 1

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        if width <= 0:
            return Strip.blank(0)
        face = self._face
        face_w = len(face)
        if y == 0:
            face_style = RichStyle(
                color=self._face_fg,
                bgcolor=self._face_bg,
                bold=True,
                reverse=self.has_focus,
            )
            hk = self._hotkey_index()
            tail_w = max(0, width - face_w)
            if hk < 0:
                return Strip([
                    Segment(face, face_style),
                    Segment(" " * tail_w),
                ])
            # Split face into [pre][hot][post] so the hotkey char gets
            # an extra `underline` style on top of the face style.
            hot_style = face_style + RichStyle(underline=True)
            return Strip([
                Segment(face[:hk], face_style),
                Segment(face[hk], hot_style),
                Segment(face[hk + 1:], face_style),
                Segment(" " * tail_w),
            ])
        return Strip.blank(width)

    def on_click(self, event) -> None:
        if event.y == 0 and 0 <= event.x < len(self._face):
            event.stop()
            self.action_press()

    def action_press(self) -> None:
        self.post_message(ShadowButton.Pressed(self))


def _exclude_history_input(default: str, input_id: str) -> HistoryInput:
    """The "Exclude names matching" field of the copy/move and pack dialogs.

    Prefilled with the last mask used (or ``default`` before there is any
    history); the drop-down offers the remembered masks plus ``default`` so
    the stock mask is always one pick away. Recorded on submit by
    :func:`remember_exclude`.
    """
    history = get_exclude_history()
    return HistoryInput(
        value=history[0] if history else default,
        choices=[*history, default],
        placeholder="e.g. node_modules;*.pyc;-.gitignore",
        input_id=input_id,
    )


class FocusChainMixin:
    """Keyboard navigation mixin for modal dialogs.

    Provides a uniform Tab / Shift+Tab / Left / Right focus chain across
    a subclass-provided list of focusable widgets. Originally lifted from
    `ChangeAttributesDialog`. Up/Down are deliberately NOT included — they
    would clash with `Input` cursor-line navigation; dialogs that need
    Up/Down (e.g. perm-checkbox columns) declare them in their own
    `BINDINGS`.

    Subclass contract:
        - Override `_focusables()` to return widgets in tab order.
        - Place the mixin BEFORE `Container` in the bases so the
          `__init_subclass__` runs before the DOMNode chain freezes.

    Implementation note: Textual collects `BINDINGS` only from classes
    inheriting `DOMNode`, so a plain Python mixin's `BINDINGS` are
    invisible to the binding registry. To work around that we splice
    the nav bindings into the concrete subclass's `BINDINGS` via
    `__init_subclass__` — the subclass IS a DOMNode, so its BINDINGS
    are honoured.
    """

    NAV_BINDINGS = [
        Binding("tab",       "focus_next",        show=False),
        Binding("shift+tab", "focus_prev",        show=False),
        Binding("left",      "select_button(-1)", show=False),
        Binding("right",     "select_button(1)",  show=False),
    ]

    def __init_subclass__(cls, **kwargs) -> None:
        # Splice nav bindings BEFORE delegating up the chain — DOMNode's
        # __init_subclass__ snapshots BINDINGS into its registry, so we
        # must mutate cls.BINDINGS first.
        own = list(getattr(cls, "BINDINGS", []) or [])
        own_keys = {b.key for b in own if hasattr(b, "key")}
        cls.BINDINGS = own + [
            b for b in FocusChainMixin.NAV_BINDINGS if b.key not in own_keys
        ]
        super().__init_subclass__(**kwargs)

    def _focusables(self) -> list[Widget]:
        return []

    def _current_focus_index(self) -> int:
        focused = self.app.focused if self.app is not None else None
        for i, w in enumerate(self._focusables()):
            if w is focused:
                return i
        return -1

    def _move_focus(self, delta: int) -> None:
        chain = self._focusables()
        if not chain:
            return
        idx = self._current_focus_index()
        if idx == -1:
            chain[0].focus()
            return
        chain[(idx + delta) % len(chain)].focus()

    def action_focus_next(self) -> None:
        self._move_focus(1)

    def action_focus_prev(self) -> None:
        self._move_focus(-1)

    def action_select_button(self, delta: int) -> None:
        # Left/Right only swap between buttons. If focus is on an Input
        # (or anything that isn't a ShadowButton/DialogButton), no-op so
        # cursor movement inside the Input keeps working.
        focused = self.app.focused if self.app is not None else None
        if not isinstance(focused, (ShadowButton, DialogButton)):
            return
        chain = self._focusables()
        idx = self._current_focus_index()
        if idx == -1 or not chain:
            return
        n = len(chain)
        # Walk in `delta` direction until we hit the next focusable that
        # is also a button. Stops if we wrap fully.
        for step in range(1, n + 1):
            cand = chain[(idx + delta * step) % n]
            if isinstance(cand, (ShadowButton, DialogButton)):
                cand.focus()
                return


class ConfirmDialog(FocusChainMixin, Container, WindowContent):
    """Yes/No confirmation with clickable shadow buttons.

    Y/Enter confirms, N/Esc cancels — keyboard bindings bubble up from
    inner buttons so the hotkeys still work no matter what is focused.
    """

    # Dialog itself is not focusable — keyboard focus belongs to one of
    # the ShadowButtons. If the container were also focusable, Textual's
    # default Tab traversal would land on it AFTER our FocusChainMixin
    # cycled the buttons, breaking the wrap from No → Yes.
    can_focus = False

    BINDINGS = [
        Binding("y", "confirm", show=False),
        Binding("enter", "confirm", show=False),
        Binding("n", "cancel", show=False),
        Binding("escape", "cancel", show=False),
    ]

    DEFAULT_CSS = """
    ConfirmDialog {
        layout: vertical;
    }
    ConfirmDialog #cd-prompt {
        margin: 1 1 0 1;
    }
    ConfirmDialog #cd-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Result(Message):
        def __init__(self, dialog: "ConfirmDialog", confirmed: bool) -> None:
            self.dialog = dialog
            self.confirmed = confirmed
            super().__init__()

    def __init__(self, prompt: str, *, context: object | None = None) -> None:
        super().__init__()
        self.prompt = prompt
        # Caller-supplied payload (e.g. a DeleteRequest dataclass) so the
        # App's on_confirm_dialog_result can dispatch by isinstance.
        self.context = context
        self.window_title = "Confirm"

    def compose(self) -> ComposeResult:
        yield Static(self.prompt, id="cd-prompt")
        with Horizontal(id="cd-buttons"):
            yield ShadowButton(
                "Yes", id="cd-yes", hotkey="y"
            )
            yield ShadowButton(
                "No", id="cd-no", face_bg="rgb(160,40,40)", hotkey="n"
            )

    def on_mount(self) -> None:
        self.call_after_refresh(self._focus_default)

    def _focus_default(self) -> None:
        try:
            self.query_one("#cd-yes", ShadowButton).focus()
        except Exception:
            pass

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self.query_one("#cd-yes", ShadowButton),
                self.query_one("#cd-no", ShadowButton),
            ]
        except Exception:
            return []

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "cd-yes":
            self.action_confirm()
        elif event.button.id == "cd-no":
            self.action_cancel()

    def action_confirm(self) -> None:
        self.post_message(ConfirmDialog.Result(self, True))

    def action_cancel(self) -> None:
        self.post_message(ConfirmDialog.Result(self, False))


class QuitDialog(FocusChainMixin, Container, WindowContent):
    """Quit confirmation: leave the shell in the start dir or the panel's dir.

    The shell can only follow the panel when it was launched through the
    ``dunders --shell-init`` wrapper (see ``dunders.shell_init``); the choice
    is reported either way and the app decides what to do with it.

    Y = Yes, start dir (the old plain "Yes"), C = Yes, current dir,
    N/Esc = No. Enter presses the focused button (ShadowButton's own binding).
    """

    can_focus = False

    START = "start"
    CURRENT = "current"

    BINDINGS = [
        Binding("y", "choose('start')", show=False),
        Binding("c", "choose('current')", show=False),
        Binding("n", "cancel", show=False),
        Binding("escape", "cancel", show=False),
    ]

    DEFAULT_CSS = """
    QuitDialog { layout: vertical; }
    QuitDialog #qd-prompt { margin: 1 1 0 1; }
    QuitDialog #qd-buttons { height: 1; align: center middle; margin-top: 1; }
    QuitDialog #qd-note { margin: 1 1 0 1; text-style: dim; }
    """

    class Result(Message):
        def __init__(self, dialog: "QuitDialog", choice: str | None) -> None:
            self.dialog = dialog
            self.choice = choice  # START / CURRENT, or None for "No"
            super().__init__()

    def __init__(
        self, prompt: str = "Quit dunders?", note: str | None = None
    ) -> None:
        super().__init__()
        self.prompt = prompt
        # Shown under the buttons, e.g. "the shell wrapper is not installed".
        self.note = note
        self.window_title = "Exit"

    def compose(self) -> ComposeResult:
        yield Static(self.prompt, id="qd-prompt", markup=False)
        with Horizontal(id="qd-buttons"):
            yield ShadowButton(
                "Yes, start dir", id="qd-start", hotkey="y"
            )
            yield ShadowButton(
                "Yes, current dir", id="qd-current", hotkey="c"
            )
            yield ShadowButton("No", id="qd-no", hotkey="n")
        if self.note:
            yield Static(self.note, id="qd-note", markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(self._focus_default)

    def _focus_default(self) -> None:
        try:
            self.query_one("#qd-start", ShadowButton).focus()
        except Exception:
            pass

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self.query_one("#qd-start", ShadowButton),
                self.query_one("#qd-current", ShadowButton),
                self.query_one("#qd-no", ShadowButton),
            ]
        except Exception:
            return []

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        choice = {"qd-start": self.START, "qd-current": self.CURRENT}.get(
            event.button.id or ""
        )
        self.post_message(QuitDialog.Result(self, choice))

    def action_choose(self, choice: str) -> None:
        self.post_message(QuitDialog.Result(self, choice))

    def action_cancel(self) -> None:
        self.post_message(QuitDialog.Result(self, None))


class AboutDialog(Container, WindowContent):
    """Informational About modal: app name, version, and an OK button.

    Purely informational — Enter / Esc / OK all dismiss. Like
    ``SqlHistoryDialog`` it dismisses itself by posting ``Window.Closed`` up to
    the enclosing ``ModalWindow`` (``show_modal`` also closes it on Esc /
    click-outside)."""

    can_focus = False  # the OK button takes focus; the dialog is a host

    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("enter", "close", show=False),
    ]

    DEFAULT_CSS = """
    AboutDialog { layout: vertical; }
    AboutDialog #about-body {
        margin: 1 2 0 2;
        width: 1fr;
        text-align: center;
    }
    AboutDialog #about-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text
        self.window_title = "About"

    def compose(self) -> ComposeResult:
        # markup=False: the body is plain text (version strings etc.) and must
        # render literally — never parsed as Textual markup.
        yield Static(self._text, id="about-body", markup=False)
        with Horizontal(id="about-buttons"):
            yield ShadowButton("OK", id="about-ok",
                               face_bg="rgb(60,90,140)", hotkey="o")

    def on_mount(self) -> None:
        self.call_after_refresh(self._focus_ok)

    def _focus_ok(self) -> None:
        try:
            self.query_one("#about-ok", ShadowButton).focus()
        except Exception:
            pass

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        self.action_close()

    def action_close(self) -> None:
        node = self
        while node is not None:
            if isinstance(node, ModalWindow):
                node.post_message(Window.Closed(node))
                break
            node = getattr(node, "parent", None)


class GDriveConsentDialog(Container, WindowContent):
    """Shows the Google OAuth consent URL for the user to open themselves.

    Auto-opening a browser is unreliable (it often launches a fresh profile not
    signed into Google). So we just display the URL — selectable in most
    terminals — and wait; the loopback server catches the redirect from whatever
    browser the user completes it in. Cancel aborts the wait via cancel_event.
    """

    can_focus = False

    BINDINGS = [Binding("escape", "cancel", show=False)]

    DEFAULT_CSS = """
    GDriveConsentDialog { layout: vertical; }
    GDriveConsentDialog #gd-prompt { margin: 1 2 0 2; }
    GDriveConsentDialog #gd-url {
        margin: 1 2; padding: 0 1; background: $boost; color: $text;
        height: auto; max-height: 6; overflow-y: auto;
    }
    GDriveConsentDialog #gd-file { margin: 0 2; color: $text-muted; }
    /* Pin the buttons to the dialog's bottom edge so a long wrapped URL can
       never push them off-screen. */
    GDriveConsentDialog #gd-buttons {
        dock: bottom; height: 1; align: center middle; margin-bottom: 1;
    }
    """

    class Cancelled(Message):
        def __init__(self, dialog: "GDriveConsentDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(self, url: str, *, cancel_event, url_file: str | None = None) -> None:
        super().__init__()
        self._url = url
        self._url_file = url_file
        self.cancel_event = cancel_event
        self.window_title = "Google Drive sign-in"

    def compose(self) -> ComposeResult:
        yield Static(
            "Copy the consent URL (button below), open it in a browser signed "
            "into Google, authorise, then return:",
            id="gd-prompt", markup=False)
        # Plain text (no markup): the long URL breaks Textual link markup, and
        # copying wrapped terminal text truncates it (a 400). Use the Copy button.
        yield Static(self._url, id="gd-url", markup=False)
        if self._url_file:
            yield Static(f"Full URL also saved to: {self._url_file}",
                         id="gd-file", markup=False)
        with Horizontal(id="gd-buttons"):
            yield ShadowButton("Copy URL", id="gd-copy",
                               face_bg="rgb(0,120,160)", hotkey="y")
            yield ShadowButton("Cancel", id="gd-cancel",
                               face_bg="rgb(160,40,40)", hotkey="c")

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "gd-copy":
            self.action_copy_url()
        else:
            self.action_cancel()

    def action_copy_url(self) -> None:
        from dunders.windowing.core import clipboard
        try:
            clipboard.copy(self._url, app=self.app)
        except Exception:
            self.app.notify("Could not copy to clipboard.", severity="warning")

    def action_cancel(self) -> None:
        try:
            self.cancel_event.set()
        except Exception:
            pass
        self.post_message(GDriveConsentDialog.Cancelled(self))


class InputDialog(Container, WindowContent):
    """Single-line text-input modal. Enter submits, Esc cancels.

    Note on multiple inheritance: WindowContent is a Widget; Container is
    also a Widget. We need Container so we can yield the Input widget from
    compose(). The WindowContent mixin gives us the title/dirty plumbing.
    """

    can_focus = False  # the inner Input takes focus; the dialog itself is a host

    DEFAULT_CSS = """
    InputDialog {
        layout: vertical;
    }
    InputDialog Input {
        margin: 1 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
        color: $text;
    }
    InputDialog Input:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "InputDialog", value: str) -> None:
            self.dialog = dialog
            self.value = value
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "InputDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        prompt: str,
        *,
        initial: str = "",
        context: object | None = None,
        password: bool = False,
    ) -> None:
        super().__init__()
        self.prompt = prompt
        self._initial = initial
        # Caller-supplied payload — same idea as ConfirmDialog.context.
        self.context = context
        self.window_title = prompt
        self._input = Input(id="input-dialog-input", password=password)

    def compose(self) -> ComposeResult:
        yield self._input

    def on_mount(self) -> None:
        if self._initial:
            self._input.value = self._initial

    # --- API used by the app shell + tests -------------------------------

    def get_value(self) -> str:
        return self._input.value

    def set_value(self, value: str) -> None:
        self._input.value = value

    def focus_input(self) -> None:
        self._input.focus()

    def action_submit(self) -> None:
        self.post_message(InputDialog.Submitted(self, self._input.value))

    def action_cancel(self) -> None:
        self.post_message(InputDialog.Cancelled(self))

    # --- key routing ------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_key(self, event) -> None:
        if event.key == "escape":
            event.stop()
            self.action_cancel()


class CopyMoveDialog(FocusChainMixin, Container, WindowContent):
    """Confirm copy/move with editable destination path and clickable buttons.

    Single-target operations let the user rename the file by editing the
    destination path; multi-target operations only accept a destination
    directory (the trailing path component is ignored unless it points at a
    directory). Enter / OK button submits, Esc / Cancel button cancels.
    """

    can_focus = False  # the inner Input takes focus

    DEFAULT_CSS = """
    CopyMoveDialog {
        layout: vertical;
    }
    CopyMoveDialog #cm-prompt {
        margin: 0 1;
    }
    CopyMoveDialog #cm-input {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    CopyMoveDialog #cm-input:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    CopyMoveDialog #cm-skip {
        margin-top: 1;
    }
    CopyMoveDialog #cm-exclude-on {
        margin-top: 1;
    }
    CopyMoveDialog #cm-exclude {
        margin: 0;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    CopyMoveDialog #cm-exclude:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    CopyMoveDialog #cm-password-row {
        height: 1;
        margin: 1 1 0 1;
    }
    CopyMoveDialog #cm-password-row.-hidden {
        display: none;
    }
    CopyMoveDialog #cm-password-label {
        width: 11;
    }
    CopyMoveDialog #cm-password {
        width: 1fr;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    CopyMoveDialog #cm-password:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    CopyMoveDialog #cm-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "CopyMoveDialog", value: str) -> None:
            self.dialog = dialog
            self.value = value
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "CopyMoveDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        prompt: str,
        *,
        initial: str = "",
        ok_label: str = "OK",
        ok_hotkey: str | None = None,
        title: str = "Copy",
        context: object | None = None,
        password_field: bool = False,
    ) -> None:
        super().__init__()
        self.prompt = prompt
        self._initial = initial
        self._ok_label = ok_label
        # Password for a NEW archive named with the `zip:` prefix; the row is
        # shown only while the destination starts with "zip:".
        self._password_field = password_field
        self._password_input = Input(
            password=True, placeholder="empty = no password", id="cm-password"
        )
        # Cancel always claims 'c'. If the OK label also starts with 'c'
        # (e.g. "Copy"), pick the first non-'c' alpha char so they don't
        # collide. Caller can override via ok_hotkey.
        self._ok_hotkey = (ok_hotkey or self._auto_ok_hotkey(ok_label)).lower()
        self.context = context
        self.window_title = title
        self._input = Input(value=initial, id="cm-input")
        # Prefilled but inert until the checkbox is ticked: the common case is
        # "skip dotfiles, keep .gitignore", and a "-" prefix marks an exception.
        self._exclude_box = _exclude_history_input(DEFAULT_EXCLUDE, "cm-exclude")
        self._exclude_input = self._exclude_box.input

    @staticmethod
    def _auto_ok_hotkey(label: str) -> str:
        first = label[:1].lower()
        if first and first != "c":
            return first
        for ch in label[1:].lower():
            if ch.isalpha() and ch != "c":
                return ch
        return first or "o"

    def compose(self) -> ComposeResult:
        yield Static(self.prompt, id="cm-prompt")
        yield self._input
        yield _PermCheckbox(
            label_markup="Skip existing (don't overwrite)",
            checked=False, id="cm-skip",
        )
        # Refines "Skip existing" for resuming an interrupted copy: the torn
        # file (size differs) is copied again, finished ones are kept.
        yield _PermCheckbox(
            label_markup="  …but overwrite if size differs (resume)",
            checked=False, id="cm-skip-size",
        )
        yield _PermCheckbox(
            label_markup="Exclude names matching:",
            checked=False, id="cm-exclude-on",
        )
        yield self._exclude_box
        if self._password_field:
            with Horizontal(id="cm-password-row", classes=self._password_row_class()):
                yield Static("Password:", id="cm-password-label")
                yield self._password_input
        with Horizontal(id="cm-buttons"):
            yield ShadowButton(
                self._ok_label,
                id="cm-ok",
                face_bg="rgb(0,160,90)",
                hotkey=self._ok_hotkey,
            )
            yield ShadowButton(
                "Cancel",
                id="cm-cancel",
                face_bg="rgb(160,40,40)",
                hotkey="c",
            )

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self._input,
                self.query_one("#cm-skip", _PermCheckbox),
                self.query_one("#cm-skip-size", _PermCheckbox),
                self.query_one("#cm-exclude-on", _PermCheckbox),
                self._exclude_input,
                *([self._password_input] if self._password_row_visible() else []),
                self.query_one("#cm-ok", ShadowButton),
                self.query_one("#cm-cancel", ShadowButton),
            ]
        except Exception:
            return [self._input]

    @property
    def skip_existing(self) -> bool | str:
        """The "Skip existing" policy, read at submit: False (overwrite), True
        (skip anything that exists) or ``SKIP_SAME_SIZE`` when the "overwrite
        if size differs" refinement is ticked too. The refinement alone means
        nothing — without skipping, every existing file is overwritten anyway."""
        try:
            if not self.query_one("#cm-skip", _PermCheckbox).checked:
                return False
            if self.query_one("#cm-skip-size", _PermCheckbox).checked:
                return SKIP_SAME_SIZE
            return True
        except Exception:
            return False

    @property
    def exclude_masks(self) -> tuple[str, ...]:
        """Masks to skip, read at submit; ``()`` when the checkbox is off.

        The checkbox is the on/off switch the field alone cannot be: a mask the
        user typed and then thought better of stays visible in the box without
        silently dropping files from the copy.
        """
        try:
            if not self.query_one("#cm-exclude-on", _PermCheckbox).checked:
                return ()
        except Exception:
            return ()
        return parse_exclude_masks(self._exclude_input.value)

    def _password_row_visible(self) -> bool:
        return self._password_field and (
            self._input.value.strip().lower().startswith("zip:")
        )

    def _password_row_class(self) -> str:
        return "" if self._password_row_visible() else "-hidden"

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input is not self._input or not self._password_field:
            return
        try:
            row = self.query_one("#cm-password-row")
        except Exception:
            return
        row.set_class(not self._password_row_visible(), "-hidden")

    @property
    def password(self) -> str | None:
        """Password for a new ``zip:`` archive, read at submit; ``None`` when
        blank/whitespace or when the destination is not a ``zip:`` target."""
        if not self._password_row_visible():
            return None
        from dunders.fm.providers.zip_provider import normalize_password

        return normalize_password(self._password_input.value)

    def get_value(self) -> str:
        return self._input.value

    def set_value(self, value: str) -> None:
        self._input.value = value

    def focus_input(self) -> None:
        self._input.focus()

    def action_submit(self) -> None:
        remember_exclude(self._exclude_input.value)
        self.post_message(CopyMoveDialog.Submitted(self, self._input.value))

    def action_cancel(self) -> None:
        self.post_message(CopyMoveDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "cm-ok":
            self.action_submit()
        elif event.button.id == "cm-cancel":
            self.action_cancel()

    def on_key(self, event) -> None:
        key = event.key
        if key == "escape":
            event.stop()
            self.action_cancel()
            return
        # OK hotkey letter (e.g. 'o' for Copy, 'm' for Move) and 'c' for
        # Cancel. Textual's Input swallows printable keys before they
        # bubble, so these only fire when focus is NOT on the cm-input.
        if not key or len(key) != 1:
            return
        norm = key.lower()
        if norm == self._ok_hotkey:
            event.stop()
            self.action_submit()
        elif norm == "c":
            event.stop()
            self.action_cancel()


class NewFileDialog(FocusChainMixin, Container, WindowContent):
    """Modal "New file" prompt: borderless single-line input + Create/Cancel.

    The input is rendered with a flat $boost background (no border) and
    Create/Cancel are :class:`ShadowButton` instances so the dialog matches
    the Turbo-Vision-style copy/move modal.
    """

    can_focus = False  # the inner Input takes focus

    DEFAULT_CSS = """
    NewFileDialog {
        layout: vertical;
    }
    NewFileDialog #nf-prompt {
        margin: 0 1;
    }
    NewFileDialog #nf-input {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    NewFileDialog #nf-input:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    NewFileDialog #nf-password-row {
        height: 1;
        margin: 1 1 0 1;
    }
    NewFileDialog #nf-password-label {
        width: 11;
    }
    NewFileDialog #nf-password {
        width: 1fr;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    NewFileDialog #nf-password:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    NewFileDialog #nf-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "NewFileDialog", value: str) -> None:
            self.dialog = dialog
            self.value = value
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "NewFileDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        prompt: str,
        *,
        context: object | None = None,
        submit_label: str = "Create",
        submit_hotkey: str | None = None,
        title: str = "New",
        initial: str = "",
        placeholder: str = "",
        password_field: bool = False,
    ) -> None:
        super().__init__()
        self.prompt = prompt
        self.context = context
        # Optional masked "Password:" row (new archives); blank = no password.
        self._password_input = (
            Input(password=True, placeholder="empty = no password", id="nf-password")
            if password_field else None
        )
        self.window_title = title
        self._submit_label = submit_label
        # Reuse CopyMoveDialog's policy: Cancel claims 'c'; if the
        # submit label also starts with 'c' (e.g. "Create"), step over
        # to the next non-'c' letter — c[R]eate. Caller can override.
        self._submit_hotkey = (
            submit_hotkey or CopyMoveDialog._auto_ok_hotkey(submit_label)
        ).lower()
        self._initial = initial
        self._input = Input(id="nf-input", placeholder=placeholder)

    def compose(self) -> ComposeResult:
        yield Static(self.prompt, id="nf-prompt")
        yield self._input
        if self._password_input is not None:
            with Horizontal(id="nf-password-row"):
                yield Static("Password:", id="nf-password-label")
                yield self._password_input
        with Horizontal(id="nf-buttons"):
            yield ShadowButton(
                self._submit_label,
                id="nf-create",
                face_bg="rgb(0,160,90)",
                hotkey=self._submit_hotkey,
            )
            yield ShadowButton(
                "Cancel",
                id="nf-cancel",
                face_bg="rgb(160,40,40)",
                hotkey="c",
            )

    def on_mount(self) -> None:
        if self._initial:
            self._input.value = self._initial

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self._input,
                *([self._password_input] if self._password_input is not None else []),
                self.query_one("#nf-create", ShadowButton),
                self.query_one("#nf-cancel", ShadowButton),
            ]
        except Exception:
            return [self._input]

    @property
    def password(self) -> str | None:
        """The password field's value, read at submit; ``None`` when the
        dialog has no field or it is blank/whitespace."""
        if self._password_input is None:
            return None
        from dunders.fm.providers.zip_provider import normalize_password

        return normalize_password(self._password_input.value)

    def get_value(self) -> str:
        return self._input.value

    def focus_input(self) -> None:
        self._input.focus()

    def action_submit(self) -> None:
        self.post_message(NewFileDialog.Submitted(self, self._input.value))

    def action_cancel(self) -> None:
        self.post_message(NewFileDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "nf-create":
            self.action_submit()
        elif event.button.id == "nf-cancel":
            self.action_cancel()

    def on_key(self, event) -> None:
        key = event.key
        if key == "escape":
            event.stop()
            self.action_cancel()
            return
        if not key or len(key) != 1:
            return
        norm = key.lower()
        if norm == self._submit_hotkey:
            event.stop()
            self.action_submit()
        elif norm == "c":
            event.stop()
            self.action_cancel()


class _Cycler(Static):
    """One-row ``Label:  ◀ value ▶`` choice. Left/Right/Space/Enter or a click
    steps through ``options``; posts :class:`_Cycler.Changed`. Focus styling
    matches ``_PermCheckbox`` so the two read as one family of fields."""

    can_focus = True

    DEFAULT_CSS = """
    _Cycler {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: $surface;
        color: $text;
    }
    _Cycler:focus {
        background: $accent;
        color: $text;
        text-style: bold;
    }
    """

    BINDINGS = [
        Binding("left", "step(-1)", show=False),
        Binding("right", "step(1)", show=False),
        Binding("space", "step(1)", show=False),
        Binding("enter", "step(1)", show=False),
    ]

    class Changed(Message):
        def __init__(self, cycler: "_Cycler") -> None:
            self.cycler = cycler
            super().__init__()

    def __init__(self, label: str, options: list[tuple[object, str]], *,
                 index: int = 0, id: str | None = None) -> None:
        self._label = label
        self.options = options
        self.index = index
        super().__init__(self._text(), markup=False, id=id)

    @property
    def value(self) -> object:
        return self.options[self.index][0]

    def _text(self) -> str:
        return f"{self._label:<9}◀ {self.options[self.index][1]} ▶"

    def action_step(self, delta: int) -> None:
        self.index = (self.index + delta) % len(self.options)
        self.update(self._text())
        self.post_message(_Cycler.Changed(self))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.focus()
        self.action_step(1)


def strip_archive_suffix(name: str) -> str:
    """``name`` without a known archive suffix (``.zip``, ``.7z``, any tar one
    — ``.tar.gz``, ``.tgz``, …)."""
    from dunders.fm.providers.tar_provider import TAR_SUFFIXES

    low = name.lower()
    for ext in (*(s for s, _ in TAR_SUFFIXES), ".zip", ".7z"):
        if low.endswith(ext):
            return name[: -len(ext)]
    return name


def archive_name_for(name: str, fmt: str) -> str:
    """Archive filename for a typed ``name`` and a pack format: kept as is when
    its suffix already means that format (``x.tgz`` for ``tar.gz``), otherwise
    any archive suffix is swapped for ``.<fmt>``."""
    from dunders.fm.providers.tar_provider import compression_for_name, looks_tar

    low = name.lower()
    if fmt == "tar" or fmt.startswith("tar."):
        comp = fmt.partition(".")[2]
        if looks_tar(name) and compression_for_name(name) == comp:
            return name
    elif low.endswith(f".{fmt}"):
        return name
    return f"{strip_archive_suffix(name)}.{fmt}"


class PackDialog(FocusChainMixin, Container, WindowContent):
    """"Create archive…": archive name, format (zip/7z/tar.gz/tar.xz/tar),
    compression level,
    an optional exclusion filter and — zip only — a password.

    Switching the format swaps the name's ``.zip``/``.7z``/``.tar…`` suffix. The
    password row hides for 7z: the app cannot open encrypted 7z archives, so
    it never creates one."""

    can_focus = False  # the name Input takes focus

    DEFAULT_CSS = """
    PackDialog {
        layout: vertical;
    }
    PackDialog #pk-prompt {
        margin: 0 1;
        height: 1;
    }
    PackDialog #pk-input, PackDialog #pk-exclude {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    PackDialog #pk-input:focus, PackDialog #pk-exclude:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    PackDialog #pk-exclude {
        margin: 0;
    }
    PackDialog #pk-format, PackDialog #pk-exclude-on {
        margin-top: 1;
    }
    PackDialog #pk-password-row {
        height: 1;
        margin: 1 1 0 1;
    }
    PackDialog #pk-password-row.-hidden {
        display: none;
    }
    PackDialog #pk-password-label {
        width: 11;
    }
    PackDialog #pk-password {
        width: 1fr;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    PackDialog #pk-password:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    PackDialog #pk-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "PackDialog", value: str) -> None:
            self.dialog = dialog
            self.value = value
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "PackDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(self, prompt: str, *, initial: str = "",
                 context: object | None = None) -> None:
        from dunders.fm.actions import DEFAULT_PACK_LEVEL, PACK_FORMATS, PACK_LEVELS

        super().__init__()
        self.prompt = prompt
        self.context = context
        self.window_title = "Create archive"
        self._initial = initial
        self._input = Input(id="pk-input")
        self._format = _Cycler(
            "Format:", [(f, f) for f in PACK_FORMATS], id="pk-format")
        levels = [(n, f"{name} ({n})") for n, name in PACK_LEVELS]
        self._level = _Cycler(
            "Level:", levels,
            index=[n for n, _ in levels].index(DEFAULT_PACK_LEVEL), id="pk-level")
        self._exclude_on = _PermCheckbox(
            label_markup="Exclude names matching:", checked=False,
            id="pk-exclude-on")
        self._exclude_box = _exclude_history_input(DEFAULT_PACK_EXCLUDE, "pk-exclude")
        self._exclude_input = self._exclude_box.input
        self._password_input = Input(
            password=True, placeholder="empty = no password", id="pk-password")

    def compose(self) -> ComposeResult:
        # One row, path trimmed from the left on resize: a wrapped long cwd
        # pushed the buttons out of the fixed-height modal.
        yield Static(self.prompt, id="pk-prompt", markup=False)
        yield self._input
        yield self._format
        yield self._level
        yield self._exclude_on
        yield self._exclude_box
        with Horizontal(id="pk-password-row"):
            yield Static("Password:", id="pk-password-label")
            yield self._password_input
        with Horizontal(id="pk-buttons"):
            yield ShadowButton("Pack", id="pk-ok", face_bg="rgb(0,160,90)",
                               hotkey="p")
            yield ShadowButton("Cancel", id="pk-cancel",
                               face_bg="rgb(160,40,40)", hotkey="c")

    def on_mount(self) -> None:
        self._input.value = self._initial

    def on_resize(self, event: events.Resize) -> None:
        try:
            self.query_one("#pk-prompt", Static).update(
                _ellipsize_left(self.prompt, max(1, event.size.width - 2)))
        except Exception:
            pass

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self._input, self._format, self._level,
                self._exclude_on, self._exclude_input,
                *([self._password_input] if self.fmt == "zip" else []),
                self.query_one("#pk-ok", ShadowButton),
                self.query_one("#pk-cancel", ShadowButton),
            ]
        except Exception:
            return [self._input]

    @property
    def fmt(self) -> str:
        return str(self._format.value)

    @property
    def level(self) -> int:
        return int(self._level.value)

    @property
    def exclude_masks(self) -> tuple[str, ...]:
        """Masks to leave out, read at submit; ``()`` while the box is off."""
        if not self._exclude_on.checked:
            return ()
        return parse_exclude_masks(self._exclude_input.value)

    @property
    def password(self) -> str | None:
        """Zip password, ``None`` when blank or the format is 7z."""
        if self.fmt != "zip":
            return None
        from dunders.fm.providers.zip_provider import normalize_password

        return normalize_password(self._password_input.value)

    def get_value(self) -> str:
        return self._input.value

    def focus_input(self) -> None:
        self._input.focus()

    def on__cycler_changed(self, event: "_Cycler.Changed") -> None:
        event.stop()
        if event.cycler is not self._format:
            return
        # Keep the name's suffix in step with the format.
        self._input.value = f"{strip_archive_suffix(self._input.value)}.{self.fmt}"
        try:
            self.query_one("#pk-password-row").set_class(
                self.fmt != "zip", "-hidden")
        except Exception:
            pass

    def action_submit(self) -> None:
        remember_exclude(self._exclude_input.value)
        self.post_message(PackDialog.Submitted(self, self._input.value))

    def action_cancel(self) -> None:
        self.post_message(PackDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "pk-ok":
            self.action_submit()
        elif event.button.id == "pk-cancel":
            self.action_cancel()

    def on_key(self, event) -> None:
        key = event.key
        if key == "escape":
            event.stop()
            self.action_cancel()
            return
        # Hotkeys only reach here when focus is NOT in an Input (it swallows
        # printable keys first).
        if not key or len(key) != 1:
            return
        if key.lower() == "p":
            event.stop()
            self.action_submit()
        elif key.lower() == "c":
            event.stop()
            self.action_cancel()


class ProgressDialog(WindowContent):
    """Progress modal: title + current file + bar + a real Cancel button.

    Two progress channels feed it:

    * ``set_copy_status(CopyStatus)`` — the copy path. Shows the file being
      copied and moves the bar by **bytes**, so a multi-GB file animates
      smoothly instead of jumping 0→100% in one step.
    * ``set_progress(current, total)`` — the legacy whole-item counter used by
      delete/pack/move.

    The action helper running on a worker thread reads ``cancel_event`` to know
    if it should stop. Pressing ``c``/``Esc``/``Enter`` or clicking the
    ``[ Cancel ]`` button sets the event; the worker checks it (between items
    and, for copy, between chunks) and reports ``cancelled=True``.
    """

    can_focus = True

    BINDINGS = [
        Binding("space", "cancel", show=False),  # Cancel is the focus target
        Binding("c", "cancel", show=False),
        Binding("escape", "cancel", show=False),
        Binding("enter", "cancel", show=False),
    ]

    def __init__(self, title: str, total: int) -> None:
        super().__init__()
        self.title_text = title
        self.window_title = title
        self.total = total
        self.current = 0
        self.label = ""
        self.is_bytes = False
        # Indeterminate = total unknown (a lazily-measured slow/network copy):
        # show a count-up + a sliding block instead of a misleading full bar.
        self.indeterminate = False
        # Copy shows a SECOND bar (current file) + a file counter; delete/pack/
        # move keep the single-bar layout.
        self.two_bars = False
        self.file_done = 0
        self.file_total = 0
        self.files_done = 0
        self.files_total = 0
        self.read_bytes = 0
        self.written_bytes = 0
        self.compressed = False
        # Animation clock for indeterminate bars: advances one step per update so
        # the marquee sweeps SMOOTHLY. Seeding the slider with the raw byte/file
        # count instead made the block teleport (count % width jumps by big,
        # irregular amounts) — "jumping like crazy".
        self._anim = 0
        # Mouse is over [ Cancel ]: without this the button painted one fixed
        # style and gave no feedback at all on hover, so it read as dead.
        self._hover_cancel = False
        self.cancel_event = threading.Event()
        # Copy shows elapsed time only — no ETA: a big tree's total is often
        # unknown (measured lazily or not at all), so a forecast would lie.
        self._started = time.monotonic()
        # (time, read_bytes, written_bytes) sampled by the 1 s clock; the speed
        # is the delta across this short window, so it follows the CURRENT
        # rate (a stalled flush drops to 0) instead of a whole-run average.
        self._samples: deque[tuple[float, int, int]] = deque(maxlen=4)

    def on_mount(self) -> None:
        # Tick once a second so the clock keeps running while the worker is
        # silent — exactly when a destination is flushing and it matters most.
        self.set_interval(1.0, self._tick_clock)

    def _tick_clock(self) -> None:
        self._samples.append(
            (time.monotonic(), self.read_bytes, self.written_bytes))
        if self.two_bars:
            self.refresh()

    def _speeds(self) -> tuple[float, float]:
        """``(read, written)`` bytes/s over the sample window; before two
        samples exist, the average since the dialog opened."""
        now = time.monotonic()
        if len(self._samples) >= 2:
            t0, r0, w0 = self._samples[0]
        else:
            t0, r0, w0 = self._started, 0, 0
        dt = now - t0
        if dt <= 0:
            return 0.0, 0.0
        return ((self.read_bytes - r0) / dt, (self.written_bytes - w0) / dt)

    def _elapsed_text(self) -> str:
        secs = int(time.monotonic() - self._started)
        h, rem = divmod(secs, 3600)
        m, sec = divmod(rem, 60)
        return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"

    def set_progress(self, current: int, total: int) -> None:
        self.current = current
        self.total = total
        self.is_bytes = False
        self.indeterminate = total <= 0
        self.two_bars = False
        self._anim += 1
        self.refresh()

    def set_copy_status(self, status: "CopyStatus") -> None:
        self.current = status.done
        self.total = status.total
        self.label = status.label
        self.is_bytes = status.is_bytes
        self.indeterminate = status.total <= 0
        self.file_done = status.file_done
        self.file_total = status.file_total
        self.files_done = status.files_done
        self.files_total = status.files_total
        self.read_bytes = status.read_bytes
        self.written_bytes = status.written_bytes
        self.compressed = status.compressed
        self.two_bars = True
        self._anim += 1
        self.refresh()

    # Layout: y0 title, y1 blank, y2 current file. Single-bar: y3 bar. Two-bar
    # (copy): y3 overall bar, y4 current-file bar, y5 read bytes + speed and
    # the elapsed time, y6 written bytes + speed.
    # The bars move on bytes the destination accepted; the y5 line shows how far
    # reading got ahead, so a writer that is still flushing (7z compressing, a
    # buffered upload) reads as "still writing" rather than a hang at 100%.
    # The Cancel button renders on
    # the LAST inner row (computed from the height), so the modal border can
    # never push it off-screen.
    _LABEL_Y = 2
    _BAR_Y = 3
    _FILE_BAR_Y = 4
    _IO_Y = 5
    _IO2_Y = 6
    _CANCEL_LABEL = "[ Cancel ]"

    _BAR_FILLED = "█"
    _BAR_READ = "▓"   # read from the source, not yet accepted by the destination
    _BAR_EMPTY = "░"
    # Three-tone byte bar: written / read-ahead / remaining. Standard ANSI names
    # follow the terminal's own palette, so they stay legible on light and dark
    # themes; the distinct glyphs carry the meaning even without colour.
    _WRITTEN_STYLE = RichStyle(color="green")
    _READ_STYLE = RichStyle(color="yellow")

    @property
    def _cancel_y(self) -> int:
        return max(self._IO2_Y + 1, self.size.height - 1)

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        if width <= 0:
            return Strip.blank(0)
        # Button first so it always wins its (dynamic) row.
        if y == self._cancel_y:
            return self._render_cancel(width)
        if y == 0:
            text = (" " + self.title_text).ljust(width)[:width]
            return Strip([Segment(text, RichStyle(bold=True))])
        if y == self._LABEL_Y:
            return self._render_label(width)
        if y == self._BAR_Y:
            read = (self.current + self._read_ahead) if self.is_bytes else 0
            tag = self._TOTAL_TAG if self.two_bars else ""
            return self._bar_line(width, self.current, self.total, self.is_bytes,
                                  read=read, tag=tag)
        if (self.two_bars and y == self._FILE_BAR_Y
                and not (self.compressed and self.file_total <= 0)):
            # (7z packing reports no per-file progress: no File bar then.)
            return self._bar_line(width, self.file_done, self.file_total, True,
                                  read=self.file_done + self._read_ahead,
                                  tag=self._FILE_TAG)
        if self.two_bars and y in (self._IO_Y, self._IO2_Y):
            return self._render_io(width, y)
        return Strip([Segment(" " * width)])

    def _render_label(self, width: int) -> Strip:
        shown = _ellipsize_left(self.label, max(1, width - 4))
        left = "  " + shown
        if self.two_bars and self.files_total > 0:
            right = f"{self.files_done}/{self.files_total} "
            pad = max(1, width - len(left) - len(right))
            text = (left + " " * pad + right)[:width]
        else:
            text = left.ljust(width)[:width]
        return Strip([Segment(text, RichStyle(dim=True))])

    def _render_io(self, width: int, y: int) -> Strip:
        """y5: read bytes + speed, elapsed on the right; y6: written + speed."""
        left = ""
        if self.read_bytes or self.written_bytes:
            r_speed, w_speed = self._speeds()
            out_name = "Packed:" if self.compressed else "Written:"
            n, speed, name = ((self.read_bytes, r_speed, "Read:")
                              if y == self._IO_Y else
                              (self.written_bytes, w_speed, out_name))
            # Current rate (reacts to a stall at once) next to the whole-run
            # average (what the copy has really sustained).
            elapsed = time.monotonic() - self._started
            avg = n / elapsed if elapsed > 0 else 0.0
            left = (f"  {name:<8} {format_size(n):>7}"
                    f"  {format_size(int(speed)) + '/s':>9}"
                    f"  avg {format_size(int(avg))}/s")
        right = f"Elapsed: {self._elapsed_text()} " if y == self._IO_Y else ""
        pad = max(1, width - len(left) - len(right))
        text = (left + " " * pad + right)[:width]
        return Strip([Segment(text.ljust(width), RichStyle(dim=True))])

    @staticmethod
    def _ratio(done: int, total: int) -> float:
        if total > 0:
            return max(0.0, min(1.0, done / total))
        # No measurable work (e.g. all-empty files): treat as complete.
        return 1.0

    # Fixed-width trailing fields so the bar length never jitters as the numbers
    # change (e.g. "5.0M/20.0M" vs "512.0K/1.0M", or "25%" vs "100%"). The bar
    # itself is then a constant width for a given dialog width, and the two bars
    # line up under each other.
    _COUNTER_W = 18
    # Copy shows two bars that look identical for a single file; tag them so
    # the whole operation and the current file are told apart. Equal widths
    # keep the two bars aligned.
    _TOTAL_TAG = "Total "
    _FILE_TAG = "File  "
    _PCT_W = 4

    @property
    def _read_ahead(self) -> int:
        """Bytes read but not yet written. Every earlier file's writer has
        closed (and reported) before the next one opens, so the whole gap
        belongs to the current file. Packing writes COMPRESSED bytes, so the
        gap there is the compression saving, not pending work: none shown."""
        if self.compressed:
            return 0
        return max(0, self.read_bytes - self.written_bytes)

    def _bar_line(self, width: int, done: int, total: int, is_bytes: bool,
                  *, read: int = 0, tag: str = "") -> Strip:
        indet = total <= 0
        if is_bytes:
            counter = (format_size(done) if indet
                       else f"{format_size(done)}/{format_size(total)}")
        else:
            counter = str(done) if indet else f"{done}/{total}"
        pct = "" if indet else f"{int(self._ratio(done, total) * 100)}%"
        counter = counter[:self._COUNTER_W].rjust(self._COUNTER_W)
        pct = pct[:self._PCT_W].rjust(self._PCT_W)
        head = f"  {tag}["
        # Reserved: head + "]" (1) + " " + counter + " " + pct.
        bar_width = max(1, width - len(head) - 2 - self._COUNTER_W - self._PCT_W - 2)
        if indet:
            text = f"{head}{self._sliding_bar(bar_width)}] {counter} {pct}"
            return Strip([Segment(text.ljust(width)[:width])])
        filled = int(self._ratio(done, total) * bar_width)
        ahead = max(filled, int(self._ratio(max(read, done), total) * bar_width))
        tail = f"] {counter} {pct}"
        segs = [
            Segment(head),
            Segment(self._BAR_FILLED * filled, self._WRITTEN_STYLE),
            Segment(self._BAR_READ * (ahead - filled), self._READ_STYLE),
            Segment(self._BAR_EMPTY * (bar_width - ahead)),
            Segment(tail),
        ]
        used = len(head) + bar_width + len(tail)
        if used < width:
            segs.append(Segment(" " * (width - used)))
        return Strip(segs).crop(0, width)

    def _sliding_bar(self, bar_width: int) -> str:
        """A block that sweeps smoothly back and forth, one cell per update
        (driven by ``self._anim``), for an unknown-total bar. Uses the animation
        clock — NOT the byte/file count — so it never teleports."""
        block = max(3, min(bar_width, bar_width // 6 or 1))
        span = max(1, bar_width - block)
        cycle = 2 * span
        p = self._anim % cycle
        head = p if p <= span else cycle - p  # ping-pong: 0..span..0
        cells = [self._BAR_EMPTY] * bar_width
        for i in range(block):
            cells[min(head + i, bar_width - 1)] = self._BAR_FILLED
        return "".join(cells)

    def _cancel_x(self, width: int) -> int:
        """Left column of the centred Cancel button."""
        return max(2, (width - len(self._CANCEL_LABEL)) // 2)

    def _get_palette(self) -> "Palette | None":
        try:
            for anc in self.ancestors_with_self:
                pal = getattr(anc, "palette", None)
                if isinstance(pal, Palette):
                    return pal
        except Exception:
            return None
        return None

    def _cancel_style(self) -> RichStyle:
        """Reverse-video pill, brightened while the mouse is over it: the
        theme's ``menu.item.active`` — the same hover look as a panel action
        icon — falling back to an underline when no palette is reachable
        (bare-host tests), since plain reverse is already the resting style."""
        if not self._hover_cancel:
            return RichStyle(bold=True, reverse=True)
        pal = self._get_palette()
        if pal is not None:
            role = pal.get("menu.item.active")
            if role.fg is not None or role.bg is not None:
                return role.to_rich() + RichStyle(bold=True)
        return RichStyle(bold=True, reverse=True, underline=True)

    def _render_cancel(self, width: int) -> Strip:
        start = self._cancel_x(width)
        before = " " * start
        after = " " * max(0, width - start - len(self._CANCEL_LABEL))
        return Strip([
            Segment(before),
            Segment(self._CANCEL_LABEL, self._cancel_style()),
            Segment(after),
        ])

    def _over_cancel(self, x: int, y: int) -> bool:
        if y != self._cancel_y:
            return False
        start = self._cancel_x(self.size.width)
        return start <= x < start + len(self._CANCEL_LABEL)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        hover = self._over_cancel(event.x, event.y)
        if hover != self._hover_cancel:
            self._hover_cancel = hover
            self.refresh()

    def on_leave(self, event: events.Leave) -> None:
        if self._hover_cancel:
            self._hover_cancel = False
            self.refresh()

    def on_click(self, event) -> None:
        """Mouse cancel: click on the centred [ Cancel ] button."""
        if self._over_cancel(getattr(event, "x", -1), getattr(event, "y", -1)):
            event.stop()
            self.action_cancel()

    def action_cancel(self) -> None:
        self.cancel_event.set()


class FolderStatsDialog(WindowContent):
    """F3-on-a-folder statistics modal, filled by a background worker.

    Shows file/sub-folder counts, total size, the largest file and the max
    nesting depth, updating live as ``set_stats`` is marshalled in from the
    scan worker. A single centred button is **[ Cancel ]** while scanning
    (pressing it sets ``cancel_event`` so the worker stops and returns the
    partial result) and **[ Close ]** once done — the dialog never auto-closes,
    the user reads the numbers and dismisses it (like ``ProgressDialog`` for the
    Cancel plumbing, ``AboutDialog`` for the self-dismiss).
    """

    can_focus = True

    BINDINGS = [
        Binding("space", "primary", show=False),  # the button IS the focus target
        Binding("c", "primary", show=False),
        Binding("escape", "primary", show=False),
        Binding("enter", "primary", show=False),
    ]

    class Dismissed(Message):
        """Posted when the user closes the (finished) stats modal, so the app
        routes it through ``_close_modal`` — which restores panel focus. A raw
        ``Window.Closed`` bypasses that and leaves focus stranded off the panel."""

        def __init__(self, dialog: "FolderStatsDialog") -> None:
            self.dialog = dialog
            super().__init__()

    _TITLE_Y = 0
    _FILES_Y = 2
    _FOLDERS_Y = 3
    _SIZE_Y = 4
    _LARGEST_Y = 5
    _DEPTH_Y = 6
    _STATUS_Y = 8

    @property
    def _BTN_Y(self) -> int:
        """The button sits on the LAST content row, computed from the actual
        inner height (window chrome eats ~2 rows, and show_modal clamps to the
        terminal), so it can never render off-screen the way a fixed row could."""
        return max(self._STATUS_Y + 1, self.size.height - 1)

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name
        self.window_title = "Folder statistics"
        self.cancel_event = threading.Event()
        self._done = False
        self._hover_btn = False
        self._stats: "FolderStats | None" = None

    def set_stats(self, stats: "FolderStats", done: bool) -> None:
        self._stats = stats
        if done:
            self._done = True
        self.refresh()

    @property
    def _btn_label(self) -> str:
        return "[ Close ]" if self._done else "[ Cancel ]"

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        if width <= 0:
            return Strip.blank(0)
        s = self._stats
        # Button first: on a very short terminal its (dynamic) bottom row may
        # collide with a field row — the button must win so it stays reachable.
        if y == self._BTN_Y:
            return self._render_button(width)
        if y == self._TITLE_Y:
            text = (" " + _ellipsize_left(self._name, max(1, width - 2))).ljust(width)[:width]
            return Strip([Segment(text, RichStyle(bold=True))])
        if y == self._FILES_Y:
            return self._kv("Files", "…" if s is None else str(s.files), width)
        if y == self._FOLDERS_Y:
            return self._kv("Folders", "…" if s is None else str(s.dirs), width)
        if y == self._SIZE_Y:
            val = "…" if s is None else f"{format_size(s.total_bytes)}  ({s.total_bytes} bytes)"
            return self._kv("Total size", val, width)
        if y == self._LARGEST_Y:
            if s is None or not s.largest_name:
                val = "…" if s is None else "—"
            else:
                shown = _ellipsize_left(s.largest_name, max(1, width - 28))
                val = f"{shown}  ({format_size(s.largest_size)})"
            return self._kv("Largest", val, width)
        if y == self._DEPTH_Y:
            return self._kv("Max depth", "…" if s is None else str(s.max_depth), width)
        if y == self._STATUS_Y:
            return self._render_status(width)
        return Strip([Segment(" " * width)])

    def _get_palette(self) -> "Palette | None":
        try:
            for anc in self.ancestors_with_self:
                pal = getattr(anc, "palette", None)
                if isinstance(pal, Palette):
                    return pal
        except Exception:
            return None
        return None

    def _value_style(self) -> RichStyle:
        """Highlight colour for the result VALUES — theme-aware (the active
        palette's bold title accent), with a readable fallback when no palette
        is reachable (headless tests)."""
        pal = self._get_palette()
        if pal is not None:
            try:
                fg = pal.get("window.title.focused").fg
                if fg:
                    return RichStyle(color=fg, bold=True)
            except Exception:
                pass
        return RichStyle(color="rgb(135,215,215)", bold=True)

    def _kv(self, key: str, value: str, width: int) -> Strip:
        prefix = f"  {key}: "
        line = (prefix + value).ljust(width)[:width]
        if len(line) <= len(prefix):
            return Strip([Segment(line, RichStyle(dim=True))])
        return Strip([
            Segment(prefix, RichStyle(dim=True)),
            Segment(line[len(prefix):], self._value_style()),
        ])

    def _render_status(self, width: int) -> Strip:
        if not self._done:
            msg, style = "  Scanning…", RichStyle(dim=True)
        elif self._stats is not None and self._stats.partial:
            msg, style = "  Cancelled (partial result)", RichStyle(italic=True)
        else:
            msg, style = "  Done", RichStyle(bold=True)
        return Strip([Segment(msg.ljust(width)[:width], style)])

    def _btn_x(self, width: int) -> int:
        return max(2, (width - len(self._btn_label)) // 2)

    def _button_style(self) -> RichStyle:
        """Same hover contract as ``ProgressDialog``'s Cancel: reverse-video at
        rest, ``menu.item.active`` under the mouse."""
        if not self._hover_btn:
            return RichStyle(bold=True, reverse=True)
        pal = self._get_palette()
        if pal is not None:
            role = pal.get("menu.item.active")
            if role.fg is not None or role.bg is not None:
                return role.to_rich() + RichStyle(bold=True)
        return RichStyle(bold=True, reverse=True, underline=True)

    def _render_button(self, width: int) -> Strip:
        label = self._btn_label
        start = self._btn_x(width)
        before = " " * start
        after = " " * max(0, width - start - len(label))
        return Strip([
            Segment(before),
            Segment(label, self._button_style()),
            Segment(after),
        ])

    def _over_button(self, x: int, y: int) -> bool:
        if y != self._BTN_Y:
            return False
        start = self._btn_x(self.size.width)
        return start <= x < start + len(self._btn_label)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        hover = self._over_button(event.x, event.y)
        if hover != self._hover_btn:
            self._hover_btn = hover
            self.refresh()

    def on_leave(self, event: events.Leave) -> None:
        if self._hover_btn:
            self._hover_btn = False
            self.refresh()

    def on_click(self, event) -> None:
        if self._over_button(getattr(event, "x", -1), getattr(event, "y", -1)):
            event.stop()
            self.action_primary()

    def action_primary(self) -> None:
        """Cancel the scan while running; dismiss the modal once done."""
        if not self._done:
            self.cancel_event.set()
            return
        self.post_message(FolderStatsDialog.Dismissed(self))


def _ellipsize_left(text: str, width: int) -> str:
    """Trim `text` to `width`, keeping the **tail** (basename) visible.

    Long paths matter most at the end, so we drop the head and prefix `…`.
    """
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return "…" + text[-(width - 1):]


_CHMOD_PERMS: tuple[tuple[int, str, str], ...] = (
    # (mask, label-with-rich-underline, hotkey letter)
    (0o4000, "set [u]u[/u]ser ID on execution", "u"),
    (0o2000, "set [u]g[/u]roup ID on execution", "g"),
    (0o1000, "stick[u]y[/u] bit", "y"),
    (0o0400, "[u]r[/u]ead by owner", "r"),
    (0o0200, "[u]w[/u]rite by owner", "w"),
    (0o0100, "e[u]x[/u]ecute/search by owner", "x"),
    (0o0040, "rea[u]d[/u] by group", "d"),
    (0o0020, "write [u]b[/u]y group", "b"),
    (0o0010, "execute/sea[u]r[/u]ch by group", "r2"),
    (0o0004, "read by [u]o[/u]thers", "o"),
    (0o0002, "wr[u]i[/u]te by others", "i"),
    (0o0001, "execu[u]t[/u]e by others", "t"),
)


class DialogButton(Static):
    """Focusable Label-style button for the chmod dialog footer.

    Uses the same `Label.btn` visual style (centered text on $boost,
    accent on focus/selection) but is focusable so Tab/Arrow keys can
    move keyboard focus to it. Enter/Space posts ``Pressed``.
    """

    can_focus = True

    DEFAULT_CSS = """
    DialogButton {
        width: auto;
        padding: 0 2;
        margin: 0 1;
        background: $boost;
        color: $text;
    }
    DialogButton:hover { background: $accent; }
    DialogButton:focus {
        background: $accent;
        color: $text;
        text-style: bold;
    }
    """

    BINDINGS = [
        Binding("enter", "press", show=False),
        Binding("space", "press", show=False),
    ]

    class Pressed(Message):
        def __init__(self, button: "DialogButton") -> None:
            self.button = button
            super().__init__()

    def __init__(self, label: str, *, id: str | None = None) -> None:
        super().__init__(label, markup=True, id=id)

    def action_press(self) -> None:
        self.post_message(DialogButton.Pressed(self))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.focus()
        self.action_press()


class _PermCheckbox(Static):
    """Single chmod permission row: '[x] label' / '[ ] label'.

    Focusable so Up/Down navigation through siblings works via standard
    Textual focus traversal. Space or Enter toggles ``checked``.
    """

    can_focus = True

    DEFAULT_CSS = """
    _PermCheckbox {
        height: 1;
        width: 100%;
        padding: 0 1;
        background: $surface;
        color: $text;
    }
    _PermCheckbox:focus {
        background: $accent;
        color: $text;
        text-style: bold;
    }
    """

    BINDINGS = [
        Binding("space", "toggle", show=False),
        Binding("enter", "toggle", show=False),
    ]

    class Toggled(Message):
        def __init__(self, box: "_PermCheckbox") -> None:
            self.box = box
            super().__init__()

    def __init__(self, *, label_markup: str, mask: int = 0, checked: bool = False,
                 id: str | None = None) -> None:
        mark = "x" if checked else " "
        super().__init__(f"\\[{mark}] {label_markup}", markup=True, id=id)
        self._label_markup = label_markup
        self.mask = mask
        self.checked = checked

    def _refresh_label(self) -> None:
        # Don't shadow Widget._render — it's the internal render hook that
        # MUST return a Visual. Naming this `_render` returned None and
        # crashed the renderer with `'NoneType' has no attribute 'render_strips'`.
        mark = "x" if self.checked else " "
        self.update(f"\\[{mark}] {self._label_markup}")

    def action_toggle(self) -> None:
        self.checked = not self.checked
        self._refresh_label()
        self.post_message(_PermCheckbox.Toggled(self))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.focus()
        self.action_toggle()


class ChangeAttributesDialog(FocusChainMixin, Container, WindowContent):
    """mc-style chmod dialog: 12 permission checkboxes + file info + buttons.

    Layout mirrors Midnight Commander's "Chmod command" dialog: a left
    "Permission" group with 12 toggleable rows (setuid/setgid/sticky +
    rwx for owner/group/other), a right "File" group with read-only
    name / octal / owner / group, and a bottom row with Set / Cancel.

    Navigation: Tab/Shift+Tab/Up/Down cycle through the checkboxes and
    buttons. Left/Right swap between Set and Cancel when a button is
    focused. Space/Enter on a checkbox toggles; on a button presses.
    Esc cancels.
    """

    can_focus = False

    BINDINGS = [
        # Tab / Shift+Tab / Left / Right come from FocusChainMixin.
        # Up / Down stay here so the perm-checkbox column also responds
        # to vertical-arrow nav (the mixin omits Up/Down to avoid Input
        # cursor clashes in other dialogs).
        Binding("up", "focus_prev", show=False),
        Binding("down", "focus_next", show=False),
        Binding("escape", "cancel", show=False),
    ]

    DEFAULT_CSS = """
    ChangeAttributesDialog {
        layout: vertical;
        background: $surface;
    }
    ChangeAttributesDialog #ca-body {
        height: 1fr;
        layout: horizontal;
    }
    ChangeAttributesDialog #ca-perms {
        width: 1fr;
        height: 100%;
        border: round $accent;
        padding: 0 0;
    }
    ChangeAttributesDialog #ca-info {
        width: 32;
        height: 100%;
        border: round $accent;
        padding: 0 1;
    }
    ChangeAttributesDialog #ca-info .ca-info-label {
        color: $text-muted;
    }
    ChangeAttributesDialog #ca-info .ca-info-value {
        color: $text;
        margin-bottom: 1;
    }
    ChangeAttributesDialog #ca-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    ChangeAttributesDialog Label.btn {
        width: auto;
        padding: 0 2;
        margin: 0 1;
        background: $boost;
        color: $text;
    }
    ChangeAttributesDialog Label.btn:hover { background: $accent; }
    ChangeAttributesDialog Label.btn.-selected {
        background: $accent;
        color: $text;
        text-style: bold;
    }
    ChangeAttributesDialog Label.btn.-selected:hover { background: $accent-lighten-1; }
    """

    class Submitted(Message):
        def __init__(self, dialog: "ChangeAttributesDialog", mode: int) -> None:
            self.dialog = dialog
            self.mode = mode
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "ChangeAttributesDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        *,
        target_label: str,
        current_mode: int,
        full_st_mode: int | None = None,
        owner_name: str = "",
        group_name: str = "",
        context: object | None = None,
    ) -> None:
        super().__init__()
        self._target_label = target_label
        self._current_mode = current_mode & 0o7777
        # Permissions field shows full st_mode (file type + perms) like mc
        # does — falls back to permission bits only if caller didn't supply.
        self._display_mode = full_st_mode if full_st_mode is not None else self._current_mode
        self._owner_name = owner_name
        self._group_name = group_name
        self.context = context
        self.window_title = "Chmod command"
        self._boxes: list[_PermCheckbox] = []

    def compose(self) -> ComposeResult:
        with Container(id="ca-body"):
            with Container(id="ca-perms"):
                self._boxes = []
                for mask, label_markup, _ in _CHMOD_PERMS:
                    box = _PermCheckbox(
                        label_markup=label_markup,
                        mask=mask,
                        checked=bool(self._current_mode & mask),
                    )
                    self._boxes.append(box)
                    yield box
            with Container(id="ca-info"):
                yield Static("Name:", classes="ca-info-label")
                yield Static(self._target_label or "—", classes="ca-info-value")
                yield Static("Permissions (octal):", classes="ca-info-label")
                yield Static(f"{self._display_mode:o}", classes="ca-info-value")
                yield Static("Owner name:", classes="ca-info-label")
                yield Static(self._owner_name or "—", classes="ca-info-value")
                yield Static("Group name:", classes="ca-info-label")
                yield Static(self._group_name or "—", classes="ca-info-value")
        with Horizontal(id="ca-buttons"):
            yield DialogButton("[u]S[/u]et", id="ca-set")
            yield DialogButton("[u]C[/u]ancel", id="ca-cancel")

    def on_mount(self) -> None:
        self.call_after_refresh(self._focus_first_box)

    def _focus_first_box(self) -> None:
        if self._boxes:
            try:
                self._boxes[0].focus()
            except Exception:
                pass

    def focus_input(self) -> None:
        # Kept for API symmetry with other fm dialogs (see app.py wiring).
        self._focus_first_box()

    def _focusables(self) -> list[Widget]:
        try:
            ok = self.query_one("#ca-set", DialogButton)
            cancel = self.query_one("#ca-cancel", DialogButton)
        except Exception:
            return list(self._boxes)
        return [*self._boxes, ok, cancel]

    def on_key(self, event) -> None:
        key = event.key
        if not key or len(key) != 1:
            return
        # Lowercase so Shift+S / capslock are equivalent to plain s.
        key = key.lower()
        # Set / Cancel hotkeys — global, work from any focus.
        if key == "s":
            event.stop()
            self.action_submit()
            return
        if key == "c":
            event.stop()
            self.action_cancel()
            return
        # Per-row hotkeys: pressing the underlined letter toggles the
        # matching box and parks focus on it.
        for box, perm in zip(self._boxes, _CHMOD_PERMS):
            hotkey = perm[2]
            normalised = hotkey[0] if hotkey.endswith("2") else hotkey
            if normalised == key:
                event.stop()
                box.focus()
                box.action_toggle()
                return

    def on_dialog_button_pressed(self, event: "DialogButton.Pressed") -> None:
        event.stop()
        if event.button.id == "ca-set":
            self.action_submit()
        elif event.button.id == "ca-cancel":
            self.action_cancel()

    def _compute_mode(self) -> int:
        mode = 0
        for box in self._boxes:
            if box.checked:
                mode |= box.mask
        return mode

    def action_submit(self) -> None:
        self.post_message(ChangeAttributesDialog.Submitted(self, self._compute_mode()))

    def action_cancel(self) -> None:
        self.post_message(ChangeAttributesDialog.Cancelled(self))


# Folders nobody wants in a "Find file" hit list. Prefilled into the
# dialog's exclude field; the user is free to clear it. Parsed by
# dunders.fm.exclude, so a "-" prefix marks an exception here too.
DEFAULT_EXCLUDE_MASKS = ".venv;.omc"


class FindFileDialog(FocusChainMixin, Container, WindowContent):
    """Far Manager-style "Find file" dialog.

    Three text inputs (mask, exclude-mask, contains-text) plus five
    checkboxes plus Find / Cancel buttons. The exclude mask is the
    "don't look here" filter — several patterns separated by ``;`` (a
    comma or a space works too), each pruning a folder subtree or a file
    by name, with the same ``-`` exception syntax the copy/move dialog
    uses (:mod:`dunders.fm.exclude`). It defaults to
    :data:`DEFAULT_EXCLUDE_MASKS` so a search in a project root does not
    descend into the virtualenv.
    Posts :class:`Submitted` with a fully-built
    :class:`FindOptions` value when Find is pressed (or Enter while a
    text input is focused). Pressing Find with an empty mask is a no-op
    so the user cannot accidentally start a "match-everything" search;
    they must type at least ``*`` if they really want it.
    """

    can_focus = False

    BINDINGS = [
        Binding("escape", "cancel", show=False),
    ]

    DEFAULT_CSS = """
    FindFileDialog {
        layout: vertical;
        background: $surface;
    }
    FindFileDialog Static.ff-label {
        margin: 1 1 0 1;
        color: $text;
    }
    FindFileDialog Input {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
        color: $text;
    }
    FindFileDialog Input:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    FindFileDialog #ff-checks {
        layout: horizontal;
        height: auto;
        margin: 1 1 0 1;
    }
    FindFileDialog #ff-checks-left, FindFileDialog #ff-checks-right {
        width: 1fr;
        height: auto;
        layout: vertical;
    }
    FindFileDialog #ff-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "FindFileDialog", options: "FindOptions") -> None:
            self.dialog = dialog
            self.options = options
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "FindFileDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        *,
        start_dir,
        initial_mask: str = "*",
        initial_exclude: str = DEFAULT_EXCLUDE_MASKS,
        initial_contains: str = "",
        case_sensitive_mask: bool = False,
        case_sensitive_text: bool = False,
        whole_words: bool = False,
        search_for_folders: bool = True,
        follow_symlinks: bool = True,
        context: object | None = None,
    ) -> None:
        super().__init__()
        self.start_dir = start_dir
        self.context = context
        self.window_title = "Find file"
        self._initial_mask = initial_mask
        self._initial_exclude = initial_exclude
        self._initial_contains = initial_contains
        self._initial_flags = {
            "ff-cs-mask":   case_sensitive_mask,
            "ff-cs-text":   case_sensitive_text,
            "ff-whole":     whole_words,
            "ff-folders":   search_for_folders,
            "ff-symlinks":  follow_symlinks,
        }
        self._mask_input = Input(id="ff-mask")
        self._exclude_input = Input(id="ff-exclude")
        self._text_input = Input(id="ff-text")
        self._checkboxes: dict[str, _PermCheckbox] = {}

    def compose(self) -> ComposeResult:
        yield Static("A file [u]m[/u]ask or several file masks:", classes="ff-label", markup=True)
        yield self._mask_input
        yield Static(
            "Skip files and fol[u]d[/u]ers matching (; separated):",
            classes="ff-label",
            markup=True,
        )
        yield self._exclude_input
        yield Static("Cont[u]a[/u]ining text:", classes="ff-label", markup=True)
        yield self._text_input
        with Container(id="ff-checks"):
            with Container(id="ff-checks-left"):
                yield _PermCheckbox(
                    label_markup="Case [u]s[/u]ensitive file masks",
                    mask=0,
                    checked=self._initial_flags["ff-cs-mask"],
                )
                yield _PermCheckbox(
                    label_markup="[u]C[/u]ase sensitive text",
                    mask=0,
                    checked=self._initial_flags["ff-cs-text"],
                )
                yield _PermCheckbox(
                    label_markup="[u]W[/u]hole words",
                    mask=0,
                    checked=self._initial_flags["ff-whole"],
                )
            with Container(id="ff-checks-right"):
                yield _PermCheckbox(
                    label_markup="Search for f[u]o[/u]lders",
                    mask=0,
                    checked=self._initial_flags["ff-folders"],
                )
                yield _PermCheckbox(
                    label_markup="Search in symbolic lin[u]k[/u]s",
                    mask=0,
                    checked=self._initial_flags["ff-symlinks"],
                )
        with Horizontal(id="ff-buttons"):
            yield ShadowButton(
                "Find",
                id="ff-find",
                face_bg="rgb(0,160,90)",
                hotkey="f",
            )
            yield ShadowButton(
                "Cancel",
                id="ff-cancel",
                face_bg="rgb(160,40,40)",
                hotkey="c",
            )

    def on_mount(self) -> None:
        self._mask_input.value = self._initial_mask
        self._exclude_input.value = self._initial_exclude
        self._text_input.value = self._initial_contains
        # Snapshot the per-id checkboxes so _build_options / focus chain
        # see them in deterministic order.
        boxes = list(self.query(_PermCheckbox))
        # The compose order is: cs-mask, cs-text, whole, folders, symlinks.
        keys = ["ff-cs-mask", "ff-cs-text", "ff-whole", "ff-folders", "ff-symlinks"]
        for key, box in zip(keys, boxes):
            self._checkboxes[key] = box
        self.call_after_refresh(self.focus_input)

    # --- public API used by app shell + tests --------------------------

    def focus_input(self) -> None:
        self._mask_input.focus()

    def get_mask_text(self) -> str:
        return self._mask_input.value

    def get_exclude_text(self) -> str:
        return self._exclude_input.value

    def get_contains_text(self) -> str:
        return self._text_input.value

    def is_checked(self, key: str) -> bool:
        box = self._checkboxes.get(key)
        return bool(box and box.checked)

    def _focusables(self) -> list[Widget]:
        chain: list[Widget] = [
            self._mask_input,
            self._exclude_input,
            self._text_input,
        ]
        for key in ("ff-cs-mask", "ff-cs-text", "ff-whole", "ff-folders", "ff-symlinks"):
            box = self._checkboxes.get(key)
            if box is not None:
                chain.append(box)
        try:
            chain.append(self.query_one("#ff-find", ShadowButton))
            chain.append(self.query_one("#ff-cancel", ShadowButton))
        except Exception:
            pass
        return chain

    def _build_options(self) -> "FindOptions | None":
        from dunders.fm.find_file import FindOptions, parse_masks

        masks = parse_masks(self._mask_input.value)
        if not masks:
            return None
        return FindOptions(
            masks=masks,
            case_sensitive_mask=self.is_checked("ff-cs-mask"),
            contains=self._text_input.value,
            case_sensitive_text=self.is_checked("ff-cs-text"),
            whole_words=self.is_checked("ff-whole"),
            search_for_folders=self.is_checked("ff-folders"),
            follow_symlinks=self.is_checked("ff-symlinks"),
            exclude_masks=parse_exclude_masks(self._exclude_input.value),
        )

    def action_submit(self) -> None:
        opts = self._build_options()
        if opts is None:
            # Empty mask — nudge focus back to mask input, do nothing.
            self._mask_input.focus()
            return
        self.post_message(FindFileDialog.Submitted(self, opts))

    def action_cancel(self) -> None:
        self.post_message(FindFileDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "ff-find":
            self.action_submit()
        elif event.button.id == "ff-cancel":
            self.action_cancel()


class AddBookmarkDialog(FocusChainMixin, Container, WindowContent):
    """Modal prompt for a bookmark label, styled like NewFileDialog (flat
    single-line input + Save/Cancel ShadowButtons). For a network location it
    also offers a 'remember password' checkbox. Posts Submitted(label, remember)."""

    can_focus = False  # the inner Input takes focus

    DEFAULT_CSS = """
    AddBookmarkDialog { layout: vertical; }
    AddBookmarkDialog #ab-prompt { margin: 0 1; }
    AddBookmarkDialog #ab-input {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
        background: $boost;
    }
    AddBookmarkDialog #ab-input:focus {
        background: $accent;
        color: $text;
        border: none;
    }
    AddBookmarkDialog #ab-remember { margin: 1 1 0 1; }
    AddBookmarkDialog #ab-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, dialog: "AddBookmarkDialog", label: str, remember: bool) -> None:
            self.dialog = dialog
            self.label = label
            self.remember = remember
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "AddBookmarkDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(self, *, default_label: str, ask_password: bool,
                 default_remember: bool = False, context: object | None = None) -> None:
        super().__init__()
        self.window_title = "Add bookmark"
        self._default_label = default_label
        self._ask_password = ask_password
        self.context = context
        self._label_input = Input(id="ab-input")
        self._remember = _PermCheckbox(
            label_markup="Remember password (stored in a 0600 file)",
            checked=default_remember, id="ab-remember",
        )

    def compose(self) -> ComposeResult:
        yield Static("Bookmark label:", id="ab-prompt")
        yield self._label_input
        if self._ask_password:
            yield self._remember
        with Horizontal(id="ab-buttons"):
            yield ShadowButton("Save", id="ab-save", hotkey="s")
            yield ShadowButton("Cancel", id="ab-cancel", face_bg="rgb(160,40,40)", hotkey="c")

    def on_mount(self) -> None:
        self._label_input.value = self._default_label
        self._label_input.focus()

    def _focusables(self) -> list[Widget]:
        out: list[Widget] = [self._label_input]
        if self._ask_password:
            out.append(self._remember)
        try:
            out.append(self.query_one("#ab-save", ShadowButton))
            out.append(self.query_one("#ab-cancel", ShadowButton))
        except Exception:
            pass
        return out

    def action_submit(self) -> None:
        remember = self._ask_password and self._remember.checked
        self.post_message(AddBookmarkDialog.Submitted(self, self._label_input.value, remember))

    def action_cancel(self) -> None:
        self.post_message(AddBookmarkDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "ab-save":
            self.action_submit()
        elif event.button.id == "ab-cancel":
            self.action_cancel()

    def on_key(self, event) -> None:
        key = event.key
        if key == "escape":
            event.stop()
            self.action_cancel()
            return
        if not key or len(key) != 1:
            return
        norm = key.lower()
        if norm == "s":
            event.stop()
            self.action_submit()
        elif norm == "c":
            event.stop()
            self.action_cancel()


class _BookmarkTable(DataTable):
    """A full-row-cursor table whose first column is a click-to-delete button.

    Navigation highlights the whole row (both columns). A single click routes
    to ``click_cb(row, column)`` instead of DataTable's select-on-second-click
    behaviour, so clicking the ✗ deletes that row and clicking the label opens
    it.
    """

    _WHEEL_STEP = 3

    def __init__(self, *, click_cb, **kwargs) -> None:
        super().__init__(cursor_type="row", show_header=False, **kwargs)
        self._click_cb = click_cb

    def _wheel_move(self, delta: int) -> None:
        """Move the row cursor by ``delta`` rows (clamped), which scrolls the
        list to keep the cursor visible."""
        if self.row_count == 0:
            return
        row = self.cursor_coordinate.row + delta
        row = max(0, min(self.row_count - 1, row))
        self.move_cursor(row=row)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._wheel_move(self._WHEEL_STEP)
        event.stop()
        event.prevent_default()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._wheel_move(-self._WHEEL_STEP)
        event.stop()
        event.prevent_default()

    async def _on_click(self, event: events.Click) -> None:
        meta = event.style.meta
        row = meta.get("row", -1)
        column = meta.get("column", -1)
        if row >= 0 and column >= 0:
            event.stop()
            self.cursor_coordinate = Coordinate(row, column)
            self._click_cb(row, column)
            return
        await super()._on_click(event)


class BookmarksDialog(Container, WindowContent):
    """A modal table of saved bookmarks: a delete column (✗) and the Label.

    Clicking the ✗ removes that row (the table refreshes in place, posting
    Remove(index)); clicking the label — or Enter on the highlighted row —
    opens it (Open(index)). The row cursor highlights both columns at once.
    Buttons below add the current location or close. Esc closes; Delete removes
    the highlighted row.
    """

    DEFAULT_CSS = """
    BookmarksDialog { layout: vertical; width: 60; height: auto; max-height: 24; padding: 1 1; }
    BookmarksDialog DataTable { height: auto; max-height: 16; }
    BookmarksDialog #bm-empty { margin: 1; color: $text-muted; }
    BookmarksDialog #bm-remember { margin: 1 1 0 1; }
    BookmarksDialog #bm-buttons { height: 1; align: center middle; margin-top: 1; }
    """

    class Open(Message):
        def __init__(self, dialog: "BookmarksDialog", index: int) -> None:
            self.dialog = dialog
            self.index = index
            super().__init__()

    class Remove(Message):
        def __init__(self, dialog: "BookmarksDialog", index: int) -> None:
            self.dialog = dialog
            self.index = index
            super().__init__()

    class AddCurrent(Message):
        def __init__(self, dialog: "BookmarksDialog", remember: bool = False) -> None:
            self.dialog = dialog
            self.remember = remember
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "BookmarksDialog") -> None:
            self.dialog = dialog
            super().__init__()

    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("delete", "remove", show=False),
    ]

    _DEL_COL = 0  # the ✗ column index

    def __init__(self, bookmarks: list[dict], *, can_remember: bool = False,
                 default_remember: bool = False) -> None:
        super().__init__()
        self.window_title = "Bookmarks"
        self._bookmarks = bookmarks
        self._can_remember = can_remember
        self._table = _BookmarkTable(click_cb=self._on_cell_click, id="bm-table")
        self._remember = _PermCheckbox(
            label_markup="Remember password (stored in a 0600 file)",
            checked=default_remember, id="bm-remember",
        ) if can_remember else None

    def compose(self) -> ComposeResult:
        yield self._table
        yield Static("No bookmarks yet — press Ctrl+D in a panel to add one.", id="bm-empty")
        if self._remember is not None:
            yield self._remember
        with Horizontal(id="bm-buttons"):
            yield ShadowButton("Add current", id="bm-add", hotkey="a")
            yield ShadowButton("Close", id="bm-close", face_bg="rgb(160,40,40)", hotkey="c")

    def on_mount(self) -> None:
        self._table.add_column("", width=3)
        self._table.add_column("Label")
        self.refresh_rows(self._bookmarks)
        self._table.focus()

    def refresh_rows(self, bookmarks: list[dict]) -> None:
        """Rebuild the table from ``bookmarks`` (called after a delete so the
        dialog stays open and stays consistent)."""
        self._bookmarks = bookmarks
        self._table.clear()
        for b in bookmarks:
            self._table.add_row("✗", b["label"])
        try:
            self.query_one("#bm-empty", Static).display = not bookmarks
            self._table.display = bool(bookmarks)
        except Exception:
            pass

    def _on_cell_click(self, row: int, column: int) -> None:
        if not 0 <= row < len(self._bookmarks):
            return
        if column == self._DEL_COL:
            self._remove_index(row)
        else:
            self._open_index(row)

    def on_data_table_row_selected(self, event: "DataTable.RowSelected") -> None:
        # Keyboard Enter on the highlighted row opens it.
        row = event.cursor_row
        if 0 <= row < len(self._bookmarks):
            self._open_index(row)

    def action_cancel(self) -> None:
        self.post_message(BookmarksDialog.Cancelled(self))

    def action_remove(self) -> None:
        coord = self._table.cursor_coordinate
        if coord is not None and 0 <= coord.row < len(self._bookmarks):
            self._remove_index(coord.row)

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "bm-add":
            remember = self._remember.checked if self._remember is not None else False
            self.post_message(BookmarksDialog.AddCurrent(self, remember))
        elif event.button.id == "bm-close":
            self.post_message(BookmarksDialog.Cancelled(self))

    def _open_index(self, index: int) -> None:
        self.post_message(BookmarksDialog.Open(self, index))

    def _remove_index(self, index: int) -> None:
        self.post_message(BookmarksDialog.Remove(self, index))


class DockerRunDialog(FocusChainMixin, Container, WindowContent):
    """Modal dialog for ``docker run``.

    Shows the image name (read-only), then accepts an optional container name,
    comma-separated port mappings (``-p`` values) and comma-separated volume
    mappings (``-v`` values). Posts ``Submitted(context=..., spec={...})`` on
    GO and ``Cancelled`` on Cancel/Escape.  Mirrors the :class:`CopyMoveDialog`
    structure (palette ``apply_theme``, :class:`ShadowButton`, focus chain).
    """

    can_focus = False  # inner Inputs take focus

    DEFAULT_CSS = """
    DockerRunDialog {
        layout: vertical;
    }
    DockerRunDialog .dr-label {
        margin: 1 1 0 1;
    }
    DockerRunDialog .dr-image {
        margin: 0 1;
        padding: 0 1;
    }
    DockerRunDialog .dr-field {
        margin: 0 1;
        height: 1;
        padding: 0 1;
        border: none;
    }
    DockerRunDialog #dr-buttons {
        height: 1;
        align: center middle;
        margin-top: 1;
    }
    """

    class Submitted(Message):
        def __init__(
            self,
            dialog: "DockerRunDialog",
            context: object,
            spec: dict,
        ) -> None:
            self.dialog = dialog
            self.context = context
            self.spec = spec
            super().__init__()

    class Cancelled(Message):
        def __init__(self, dialog: "DockerRunDialog") -> None:
            self.dialog = dialog
            super().__init__()

    def __init__(
        self,
        image: str,
        *,
        context: object | None = None,
        title: str = "Docker run",
    ) -> None:
        super().__init__()
        self.image = image
        self.context = context
        self.window_title = title
        self._name_input = Input(id="dr-name", classes="dr-field")
        self._ports_input = Input(
            id="dr-ports", classes="dr-field",
            placeholder="8080:80, 443:443",
        )
        self._vols_input = Input(
            id="dr-vols", classes="dr-field",
            placeholder="/host/path:/container/path",
        )

    def compose(self) -> ComposeResult:
        yield Static("Image:", classes="dr-label")
        yield Static(self.image, classes="dr-image")
        yield Static("Container name (optional):", classes="dr-label")
        yield self._name_input
        yield Static("Ports  (-p, comma-separated):", classes="dr-label")
        yield self._ports_input
        yield Static("Volumes  (-v, comma-separated):", classes="dr-label")
        yield self._vols_input
        with Horizontal(id="dr-buttons"):
            yield ShadowButton("Run", id="dr-run", hotkey="r")
            yield ShadowButton(
                "Cancel", id="dr-cancel", face_bg="rgb(160,40,40)", hotkey="c",
            )

    def on_mount(self) -> None:
        self.apply_theme()
        self._name_input.focus()

    # --- theming -----------------------------------------------------------

    def _get_palette(self) -> Palette | None:
        try:
            for anc in self.ancestors_with_self:
                pal = getattr(anc, "palette", None)
                if isinstance(pal, Palette):
                    return pal
        except Exception:
            return None
        return None

    def apply_theme(self) -> None:
        """Paint the surface and inputs from the palette so theme switches
        (Options menu / Ctrl+T) restyle the dialog automatically.

        CSS here is layout-only; colors are applied inline via this method,
        mirroring the ``AiConfigDialog`` / ``ModelPickerDialog`` pattern."""
        palette = self._get_palette()
        if palette is None:
            self.refresh()
            return
        content = palette.get("window.content")
        sunken = palette.get("desktop.background")
        border_idle = palette.get("menu.dropdown.border")
        border_focus = palette.get("window.border.focused")
        field_bg = sunken.bg or content.bg
        field_fg = content.fg
        focus_bg = content.bg or sunken.bg
        border_idle_c = border_idle.fg or content.fg
        border_focus_c = border_focus.fg or content.fg
        if content.bg is not None:
            self.styles.background = content.bg
        if content.fg is not None:
            self.styles.color = content.fg
        for inp in (self._name_input, self._ports_input, self._vols_input):
            focused = inp.has_focus
            bg = focus_bg if focused else field_bg
            border = border_focus_c if focused else border_idle_c
            if bg is not None:
                inp.styles.background = bg
            if field_fg is not None:
                inp.styles.color = field_fg
            if border is not None:
                inp.styles.border = ("round", border)
        self.refresh()

    def on_descendant_focus(self, event) -> None:  # noqa: ANN001
        if isinstance(getattr(event, "widget", None), Input):
            self.apply_theme()

    def on_descendant_blur(self, event) -> None:  # noqa: ANN001
        if isinstance(getattr(event, "widget", None), Input):
            self.apply_theme()

    def focus_input(self) -> None:
        """Focus the first editable field (container name)."""
        self._name_input.focus()

    def _focusables(self) -> list[Widget]:
        try:
            return [
                self._name_input,
                self._ports_input,
                self._vols_input,
                self.query_one("#dr-run", ShadowButton),
                self.query_one("#dr-cancel", ShadowButton),
            ]
        except Exception:
            return [self._name_input]

    def _build_spec(self) -> dict:
        ports = [p.strip() for p in self._ports_input.value.split(",") if p.strip()]
        vols = [v.strip() for v in self._vols_input.value.split(",") if v.strip()]
        return {
            "image": self.image,
            "name": self._name_input.value.strip(),
            "ports": ports,
            "volumes": vols,
            "detach": True,
        }

    def action_submit(self) -> None:
        self.post_message(
            DockerRunDialog.Submitted(self, self.context, self._build_spec())
        )

    def action_cancel(self) -> None:
        self.post_message(DockerRunDialog.Cancelled(self))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    def on_shadow_button_pressed(self, event: "ShadowButton.Pressed") -> None:
        event.stop()
        if event.button.id == "dr-run":
            self.action_submit()
        elif event.button.id == "dr-cancel":
            self.action_cancel()

    def on_key(self, event) -> None:
        if event.key == "escape":
            event.stop()
            self.action_cancel()
