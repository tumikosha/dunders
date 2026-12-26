"""dunders — Norton Commander/mc-style terminal shell on top of dunders.windowing.

Phase 1: skeleton only. Composes MenuBar + Desktop + CommandLine + StatusBar
and mounts an initial set of windows depending on the launch mode:

    fm     -> two FilePanel windows tiled in the upper area (default)
    editor -> a placeholder editor window maximized; panels mounted hidden
    cli    -> a placeholder agent window maximized; panels mounted hidden

Later phases will: wire commands, file ops, real editor/agent content, etc.
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from rich.segment import Segment
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.geometry import Offset, Size
from textual.strip import Strip

from dunders.core.plugins import EventBus, PluginApi, load_plugins
from dunders.core.vfs import VfsPath
from dunders.core.vfs.provider import ProviderPreview
from dunders.fm.actions import (
    CopyStatus,
    OpResult,
    chmod_paths,
    pack_paths,
)
from dunders.fm.vfs_engine import transfer
from dunders.fm.vfs_local import default_registry
from dunders.fm.commandline import CommandLine
from dunders.fm.console.backends import make_backend
import dunders.fm.console.backends.subprocess_be as _subprocess_be  # noqa: F401 — registers "subprocess"
import dunders.fm.console.backends.pty_be  # noqa: F401 — registers "pty" on POSIX
from dunders.fm.console.history import History
from dunders.fm.console.registry import ConsoleRegistry
from dunders.fm.console.handover import TerminalHandover, make_handover
from dunders.fm.console.runner import CommandRunner
from dunders.fm.console.window import ConsoleContent
from dunders.config.bookmarks import add_bookmark, list_bookmarks, remove_bookmark
from dunders.fm.dialogs import (
    AboutDialog,
    AddBookmarkDialog,
    BookmarksDialog,
    ChangeAttributesDialog,
    ConfirmDialog,
    CopyMoveDialog,
    PackDialog,
    archive_name_for,
    DockerRunDialog,
    FindFileDialog,
    FolderStatsDialog,
    InputDialog,
    NewFileDialog,
    ProgressDialog,
    QuitDialog,
)
from dunders import shell_init
from dunders.fm.file_panel import FilePanel
from dunders.fm.folder_stats import scan_folder_stats
from dunders.fm.find_file import FindOptions, walk as find_walk
from dunders.fm.find_results import SearchResultsContent
from dunders.fm.keymap import DEFAULT_FKEY_LABELS, EDITOR_FKEY_LABELS
from dunders.fm.user_menu import MacroContext, collect_prompts, expand_macros
from dunders.fm.user_menu_loader import load_menu, seed_global_menu
from dunders.fm.user_menu_dialog import UserMenuDialog
from dunders.config import user_config
from dunders.fm.panel_view import PanelViewMode
from dunders.fm.sort import SortOrder
from dunders.windowing import (
    BorderStyle,
    CommandDispatcher,
    CommandPaletteContent,
    CommandRegistry,
    CommandRouter,
    Decorations,
    Desktop,
    Dropdown,
    Menu,
    MenuBar,
    MenuItem,
    MenuSeparator,
    StatusBar,
    StatusItem,
    Window,
    WindowCommand,
    WindowFocusChanged,
    WindowManager,
    list_themes,
    resolve_theme_path,
    theme_registry,
    make_window,
    show_command_palette,
    show_modal,
)
from dunders.windowing.tree import JsonYamlTreeContent
from dunders.windowing.content import WindowContent
from dunders.windowing.core import clipboard
from dunders.windowing.editor.language_picker import show_language_picker
from dunders.fm.csv_viewer import CsvViewerContent, decode_text, looks_utf16
from dunders.fm.hex_viewer import HexViewerContent, HexViewerWidget
from dunders.fm.key_probe import KeyProbeContent
from dunders.fm.viewer import ViewerContent
from dunders.fm.image_viewer import ImageViewerContent, PILLOW_AVAILABLE, sniff_image
from dunders.fm.markdown_viewer import MarkdownViewerContent, looks_markdown
from dunders.fm.doc_converter import (
    MARKITDOWN_AVAILABLE,
    ConvertCancelled,
    ConvertError,
    convert_to_markdown_subprocess,
    looks_office,
)
from dunders.fm.pdf_to_md import (
    PDFPLUMBER_AVAILABLE,
    assets_dir_name,
    check_destination,
    convert_pdf_subprocess,
)
from dunders.fm import associations_loader
from dunders.fm.associations import (
    ExternalAction,
    current_os_name,
    resolve as resolve_association,
)
from dunders.windowing.editor import EditorContent
from dunders.fm.form_dialog import FormDialog
from dunders.fm.forms_service import FormsService
from dunders.forms import EXAMPLE_FORM_JSON, SchemaError, looks_form, parse_schema


def _theme_label(name: str) -> str:
    """Turn a theme id like ``midnight_commander`` into ``Midnight Commander``."""
    return name.replace("_", " ").replace("-", " ").title()


class _FocusableEditorContent(EditorContent):
    """EditorContent variant that focuses the inner editor on mount.

    The base EditorContent is a non-focusable wrapper; calling .focus()
    on it lands on the wrapper which doesn't accept keys. The actual
    focusable widget is `_editor`. Auto-focusing here removes the
    "click in the window before keys work" gotcha after F4.
    """

    def on_mount(self) -> None:
        self._editor.focus()

    def focus(self, scroll_visible: bool = True):
        # Forward focus to the inner editor widget so click/tab focus
        # via Desktop.focus_window lands on the actual key target.
        try:
            self._editor.focus()
        except Exception:
            return super().focus(scroll_visible)
        return self

    def get_commands(self):
        commands = super().get_commands()
        app = getattr(self, "app", None)
        handler = getattr(app, "action_project_view", None)
        if callable(handler):
            commands.append(
                WindowCommand(
                    id="project_view", label="Project View",
                    handler=handler, hotkey="f9",
                )
            )
        um = getattr(app, "action_user_menu", None)
        if callable(um):
            commands.append(
                WindowCommand(
                    id="user_menu", label="User menu",
                    handler=um, hotkey="f2",
                )
            )
        sq = getattr(app, "action_save_and_quit", None)
        if callable(sq):
            commands.append(
                WindowCommand(
                    id="save_quit", label="Save & Quit",
                    handler=lambda: sq(self), hotkey="ctrl+g",
                )
            )
        return commands


from dunders.windowing.helpers import ModalWindow  # noqa: E402


def _copy_part(raw: str, part: str) -> str | None:
    """Split a buffer's file_path into the piece a title-bar button copies.

    `part` is "dir", "name" or "path"; anything else returns None.

    Local paths are absolutised first: `__ CLAUDE.md` stores exactly that
    relative string, so the directory came out as "." and the "full path" as
    the bare name — neither of which is pasteable anywhere. A VFS locator
    (`sftp://host/a/b.txt`, `zip:///arch.zip!/inner/x.py`) is left alone and
    split on "/" instead, since it is not a filesystem path at all.
    """
    if part not in ("dir", "name", "path"):
        return None
    if "://" in raw:
        head, _, tail = raw.rpartition("/")
        return {"dir": head or raw, "name": tail or raw, "path": raw}[part]
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = Path(os.path.normpath(str(path)))
    return {"dir": str(path.parent), "name": path.name, "path": str(path)}[part]


def _table_stem(name: str) -> str:
    """A DB table name from a file/segment name — drop a trailing
    ``.jsonl``/``.json`` so ``pages2.jsonl`` -> ``pages2``."""
    for suffix in (".jsonl", ".json"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _resolve_copy_dest(
    user_dest: Path, source_name: str | None
) -> tuple[Path, str | None]:
    """Split a copy/move destination into ``(dest_dir, rename_to)``.

    ``source_name`` is the single source's basename, or None for a multi-item
    copy (which always drops into ``user_dest`` as a container).

    The single-item dialog prefills the destination as ``<dir>/<source-name>``
    so it doubles as copy-with-rename. If that path already exists as a
    directory, treating it as a container would append the source name AGAIN —
    copying ``front`` onto an existing ``dest/front`` yielded ``dest/front/front``.
    So when the target's basename already equals the source name, interpret it
    as the full target path (overwrite/merge into it, mc-style) instead of
    nesting. A different existing directory is still a container (copy into it).
    """
    if source_name is not None and user_dest.name == source_name:
        return user_dest.parent, user_dest.name
    if user_dest.is_dir():
        return user_dest, None
    rename_to = user_dest.name if source_name is not None else None
    return user_dest.parent, rename_to


def _parse_remote_copy_dest(
    dest_loc: VfsPath, raw: str, *, single: bool
) -> tuple[VfsPath, str | None]:
    """Split a typed remote-filesystem (sftp/ftp) copy destination into
    ``(dir_loc, rename_to)``.

    The dialog prefills an editable ``<scheme>://…!/dir/name`` locator; for a
    single file the edited basename becomes ``rename_to`` (so the file can be
    renamed on the way in) and the directory is its parent. A multi-item copy
    (or an unparseable value) drops into the locator as a plain directory.
    """
    if not raw:
        return dest_loc, None  # nothing typed -> drop into the current dir
    try:
        target = VfsPath.parse(raw)
    except ValueError:
        return dest_loc, None
    if single and target.parts:
        return (target.parent or dest_loc), target.name
    return target, None


# --- Dialog payload types --------------------------------------------------
# Each F-key flow attaches a typed request to its dialog so
# on_confirm_dialog_result / on_input_dialog_submitted can dispatch via
# isinstance instead of stringly-typed `_op` attributes.


@dataclass(frozen=True)
class CopyMoveRequest:
    op: Literal["copy", "move"]
    targets: list[VfsPath]  # scheme-agnostic so archive members can be extracted
    dest: Path
    base: Path  # source panel cwd — arcname root when the dest is a "zip:" target
    dest_loc: VfsPath  # opposite panel location; non-file -> write INTO an archive


@dataclass(frozen=True)
class DeleteRequest:
    targets: list[VfsPath]  # scheme-agnostic: local files or archive members


@dataclass(frozen=True)
class PackRequest:
    """Create a new zip/7z from a local selection (F-menu "Create archive…")."""

    targets: list[Path]
    base: Path  # arcnames are relative to this (the source panel cwd)


@dataclass(frozen=True)
class ArchiveUnlockRequest:
    """Masked password prompt for entering an encrypted archive; on success
    the panel navigates into ``loc`` (see ``FilePanel.UnlockRequired``)."""

    panel: "FilePanel"
    loc: VfsPath


@dataclass(frozen=True)
class OpenDunderRequest:
    """Open a dunder (provider) in the active panel from the "_" menu: prompt
    for a spec, then resolve_target it and navigate the panel into the result."""

    scheme: str


@dataclass(frozen=True)
class DunderPasswordRequest:
    """A masked password prompt chained after OpenDunderRequest when the
    provider needs credentials (e.g. FTP user without an inline password)."""

    scheme: str
    spec: str


@dataclass(frozen=True)
class SelectGroupRequest:
    """Routes the "Select/Unselect group" mask prompt back to its panel."""

    panel: "FilePanel"
    select: bool


@dataclass(frozen=True)
class MkdirRequest:
    parent_loc: VfsPath


@dataclass(frozen=True)
class NewFileRequest:
    parent: Path


@dataclass(frozen=True)
class SaveAsRequest:
    """Routes the prompt dialog used by Editor → Save As back to the editor."""

    editor: "EditorContent"


@dataclass(frozen=True)
class ChangeAttributesRequest:
    targets: list[Path]


@dataclass(frozen=True)
class HexSearchRequest:
    """Routes the InputDialog used by F3 hex viewer back to its widget."""

    widget: HexViewerWidget


@dataclass(frozen=True)
class CsvFilterRequest:
    """Routes the Ctrl+F substring-filter InputDialog back to the CSV viewer."""

    content: CsvViewerContent


@dataclass(frozen=True)
class FindFileRequest:
    """Settings for one Find-file run, attached to the dialog context."""

    options: FindOptions
    start_dir: Path


@dataclass(frozen=True)
class OpenFileRequest:
    """Marker context: the InputDialog value is a path to open in the editor."""


@dataclass(frozen=True)
class CancelSearchRequest:
    """Routes the Yes/No interrupt confirmation back to the SearchResultsContent."""

    content: SearchResultsContent


@dataclass(frozen=True)
class UserMenuPromptRequest:
    label: str


@dataclass(frozen=True)
class AddBookmarkRequest:
    loc: VfsPath  # the cwd_loc being bookmarked


@dataclass
class FormRequest:
    """Context payload for a FormDialog: where the result goes."""

    schema_path: "Path | None" = None
    on_result: "object | None" = None  # callable(result | None) | None


@dataclass(frozen=True)
class DockerPullRequest:
    """Context for the InputDialog that prompts for an image ref to pull."""

    endpoint: str


@dataclass(frozen=True)
class DockerRunRequest:
    """Context for the DockerRunDialog that prompts for run parameters."""

    endpoint: str


@dataclass(frozen=True)
class ProviderActionConfirm:
    """Confirm context for destructive provider actions (docker.remove, etc.)."""

    action: object
    targets: tuple  # VfsPath sequence; tuple to allow frozen dataclass


@dataclass(frozen=True)
class PdfToMarkdownRequest:
    """InputDialog context: the value names the .md to write for ``src``."""

    src: Path


@dataclass(frozen=True)
class PdfToMarkdownConfirm:
    """ConfirmDialog context: overwrite ``dest`` (and its images folder)."""

    src: Path
    dest: Path


@dataclass(frozen=True)
class FormSchemaPromptRequest:
    """Marks an InputDialog whose value is a path to a .form.json schema."""


LaunchMode = Literal["fm", "editor", "cli", "we", "we-mc"]
TerminalMode = Literal["relay", "suspend"]

# Provider action ids that must be confirmed before running.
_DESTRUCTIVE: frozenset[str] = frozenset({
    "docker.remove",
    "docker.image.remove",
    "docker.network.remove",
    "docker.volume.remove",
    "docker.compose.down",
    "docker.prune",
})

# Files with one of these extensions are treated as runnable scripts even when
# they lack the executable bit and a shebang; the value is the interpreter we
# prefix the path with. Mirrors the mc "extension file" convention loosely.
_SCRIPT_INTERPRETERS: dict[str, str] = {
    ".sh": "sh",
    ".bash": "bash",
    ".zsh": "zsh",
    ".py": "python3",
    ".pl": "perl",
    ".rb": "ruby",
    ".js": "node",
}

# `we`-mode cascade geometry: each successive editor window is shifted by
# (_WE_CASCADE_DX, _WE_CASCADE_DY); all windows share one shrunk size so the
# last file's bottom-right corner pins to the desktop corner.
_WE_CASCADE_DX = 2
_WE_CASCADE_DY = 1
_WE_MIN_W = 20
_WE_MIN_H = 6


class _StubContent(WindowContent):
    """One-line placeholder used by editor/agent windows in Phase 1."""

    def __init__(self, message: str, title: str) -> None:
        super().__init__()
        self._message = message
        self.window_title = title

    def render_line(self, y: int) -> Strip:
        if y != 0 or self.size.width <= 0:
            return Strip.blank(max(0, self.size.width))
        text = f" {self._message} ".ljust(self.size.width)[: self.size.width]
        return Strip([Segment(text)])


class DundersApp(App):
    """Top-level app shell for the NC-style dunders."""

    TITLE = "dunders"

    # Disable Textual's built-in command palette: it binds ctrl+p as a
    # priority binding that pre-empts our CommandRouter, and it only lists
    # generic Textual commands (no app providers registered). The app's own
    # CommandPaletteContent (palette.open, Ctrl+K) is the real palette.
    ENABLE_COMMAND_PALETTE = False

    # Every copy — our own clipboard.copy callers, the editor's Ctrl+C, and
    # Textual's built-ins (Input/TextArea Ctrl+C, screen text selection) —
    # ends in copy_to_clipboard, so this is the one place that writes the
    # system clipboard and confirms it. See clipboard.copy.
    copies_to_system_clipboard = True

    def copy_to_clipboard(self, text: str) -> None:
        # Textual's own version only emits OSC 52, which macOS Terminal.app
        # ignores: a Ctrl+C in a dialog's Input silently copied nothing.
        system_ok = clipboard.system_copy(text)
        super().copy_to_clipboard(text)
        if not text:
            return
        notice = clipboard.copy_notice(text)
        try:
            if system_ok:
                self.notify(notice, timeout=2, markup=False)
            else:
                # pbcopy/xclip missing (SSH, headless Linux): only the
                # terminal's OSC 52 is left, and not every terminal honours it.
                self.notify(
                    f"{notice} (terminal OSC 52 only — no pbcopy/xclip)",
                    severity="warning", timeout=4, markup=False,
                )
        except Exception:
            pass  # app tearing down; the copy itself already happened

    CSS = """
    Screen { background: $panel; }
    Desktop { margin-top: 1; }
    Vertical#bottom-stack { dock: bottom; height: auto; }
    #bottom-stack > CommandLine { height: auto; }
    #bottom-stack > StatusBar { height: 1; }
    """

    BINDINGS = [
        # Static bindings only for app-level mechanics (menu activation,
        # focus chain, app quit, modal escape). The Norton-Commander F-keys
        # (F3 View, F4 Edit, F5 Copy, F6 Move, F7 Mkdir, F8 Delete) come
        # from FilePanel.get_commands() and are routed dynamically via
        # CommandRouter when a panel has focus. Editor-scoped hotkeys
        # (Save/Split/Fold) come from EditorContent.get_commands().
        Binding("f1", "menu", "Menu", show=False),
        Binding("f10", "quit", "Quit", show=False),
        Binding("escape", "close_editor", "Close editor", show=False),
        # priority=True so Tab routes to panel-switch instead of Textual's
        # default focus cycler. Future text-input children (CommandLine
        # input, dialogs) will need a guard inside action_focus_other_panel
        # that no-ops when self.focused is an Input-derived widget.
        Binding("tab", "focus_other_panel", "Other panel", show=False, priority=True),
        # Shift+Tab cycles forward through every visible desktop window
        # (panels + open editor/viewer). priority=True so Textual's default
        # shift+tab focus_previous doesn't pre-empt it.
        Binding("shift+tab", "cycle_window", "Other window", show=False, priority=True),
        Binding("alt+l", "focus_left_panel", "Left panel", show=False),
        Binding("alt+r", "focus_right_panel", "Right panel", show=False),
        Binding("alt+c", "focus_command_line", "Command line", show=False, priority=True),
        Binding("alt+a", "toggle_ai_cmd_mode", "AI command mode", show=False, priority=True),
        Binding("ctrl+n", "insert_current_file", "Insert file name/path", show=False),
        # IconTray restore: Ctrl+W is a chord prefix; the next 1..9 keypress
        # restores the corresponding tray icon. Priority so it fires even
        # when an editor / Input has focus. Ctrl-digit alone doesn't work
        # in macOS Terminal.app / iTerm2 (no escape sequence emitted), and
        # Alt-digit needs "Esc as Meta" to be enabled in the terminal —
        # the chord-style works everywhere, mirrors tmux/screen prefix
        # idiom.
        Binding("ctrl+w", "tray_chord_start", show=False, priority=True),
        # The digit half of the chord. These are priority bindings so they
        # fire BEFORE the focused widget (e.g. an editor in `we`-mode) can
        # swallow the digit. check_action() keeps them disabled until a
        # Ctrl+W set _tray_chord_pending, so normal digit typing passes
        # straight through to the editor.
        *[
            Binding(str(d), f"tray_restore_digit({d})", show=False, priority=True)
            for d in range(1, 10)
        ],
    ]

    def __init__(
        self,
        *,
        launch_mode: LaunchMode = "fm",
        initial_path: str | Path | None = None,
        initial_paths: list[str | Path] | None = None,
        terminal_mode: TerminalMode = "relay",
        project_dir: str | Path | None = None,
    ) -> None:
        super().__init__()
        # Drop Textual's built-in priority ctrl+q→quit binding so the key is
        # free for user-bindable actions (e.g. recorded macros). The app
        # exits via F10 instead.
        self._bindings.key_to_bindings.pop("ctrl+q", None)
        self.launch_mode: LaunchMode = launch_mode
        self.initial_path: Path | None = (
            Path(initial_path).expanduser() if initial_path else None
        )
        self.initial_paths: list[Path] = [
            Path(p).expanduser() for p in (initial_paths or [])
        ]
        self.terminal_mode: TerminalMode = terminal_mode
        # The shell's directory at launch: "Yes, start dir" on quit hands it
        # back, so a --shell-init wrapper leaves the shell where it was.
        self.start_dir: Path = Path.cwd()
        # True when launched through the --shell-init wrapper, i.e. the shell
        # can follow "Yes, current dir". main._run_app sets it authoritatively;
        # this default covers launches that construct the app directly.
        self.shell_wrapper_active: bool = shell_init.ENV_VAR in os.environ
        # Where the panels (and so Project View's tree) start. Set from --pd;
        # None means "derive it", which is what every non-editor launch does.
        self.project_dir: Path | None = (
            Path(project_dir).expanduser() if project_dir else None
        )
        # VFS provider registry for file operations routed through transfer().
        self._vfs_registry = default_registry()
        # Plugin runtime: an event bus + the narrow PluginApi handed to each
        # discovered dunder. Plugins register before panels are built (below in
        # _add_panel_windows), so a plugin-added provider is live from startup.
        # Set DUNDERS_NO_PLUGINS=1 to skip discovery (CI / bisecting).
        self.events = EventBus()
        # The shared LLM foundation (app.ai / api.ai). Constructed without an
        # event loop here; the loop is attached in on_mount for run_sync.
        from dunders.ai import LlmService

        self.ai = LlmService(events=self.events)
        self.forms = FormsService(self)
        self.plugin_api = PluginApi(
            vfs=self._vfs_registry, events=self.events, ai=self.ai
        )
        self.loaded_plugins: list[str] = []
        if not os.environ.get("DUNDERS_NO_PLUGINS"):
            self.loaded_plugins = load_plugins(self.plugin_api)
        # When on, command-line submissions are treated as natural-language
        # intents (NL→command) without needing a #/? prefix. Toggled by Alt+A.
        self._ai_cmd_mode = False
        # The active terminal-handover strategy in we-mc mode (None otherwise).
        self._handover = None
        self.desktop: Desktop | None = None
        self.menu_bar: MenuBar | None = None
        self.status_bar: StatusBar | None = None
        self.command_line: CommandLine | None = None
        self.manager: WindowManager | None = None
        # Saved before activating the menu bar so Esc/dismiss can return
        # focus to whatever the user was on (typically a panel).
        self._pre_menu_focus = None
        # Captured separately from widget focus: when the menu is opened via
        # mouse click, MenuBar steals widget focus before our handler runs,
        # but Desktop.focused_window is unaffected (Dropdown is not a Window).
        # Preserving it lets us restore z-order on dismiss.
        self._pre_menu_window: Window | None = None
        # Saved before opening a modal dialog so _close_modal returns focus
        # to the panel the user was on, not always to panel-left.
        self._pre_modal_panel_id: str | None = None
        # Last "Select group" mask, prefilled next time (mc keeps it too).
        self._select_group_mask: str = "*"
        # TV-style command dispatcher: focused window's content publishes
        # commands; this app routes hotkeys + menu items through them.
        self.command_registry: CommandRegistry = CommandRegistry()
        self.dispatcher: CommandDispatcher | None = None
        self.router: CommandRouter | None = None
        # Tracks the last panel window that held desktop focus.  Used so
        # F-key commands and _active_panel() still resolve correctly when
        # Textual widget focus is on the CommandLine input rather than a
        # panel content widget.
        self._last_focused_panel_window: Window | None = None
        self._active_dropdown: Dropdown | None = None
        self.console_registry: ConsoleRegistry[ConsoleContent] = ConsoleRegistry(
            factory=self._create_console_content,
        )
        self.command_history: History | None = None
        self.command_runner: CommandRunner | None = None
        self._pre_console_focus = None
        self._console_default_window = None
        # Last submitted Find file options, so re-opening the dialog (and the
        # results window's "New search") starts from what the user typed
        # instead of the defaults. Session-only; never persisted to disk.
        self._last_find_options: FindOptions | None = None
        self._user_menu_ctx: MacroContext | None = None
        self._user_menu_pending: dict | None = None
        self._editor_seq = 0
        # Project View (F9): id of the panel currently acting as the 1/4 tree,
        # or None when Project View is not active. Drives resize relayout and
        # the editor-side entry point; cleared by _toggle_panel (the exit path).
        self._project_tree_panel_id: str | None = None
        # The tree panel's view mode before Project View narrowed it to SHORT,
        # restored when Project View exits. None while not in Project View.
        self._project_prev_view_mode: PanelViewMode | None = None
        # Ids of the editor windows created by the `we`-mode cascade, so the
        # deferred geometry callback only ever resizes THIS cascade's windows
        # (never a later F4-opened editor, never panels).
        self._cascade_ids: list[str] = []
        # True for one keypress after Ctrl+W: the next digit (1-9) restores
        # that tray icon. Cleared on any keypress (digit or otherwise).
        self._tray_chord_pending: bool = False
        # Full menu list, including focus-scoped menus like "Editor" that
        # are only mounted on `menu_bar.menus` while a relevant window is
        # focused.
        self._all_menus: list[Menu] = []
        # Available theme names (built-in + user + examples) and the index of
        # the currently active one, so "Cycle theme" advances predictably.
        self._theme_names: list[str] = []
        self._theme_index: int = 0
        # Set by _resolve_initial_theme when the persisted theme fails to load
        # and we fall back to modern_dark; surfaced as a notify once mounted so
        # the fallback is never silent.
        self._theme_load_warning: str | None = None

    def compose(self) -> ComposeResult:
        self.menu_bar = MenuBar()
        self.desktop = Desktop(theme_name=self._resolve_initial_theme())
        # Honour XDG_CONFIG_HOME like the rest of the config (user_config) so the
        # command history lives next to config.json and stays test-isolated.
        hist_path = user_config.config_dir() / "history"
        self.command_history = History(hist_path, cap=1000)
        self.command_line = CommandLine(id="cmdline", history=self.command_history)
        # While file panels are visible, up/down at the cmdline buffer edge
        # drive the active panel instead of command history (NC/Far style).
        self.command_line.set_panel_nav(self._cmdline_panel_nav)
        label, tip = self._run_mode_chip()
        self.command_line.set_run_mode(label, tooltip=tip)
        self.status_bar = StatusBar(items=self._panel_status_items())
        yield self.menu_bar
        yield self.desktop
        # Wrap the bottom strip in a Vertical so cmdline and statusbar
        # stack as proper 2 separate rows (multiple `dock: bottom` widgets
        # at the same edge collapse into one row in Textual).
        with Vertical(id="bottom-stack"):
            yield self.command_line
            yield self.status_bar

    def _start_hangup_watch(self) -> None:
        """Exit when the terminal hangs up, even if SIGHUP never arrives.

        See :mod:`dunders.hangup`: with SIGHUP ignored or not delivered, a
        closed terminal leaves Textual's input thread
        spinning at 100% CPU forever. Unsaved buffers are lost on this path,
        exactly as they are when SIGHUP kills the process.
        """
        from dunders.hangup import stdin_tty_fd, tty_hung_up

        if self.is_headless:
            return
        fd = stdin_tty_fd()
        if fd is None:
            return

        def check() -> None:
            if tty_hung_up(fd):
                self._exit_after_hangup()

        self.set_interval(1.0, check, name="hangup-watch")

    def _exit_after_hangup(self) -> None:
        import threading

        if getattr(self, "_hangup_exiting", False):
            return
        self._hangup_exiting = True
        # Not action_quit: its ConfirmDialog would wait on a terminal that is
        # gone. If shutdown itself wedges on the dead tty, force the exit.
        timer = threading.Timer(3.0, os._exit, args=(129,))
        timer.daemon = True
        timer.start()
        self.exit(return_code=129)

    def on_mount(self) -> None:
        assert self.desktop is not None and self.menu_bar is not None
        # Attach the running event loop to the LLM service so worker threads can
        # bridge into it via ai.run_sync(...).
        try:
            import asyncio

            self.ai.set_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        # Clean any viewer-member temps orphaned by a previous crash.
        self._sweep_scratch()
        self._start_hangup_watch()
        self.manager = WindowManager(self.desktop)
        # Re-tile panels / refill cascade editors whenever the desktop is
        # resized. Hooked on the Desktop (not App.on_resize) because there
        # Desktop.size already reflects the new terminal size.
        self.desktop.on_resized = self._relayout_after_resize
        self.dispatcher = CommandDispatcher(self.desktop, self.command_registry)
        self.router = CommandRouter(self.dispatcher)
        self.command_runner = CommandRunner(
            registry=self.console_registry,
            backend=make_backend("subprocess"),
            panel_cwd_getter=self._panel_cwd_for_test,
            panel_cd=self._panel_cd,
            on_busy_changed=self._on_console_busy_changed,
        )

        # Replace the runner's default no-op backend-request hook so :backend
        # switches actually swap the runner's backend.
        def _on_backend_request(name: str) -> None:
            if self.command_runner is None:
                return
            target = self.console_registry.get_or_create(None)
            try:
                self.command_runner.set_backend(make_backend(name))
                target.append(f"[backend switched to {name}]\n".encode())
            except Exception as e:
                target.append(f"[backend {name} unavailable: {e}]\n".encode())

        self.command_runner._on_backend_request = _on_backend_request  # type: ignore[assignment]

        self._register_app_commands()
        self.menu_bar.bind_dispatcher(self.dispatcher)
        self._build_menus()
        self._mount_initial_windows()
        self._refresh_panels()
        if self._is_panel_mode():
            # Start with only the panels + command line visible; the console
            # is mounted lazily on the first command (or via Toggle console),
            # so the bottom half stays clear until the user needs it.
            self._focus_panel("panel-left")
            # Default focus rule: with a file argument the user is in
            # "open this thing" mode and the cmdline is more useful as the
            # initial focus; without one, they're browsing — keep keyboard
            # focus on the active panel so arrow keys move the selection.
            if self.initial_path is not None and self.initial_path.is_file():
                self.call_after_refresh(self._focus_command_line)
        # Watch the menu bar's active index: when it transitions to None
        # the menu was dismissed (Esc / item chosen), so restore focus to
        # whatever was active before F1.
        self.watch(
            self.menu_bar,
            "active_index",
            self._on_menu_active_index_changed,
            init=False,
        )
        # Defer layout: at on_mount Desktop.size is still 0×0, so tile
        # math early-returns. call_after_refresh fires once Textual has
        # propagated the real terminal size to children.
        self.call_after_refresh(self._apply_default_layout)
        # Editor launches (`dunders FILE`, `__ FILE`) open in Project View.
        # Deferred for the same reason as the layout: Project View sizes the
        # tree against Desktop.size, which is 0×0 until after the first refresh.
        if self.launch_mode in ("editor", "we"):
            self.call_after_refresh(self._enter_launch_project_view)
        # A persisted theme that failed to load fell back to modern_dark during
        # compose(); now that the app is mounted, tell the user (notify needs a
        # running app, so it can't fire from _resolve_initial_theme).
        if self._theme_load_warning is not None:
            self.notify(
                self._theme_load_warning,
                title="Ошибка темы",
                severity="warning",
                timeout=8.0,
            )
            self._theme_load_warning = None

    def on_unmount(self) -> None:
        # Tear down the we-mc terminal handover so its persistent PTY shell
        # (relay mode) doesn't leak when the app exits.
        if self._handover is not None:
            try:
                self._handover.shutdown()
            except Exception:
                pass

    def on_confirm_dialog_result(self, event: ConfirmDialog.Result) -> None:
        ctx = event.dialog.context
        self._close_modal(event.dialog)
        if not event.confirmed:
            return
        if isinstance(ctx, DeleteRequest):
            self._run_delete(ctx)
        elif isinstance(ctx, CancelSearchRequest):
            ctx.content.cancel_event.set()
        elif isinstance(ctx, ProviderActionConfirm):
            self._do_provider_action(ctx.action, list(ctx.targets))
        elif isinstance(ctx, PdfToMarkdownConfirm):
            self._run_pdf_to_markdown(ctx.src, ctx.dest)

    def on_copy_move_dialog_submitted(
        self, event: CopyMoveDialog.Submitted
    ) -> None:
        ctx = event.dialog.context
        # Read the "Skip existing" checkbox and the exclusion masks before the
        # dialog is torn down.
        # False / True / SKIP_SAME_SIZE (resume: redo only files whose size
        # differs) — kept as-is, not bool()-ed, so the size policy survives.
        skip = getattr(event.dialog, "skip_existing", False)
        exclude = tuple(getattr(event.dialog, "exclude_masks", ()) or ())
        password = getattr(event.dialog, "password", None)
        self._close_modal(event.dialog)
        if not isinstance(ctx, CopyMoveRequest):
            return
        raw = (event.value or "").strip()
        if ctx.dest_loc.scheme != "file":
            # Copying a file INTO a database: the typed locator's trailing
            # segment names the target table (prefilled editable). Route the
            # import to that table via a rename so _DbWriter picks up the name.
            if ctx.dest_loc.scheme == "db" and len(ctx.targets) == 1:
                table = self._db_dest_table(raw)
                if table:
                    root = VfsPath(scheme="db", root=ctx.dest_loc.root, parts=())
                    self._run_copy_into_target(ctx, root, rename_to=f"{table}.jsonl",
                                               skip_existing=skip, exclude=exclude)
                    return
            # A real remote filesystem (sftp/ftp): honour the edited destination
            # path so a single file can be renamed on the way in. Parse the typed
            # locator into (dir, basename): the basename becomes rename_to.
            prov = self._vfs_registry.resolve(ctx.dest_loc)
            if getattr(prov, "remote_fs", False):
                target, rename = _parse_remote_copy_dest(
                    ctx.dest_loc, raw, single=len(ctx.targets) == 1
                )
                self._run_copy_into_target(ctx, target, rename_to=rename,
                                           skip_existing=skip, exclude=exclude)
                return
            # Copy/move INTO a browsed archive at its current sub-path; the
            # typed value is ignored (append-only, no path editing). Checked
            # before the provider-prefix path since the prefill is a "<scheme>://"
            # URI which would otherwise match the prefix dispatch.
            self._run_copy_into_archive(ctx, skip_existing=skip, exclude=exclude)
            return
        # Provider prefix: "<scheme>:<spec>" (e.g. zip:backup.zip, ftp:host/path)
        # hands <spec> to that provider, which creates the target archive/
        # connection; we copy the selection in and open it in the dest panel.
        try:
            target = self._resolve_prefixed_target(
                raw, base=ctx.dest_loc, password=password
            )
        except PermissionError as exc:  # e.g. wrong password for an archive
            self.notify(str(exc), severity="error")
            return
        if target is not None:
            needs = getattr(self._vfs_registry.resolve(target), "needs_unlock", None)
            if callable(needs) and needs(target):
                self.notify(
                    f"{Path(target.root).name} is password-protected — "
                    "type its password in the Password field",
                    severity="error",
                )
                return
            dest_panel = self._opposite_panel(self._active_panel())
            self._run_copy_into_target(ctx, target, open_in=dest_panel,
                                       skip_existing=skip, exclude=exclude)
            return
        user_dest = Path(raw).expanduser() if raw else ctx.dest
        self._run_copy_move(ctx, user_dest, skip_existing=skip, exclude=exclude)

    def _resolve_prefixed_target(
        self, raw: str, *, base: VfsPath, password: str | None = None
    ) -> VfsPath | None:
        """Map a typed ``<scheme>:<spec>`` destination to a write-target locator
        via the matching provider's ``resolve_target`` (its declared prefix).

        Returns None when there is no ``<scheme>:`` prefix for a registered
        provider that implements the optional resolver — the caller then treats
        the value as an ordinary local path. A ``PermissionError`` (wrong
        archive password) propagates so it is reported instead of silently
        falling back to a local path literally named ``zip:…``.
        """
        scheme, sep, spec = raw.partition(":")
        if not sep or scheme not in self._vfs_registry.schemes():
            return None
        provider = self._vfs_registry.for_scheme(scheme)
        resolver = getattr(provider, "resolve_target", None)
        if resolver is None:
            return None
        try:
            # Only pass a password when there is one, so third-party resolvers
            # written against the older (spec, *, base) signature keep working.
            extra = {"password": password} if password is not None else {}
            return resolver(spec.strip(), base=base, **extra)
        except PermissionError:
            raise
        except Exception:
            return None

    def _db_dest_table(self, raw: str) -> str | None:
        """Target table name from a typed ``db://<root>!/<table>`` destination.

        Returns the (extension-stripped) trailing segment, or None when the
        value isn't a db locator with a table segment (so the caller falls back
        to the append-only archive path)."""
        try:
            parsed = VfsPath.parse(raw.strip())
        except ValueError:
            return None
        if parsed.scheme != "db" or not parsed.parts:
            return None
        return _table_stem(parsed.parts[-1]) or None

    def _status_marshaller(self, progress: ProgressDialog):
        """Wrap a worker-thread copy callback so it can't starve the UI.

        Byte-granular copy fires a status per 1 MiB chunk — thousands per
        second on a fast disk. Marshalling every one to the UI thread pegs the
        event loop so it never services the Cancel click. We throttle to
        ~12 fps, but always let through the *first sight of a new file* (so the
        name shows before its bytes start flowing) and the final 100 %.
        """
        last_t = [0.0]
        last_label = [None]

        def _on_status(status) -> None:
            now = time.monotonic()
            new_file = status.label != last_label[0]
            done = status.done >= status.total
            if new_file or done or (now - last_t[0]) >= 0.08:
                last_t[0] = now
                last_label[0] = status.label
                self.call_from_thread(progress.set_copy_status, status)

        return _on_status

    def _run_copy_into_archive(self, ctx: CopyMoveRequest, *,
                               skip_existing: bool | str = False,
                               exclude: tuple[str, ...] = ()) -> None:
        """Copy/move the selection into the browsed archive (ctx.dest_loc)."""
        self._run_copy_into_target(ctx, ctx.dest_loc, skip_existing=skip_existing,
                                   exclude=exclude)

    def _run_copy_into_target(
        self, ctx: CopyMoveRequest, target: VfsPath, *, open_in=None, rename_to=None,
        skip_existing: bool | str = False, exclude: tuple[str, ...] = (),
    ) -> None:
        """Copy/move the selection into ``target`` via the transfer engine.

        ``open_in`` (a FilePanel) is navigated into ``target`` once the op
        succeeds — so creating ``zip:foo`` lands you inside the new archive.
        ``rename_to`` overrides the destination basename for a single source
        (used to name a target DB table on import).
        """
        if self.desktop is None:
            return
        op_label = "Copying" if ctx.op == "copy" else "Moving"
        progress = ProgressDialog(title=op_label, total=len(ctx.targets))
        show_modal(self.desktop, progress, title=op_label, size=(64, 11))
        self.call_after_refresh(progress.focus)

        _on_status = self._status_marshaller(progress)

        def _worker() -> None:
            def _on_progress(i: int, n: int) -> None:
                self.call_from_thread(progress.set_progress, i, n)

            result = transfer(
                self._vfs_registry,
                ctx.targets,
                target,
                mode=ctx.op,
                rename_to=rename_to,
                on_progress=_on_progress,
                on_status=_on_status,
                cancel_event=progress.cancel_event,
                skip_existing=skip_existing,
                exclude=exclude,
            )
            self.call_from_thread(
                self._finish_into_target, ctx.op, progress, result, target, open_in
            )

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _finish_into_target(self, op, progress, result, target, open_in) -> None:
        self._finish_op(op, progress, result)
        if open_in is not None and not result.errors and not result.cancelled:
            open_in._change_cwd_loc(target)

    def on_copy_move_dialog_cancelled(
        self, event: CopyMoveDialog.Cancelled
    ) -> None:
        self._close_modal(event.dialog)

    def _run_copy_move(self, req: CopyMoveRequest, user_dest: Path, *,
                       skip_existing: bool | str = False,
                       exclude: tuple[str, ...] = ()) -> None:
        if self.desktop is None:
            return
        source_name = req.targets[0].name if len(req.targets) == 1 else None
        dest_dir, rename_to = _resolve_copy_dest(user_dest, source_name)
        op_label = "Copying" if req.op == "copy" else "Moving"
        progress = ProgressDialog(title=op_label, total=len(req.targets))
        show_modal(self.desktop, progress, title=op_label, size=(64, 11))
        self.call_after_refresh(progress.focus)

        _on_status = self._status_marshaller(progress)

        def _worker() -> None:
            def _on_progress(i: int, n: int) -> None:
                self.call_from_thread(progress.set_progress, i, n)

            result = transfer(
                self._vfs_registry,
                req.targets,  # already VfsPath (may be zip-scheme for extraction)
                VfsPath.local(dest_dir),
                mode=req.op,
                rename_to=rename_to,
                on_progress=_on_progress,
                on_status=_on_status,
                cancel_event=progress.cancel_event,
                skip_existing=skip_existing,
                exclude=exclude,
            )
            self.call_from_thread(self._finish_op, req.op, progress, result)

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _run_delete(self, req: DeleteRequest) -> None:
        if self.desktop is None:
            return
        progress = ProgressDialog(title="Deleting", total=len(req.targets))
        show_modal(self.desktop, progress, title="Delete", size=(64, 9))
        self.call_after_refresh(progress.focus)

        targets = req.targets
        provider = self._vfs_registry.resolve(targets[0]) if targets else None

        def _worker() -> None:
            def _on_progress(i: int, n: int) -> None:
                self.call_from_thread(progress.set_progress, i, n)

            if provider is None:
                result = OpResult()
            else:
                # LocalProvider.delete wraps delete_paths; archive providers
                # repack / `7z d`. Same contract, so one path serves both.
                result = provider.delete(
                    targets,
                    on_progress=_on_progress,
                    cancel_event=progress.cancel_event,
                )
            self.call_from_thread(self._finish_op, "delete", progress, result)

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _run_pack(
        self,
        targets: list[Path],
        dest_zip: Path,
        base: Path,
        *,
        password: str | None = None,
        fmt: str = "zip",
        level: int | None = None,
        exclude: tuple[str, ...] = (),
    ) -> None:
        if self.desktop is None:
            return
        progress = ProgressDialog(title="Packing", total=len(targets))
        show_modal(self.desktop, progress, title="Create archive", size=(64, 11))
        self.call_after_refresh(progress.focus)
        # Byte-level status (bars, read/packed speeds, clock), throttled like
        # the copy path so per-chunk updates can't starve the UI.
        on_status = self._status_marshaller(progress)

        def _worker() -> None:
            result = pack_paths(
                targets,
                dest_zip,
                base=base,
                on_status=on_status,
                cancel_event=progress.cancel_event,
                password=password,
                fmt=fmt,
                level=level,
                exclude=exclude,
            )
            # The fresh archive replaces whatever was at that path: remember
            # its password (or drop a stale one) so entering it is consistent.
            if fmt == "zip":
                zp = self._vfs_registry.for_scheme("zip")
                if password and not result.errors and not result.cancelled:
                    zp.set_password(str(dest_zip), password)
                else:
                    zp.forget_password(str(dest_zip))
            self.call_from_thread(self._finish_op, "pack", progress, result)

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _finish_op(
        self,
        op: str,
        progress: ProgressDialog,
        result: OpResult,
    ) -> None:
        """Called on the main thread after a worker copy/move/delete finishes."""
        self._close_modal(progress)
        self._report_op_result(op, result)
        self._refresh_panels()
        # Notify plugins (e.g. __office__ playing a sound on a successful copy).
        self.events.emit(f"op.{op}.done", result)

    def on_input_dialog_submitted(self, event: InputDialog.Submitted) -> None:
        ctx = event.dialog.context
        if isinstance(ctx, UserMenuPromptRequest):
            self._close_modal(event.dialog)
            if self._user_menu_pending is not None:
                self._user_menu_pending["values"][ctx.label] = event.value
                self._advance_user_menu_prompts()
            return
        if isinstance(ctx, HexSearchRequest) and event.value:
            # Close modal first so the viewer is back on top before we scroll
            # — otherwise the post-search refresh paints behind the dialog.
            self._close_modal(event.dialog)
            ctx.widget.search(event.value)
            ctx.widget.focus()
            return
        if isinstance(ctx, CsvFilterRequest):
            self._close_modal(event.dialog)
            ctx.content.apply_filter(event.value)  # empty string clears it
            # Removing the modal (whose Input had focus) schedules a deferred
            # focus reset to a panel; defer ours so it lands last on the viewer.
            self.call_after_refresh(self._refocus_content_window, ctx.content)
            return
        if isinstance(ctx, SelectGroupRequest):
            self._close_modal(event.dialog)
            if event.value.strip():
                self._select_group_mask = event.value.strip()
                n = ctx.panel.select_by_mask(event.value, select=ctx.select)
                if not n:
                    self.notify("No matching files.", timeout=2)
            return
        if isinstance(ctx, OpenFileRequest):
            self._close_modal(event.dialog)
            raw = event.value.strip()
            if raw:
                target = Path(raw).expanduser()
                if not target.is_dir():
                    self._open_editor_window(target, read_only=False)
            return
        if isinstance(ctx, ArchiveUnlockRequest):
            self._close_modal(event.dialog)
            self._unlock_archive(ctx, event.value)
            return
        if isinstance(ctx, DunderPasswordRequest):
            self._close_modal(event.dialog)
            self._do_open_dunder(ctx.scheme, ctx.spec, password=event.value)
            return
        if isinstance(ctx, PdfToMarkdownRequest):
            self._close_modal(event.dialog)
            self._pdf_to_markdown_target(ctx.src, event.value)
            return
        if isinstance(ctx, FormSchemaPromptRequest):
            self._close_modal(event.dialog)
            self._open_form_source(Path(event.value).expanduser())
            return
        if isinstance(ctx, DockerPullRequest):
            self._close_modal(event.dialog)
            ref = event.value.strip()
            if not ref:
                return
            provider = self._vfs_registry.for_scheme("docker")
            def _work():
                result = provider.pull(ref, ctx.endpoint)
                self.call_from_thread(self._after_provider_action,
                                      self._active_panel(), result, None)
            self.run_worker(_work, thread=True, exclusive=False, group="docker-pull")
            return
        self._close_modal(event.dialog)

    def on_hex_viewer_widget_find_requested(
        self, event: HexViewerWidget.FindRequested
    ) -> None:
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Find string:",
            initial="",
            context=HexSearchRequest(widget=event.widget),
        )
        show_modal(self.desktop, dialog, title="Find", size=(50, 5))
        # InputDialog defers focus until on_mount fires; calling focus_input
        # immediately after show_modal is the established pattern in mkdir.
        dialog.focus_input()

    def on_csv_viewer_content_filter_requested(
        self, event: CsvViewerContent.FilterRequested
    ) -> None:
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Filter rows (substring, empty to clear):",
            initial=event.content.filter_query,
            context=CsvFilterRequest(content=event.content),
        )
        show_modal(self.desktop, dialog, title="Filter", size=(54, 5))
        dialog.focus_input()

    def on_input_dialog_cancelled(self, event: InputDialog.Cancelled) -> None:
        ctx = event.dialog.context
        if isinstance(ctx, UserMenuPromptRequest):
            self._user_menu_pending = None
        self._close_modal(event.dialog)
        if isinstance(ctx, CsvFilterRequest):
            # Don't strand focus on a panel — return it to the viewer (deferred
            # so it wins over the modal-close focus reset).
            self.call_after_refresh(self._refocus_content_window, ctx.content)

    def _report_op_result(self, op_name: str, result: OpResult) -> None:
        """Surface OpResult.errors to the default console window."""
        if not result.errors:
            return
        if self.command_runner is None:
            return
        target = self.console_registry.get_or_create(None)
        for err in result.errors:
            target.append(f"{op_name}: {err}\n".encode())

    def _relayout_after_resize(self) -> None:
        """Re-tile panels and refill cascade editors after a terminal resize.

        Driven by ``Desktop.on_resize`` (via ``Desktop.on_resized``) rather
        than the App's own resize event, because at that point ``Desktop.size``
        already reflects the new terminal size. App.on_resize fires too early —
        ``Desktop.size`` still lags — so panels would re-tile to the previous
        half-width (notably in we/editor/cli, where no later layout pass
        corrects it).

        Panels are tiled to halves in every mode. In editor/cli/we they may be
        hidden, in which case this is a harmless no-op until they're revealed.
        Without re-tiling, a resize leaves panels at stale geometry: the
        Desktop's clamp only shrinks (never grows) and, on shrink, slides an
        out-of-bounds panel inward — so the two panels overlap on shrink and
        don't grow on enlarge.
        """
        if self.desktop is None or self.manager is None:
            return
        if self._project_tree_panel_id is not None:
            self._relayout_project_view()
            return
        self._tile_panels()
        # we-mode cascade editor windows must keep filling the desktop too.
        if self._cascade_ids:
            self._apply_cascade_geometry()

    def _relayout_project_view(self) -> None:
        """Re-apply the 1/4 tree + 3/4 editor split after a terminal resize."""
        tree_id = self._project_tree_panel_id
        if tree_id is None:
            return
        try:
            tree_win = self.desktop.query_one(f"#{tree_id}", Window)
        except Exception:
            return
        editors = [
            w for w in self.desktop.windows
            if isinstance(w.content, EditorContent)
        ]
        if tree_win not in self.desktop.windows or not editors:
            return
        # Project View keeps exactly one visible editor; others are minimized.
        self._layout_project_view(tree_win=tree_win, editor_win=editors[-1])

    # --- private helpers --------------------------------------------------

    def _register_app_commands(self) -> None:
        """Register focus-independent commands.

        Panel F-keys (View/Edit/Copy/Move/Mkdir/Delete) are NOT registered
        here — they live on FilePanel.get_commands() and route via focus.
        Editor commands (Save/Find/Split/Fold) live on EditorContent.
        """
        m = self.manager
        # Hotkeys ALREADY declared in BINDINGS (f1, f10, tab, alt+l, alt+r,
        # escape) are intentionally NOT duplicated here — both paths firing
        # would call the action twice (and destroy ``_pre_menu_focus``).
        cmds = [
            WindowCommand(id="app.menu", label="Menu", handler=self.action_menu),
            WindowCommand(id="app.quit", label="Quit", handler=self.action_quit),
            WindowCommand(id="app.open_file", label="Open File...", handler=self.action_open_file),
            WindowCommand(id="view.tile_h", label="Tile horizontal", handler=lambda: m.tile_horizontal()),
            WindowCommand(id="view.tile_v", label="Tile vertical", handler=lambda: m.tile_vertical(), hotkey="ctrl+u"),
            WindowCommand(id="view.cascade", label="Cascade", handler=lambda: m.cascade()),
            # Terminal-independent alias for the alt+c command-line focus
            # binding: macOS Terminal/iTerm send Option+C as the literal
            # character "ç" (unless "Use Option as Meta" is on), so alt+c
            # never reaches the app there. Ctrl+E always does. alt+c stays in
            # BINDINGS for terminals that do forward Meta.
            WindowCommand(
                id="app.focus_command_line",
                label="Command line",
                handler=self._focus_command_line,
                hotkey="ctrl+e",
            ),
            WindowCommand(id="window.hide", label="Hide", handler=lambda: m.hide_focused()),
            WindowCommand(id="window.maximize", label="Maximize", handler=lambda: m.maximize_focused(), hotkey="f5"),
            WindowCommand(id="panel.left.toggle", label="Toggle Left Panel", handler=lambda: self._toggle_panel("panel-left"), hotkey="ctrl+1"),
            WindowCommand(id="panel.right.toggle", label="Toggle Right Panel", handler=lambda: self._toggle_panel("panel-right"), hotkey="ctrl+2"),
            WindowCommand(id="palette.open", label="Command Palette", handler=self.action_open_palette, hotkey="ctrl+k"),
            WindowCommand(id="bookmark.add", label="Add bookmark…", handler=self.action_add_bookmark, hotkey="ctrl+d"),
            WindowCommand(id="bookmark.open", label="Bookmarks…", handler=self.action_open_bookmarks, hotkey="ctrl+b"),
            WindowCommand(id="cmd.history", label="Command history…", handler=self.action_show_command_history, hotkey="alt+h"),
            WindowCommand(id="ai.settings", label="AI / LLM settings…", handler=self.action_ai_settings),
            WindowCommand(id="form.open", label="Form editor…", handler=self.action_form_open),
            WindowCommand(id="pdf.to_md", label="Convert PDF to Markdown…",
                          handler=self.action_pdf_to_markdown),
            WindowCommand(id="assoc.edit", label="Edit file associations…", handler=self.action_edit_associations),
            WindowCommand(id="panels.fullscreen", label="Panels Fullscreen", handler=self.action_panels_fullscreen, hotkey="ctrl+p"),
            WindowCommand(
                id="console.toggle",
                label="Toggle console",
                handler=self.action_toggle_console,
                hotkey="ctrl+o",
            ),
            # Diagnostic: open the Key Probe window. No hotkey on purpose — the
            # whole point is to diagnose keys (Ctrl+digit / Alt+letter) that do
            # NOT reach the app, so it's reached via the Help menu / palette.
            WindowCommand(
                id="help.key_probe",
                label="Key Probe",
                handler=self.action_key_probe,
            ),
            WindowCommand(
                id="help.show",
                label="Help (keys & AI)…",
                handler=self.action_help_show,
            ),
            WindowCommand(
                id="help.about",
                label="About…",
                handler=self.action_about,
            ),
        ]
        # Per-panel sort commands. Side-suffixed labels are what the command
        # palette shows; menu items override the label so the dropdown reads
        # "Name / Extension / Size / Date" without redundant " (left)" tags.
        for side, panel_id in (("left", "panel-left"), ("right", "panel-right")):
            for order, label in (
                (SortOrder.NAME, "name"),
                (SortOrder.EXT, "extension"),
                (SortOrder.SIZE, "size"),
                (SortOrder.MTIME, "date"),
            ):
                cmds.append(WindowCommand(
                    id=f"panel.{side}.sort_{order.value}",
                    label=f"Sort by {label} ({side})",
                    handler=(lambda pid=panel_id, o=order: self._set_panel_sort(pid, o)),
                ))
        for side, panel_id in (("left", "panel-left"), ("right", "panel-right")):
            for mode, label in (
                (PanelViewMode.BRIEF, "Brief"),
                (PanelViewMode.MEDIUM, "Medium"),
                (PanelViewMode.SHORT, "Short"),
                (PanelViewMode.FULL, "Full"),
                (PanelViewMode.DETAILED, "Detailed"),
                (PanelViewMode.DESCRIPTION, "Description"),
            ):
                cmds.append(WindowCommand(
                    id=f"panel.{side}.view_{mode.value}",
                    label=f"View: {label} ({side})",
                    handler=(lambda pid=panel_id, m=mode: self._set_panel_view_mode(pid, m)),
                ))
        # Theme commands: one "Cycle theme" plus a direct-select command per
        # available theme. Names come from list_themes() (built-in + user +
        # examples), kept in self._theme_names so Options menu mirrors them.
        self._theme_names = list_themes()
        if self.desktop is not None:
            current = self.desktop.palette.theme.name
            if current in self._theme_names:
                self._theme_index = self._theme_names.index(current)
        cmds.append(WindowCommand(
            id="theme.cycle",
            label="Cycle theme",
            handler=self.action_cycle_theme,
            hotkey="ctrl+t",
        ))
        cmds.append(WindowCommand(
            id="theme.edit",
            label="Edit theme",
            handler=self.action_edit_theme,
        ))
        for name in self._theme_names:
            cmds.append(WindowCommand(
                id=f"theme.set.{name}",
                label=f"Theme: {_theme_label(name)}",
                handler=(lambda n=name: self._apply_theme(n, persist=True)),
            ))
        # Dunders menu ("_"): one open-command per registered provider that
        # declares a display name and a resolve_target (archive/connection it
        # can open or create in the active panel).
        for scheme, label in self._openable_dunders():
            cmds.append(WindowCommand(
                id=f"dunder.open.{scheme}",
                label=label,
                handler=(lambda s=scheme: self._open_dunder(s)),
            ))
        cmds.append(WindowCommand(
            id="dunder.open.tree",
            label="Tree (JSON/YAML)",
            handler=self._open_tree_dunder,
        ))
        cmds.extend(self._bookmark_commands())
        self.command_registry.register_many(cmds)

    def _openable_dunders(self) -> list[tuple[str, str]]:
        """(scheme, display_name) for providers that can be opened from "_",
        i.e. those declaring both a display name and a resolve_target."""
        out: list[tuple[str, str]] = []
        # "file" (Local files) first — the quick way home/back to the local FS —
        # then the rest alphabetically.
        for scheme in sorted(self._vfs_registry.schemes(), key=lambda s: (s != "file", s)):
            provider = self._vfs_registry.for_scheme(scheme)
            label = getattr(provider, "display_name", None)
            if label and hasattr(provider, "resolve_target"):
                out.append((scheme, label))
        return out

    def action_open_palette(self) -> None:
        if self.dispatcher is None or self.desktop is None:
            return
        show_command_palette(self.desktop, self.dispatcher)

    def action_panels_fullscreen(self) -> None:
        """Ctrl+P (global): bring the two file panels back full-screen.

        Minimizes any open editor/viewer/console windows to the IconTray
        (preserving their state, restorable via Ctrl+W; the default console
        also re-surfaces on the next command or Ctrl+O), exits Project View,
        reveals both panels un-maximized, tiles them across the FULL Desktop,
        and focuses the last-active panel. A no-op re-tile when already in the
        panel layout.
        """
        if self._has_active_modal() or self.desktop is None:
            return
        # Exit Project View if active so panels return to a full 1/2 split.
        self._restore_tree_view_mode()
        self._project_tree_panel_id = None
        # Stash editor/viewer/console windows in the tray so the panels can
        # fill the WHOLE screen (otherwise the console reserves the bottom
        # half in _tile_panels and the panels only get the top half).
        for w in list(self.desktop.windows):
            if isinstance(w.content, (EditorContent, ViewerContent, HexViewerContent, ImageViewerContent, CsvViewerContent, MarkdownViewerContent, ConsoleContent)) or getattr(w.content, "closes_on_escape", False):
                self.desktop.minimize_window(w)
        # Reveal both panels un-maximized.
        for panel_id in ("panel-left", "panel-right"):
            try:
                win = self.desktop.query_one(f"#{panel_id}", Window)
            except Exception:
                continue
            win.maximized = False
            if win not in self.desktop.windows:
                self.desktop.show_window(win)
        self._tile_panels()
        # Focus the last-active panel, falling back to the left one.
        target = self._last_focused_panel_window
        if target is None or target not in self.desktop.windows:
            target_id = "panel-left"
        else:
            target_id = target.id or "panel-left"
        self._focus_panel(target_id)

    def _resolve_initial_theme(self) -> str:
        """Theme to paint on startup: the persisted one if still valid, else
        the built-in default. Validates against list_themes() and a load probe
        so a stale/renamed/corrupt entry can never crash the initial paint."""
        name = user_config.get_theme()
        if name and name in list_themes():
            try:
                theme_registry.get(name)
            except Exception as exc:
                self._theme_load_warning = (
                    f"Тема «{name}» не загрузилась: {exc}.\n"
                    "Используется modern_dark — выберите другую в меню Options."
                )
                return "modern_dark"
            return name
        return "modern_dark"

    def _apply_theme(self, name: str, *, persist: bool = False) -> None:
        """Switch the active theme and repaint the whole shell.

        Desktop.set_theme repaints the desktop, windows and icon tray; the
        menu bar and status bar resolve the palette lazily from the desktop,
        so they just need a refresh to pick up the new colours. ``persist``
        writes the choice to the user config so it survives a restart — set
        for user-initiated switches, left off for programmatic/test calls.
        """
        if self.desktop is None:
            return
        # Drop any cached parse so re-selecting a theme after editing its file
        # (Options → Edit theme) re-reads it from disk and shows the changes.
        theme_registry.invalidate(name)
        # A malformed theme file still appears in list_themes()/the Options menu,
        # so selecting it lands here. Loading raises ThemeLoadError; if that
        # escaped this handler the menu dropdown would freeze. Catch it, keep the
        # current (working) theme, leave the config untouched, and tell the user
        # so they can pick another from the still-live Options menu.
        try:
            self.desktop.set_theme(name)
        except Exception as exc:
            self.notify(
                f"Тема «{name}» не загрузилась: {exc}.\n"
                "Выберите другую тему в меню Options.",
                title="Ошибка темы",
                severity="error",
                timeout=8.0,
            )
            return
        if name in self._theme_names:
            self._theme_index = self._theme_names.index(name)
        if self.menu_bar is not None:
            self.menu_bar.refresh()
        if self.status_bar is not None:
            self.status_bar.refresh()
        if persist:
            user_config.set_theme(name)

    def action_cycle_theme(self) -> None:
        """Advance to the next available theme (Ctrl+T / Options menu)."""
        if not self._theme_names:
            return
        self._theme_index = (self._theme_index + 1) % len(self._theme_names)
        self._apply_theme(self._theme_names[self._theme_index], persist=True)

    def action_edit_theme(self) -> None:
        """Open the current theme's .toml in the editor (Options → Edit theme)."""
        if self.desktop is None or self._has_active_modal():
            return
        name = self.desktop.palette.theme.name
        path = resolve_theme_path(name)
        if path is None:
            self.notify(
                f"Тема «{name}» встроена и не имеет файла — "
                "переключитесь на другую тему, чтобы редактировать.",
                severity="warning",
            )
            return
        self._open_editor_window(path)

    def action_key_probe(self) -> None:
        """Open the diagnostic Key Probe window.

        Reachable from Help > Key Probe (and the command palette). Mounts a
        focusable KeyProbeContent so every keystroke that arrives is echoed,
        letting users see exactly what Textual decodes on their terminal.
        """
        if self.desktop is None:
            return
        if self._has_active_modal():
            return
        content = KeyProbeContent()
        win = make_window(
            content,
            title="Key Probe",
            position=(4, 2),
            size=(64, 18),
            decorations=Decorations(close_box=True, zoom_box=True, resize_grip=True),
            id="key-probe",
        )
        self.desktop.add_window(win)
        self._claim_post_menu_focus(win)
        self.call_after_refresh(content.focus)

    def action_help_show(self) -> None:
        """Help ▸ Help (keys & AI)… — open the bundled HELP.md in the Markdown
        viewer (read-only, rendered)."""
        if self.desktop is None or self._has_active_modal():
            return
        help_path = Path(__file__).parent / "HELP.md"
        try:
            text = help_path.read_text(encoding="utf-8")
        except OSError as exc:
            self.notify(f"Could not open help: {exc}", severity="error")
            return
        self._editor_seq += 1
        self._mount_maximized_content(
            MarkdownViewerContent.from_text("HELP.md", text),
            title="Help",
            win_id=f"help-{self._editor_seq}",
        )

    def action_about(self) -> None:
        """Help ▸ About… — a small modal with the app name and version."""
        if self.desktop is None or self._has_active_modal():
            return
        import platform
        from importlib.metadata import PackageNotFoundError, version

        import textual

        try:
            ver = version("dunders")
        except PackageNotFoundError:
            # Not installed (running from a source checkout): fall back to the
            # version declared in pyproject.toml. Keep the two in sync.
            ver = "0.2.5"
        text = (
            "dunders\n\n"
            f"Version {ver}\n\n"
            "Terminal editor + Norton Commander-style\n"
            "file manager, built on Textual.\n\n"
            f"Python {platform.python_version()} · Textual {textual.__version__}"
        )
        show_modal(self.desktop, AboutDialog(text),
                   title="About dunders", size=(52, 14))

    def action_open_file(self) -> None:
        if self.desktop is None:
            return
        if self._has_active_modal():
            return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Open file (path):",
            initial="",
            context=OpenFileRequest(),
        )
        show_modal(self.desktop, dialog, title="Open File", size=(60, 5))
        self.call_after_refresh(dialog.focus_input)

    def on_command_palette_content_picked(self, message) -> None:
        win = self._modal_window_for(message.palette)
        if win is not None and self.desktop is not None:
            self.desktop.remove_window(win)
        if self.dispatcher is not None:
            self.dispatcher.dispatch(message.command.id)
        message.stop()

    def on_command_palette_content_dismissed(self, message) -> None:
        win = self._modal_window_for(message.palette)
        if win is not None and self.desktop is not None:
            self.desktop.remove_window(win)
        message.stop()

    def _modal_window_for(self, content):
        node = getattr(content, "parent", None)
        while node is not None:
            if isinstance(node, ModalWindow):
                return node
            node = getattr(node, "parent", None)
        return None

    def _build_menus(self) -> None:
        """Populate the menu bar.

        ``MenuItem(command_id=...)`` resolves through the dispatcher: lazy
        labels, hotkey labels and enabled-state come from the matching
        :class:`WindowCommand`. Focus-scoped commands (panel.* / save / find
        / split_*) auto-light when the relevant window is focused.
        """
        assert self.menu_bar is not None
        self._all_menus = [
            # The brand menu: every openable dunder (provider) — fill in the blank.
            Menu("_", [
                *[
                    MenuItem(label=label, command_id=f"dunder.open.{scheme}")
                    for scheme, label in self._openable_dunders()
                ],
                MenuItem(label="Tree (JSON/YAML)", command_id="dunder.open.tree"),
                MenuSeparator(),
                MenuItem(label="Add current location…", command_id="bookmark.add.menu"),
                MenuItem(label="Bookmarks…", hotkey="Ctrl+B", command_id="bookmark.open"),
                *([MenuSeparator()] if list_bookmarks() else []),
                *[
                    MenuItem(label=b["label"], command_id=f"bookmark.open.{i}")
                    for i, b in enumerate(list_bookmarks())
                ],
            ]),
            Menu("Left", [
                MenuItem(label="Toggle visibility", command_id="panel.left.toggle"),
                MenuSeparator(),
                MenuItem(label="Sort by name",      command_id="panel.left.sort_name"),
                MenuItem(label="Sort by extension", command_id="panel.left.sort_ext"),
                MenuItem(label="Sort by size",      command_id="panel.left.sort_size"),
                MenuItem(label="Sort by date",      command_id="panel.left.sort_mtime"),
                MenuSeparator(),
                MenuItem(label="View: Brief",       command_id="panel.left.view_brief"),
                MenuItem(label="View: Medium",      command_id="panel.left.view_medium"),
                MenuItem(label="View: Short",       command_id="panel.left.view_short"),
                MenuItem(label="View: Full",        command_id="panel.left.view_full"),
                MenuItem(label="View: Detailed",    command_id="panel.left.view_detailed"),
                MenuItem(label="View: Description", command_id="panel.left.view_description"),
            ]),
            Menu("File", [
                MenuItem(command_id="app.open_file"),
                MenuItem(label="Form editor…", command_id="form.open"),
                MenuItem(label="Convert PDF to Markdown…", command_id="pdf.to_md"),
                MenuSeparator(),
                MenuItem(command_id="panel.new"),
                MenuItem(command_id="panel.view"),
                MenuItem(command_id="panel.edit"),
                MenuSeparator(),
                MenuItem(command_id="panel.chmod"),
                MenuSeparator(),
                MenuItem(command_id="save"),
                MenuItem(command_id="save_as"),
                MenuSeparator(),
                MenuItem(label="Quit", hotkey="F10", command_id="app.quit"),
            ]),
            Menu("Command", [
                MenuItem(command_id="panel.copy"),
                MenuItem(command_id="panel.move"),
                MenuItem(command_id="panel.mkdir"),
                MenuItem(command_id="panel.delete"),
                MenuItem(command_id="panel.pack"),
                MenuItem(command_id="panel.find_file"),
                MenuSeparator(),
                MenuItem(command_id="panel.select_group"),
                MenuItem(command_id="panel.unselect_group"),
                MenuItem(command_id="panel.invert_selection"),
                MenuSeparator(),
                MenuItem(label="Edit file associations…", command_id="assoc.edit"),
            ]),
            Menu("Right", [
                MenuItem(label="Toggle visibility", command_id="panel.right.toggle"),
                MenuSeparator(),
                MenuItem(label="Sort by name",      command_id="panel.right.sort_name"),
                MenuItem(label="Sort by extension", command_id="panel.right.sort_ext"),
                MenuItem(label="Sort by size",      command_id="panel.right.sort_size"),
                MenuItem(label="Sort by date",      command_id="panel.right.sort_mtime"),
                MenuSeparator(),
                MenuItem(label="View: Brief",       command_id="panel.right.view_brief"),
                MenuItem(label="View: Medium",      command_id="panel.right.view_medium"),
                MenuItem(label="View: Short",       command_id="panel.right.view_short"),
                MenuItem(label="View: Full",        command_id="panel.right.view_full"),
                MenuItem(label="View: Detailed",    command_id="panel.right.view_detailed"),
                MenuItem(label="View: Description", command_id="panel.right.view_description"),
            ]),
            Menu("Editor", [
                MenuItem("Agent", hotkey="F12"),
                MenuSeparator(),
                # New sub‑section for editor‑level actions
                MenuSeparator(),
                MenuItem(command_id="find"),
                MenuItem(command_id="find_next"),
                MenuItem(command_id="find_prev"),
                MenuItem(command_id="replace"),
                MenuItem(command_id="replace_all"),
                MenuSeparator(),
                MenuItem(command_id="copy"),
                MenuItem(command_id="paste"),
                # Separator after Paste
                MenuSeparator(),
                # Existing editor commands
                MenuItem(command_id="split_h"),
                MenuItem(command_id="split_v"),
                MenuItem(command_id="fold_toggle"),
                MenuItem(command_id="fold_all"),
                MenuItem(command_id="unfold_all"),
                MenuItem(command_id="record_macro"),
                MenuSeparator(),
                MenuItem(command_id="toggle_syntax"),
                MenuItem(command_id="toggle_wrap"),
                MenuItem(command_id="set_language"),
                MenuSeparator(),
                MenuItem(command_id="save_quit"),
            ]),
            Menu("View", [
                MenuItem(command_id="panels.fullscreen"),  # Ctrl+P
                MenuItem(command_id="console.toggle"),       # Ctrl+O
                MenuItem(command_id="panel.toggle_hidden"),  # Alt+.
            ]),
            Menu("Options", [
                MenuItem(label="AI / LLM settings…", command_id="ai.settings"),
                MenuSeparator(),
                MenuItem(label="Cycle theme", command_id="theme.cycle"),
                MenuItem(label="Edit theme", command_id="theme.edit"),
                MenuSeparator(),
                *[
                    MenuItem(label=_theme_label(name), command_id=f"theme.set.{name}")
                    for name in self._theme_names
                ],
            ]),
            Menu("Help", [
                MenuItem(command_id="help.show"),
                MenuItem(command_id="help.key_probe"),
                MenuItem(command_id="help.about"),
            ]),
            # Items are rebuilt on every menu activation by
            # ``_refresh_windows_menu``; the empty list here is a placeholder.
            Menu("Windows", []),
        ]
        self._recompute_menu_bar()

    def _provider_menu(self) -> "Menu | None":
        """A contextual menu of the focused panel's provider actions (e.g.
        Docker lifecycle), or None when the focused scheme has no actions."""
        panel = self._active_panel()
        if panel is None:
            return None
        try:
            provider = panel._registry.resolve(panel.cwd_loc)
        except Exception:
            return None
        actions = getattr(provider, "actions", None)
        if not callable(actions):
            return None
        title = getattr(provider, "display_name", provider.scheme)
        items = [
            MenuItem(label=f"{a.icon} {a.label}".strip(),
                     command_id=f"provider.{a.id}")
            for a in actions()
        ]
        return Menu(title, items) if items else None

    def _recompute_menu_bar(self) -> None:
        """Show focus-scoped menus only when relevant.

        ``Editor`` hosts editor-only commands (split / fold / record_macro);
        showing it with a FilePanel focused leaves dead, disabled items
        in the dropdown. Filter the menu list to match the focused window's
        content type.
        """
        if self.menu_bar is None or not self._all_menus:
            return
        show_editor = self._is_editor_focused()
        self._refresh_windows_menu()
        self.menu_bar.menus = [
            m for m in self._all_menus
            if m.label != "Editor" or show_editor
        ]
        provider_menu = self._provider_menu()
        if provider_menu is not None:
            self.menu_bar.menus = [*self.menu_bar.menus, provider_menu]
        # Reset highlight if the active menu got filtered out.
        if (
            self.menu_bar.active_index is not None
            and self.menu_bar.active_index >= len(self.menu_bar.menus)
        ):
            self.menu_bar.active_index = None
        self.menu_bar.refresh()
        self._refresh_status_bar()

    def _panel_status_items(self) -> list[StatusItem]:
        # F-keys that drive file-panel actions. F1 opens the Menu; F9 opens
        # Project View (the two were swapped from the NC default).
        handlers: dict[str, Callable[[], None]] = {
            "1":  self.action_menu,
            "2":  self.action_user_menu,
            "3":  self.action_view,
            "4":  self.action_edit,
            "5":  self.action_copy,
            "6":  self.action_move,
            "7":  self.action_mkdir,
            "8":  self.action_delete,
            "9":  self.action_project_view,
            "10": self.action_quit,
        }
        return [
            StatusItem(key=label.key, label=label.label, handler=handlers.get(label.key))
            for label in DEFAULT_FKEY_LABELS
        ]

    def _editor_status_items(self) -> list[StatusItem]:
        # F-keys for an editor window. Routes through the dispatcher so the
        # focused editor's own commands fire (no panel-actions reachable —
        # those would otherwise crash because there is no active FilePanel).
        def _dispatch(cmd_id: str) -> Callable[[], None]:
            def _run() -> None:
                if self.dispatcher is not None:
                    self.dispatcher.dispatch(cmd_id)
            return _run

        handlers: dict[str, Callable[[], None]] = {
            "1":  self.action_menu,
            "2":  _dispatch("user_menu"),
            "3":  _dispatch("save_as"),
            "4":  _dispatch("replace"),
            "5":  _dispatch("split_h"),
            "6":  _dispatch("split_v"),
            "7":  _dispatch("fold_toggle"),
            "8":  _dispatch("record_macro"),
            "9":  _dispatch("project_view"),
            "10": self.action_quit,
        }
        return [
            StatusItem(key=label.key, label=label.label, handler=handlers.get(label.key))
            for label in EDITOR_FKEY_LABELS
        ]

    def _refresh_status_bar(self) -> None:
        if self.status_bar is None:
            return
        if self._is_editor_focused():
            self.status_bar.items = self._editor_status_items()
        else:
            self.status_bar.items = self._panel_status_items()

    def _is_editor_focused(self) -> bool:
        if self.desktop is None:
            return False
        win = self.desktop.focused_window
        if win is None:
            return False
        return isinstance(getattr(win, "content", None), EditorContent)

    def _refresh_windows_menu(self) -> None:
        """Rebuild the ``Windows`` menu's items from ``desktop.windows``.

        Each visible desktop window gets a row whose handler raises and
        focuses that window through ``Desktop.focus_window`` (which keeps
        z-order in sync). Cycling shortcut Shift+Tab is shown next to the
        first entry as a hint, since per-row hotkeys would conflict with
        editor input.
        """
        if self.desktop is None:
            return
        win_menu = next(
            (m for m in self._all_menus if m.label == "Windows"), None
        )
        if win_menu is None:
            return

        def _title(w) -> str:
            spec = getattr(w, "title", None)
            text = getattr(spec, "text", None) if spec is not None else None
            if text:
                return text
            wid = getattr(w, "id", None)
            return wid or "<window>"

        items: list[MenuItem | MenuSeparator] = []
        for w in list(self.desktop.windows):
            if not getattr(w, "display", True):
                continue
            label = _title(w)
            if w is self.desktop.focused_window:
                label = f"• {label}"
            items.append(
                MenuItem(
                    label=label,
                    handler=(lambda win=w: self._select_window(win)),
                )
            )
        # Minimized windows: list them after a separator with a [■] prefix
        # so they can be restored from the menu (in addition to clicking
        # their icon in the IconTray).
        if self.desktop.minimized_windows:
            if items:
                items.append(MenuSeparator())
            for w in list(self.desktop.minimized_windows):
                items.append(
                    MenuItem(
                        label=f"[■] {_title(w)}",
                        handler=(lambda win=w: self._select_window(win)),
                    )
                )
        if not items:
            items = [MenuItem(label="(no windows)", enabled=False)]
        items.append(MenuSeparator())
        items.append(MenuItem(command_id="view.tile_h"))
        items.append(MenuItem(command_id="view.tile_v"))
        items.append(MenuItem(command_id="view.cascade"))
        win_menu.items = items

    def _select_window(self, win: Window) -> None:
        """Focus ``win`` from a Windows-menu pick.

        If the picked window is currently minimized, restore it first
        (``Desktop.restore_window`` already focuses it). Otherwise just
        focus directly. Updates the post-menu restore target so
        ``_on_menu_active_index_changed`` keeps focus on the chosen window
        instead of bouncing back to the window that was active when the
        menu opened.
        """
        if self.desktop is None:
            return
        try:
            if win in self.desktop.minimized_windows:
                self.desktop.restore_window(win)
            else:
                self.desktop.focus_window(win)
        except Exception:
            return
        self._pre_menu_window = win
        self._pre_menu_focus = None

    def _is_panel_mode(self) -> bool:
        """True for layouts that show the two FM panels (fm + we-mc)."""
        return self.launch_mode in ("fm", "we-mc")

    def _panel_cwd(self) -> Path:
        # --pd wins outright: an editor launch resolves it to the cwd by
        # default, so `__ FILE` shows the tree of the directory the command
        # was run from, not of wherever the file happens to live.
        if self.project_dir is not None:
            return self.project_dir
        if self.initial_path is not None:
            return self.initial_path if self.initial_path.is_dir() else self.initial_path.parent
        # Editor launches constructed without --pd (tests, embedders) still
        # seed the tree at the first file's directory.
        if self.initial_paths:
            return self.initial_paths[0].parent
        return Path.cwd()

    def _mount_initial_windows(self) -> None:
        assert self.desktop is not None
        cwd = self._panel_cwd()

        if self.launch_mode in ("fm", "we-mc"):
            self._add_panel_windows(cwd, visible=True)
            if self.launch_mode == "we-mc":
                self._handover = make_handover(self, self.terminal_mode)
            return

        if self.launch_mode == "editor":
            # `dunders FILE` is the same thing as `__ FILE`: a real editor on
            # the file, not a placeholder. Both land in Project View (the
            # deferred _enter_launch_project_view below) so the file tree is
            # there from the first keystroke.
            self._add_panel_windows(cwd, visible=False)
            self._mount_cascaded_editors()
            return

        if self.launch_mode == "cli":
            agent = make_window(
                _StubContent(
                    "Agent mode — coming soon", title="Agent"
                ),
                title="Agent",
                position=(2, 2),
                size=(60, 18),
                id="agent",
            )
            self.desktop.add_window(agent)
            self._add_panel_windows(cwd, visible=False)
            return

        if self.launch_mode == "we":
            self._add_panel_windows(cwd, visible=False)
            self._mount_cascaded_editors()
            return

        raise ValueError(f"unknown launch_mode: {self.launch_mode!r}")

    def _mount_cascaded_editors(self) -> None:
        assert self.desktop is not None
        # `__ f1 f2` passes initial_paths; `dunders FILE` passes the single
        # initial_path instead. Treat both the same.
        wanted = list(self.initial_paths)
        if not wanted and self.initial_path is not None:
            wanted = [self.initial_path]
        # Filter: directories are skipped; missing files are kept (they open
        # as an empty buffer that saves to that path on Ctrl+S).
        files: list[Path] = []
        for p in wanted:
            if p.is_dir():
                self.notify(f"skipped {p}: not a file", severity="warning")
                continue
            files.append(p)

        self._cascade_ids = []

        if not files:
            # No usable paths -> a single untitled editor window.
            self._editor_seq += 1
            win_id = f"editor-{self._editor_seq}"
            win = self._make_editor_window(
                None,
                position=(0, 0),
                size=(_WE_MIN_W, _WE_MIN_H),
                win_id=win_id,
            )
            self.desktop.add_window(win)
            self._cascade_ids.append(win_id)
        else:
            n = len(files)
            # Add in reverse so the first file is added LAST -> ends up on top
            # of the z-order and focused, sitting at offset (0, 0).
            for i in reversed(range(n)):
                self._editor_seq += 1
                win_id = f"editor-{self._editor_seq}"
                win = self._make_editor_window(
                    files[i],
                    position=(i * _WE_CASCADE_DX, i * _WE_CASCADE_DY),
                    size=(_WE_MIN_W, _WE_MIN_H),
                    win_id=win_id,
                )
                self.desktop.add_window(win)
                self._cascade_ids.append(win_id)

        # Defer geometry to after Textual has done its first layout pass so
        # that usable_size is non-zero.
        self.call_after_refresh(self._apply_cascade_geometry)

    def _apply_cascade_geometry(self) -> None:
        """Resize cascade editor windows to fill the desktop.

        Called via call_after_refresh so Desktop.usable_size is non-zero.
        Scoped to the ids captured in `_cascade_ids` so it never touches a
        later F4-opened editor or a panel.
        """
        assert self.desktop is not None
        W = self.desktop.usable_size.width
        H = self.desktop.usable_size.height
        if W <= 0 or H <= 0:
            return
        n = len(self._cascade_ids)
        if n == 0:
            return
        cw = max(_WE_MIN_W, W - (n - 1) * _WE_CASCADE_DX)
        ch = max(_WE_MIN_H, H - (n - 1) * _WE_CASCADE_DY)
        for wid in self._cascade_ids:
            try:
                win = self.desktop.query_one(f"#{wid}", Window)
            except Exception:
                continue
            win.styles.width = cw
            win.styles.height = ch

    def _add_panel_windows(self, cwd: Path, *, visible: bool) -> None:
        assert self.desktop is not None
        left = make_window(
            FilePanel(cwd=cwd, registry=self._vfs_registry),
            title=str(cwd), position=(0, 0), size=(40, 12),
            decorations=Decorations(close_box=True, copy_box=True),
            id="panel-left",
        )
        right = make_window(
            FilePanel(cwd=cwd, registry=self._vfs_registry),
            title=str(cwd), position=(40, 0), size=(40, 12),
            decorations=Decorations(close_box=True, copy_box=True),
            id="panel-right",
        )
        # Closing a panel (close box or Left/Right > Hide) hides it instead of
        # destroying it — panels are looked up by id elsewhere and must persist.
        left.hide_on_close = True
        right.hide_on_close = True
        self.desktop.add_window(left)
        self.desktop.add_window(right)
        if not visible:
            self.desktop.hide_window(left)
            self.desktop.hide_window(right)

    def _apply_default_layout(self) -> None:
        assert self.desktop is not None and self.manager is not None
        if not self._is_panel_mode():
            return
        if self._project_tree_panel_id is not None:
            self._relayout_project_view()
            return
        self._tile_panels()

    def _tile_panels(self) -> None:
        """Tile the two PanelWindows side by side, filling the Desktop area.

        Launch-mode-agnostic (``_apply_default_layout`` gates on fm mode; the
        panel-reveal path in ``_focus_panel`` calls this directly so panels
        come back at half-screen in editor/cli modes too).
        """
        assert self.desktop is not None
        # The Desktop already accounts for MenuBar + CommandLine + StatusBar
        # via its margin CSS, so 100% of its height/width is what the panels
        # should occupy.
        W, H = self.desktop.usable_size
        if W <= 0 or H <= 0:
            return
        half = max(3, W // 2)
        # If the default console window is mounted (and not maximized),
        # panels occupy the TOP portion and the console takes the BOTTOM.
        console_h = 0
        cwin = self._console_default_window
        if cwin is not None and not cwin.maximized and cwin in self.desktop.windows:
            console_h = max(3, H // 2)
        panels_h = max(3, H - console_h)
        for i, win_id in enumerate(("panel-left", "panel-right")):
            try:
                w = self.desktop.query_one(f"#{win_id}", Window)
            except Exception:
                continue
            # A maximized panel fills the whole desktop; the Desktop's own
            # resize handler keeps it filled. Re-tiling it to a half here would
            # fight that (and the winner depends on event ordering), so skip it.
            if w.maximized:
                continue
            x = 0 if i == 0 else half
            width = half if i == 0 else (W - half)
            w.styles.offset = Offset(x, 0)
            w.styles.width = max(3, width)
            w.styles.height = panels_h
        # Refit any console windows so they don't run past the desktop edge.
        for cw in self.desktop.windows:
            if cw.id and cw.id.startswith("win-console-") and not cw.maximized:
                self._fit_console_window(cw)

    def _layout_project_view(self, tree_win: Window, editor_win: Window) -> None:
        """Dock `tree_win` as a 1/4-width tree on its own side, `editor_win` 3/4.

        The tree keeps the side its id implies: ``panel-right`` docks right (with
        the editor on the left), every other id docks left. Both windows fill the
        full usable height.
        """
        assert self.desktop is not None
        W, H = self.desktop.usable_size
        if W <= 0 or H <= 0:
            return
        tree_w = max(8, W // 4)
        editor_w = max(3, W - tree_w)
        if tree_win.id == "panel-right":
            editor_x, tree_x = 0, W - tree_w
        else:
            tree_x, editor_x = 0, tree_w
        for win, x, width in (
            (tree_win, tree_x, tree_w),
            (editor_win, editor_x, editor_w),
        ):
            win.maximized = False
            win.styles.offset = Offset(x, 0)
            win.styles.width = width
            win.styles.height = H

    def _refresh_panels(self, *, focus_new: VfsPath | None = None) -> None:
        """Load directory contents into both panels (left and right).

        Each panel keeps the cursor on whatever entry it was on: a plain
        re-scan (e.g. after closing a viewer/editor) must not jump the cursor
        to the top. This matters most for slow providers (SFTP) whose async
        re-scan resets the cursor to 0 before the listing returns, so we pass
        the focused locator through as ``focus_loc`` to land back on it.

        ``focus_new``: a freshly-created locator (e.g. a mkdir target). Any panel
        whose cwd is its parent lands the cursor on it instead of on its previous
        entry, so a new folder is selected the moment it appears.
        """
        from dunders.fm.file_panel import FilePanel  # local: avoid circular at import-time
        for panel_id in ("panel-left", "panel-right"):
            try:
                win = self.desktop.query_one(f"#{panel_id}", Window)
            except Exception:
                continue
            content = win.content
            if isinstance(content, FilePanel):
                if focus_new is not None and content.cwd_loc == focus_new.parent:
                    focus_loc = focus_new
                else:
                    focus_loc = (
                        content.entries[content.cursor].loc
                        if 0 <= content.cursor < len(content.entries)
                        else None
                    )
                content.refresh_listing(focus_loc=focus_loc)
                content.refresh()

    def _set_panel_sort(self, panel_id: str, order: SortOrder) -> None:
        if self.desktop is None:
            return
        try:
            win = self.desktop.query_one(f"#{panel_id}", Window)
        except Exception:
            return
        panel = win.content
        if not isinstance(panel, FilePanel):
            return
        # Re-invoking the same sort from the menu flips direction; selecting a
        # different sort jumps to that order's natural direction. Mirrors the
        # double-click-on-header gesture so both UI paths feel symmetrical.
        if panel.sort_order == order:
            panel.set_sort_order(order, descending=not panel.sort_descending)
        else:
            panel.set_sort_order(order)
        panel.refresh()

    def _set_panel_view_mode(self, panel_id: str, mode: PanelViewMode) -> None:
        if self.desktop is None:
            return
        try:
            win = self.desktop.query_one(f"#{panel_id}", Window)
        except Exception:
            return
        panel = win.content
        if not isinstance(panel, FilePanel):
            return
        panel.view_mode = mode
        panel._ensure_cursor_visible()
        panel.refresh()

    def _focus_panel(self, panel_id: str) -> None:
        from dunders.fm.file_panel import FilePanel
        try:
            win = self.desktop.query_one(f"#{panel_id}", Window)
        except Exception:
            return
        if not isinstance(win.content, FilePanel):
            return
        # Revealing the panel OPPOSITE the project tree leaves Project View —
        # the user asked for the two-panel split back. Focusing the tree itself
        # is ordinary navigation inside Project View and keeps it.
        if (
            self._project_tree_panel_id is not None
            and panel_id != self._project_tree_panel_id
        ):
            self._restore_tree_view_mode()
            self._project_tree_panel_id = None
        # In editor/cli launch modes the panels are mounted hidden (and a panel
        # may also be minimized). Reveal ONLY the requested panel, give it a
        # sane half-screen geometry, and raise+focus it. ``show_window`` removes
        # it from hidden/minimized, re-adds it to the visible stack, mounts it,
        # and raises+focuses it (so it sits on top of the editor window).
        if win not in self.desktop.windows:
            self.desktop.show_window(win)
            self._tile_panels()
        self.desktop.focus_window(win)
        self.set_focus(win.content)
        self._last_focused_panel_window = win
        # If this was invoked from a menu pick, keep the post-menu focus
        # restoration on this panel — otherwise ``_on_menu_active_index_changed``
        # raises the previously-active window (the editor) back on top, hiding
        # the panel. Both menu-open paths recapture these on the next open, so
        # setting them here is safe even outside a menu. Mirrors _select_window.
        self._pre_menu_window = win
        self._pre_menu_focus = None

    def _toggle_panel(self, panel_id: str) -> None:
        """Toggle a file panel's visibility (Alt+F1 left / Alt+F2 right).

        Panels are looked up by id throughout the app, so a hidden panel is
        kept (not destroyed) and simply re-shown. Mirrors the close box,
        which hides the panel too.
        """
        if self.desktop is None:
            return
        # Toggling a panel is the Project View exit path.
        self._restore_tree_view_mode()
        self._project_tree_panel_id = None
        try:
            win = self.desktop.query_one(f"#{panel_id}", Window)
        except Exception:
            return
        if win in self.desktop.windows:
            self.desktop.hide_window(win)
        else:
            self._focus_panel(panel_id)

    def _focus_command_line(self) -> None:
        """Move Textual widget focus to the CommandLine input.

        desktop.focused_window is left unchanged (still pointing at the
        active panel window) so CommandDispatcher hotkey routing keeps
        working when the user types F-keys while the cmdline is focused.

        We use both Widget.focus() and App.set_focus() to cover both the
        Textual-internal focus state and the screen-level focus chain.
        The input is accessed via the stored ``_input`` attribute rather than
        query_one so focus lands correctly even before the widget is fully
        included in the query index.
        """
        if self.command_line is None:
            return
        inp = self.command_line._input
        if inp is None or not inp.is_mounted:
            return
        self.set_focus(inp)
        inp.focus()
        # Place the cursor at the end of the current value (no selection)
        # and force a cursor-blink "on" tick so it's visible immediately
        # rather than waiting for the first blink cycle.
        try:
            inp.cursor_position = len(inp.value)
        except Exception:
            pass
        try:
            inp._cursor_visible = True  # private reactive in Textual.Input
        except Exception:
            pass

    def _active_panel(self):
        """Return the currently focused FilePanel, or None.

        Resolution order:
          1. Walk up from ``self.focused`` — works for direct keypresses.
          2. ``desktop.focused_window.content`` — survives menu activation
             (the menu bar steals widget focus, but the desktop's tracked
             window is unaffected since dropdowns aren't windows).
          3. ``_pre_menu_window.content`` — set when the menu was opened,
             so commands invoked via menu items still target the panel
             the user was on before pressing F1.
          4. ``panel-left`` as a last-resort fallback.
        """
        node = self.focused
        while node is not None:
            if isinstance(node, FilePanel):
                return node
            node = getattr(node, "parent", None)
        if self.desktop is not None:
            win = self.desktop.focused_window
            if win is not None and isinstance(win.content, FilePanel):
                return win.content
        if self._pre_menu_window is not None and isinstance(
            self._pre_menu_window.content, FilePanel
        ):
            return self._pre_menu_window.content
        try:
            win = self.desktop.query_one("#panel-left", Window)
            if isinstance(win.content, FilePanel):
                return win.content
        except Exception:
            pass
        return None

    def _opposite_panel(self, active):
        """Given an active FilePanel, return the other panel (if any)."""
        for panel_id in ("panel-left", "panel-right"):
            try:
                win = self.desktop.query_one(f"#{panel_id}", Window)
            except Exception:
                continue
            if isinstance(win.content, FilePanel) and win.content is not active:
                return win.content
        return None

    def _panels_visible(self) -> bool:
        """True if either file panel is currently on the visible window stack.

        Hidden panels (editor/cli launch modes, close-box, Alt+F1/F2 toggle)
        live in ``desktop.hidden_windows``; a visible panel is in
        ``desktop.windows``. Drives whether cmdline up/down navigates the
        panel (panels visible) or command history (console-only).
        """
        if self.desktop is None:
            return False
        visible_ids = {w.id for w in self.desktop.windows}
        return "panel-left" in visible_ids or "panel-right" in visible_ids

    def _cmdline_panel_nav(self, direction: int) -> bool:
        """Divert a cmdline boundary up/down to the active file panel.

        Returns True when the key was consumed (panel cursor moved); False
        lets the CommandLine fall back to command-history navigation. Moves
        focus onto the panel so Enter/F-keys act on it natively — the
        existing Far-style letter routing bounces focus back to the cmdline
        on the next typed character.
        """
        if not self._panels_visible():
            return False
        panel = self._active_panel()
        if panel is None:
            return False
        win = panel.parent
        while win is not None and not isinstance(win, Window):
            win = getattr(win, "parent", None)
        if win is None or win.id not in ("panel-left", "panel-right"):
            return False
        self._focus_panel(win.id)
        panel.move_cursor(direction)
        return True

    def _close_modal(self, dialog) -> None:
        """Close the ModalWindow enclosing `dialog`. Restores panel focus.

        Walks specifically up to a ModalWindow (not just any Window) so a
        bubble-up from an inner Input or any DOM weirdness can never end
        up calling remove_window() on a panel.
        """
        win_node = dialog.parent
        while win_node is not None and not isinstance(win_node, ModalWindow):
            win_node = getattr(win_node, "parent", None)
        if win_node is not None and self.desktop is not None:
            self.desktop.remove_window(win_node)
        if self._is_panel_mode():
            target = self._pre_modal_panel_id or "panel-left"
            # Don't clear _pre_modal_panel_id here: a single action may chain
            # modals (Confirm -> Progress) and the chained close still needs
            # to know where to send focus. Each action_* re-snaps the id at
            # the start of its run, so stale values are always overwritten.
            self._focus_panel(target)

    def _refocus_content_window(self, content) -> None:
        """Raise + focus the window hosting ``content`` (a maximized viewer).

        ``_close_modal`` routes focus back to a file panel, which is wrong when
        the modal was launched from a maximized viewer (e.g. the CSV filter):
        call this afterwards to put focus back on the viewer instead."""
        win = getattr(content, "parent", None)
        while win is not None and not isinstance(win, Window):
            win = getattr(win, "parent", None)
        if win is None or self.desktop is None:
            return
        self.desktop.focus_window(win)
        widget = getattr(content, "widget", content)
        self.set_focus(widget)
        # Keep the post-menu restore on this window, not the panel _close_modal
        # raised — mirrors _focus_panel.
        self._pre_menu_window = win
        self._pre_menu_focus = None

    def _has_active_modal(self) -> bool:
        """True if any ModalWindow is currently mounted on the Desktop.

        Used to gate panel-switching and F-key actions: while a modal is
        up (Confirm / Input / Progress), Tab / Alt+L / Alt+R and the
        F-key bindings must NOT trigger so focus stays on the dialog and
        Esc / clicks reliably reach it.
        """
        if self.desktop is None:
            return False
        return any(
            isinstance(w, ModalWindow)
            for w in (self.desktop.windows + self.desktop.hidden_windows)
        )

    def _remember_active_panel_id(self) -> None:
        """Snap the active panel's id so _close_modal can route focus back."""
        panel = self._active_panel()
        if panel is None or not panel.is_mounted:
            return
        win = panel.parent
        while win is not None and not isinstance(win, Window):
            win = getattr(win, "parent", None)
        if win is not None and win.id in ("panel-left", "panel-right"):
            self._pre_modal_panel_id = win.id

    # --- placeholder action handlers --------------------------------------

    def action_mkdir(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        # F7 is VFS-routed: any provider whose scheme supports "write" (local,
        # sftp, ftp, zip append, …) can create a directory. Only read-only
        # schemes (7z browse, db) are refused. Previously this was hardwired to
        # scheme=="file", so mkdir on sftp silently bailed before the dialog.
        try:
            provider = self._vfs_registry.resolve(panel.cwd_loc)
        except KeyError:
            self._warn_archive_unsupported()
            return
        if "write" not in getattr(provider, "capabilities", frozenset()):
            self._warn_archive_unsupported()
            return
        self._remember_active_panel_id()
        dialog = NewFileDialog(
            prompt=f"Create directory in {panel._cwd_display()}:",
            context=MkdirRequest(parent_loc=panel.cwd_loc),
            submit_label="Make",
            title="Mkdir",
        )
        show_modal(self.desktop, dialog, title="Mkdir", size=(60, 7))
        self.call_after_refresh(dialog.focus_input)

    def action_pack(self) -> None:
        """Create a new zip/7z from the selection (Command → Create archive…)."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        if panel.cwd_loc.scheme != "file":
            self._warn_archive_unsupported()  # packing from inside an archive: later
            return
        targets = panel.effective_targets()
        if not targets:
            return
        self._remember_active_panel_id()
        default = f"{targets[0].name}.zip" if len(targets) == 1 else "archive.zip"
        dialog = PackDialog(
            prompt=f"Create archive in {panel.cwd}:",
            initial=default,
            context=PackRequest(targets=targets, base=panel.cwd),
        )
        show_modal(self.desktop, dialog, title="Create archive", size=(64, 15))
        self.call_after_refresh(dialog.focus_input)

    def _open_dunder(self, scheme: str) -> None:
        """"_" menu: prompt for a spec, then open that provider in the active
        panel (create/open an archive, initialise a connection, …)."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        # Google Drive, first time (no accounts yet): go STRAIGHT to the sign-in
        # form (Account label + Client ID + Client secret) — that's where the
        # keys go. With accounts present, fall through to the label prompt so you
        # can pick which one to open (a new label there still triggers sign-in).
        if scheme == "gdrive":
            from dunders.fm.providers.gdrive.config import load_accounts
            if not load_accounts():
                self._remember_active_panel_id()
                self.run_worker(self._gdrive_signin_flow(open_after=True),
                                group="gdrive-auth", exclusive=True)
                return
        provider = self._vfs_registry.for_scheme(scheme)
        label = getattr(provider, "display_name", scheme)
        # A provider may guide the prompt: `open_placeholder` is a greyed hint
        # shown in the empty field; `default_open_spec` pre-fills a value the
        # user can accept or edit. Both may be a plain str or a callable.
        placeholder = self._provider_hint(provider, "open_placeholder")
        initial = self._provider_hint(provider, "default_open_spec")
        self._remember_active_panel_id()
        dialog = NewFileDialog(
            prompt=f"Open {label} — name or address:",
            context=OpenDunderRequest(scheme=scheme),
            submit_label="Open",
            title=label,
            initial=initial,
            placeholder=placeholder,
            # Archive providers take an optional password for a new archive
            # (blank = none); it also unlocks an existing encrypted one.
            password_field=bool(getattr(provider, "supports_password", False)),
        )
        # Wider than the default modal so a provider's hint (e.g. Docker's
        # ssh:// URL form) fits in the input placeholder without truncation.
        width = max(60, len(placeholder) + 8) if placeholder else 60
        height = 9 if getattr(provider, "supports_password", False) else 7
        show_modal(self.desktop, dialog, title=label, size=(width, height))
        self.call_after_refresh(dialog.focus_input)

    def _open_tree_dunder(self) -> None:
        """"_"/palette: open the .json/.yaml file under the cursor as an
        editable tree (the JSON/YAML tree dunder)."""
        if self._has_active_modal() or self.desktop is None:
            return
        panel = self._active_panel()
        if panel is None or not (0 <= panel.cursor < len(panel.entries)):
            return
        entry = panel.entries[panel.cursor]
        if entry.is_dir or not self._is_local_entry(entry):
            self.notify("Tree: select a local .json/.yaml/.yml file", severity="warning")
            return
        path = entry.path
        if path.suffix.lower() not in (".json", ".yaml", ".yml"):
            self.notify("Tree opens .json/.yaml/.yml files", severity="warning")
            return
        self._remember_active_panel_id()
        self._editor_seq += 1
        try:
            content = JsonYamlTreeContent(str(path))
        except Exception as exc:  # noqa: BLE001 — surface parse/IO errors as a toast
            self.notify(f"Tree: cannot open {path.name}: {exc}", severity="error")
            return
        self._mount_maximized_content(
            content, title=f"Tree: {path.name}", win_id=f"tree-{self._editor_seq}"
        )

    @staticmethod
    def _provider_hint(provider: object, attr: str) -> str:
        """Read an optional provider hint (e.g. ``open_placeholder``); accept a
        plain str or a callable, and tolerate its absence / failure."""
        hint = getattr(provider, attr, "")
        try:
            hint = hint() if callable(hint) else hint
        except Exception:
            return ""
        return hint if isinstance(hint, str) else ""

    def _do_open_dunder(self, scheme: str, spec: str, *, password: str | None = None) -> None:
        panel = self._active_panel()
        if panel is None:
            return
        provider = self._vfs_registry.for_scheme(scheme)
        resolver = getattr(provider, "resolve_target", None)
        if resolver is None:
            return
        # Google Drive: one entry point. If the typed account isn't configured
        # yet, run the sign-in flow (prefilled with that label) and open the
        # panel once it succeeds — no separate "sign in" menu item.
        if scheme == "gdrive":
            from dunders.fm.providers.gdrive.config import load_accounts
            label = spec.strip() or "default"
            if label not in load_accounts():
                self.run_worker(
                    self._gdrive_signin_flow(prefill_label=label, open_after=True),
                    group="gdrive-auth", exclusive=True)
                return
        # Provider needs a secret (e.g. FTP user without an inline password) and
        # none supplied yet → prompt for it, then re-enter with the password.
        needs = getattr(provider, "needs_password", None)
        if password is None and callable(needs) and needs(spec):
            self._prompt_dunder_password(scheme, spec)
            return
        base = panel.cwd_loc
        # Slow (network) providers connect inside resolve_target — run it on a
        # worker so opening never freezes the UI. Fast providers (zip/7z create)
        # resolve locally and instantly, so stay synchronous.
        if "slow" not in getattr(provider, "capabilities", frozenset()):
            self._apply_open_result(panel, spec, self._resolve_safe(resolver, spec, base, password))
            return
        self.notify(f"Connecting to {scheme}…", severity="information", timeout=3)

        def _work() -> None:
            result = self._resolve_safe(resolver, spec, base, password)
            try:
                self.call_from_thread(self._apply_open_result, panel, spec, result)
            except Exception:
                pass  # app went away

        self.run_worker(_work, thread=True, exclusive=False, group="dunder-connect")

    def _selected_db_table_locs(self, panel) -> list:
        """Locs of the panel's effective targets (the multi-selection, or the
        cursor entry when nothing is selected) that are real DB tables, in panel
        order. Empty when none apply (caller falls back to normal F-key logic)."""
        selected = set(panel.effective_target_locs())
        return [e.loc for e in panel.entries
                if e.loc in selected
                and e.loc.scheme == "db" and e.extra.get("db.kind") == "table"]

    def _open_db_table_query(self, locs, *, mode: str) -> None:
        """F3/F4 on table name(s): open the SQL console prefilled with a query.

        ``mode='select'`` prefills ``SELECT * FROM <table>`` (View); ``mode='ddl'``
        prefills each table's ``CREATE TABLE`` + indexes (Edit). With several
        tables selected the per-table statements are concatenated (in panel
        order) into one console. Prefill only — the user runs it with Ctrl+R."""
        provider = self._vfs_registry.for_scheme("db")
        blocks: list[str] = []
        for loc in locs:
            conn = provider.conn_for(loc.root)
            table = loc.parts[0]
            try:
                blocks.append(conn.create_table_ddl(table) if mode == "ddl"
                              else conn.select_all_sql(table))
            except Exception as exc:  # noqa: BLE001 — reflection/DDL errors -> toast, no crash
                self.notify(f"SQL console: {exc}", severity="warning")
                return
        if blocks:
            self._open_db_console(initial_sql="\n\n".join(blocks))

    def _open_db_console(self, *, open_history: bool = False, initial_sql: str = "") -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        panel = self._active_panel()
        if panel is None or panel.cwd_loc.scheme != "db":
            self.notify("SQL console: focus a database panel first", severity="warning")
            return
        from dunders.fm.db_console import DbConsoleContent
        provider = self._vfs_registry.for_scheme("db")
        conn = provider.conn_for(panel.cwd_loc.root)
        self._editor_seq += 1
        content = DbConsoleContent(conn, title_db=panel.cwd_loc.root, initial_sql=initial_sql)
        self._mount_maximized_content(content, title="SQL console",
                                      win_id=f"db-console-{self._editor_seq}")
        if open_history:
            # Database → SQL history: open the console, then pop its picker on top
            # (deferred so the console is mounted first).
            self.call_after_refresh(content._open_history)

    def _run_provider_action(self, action, targets=None) -> None:
        """Run a ProviderAction on the active panel's selection, off the UI thread."""
        if getattr(action, "id", None) == "db.sql":
            self._open_db_console()
            return
        if getattr(action, "id", None) == "db.history":
            self._open_db_console(open_history=True)
            return
        if getattr(action, "id", None) == "docker.pull":
            self._prompt_docker_pull()
            return
        if getattr(action, "id", None) == "docker.run":
            self._prompt_docker_run()
            return
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None:
            return
        if targets is None:
            locs = set(panel.effective_target_locs())
            targets = [e.loc for e in panel.entries
                       if e.loc in locs and action.applies_to(e)]
        if not targets:
            return
        if getattr(action, "id", None) in _DESTRUCTIVE:
            self._confirm_provider_action(action, targets)
            return
        self._do_provider_action(action, targets)

    def _confirm_provider_action(self, action, targets: list) -> None:
        """Show a ConfirmDialog before running a destructive provider action."""
        if self.desktop is None:
            return
        prompt = f"{action.label} {len(targets)} item(s)?"
        dialog = ConfirmDialog(
            prompt=prompt,
            context=ProviderActionConfirm(action=action, targets=tuple(targets)),
        )
        show_modal(self.desktop, dialog, title=action.label, size=(56, 9))
        self.call_after_refresh(dialog.focus)

    def _do_provider_action(self, action, targets: list) -> None:
        """Execute a provider action off the UI thread (post-confirm path)."""
        panel = self._active_panel()
        if panel is None:
            return
        self.notify(f"{action.label}…", severity="information", timeout=2)

        focus = targets[0]  # keep the cursor on the acted container after re-scan

        def _work() -> None:
            result = action.run(targets)
            try:
                self.call_from_thread(self._after_provider_action, panel, result, focus)
            except Exception:
                pass  # app went away

        self.run_worker(_work, thread=True, exclusive=False, group="provider-action")

    def _after_provider_action(self, panel, result, focus_loc=None) -> None:
        errors = getattr(result, "errors", None)
        if errors:
            self.notify(str(errors[0]), severity="error")
        # Restore the cursor onto the acted container (the slow/async re-scan
        # otherwise resets it to the top). A removed container won't match and
        # the cursor simply clamps.
        panel.refresh_listing(focus_loc=focus_loc)

    @staticmethod
    def _resolve_safe(resolver, spec, base, password):
        """Run resolve_target, capturing (target, error) so the result can cross
        a worker-thread boundary."""
        try:
            return (resolver(spec.strip(), base=base, password=password), None)
        except Exception as exc:
            return (None, exc)

    def _apply_open_result(self, panel, spec, result) -> None:
        target, error = result
        if error is not None:
            # Operational failure (bad host, refused, auth, timeout): show the
            # provider's specific reason.
            self.notify(str(error) or f"Cannot open {spec!r}", severity="error")
            return
        if target is None:
            self.notify(f"Cannot open {spec!r}", severity="warning")
            return
        panel._change_cwd_loc(target)

    def _prompt_dunder_password(self, scheme: str, spec: str) -> None:
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Password:",
            context=DunderPasswordRequest(scheme=scheme, spec=spec),
            password=True,
        )
        show_modal(self.desktop, dialog, title="Password", size=(50, 5))
        self.call_after_refresh(dialog.focus_input)

    def _prompt_docker_pull(self) -> None:
        if self.desktop is None:
            return
        panel = self._active_panel()
        if panel is None:
            return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Image to pull (e.g. nginx:1.27):",
            context=DockerPullRequest(endpoint=panel.cwd_loc.root),
        )
        show_modal(self.desktop, dialog, title="Docker pull", size=(60, 5))
        self.call_after_refresh(dialog.focus_input)

    def _prompt_docker_run(self) -> None:
        if self.desktop is None:
            return
        panel = self._active_panel()
        if panel is None:
            return
        # Determine the image name from the cursor entry (an image: token).
        image = ""
        if 0 <= panel.cursor < len(panel.entries):
            image = panel.entries[panel.cursor].name
        self._remember_active_panel_id()
        dialog = DockerRunDialog(
            image,
            context=DockerRunRequest(endpoint=panel.cwd_loc.root),
        )
        show_modal(self.desktop, dialog, title="Docker run", size=(70, 14))
        self.call_after_refresh(dialog.focus_input)

    def _scheme_is_slow(self, scheme: str) -> bool:
        try:
            provider = self._vfs_registry.for_scheme(scheme)
        except KeyError:
            return False
        return "slow" in getattr(provider, "capabilities", frozenset())

    def _provider_for_entry(self, entry):
        """Return the VFS provider for *entry*'s scheme, or None if not registered."""
        try:
            return self._vfs_registry.for_scheme(entry.loc.scheme)
        except KeyError:
            return None

    def _open_preview(self, provider, entry) -> None:
        """Kick off a worker that calls provider.preview() then opens a viewer."""
        loc = entry.loc

        def _work() -> None:
            try:
                result = provider.preview(loc, entry)
            except Exception as exc:
                result = exc
            try:
                self.call_from_thread(self._show_preview, result)
            except Exception:
                pass  # app went away

        self.run_worker(_work, thread=True, exclusive=False, group="docker-preview")

    def _show_preview(self, result) -> None:
        """UI-thread callback: open a viewer window for a preview result."""
        if isinstance(result, Exception):
            self.notify(str(result) or "preview failed", severity="error")
            return
        if result is None:
            # Intentional no-op: a docker FS-file whose provider.preview() returns None
            # shows nothing on F3 by design; do not fall through to _open_member_view.
            return
        self._remember_active_panel_id()
        self._editor_seq += 1
        content = ViewerContent(initial_text=result.text, file_path=None)
        self._mount_maximized_content(
            content,
            title=result.title,
            win_id=f"preview-{self._editor_seq}",
        )

    def _scheme_accepts_empty_open(self, scheme: str) -> bool:
        """Whether opening this provider with an empty spec is meaningful
        (e.g. Docker → the container index). Defaults to False."""
        try:
            provider = self._vfs_registry.for_scheme(scheme)
        except KeyError:
            return False
        return bool(getattr(provider, "accepts_empty_open", False))

    def action_add_bookmark(self, *, loc: "VfsPath | None" = None,
                            remember_override: "bool | None" = None) -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        if loc is None:
            panel = self._active_panel()
            if panel is None:
                return
            loc = panel.cwd_loc
        self._remember_active_panel_id()
        ask_password, default_remember = self._remember_flags(loc)
        # An inline choice from the Bookmarks picker overrides the computed
        # default (the user explicitly ticked/unticked it there).
        if remember_override is not None and ask_password:
            default_remember = remember_override
        dialog = AddBookmarkDialog(
            default_label=self._bookmark_label(loc),
            ask_password=ask_password,
            default_remember=default_remember,
            context=AddBookmarkRequest(loc=loc),
        )
        # Taller when the "remember password" row is present, else it (and the
        # buttons) overflow the window and get clipped off the bottom.
        show_modal(self.desktop, dialog, title="Add bookmark",
                   size=(62, 11 if ask_password else 9))
        self.call_after_refresh(dialog._label_input.focus)

    def _remember_flags(self, loc: "VfsPath") -> tuple[bool, bool]:
        """``(can_remember, default_remember)`` for ``loc``: whether a 'remember
        password' choice is meaningful (slow/network scheme), and whether to
        pre-check it (the live connection actually has a password — the user
        just authenticated, so saving it is the expected default and avoids the
        silent 'no password supplied' on reopen)."""
        can_remember = self._scheme_is_slow(loc.scheme)
        if not can_remember:
            return False, False
        provider = self._vfs_registry.for_scheme(loc.scheme)
        getpw = getattr(provider, "connection_password", None)
        return True, bool(callable(getpw) and getpw(loc.root))

    @staticmethod
    def _bookmark_label(loc: "VfsPath") -> str:
        """Friendly default bookmark label. A db:// locator's name is the whole
        SQLAlchemy URL — noisy, and it invites users to edit the password into
        it; use the trailing segment (the database name) instead."""
        if loc.scheme == "db":
            return loc.root.rstrip("/").rsplit("/", 1)[-1] or loc.root
        return loc.name

    def _refresh_bookmarks_menu(self) -> None:
        # Re-register bookmark commands (labels/ids change as bookmarks change),
        # then rebuild the menu so the "_" section reflects the new list.
        self.command_registry.register_many(self._bookmark_commands())
        if self._all_menus:
            self._build_menus()

    def action_new(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        self._remember_active_panel_id()
        cwd = panel.cwd
        dialog = NewFileDialog(
            prompt=f"New file in {cwd}:",
            context=NewFileRequest(parent=cwd),
        )
        show_modal(self.desktop, dialog, title="New", size=(60, 7))
        self.call_after_refresh(dialog.focus_input)

    def on_add_bookmark_dialog_submitted(self, event: AddBookmarkDialog.Submitted) -> None:
        ctx = event.dialog.context
        self._close_modal(event.dialog)
        if not isinstance(ctx, AddBookmarkRequest):
            return
        label = (event.label or "").strip()
        if not label:
            return
        password = None
        if event.remember:
            provider = self._vfs_registry.for_scheme(ctx.loc.scheme)
            getpw = getattr(provider, "connection_password", None)
            if callable(getpw):
                password = getpw(ctx.loc.root)
        add_bookmark(label, ctx.loc.as_uri(), password)
        self._refresh_bookmarks_menu()

    def on_add_bookmark_dialog_cancelled(self, event: AddBookmarkDialog.Cancelled) -> None:
        self._close_modal(event.dialog)

    def on_docker_run_dialog_submitted(self, event: DockerRunDialog.Submitted) -> None:
        ctx = event.context
        self._close_modal(event.dialog)
        if not isinstance(ctx, DockerRunRequest):
            return
        try:
            provider = self._vfs_registry.for_scheme("docker")
        except KeyError:
            return
        spec = event.spec
        panel = self._active_panel()

        def _work() -> None:
            result = provider.run_image(spec, ctx.endpoint)
            try:
                self.call_from_thread(
                    self._after_provider_action, panel, result, None
                )
            except Exception:
                pass  # app went away

        self.run_worker(_work, thread=True, exclusive=False, group="docker-run")

    def on_docker_run_dialog_cancelled(self, event: DockerRunDialog.Cancelled) -> None:
        self._close_modal(event.dialog)

    def action_open_bookmarks(self) -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        self._remember_active_panel_id()
        # Offer "remember password" inline when the active location is a
        # password-capable connection (e.g. a db:// panel), so the choice is
        # visible right here rather than only in the Add-bookmark dialog.
        panel = self._active_panel()
        can_remember = default_remember = False
        if panel is not None:
            can_remember, default_remember = self._remember_flags(panel.cwd_loc)
        dialog = BookmarksDialog(
            list_bookmarks(),
            can_remember=can_remember,
            default_remember=default_remember,
        )
        show_modal(self.desktop, dialog, title="Bookmarks", size=(86, 24))
        self.call_after_refresh(dialog._table.focus)

    def action_ai_settings(self) -> None:
        """Open the LLM settings wizard (from the "_" menu)."""
        if self._has_active_modal() or self.desktop is None:
            return
        from dunders.fm.ai_config_dialog import AiConfigDialog

        self._remember_active_panel_id()
        dialog = AiConfigDialog(self.ai)
        show_modal(self.desktop, dialog, title="AI / LLM settings", size=(74, 26))
        self.call_after_refresh(dialog.focus_first_input)

    async def _gdrive_signin_flow(self, *, prefill_label: str = "default",
                                  open_after: bool = False) -> None:
        from dunders.forms.schema import FieldSpec, FormSpec

        spec = FormSpec(
            title="Google Drive sign-in",
            description=(
                "Paste your Google OAuth 'Desktop app' client (create it once at "
                "console.cloud.google.com). Then copy the consent URL and open it "
                "in a browser signed into Google."
            ),
            fields=(
                FieldSpec(key="label", type="str", label="Account label",
                          default=prefill_label, required=True),
                FieldSpec(key="client_id", type="str", label="Client ID",
                          required=True),
                FieldSpec(key="client_secret", type="str", label="Client secret",
                          required=True),
            ),
        )
        result = await self.forms.ask(spec)
        if not result:
            return
        label = result["label"].strip() or "default"
        cid = result["client_id"].strip()
        secret = result["client_secret"].strip()
        if not cid or not secret:
            self.notify("Client id and secret are required.", severity="warning")
            return
        self.run_worker(
            lambda: self._run_gdrive_consent(label, cid, secret,
                                             open_after=open_after),
            thread=True, group="gdrive-auth",
        )

    def _show_consent_dialog(self, url: str, cancel_event) -> None:
        """Show the OAuth consent URL for the user to open in their own browser
        (no auto-open). Stays up until sign-in completes or is cancelled."""
        if self.desktop is None:
            return
        from dunders.config.user_config import config_dir
        from dunders.fm.dialogs import GDriveConsentDialog

        url_file = None
        try:
            p = config_dir() / "gdrive_consent_url.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(url + "\n")
            url_file = str(p)
        except OSError:
            pass
        dialog = GDriveConsentDialog(url, cancel_event=cancel_event,
                                     url_file=url_file)
        self._gdrive_consent_dialog = dialog
        show_modal(self.desktop, dialog, title="Google Drive sign-in", size=(90, 15))

    def _close_consent_dialog(self) -> None:
        dialog = getattr(self, "_gdrive_consent_dialog", None)
        if dialog is not None:
            self._gdrive_consent_dialog = None
            try:
                self._close_modal(dialog)
            except Exception:
                pass

    def on_gdrive_consent_dialog_cancelled(self, event) -> None:
        # The dialog already set cancel_event; just take the modal down.
        self._close_consent_dialog()

    def _run_gdrive_consent(self, label: str, cid: str, secret: str, *,
                            open_after: bool = False) -> None:
        import threading

        from dunders.fm.providers.gdrive.api import UrllibTransport
        from dunders.fm.providers.gdrive.auth import run_loopback_consent
        from dunders.fm.providers.gdrive.config import save_account

        cancel = threading.Event()

        def _on_url(url: str) -> None:
            self.call_from_thread(self._show_consent_dialog, url, cancel)

        try:
            # No auto-open: just show the URL. The loopback catches the redirect
            # from whatever signed-in browser the user completes it in.
            tokens = run_loopback_consent(
                UrllibTransport(), cid, secret,
                open_browser=False, on_url=_on_url, cancel_event=cancel,
            )
        except Exception as exc:  # noqa: BLE001 - surface any failure as a toast
            self.call_from_thread(self._close_consent_dialog)
            if not cancel.is_set():
                self.call_from_thread(
                    self.notify, f"Google Drive sign-in failed: {exc}",
                    severity="error")
            return
        self.call_from_thread(self._close_consent_dialog)
        if not tokens.refresh_token:
            self.call_from_thread(
                self.notify,
                "No refresh token returned — revoke access at "
                "myaccount.google.com/permissions and retry.",
                severity="warning")
            return
        save_account(label, client_id=cid, client_secret=secret,
                     refresh_token=tokens.refresh_token)
        if open_after:
            self.call_from_thread(
                self.notify, f"Google Drive account '{label}' signed in.")
            self.call_from_thread(self._do_open_dunder, "gdrive", label)
        else:
            self.call_from_thread(
                self.notify, f"Google Drive account '{label}' signed in — open "
                "it from the '_' menu.")

    def action_edit_associations(self) -> None:
        """Seed (if needed) and open the file-associations TOML for editing."""
        if self._has_active_modal() or self.desktop is None:
            return
        path = associations_loader.seed_associations()
        self._open_editor_window(path, read_only=False)

    def action_show_command_history(self) -> None:
        """Alt+H: mc-style popup of past command-line entries (newest first)."""
        if self._has_active_modal() or self.desktop is None:
            return
        hist = self.command_history
        entries = list(reversed(hist.entries())) if hist is not None else []
        if not entries:
            self.notify("No command history yet.", severity="information",
                        title="Command history")
            return
        from dunders.fm.cmd_history_dialog import CommandHistoryDialog

        dialog = CommandHistoryDialog(
            entries,
            on_pick=self._recall_command,
            on_cancel=self._cancel_command_history,
        )
        w = min(90, max(36, max(len(e) for e in entries) + 6))
        h = min(len(entries) + 4, 22)
        self._remember_active_panel_id()
        show_modal(self.desktop, dialog, title="Command history", size=(w, h))
        self.call_after_refresh(dialog.focus_list)

    def on_command_line_history_requested(
        self, event: CommandLine.HistoryRequested
    ) -> None:
        event.stop()
        self.action_show_command_history()

    def _recall_command(self, cmd: str) -> None:
        if self.command_line is not None:
            self.command_line.set_text(cmd)
        self._focus_command_line_after_close()

    def _cancel_command_history(self) -> None:
        """Esc / Close in the history popup: leave the command line as it was
        but put the caret back into it, like recalling an entry does."""
        self._focus_command_line_after_close()

    def _focus_command_line_after_close(self) -> None:
        """Focus the command line once the history popup has finished closing.

        The popup dismisses itself by posting ``Window.Closed``, and
        ``Desktop.remove_window`` then focuses the new topmost window — a file
        panel — which undoes a focus set on the same tick. The two are queued
        independently, so a single ``call_after_refresh`` wins or loses by
        timing; nesting one more refresh puts this strictly after the close.
        """
        self.call_after_refresh(
            lambda: self.call_after_refresh(self._focus_command_line)
        )

    def on_bookmarks_dialog_open(self, event: BookmarksDialog.Open) -> None:
        self._close_modal(event.dialog)
        items = list_bookmarks()
        if 0 <= event.index < len(items):
            self._open_bookmark(items[event.index])

    def on_bookmarks_dialog_remove(self, event: BookmarksDialog.Remove) -> None:
        remove_bookmark(event.index)
        self._refresh_bookmarks_menu()
        # Keep the picker open and refresh its table in place so the user can
        # delete several bookmarks in a row.
        event.dialog.refresh_rows(list_bookmarks())

    def on_bookmarks_dialog_add_current(self, event: BookmarksDialog.AddCurrent) -> None:
        # Resolve the panel that was active when the picker opened BEFORE closing
        # the modal — afterwards _active_panel() can fall back to panel-left,
        # losing a db:// scheme (so the "remember password" checkbox would be
        # wrongly omitted and the wrong location bookmarked).
        loc = None
        pid = self._pre_modal_panel_id
        if pid and self.desktop is not None:
            try:
                win = self.desktop.query_one(f"#{pid}", Window)
            except Exception:
                win = None
            if win is not None and isinstance(win.content, FilePanel):
                loc = win.content.cwd_loc
        self._close_modal(event.dialog)
        # Carry the picker's "remember password" choice into the Add dialog so
        # the inline checkbox actually governs the saved password.
        self.action_add_bookmark(loc=loc, remember_override=event.remember)

    def on_bookmarks_dialog_cancelled(self, event: BookmarksDialog.Cancelled) -> None:
        self._close_modal(event.dialog)

    def _open_bookmark(self, bm: dict) -> None:
        panel = self._active_panel()
        if panel is None:
            return
        try:
            loc = VfsPath.parse(bm["uri"])
        except Exception:
            self.notify(f"Bad bookmark: {bm.get('label')!r}", severity="warning")
            return
        # Google Drive: the root IS the account label and the folder lives in
        # loc.parts. Reopen by navigating straight to the loc (restores the exact
        # folder) — going through _do_open_dunder would corrupt the label with a
        # trailing "/" and drop the folder path. Unknown account -> sign in.
        if loc.scheme == "gdrive":
            from dunders.fm.providers.gdrive.config import load_accounts
            if loc.root in load_accounts():
                panel._change_cwd_loc(loc)
            else:
                self._remember_active_panel_id()
                self.run_worker(
                    self._gdrive_signin_flow(prefill_label=loc.root, open_after=True),
                    group="gdrive-auth", exclusive=True)
            return
        if self._scheme_is_slow(loc.scheme):
            # A provider whose root is itself a full URL (db://<sqlalchemy-url>)
            # reopens with that URL verbatim — appending a path "/" would corrupt
            # it (e.g. the database name "mydb" becomes "mydb/"). Host/path
            # providers (sftp/ftp) keep their in-source path suffix.
            if "://" in loc.root:
                spec = loc.root
            else:
                spec = loc.root + ("/" + "/".join(loc.parts) if loc.parts else "/")
            self._do_open_dunder(loc.scheme, spec, password=bm.get("password"))
        else:
            panel._change_cwd_loc(loc)

    def _bookmark_commands(self) -> "list[WindowCommand]":
        out = [WindowCommand(id="bookmark.add.menu", label="Add current location…",
                             handler=self.action_add_bookmark)]
        for i, b in enumerate(list_bookmarks()):
            out.append(WindowCommand(
                id=f"bookmark.open.{i}",
                label=b["label"],
                handler=(lambda idx=i: self._open_bookmark_by_index(idx)),
            ))
        return out

    def _open_bookmark_by_index(self, index: int) -> None:
        items = list_bookmarks()
        if 0 <= index < len(items):
            self._open_bookmark(items[index])

    # --- Form dialog -------------------------------------------------------

    def _active_editor_selection(self) -> str:
        """Selected text in the focused editor, or "" if none."""
        win = self.desktop.focused_window if self.desktop else None
        content = getattr(win, "content", None)
        editor = getattr(content, "_editor", None)
        buf = getattr(editor, "buffer", None)
        if buf is None:
            return ""
        try:
            return buf.get_selected_text() or ""
        except Exception:
            return ""

    def _open_form(
        self,
        spec,
        *,
        schema_path=None,
        selected_text: str = "",
        on_result=None,
    ) -> None:
        if self.desktop is None:
            if on_result is not None:
                on_result(None)
            return
        self._remember_active_panel_id()
        ctx = FormRequest(schema_path=schema_path, on_result=on_result)
        dialog = FormDialog(spec, selected_text=selected_text, context=ctx)
        show_modal(
            self.desktop, dialog, title=spec.title or "Form", size=(76, 22)
        )
        self.call_after_refresh(dialog.focus_first)

    def _open_form_from_file(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            spec = parse_schema(data)
        except (OSError, ValueError, SchemaError) as exc:
            self.notify(f"Invalid form schema: {exc}", severity="error")
            return
        self._open_form(
            spec,
            schema_path=path,
            selected_text=self._active_editor_selection(),
        )

    def _open_form_source(self, path: Path) -> None:
        """File ▸ Form editor — open the schema JSON in the text editor to author
        it; seed an example first when the path does not yet exist."""
        if not path.exists():
            self._seed_example_form(path)
            return
        self._open_editor_window(path, read_only=False, bypass_form=True)

    def _seed_example_form(self, path: Path) -> None:
        if not looks_form(path.name):
            stem = path.name
            if stem.lower().endswith(".json"):
                stem = stem[: -len(".json")]
            path = path.parent / f"{stem}.form.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(EXAMPLE_FORM_JSON, encoding="utf-8")
        except OSError as exc:
            self.notify(f"Could not create {path.name}: {exc}", severity="error")
            return
        self.notify(f"Created example {path.name}")
        self._open_editor_window(path, read_only=False, bypass_form=True)

    def _write_form_result(self, schema_path: Path, result: dict) -> None:
        name = schema_path.name
        suffix = ".form.json"
        base = name[: -len(suffix)] if name.lower().endswith(suffix) else schema_path.stem
        out = schema_path.with_name(base + ".result.json")
        try:
            tmp = out.with_name(out.name + ".tmp")
            tmp.write_text(
                json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, out)
            self.notify(f"Saved {out.name}")
        except (OSError, ValueError) as exc:
            self.notify(f"Could not save result: {exc}", severity="error")

    def on_form_dialog_submitted(self, event: "FormDialog.Submitted") -> None:
        dialog = event.dialog
        ctx = getattr(dialog, "context", None)
        result = event.result
        self._close_modal(dialog)
        cb = getattr(ctx, "on_result", None)
        if cb is not None:
            cb(result)
            return
        path = getattr(ctx, "schema_path", None)
        if path is not None:
            self._write_form_result(path, result)

    def on_form_dialog_cancelled(self, event: "FormDialog.Cancelled") -> None:
        dialog = event.dialog
        ctx = getattr(dialog, "context", None)
        self._close_modal(dialog)
        cb = getattr(ctx, "on_result", None)
        if cb is not None:
            cb(None)

    # --- Form editor -------------------------------------------------------

    def action_form_open(self) -> None:
        """File ▸ Form editor… — hybrid: use a .form.json under the cursor,
        else prompt for a schema path."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        # If the cursor sits on a .form.json, open it directly.
        if 0 <= panel.cursor < len(panel.entries):
            entry = panel.entries[panel.cursor]
            path = getattr(entry, "path", None)
            if path is not None and looks_form(path.name):
                self._open_form_source(path)
                return
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Schema path (.form.json):",
            initial=str(panel.cwd) + "/",
            context=FormSchemaPromptRequest(),
        )
        show_modal(self.desktop, dialog, title="Form editor", size=(60, 5))
        self.call_after_refresh(dialog.focus_input)

    # --- PDF → Markdown ------------------------------------------------------

    def action_pdf_to_markdown(self) -> None:
        """File ▸ Convert PDF to Markdown… — the local .pdf under the cursor
        becomes ``<stem>.md`` + ``<stem>_images/`` (tables and images kept).
        Prompts for the destination, prefilled next to the PDF."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        entry = (panel.entries[panel.cursor]
                 if 0 <= panel.cursor < len(panel.entries) else None)
        if (entry is None or entry.is_dir or entry.loc.scheme != "file"
                or not entry.name.lower().endswith(".pdf")):
            self.notify("Put the cursor on a local .pdf file", severity="warning")
            return
        if not PDFPLUMBER_AVAILABLE:
            self.notify("PDF conversion needs the office extra: "
                        "pip install 'dunders[office]'", severity="warning")
            return
        src = entry.loc.to_local()
        self._remember_active_panel_id()
        dialog = InputDialog(
            "Write Markdown to (images go to <name>_images/):",
            initial=str(src.with_suffix(".md")),
            context=PdfToMarkdownRequest(src=src),
        )
        show_modal(self.desktop, dialog, title="PDF to Markdown", size=(72, 7))
        self.call_after_refresh(dialog.focus_input)

    def _pdf_to_markdown_target(self, src: Path, value: str) -> None:
        """Resolve the typed destination; confirm before overwriting."""
        raw = (value or "").strip()
        if not raw:
            return
        dest = Path(raw).expanduser()
        if not dest.is_absolute():
            dest = src.parent / dest
        if dest.suffix.lower() != ".md":
            dest = dest.with_name(dest.name + ".md")
        problem = check_destination(src, dest)
        if problem:
            self.notify(f"Cannot write {dest.name}: {problem}", severity="warning")
            return
        assets = dest.parent / assets_dir_name(dest.name)
        if dest.exists() or assets.exists():
            what = dest.name if dest.exists() else f"{assets.name}/"
            if dest.exists() and assets.exists():
                what = f"{dest.name} and {assets.name}/"
            self._remember_active_panel_id()
            dialog = ConfirmDialog(
                prompt=f"Overwrite {what}?",
                context=PdfToMarkdownConfirm(src=src, dest=dest),
            )
            show_modal(self.desktop, dialog, title="PDF to Markdown", size=(60, 9))
            self.call_after_refresh(dialog.focus)
            return
        self._run_pdf_to_markdown(src, dest)

    def _run_pdf_to_markdown(self, src: Path, dest: Path) -> None:
        """Convert in a child process behind a Converting… modal (Cancel kills
        it and leaves the destination untouched)."""
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        progress = ProgressDialog(title=f"Converting {src.name}", total=0)
        show_modal(self.desktop, progress, title="PDF to Markdown", size=(64, 9))
        self.call_after_refresh(progress.focus)

        def _tick() -> None:
            self.call_from_thread(progress.set_progress, 0, 0)

        def _worker() -> None:
            stats = error = None
            try:
                stats = convert_pdf_subprocess(
                    src, dest, cancel_event=progress.cancel_event, on_tick=_tick)
            except ConvertError as exc:
                error = exc
            except OSError as exc:  # moving the result into place failed
                error = exc
            self.call_from_thread(self._finish_pdf_to_markdown,
                                  progress, src, dest, stats, error)

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _finish_pdf_to_markdown(self, progress, src, dest, stats, error) -> None:
        self._close_modal(progress)
        if stats is None:
            # A cancel is silent; anything else is reported. (A success is
            # reported even if Cancel came too late: the files did change.)
            if not isinstance(error, ConvertCancelled):
                self.notify(f"Cannot convert {src.name}: {error}", severity="error")
            return
        msg = (f"{dest.name}: {stats.pages} page(s), {stats.tables} table(s), "
               f"{stats.images} image(s)")
        if stats.images_failed:
            msg += f", {stats.images_failed} image(s) could not be rendered"
        if stats.pages_failed:
            msg += f", {stats.pages_failed} page(s) skipped"
        self.notify(msg)
        self._refresh_panels(focus_new=VfsPath.local(dest))

    # --- Find file ---------------------------------------------------------

    def action_select_group(self) -> None:
        self._prompt_select_group(select=True)

    def action_unselect_group(self) -> None:
        self._prompt_select_group(select=False)

    def _prompt_select_group(self, *, select: bool) -> None:
        """mc's Gray+/Gray-: ask for a mask, then (un)select matching entries
        in the active panel (see ``FilePanel.select_by_mask``)."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        self._remember_active_panel_id()
        title = "Select group" if select else "Unselect group"
        dialog = InputDialog(
            "Mask (*.py;*.txt, dir/ for folders, -mask = except):",
            initial=self._select_group_mask,
            context=SelectGroupRequest(panel=panel, select=select),
        )
        show_modal(self.desktop, dialog, title=title, size=(60, 5))
        self.call_after_refresh(dialog.focus_input)

    def action_invert_selection(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is not None:
            panel.invert_selection()

    def action_find_file(self) -> None:
        """Open the Far-style Find file dialog. Search starts when user
        submits; results land in a non-modal SearchResultsContent window
        spawned by ``_start_search``.
        """
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        self._remember_active_panel_id()
        dialog = FindFileDialog(start_dir=panel.cwd, **self._find_dialog_prefs())
        show_modal(self.desktop, dialog, title="Find file", size=(72, 18))
        self.call_after_refresh(dialog.focus_input)

    def _find_dialog_prefs(self) -> dict:
        """Dialog kwargs seeded from the previous search, or {} on first use.

        FindOptions carries every field the dialog shows, so the last
        submitted value is the whole memory — no separate prefs record.
        Masks round-trip through a join on a separator parse_masks
        splits on; the exclude field uses ``;`` to match the default it
        is seeded with.
        """
        prev = self._last_find_options
        if prev is None:
            return {}
        return {
            "initial_mask": " ".join(prev.masks),
            "initial_exclude": ";".join(prev.exclude_masks),
            "initial_contains": prev.contains,
            "case_sensitive_mask": prev.case_sensitive_mask,
            "case_sensitive_text": prev.case_sensitive_text,
            "whole_words": prev.whole_words,
            "search_for_folders": prev.search_for_folders,
            "follow_symlinks": prev.follow_symlinks,
        }

    def on_find_file_dialog_submitted(
        self, event: FindFileDialog.Submitted
    ) -> None:
        dialog = event.dialog
        start_dir = dialog.start_dir
        self._last_find_options = event.options
        self._close_modal(dialog)
        self._start_search(event.options, start_dir)

    def on_find_file_dialog_cancelled(
        self, event: FindFileDialog.Cancelled
    ) -> None:
        self._close_modal(event.dialog)

    def _start_search(self, options: FindOptions, start_dir: Path) -> None:
        if self.desktop is None:
            return
        content = SearchResultsContent(options=options, start_dir=start_dir)
        dw, dh = self.desktop.usable_size.width, self.desktop.usable_size.height
        win = make_window(
            content,
            title=f"Find file: {' '.join(options.masks)}",
            position=(0, 0),
            size=(max(40, dw), max(10, dh)),
            decorations=Decorations(close_box=True, zoom_box=True, minimize_box=True, resize_grip=True),
            id="find_results",
        )
        win._saved_rect = (Offset(2, 1), Size(max(1, dw - 4), max(1, dh - 2)))
        win.maximized = True
        self.desktop.add_window(win)
        self._claim_post_menu_focus(win)
        self.call_after_refresh(content.focus)

        def _worker() -> None:
            def _on_progress(cur_dir: Path, files: int, folders: int) -> None:
                self.call_from_thread(content.update_status, cur_dir, files, folders)

            def _on_match(path: Path) -> None:
                self.call_from_thread(content.add_match, path)

            result = find_walk(
                start_dir,
                options,
                on_progress=_on_progress,
                on_match=_on_match,
                cancel_event=content.cancel_event,
            )
            self.call_from_thread(content.finish, result)

        self.run_worker(_worker, thread=True, exclusive=False, group="findfile")

    # --- Search-results window plumbing ------------------------------------

    def on_search_results_content_go_to_requested(
        self, event: SearchResultsContent.GoToRequested
    ) -> None:
        target = event.path
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        is_file = self._result_is_file(target)
        if is_file is None:
            return
        parent = target.parent if is_file else target
        try:
            panel._change_cwd(parent)
        except OSError:
            return
        # _change_cwd left cursor at the parent row; move it onto the file.
        for i, entry in enumerate(panel.entries):
            if entry.path == target:
                panel.cursor = i
                break
        panel.refresh()
        self._close_results_window(event.content)

    def _result_is_file(self, path: Path) -> bool | None:
        """``path.is_file()`` for a Find result; None (and a notice) if unstattable.

        On Python <= 3.13 ``is_file()`` raises PermissionError rather than
        returning False, and an error escaping a message handler ends the app.
        """
        try:
            return path.is_file()
        except OSError as exc:
            self.notify(f"Cannot access {path}: {exc.strerror or exc}", severity="error")
            return None

    def on_search_results_content_view_requested(
        self, event: SearchResultsContent.ViewRequested
    ) -> None:
        if self._result_is_file(event.path):
            self._open_editor_window(event.path, read_only=True)

    def on_search_results_content_edit_requested(
        self, event: SearchResultsContent.EditRequested
    ) -> None:
        if self._result_is_file(event.path):
            self._open_editor_window(event.path, read_only=False)

    def on_search_results_content_stop_requested(
        self, event: SearchResultsContent.StopRequested
    ) -> None:
        if self.desktop is None:
            return
        confirm = ConfirmDialog(
            prompt="Operation has been interrupted.\nDo you really want to cancel it?",
            context=CancelSearchRequest(content=event.content),
        )
        show_modal(self.desktop, confirm, title="Interrupt", size=(50, 6))

    def on_search_results_content_close_requested(
        self, event: SearchResultsContent.CloseRequested
    ) -> None:
        # If the search is still running, signal cancellation so the worker
        # exits promptly instead of holding the thread until natural EOF.
        if event.content.search_running:
            event.content.cancel_event.set()
        self._close_results_window(event.content)

    def on_search_results_content_new_search_requested(
        self, event: SearchResultsContent.NewSearchRequested
    ) -> None:
        # Cancel any in-flight worker, close the window, re-open the dialog.
        if event.content.search_running:
            event.content.cancel_event.set()
        self._close_results_window(event.content)
        self.action_find_file()

    def _close_results_window(self, content: SearchResultsContent) -> None:
        if self.desktop is None:
            return
        # Walk up to the enclosing Window — content is mounted inside one.
        node = content
        while node is not None:
            parent = getattr(node, "parent", None)
            if isinstance(parent, Window):
                try:
                    self.desktop.remove_window(parent)
                except Exception:
                    pass
                return
            node = parent

    def action_save_as(self, editor: EditorContent | None = None) -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        if editor is None:
            win = self.desktop.focused_window
            if win is None or not isinstance(win.content, EditorContent):
                return
            editor = win.content
        self._remember_active_panel_id()
        current = editor._editor.buffer.file_path
        if current:
            initial = current
        else:
            panel = self._active_panel()
            base = panel.cwd if panel is not None else Path.cwd()
            initial = str(base) + "/"
        dialog = NewFileDialog(
            prompt="Save as:",
            context=SaveAsRequest(editor=editor),
            submit_label="Save",
            title="Save As",
            initial=initial,
        )
        show_modal(self.desktop, dialog, title="Save As", size=(72, 7))
        self.call_after_refresh(dialog.focus_input)

    def action_save_and_quit(self, editor: EditorContent | None = None) -> None:
        """Ctrl+G: save the focused editor, then leave — no confirmation.

        Deliberately skips the F10 ConfirmDialog: this is the `$EDITOR`
        integration path (Claude Code's `ctrl+x ctrl+e` writes a temp buffer,
        runs the editor, and reads the file back once the process exits), so
        one keystroke has to both persist and quit. Only the focused editor is
        saved; edits in other windows are dropped.
        """
        if self._has_active_modal() or self.desktop is None:
            return
        if editor is None:
            win = self.desktop.focused_window
            if win is None or not isinstance(win.content, EditorContent):
                return
            editor = win.content
        try:
            editor._save()
        except Exception as exc:  # pragma: no cover - defensive
            self.notify(f"Save failed: {exc}", severity="error")
            return
        if editor.is_dirty:
            # _save() clears is_dirty only on success and no-ops on a buffer
            # with no path, so a still-dirty buffer means nothing was written.
            # Quitting here would silently discard the text.
            self.notify(
                "Not saved — use File ▸ Save As… first", severity="warning"
            )
            return
        self.exit()

    def on_editor_widget_save_quit_requested(self, message) -> None:
        """`ctrl+x ctrl+e` in the buffer does what Ctrl+G does.

        Same chord Claude Code uses to open the editor, and the one to reach
        for when Ctrl+G is remapped — which it is on plenty of machines.
        """
        editor = None
        for node in message.editor.ancestors_with_self:
            if isinstance(node, EditorContent):
                editor = node
                break
        self.action_save_and_quit(editor)

    def action_set_language(self, editor: "EditorContent") -> None:
        if self.desktop is None:
            return
        if self._has_active_modal():
            return
        self._remember_active_panel_id()
        show_language_picker(self.desktop, editor)

    def on_language_picker_content_picked(self, message) -> None:
        win = self._modal_window_for(message.picker)
        if win is not None and self.desktop is not None:
            self.desktop.remove_window(win)
        if message.picker.editor is not None:
            message.picker.editor._editor.set_language(message.language)
            message.picker.editor._editor.focus()
        message.stop()

    def on_language_picker_content_dismissed(self, message) -> None:
        win = self._modal_window_for(message.picker)
        if win is not None and self.desktop is not None:
            self.desktop.remove_window(win)
        message.stop()

    def on_new_file_dialog_submitted(
        self, event: NewFileDialog.Submitted
    ) -> None:
        ctx = event.dialog.context
        # Read the optional password field before the dialog is torn down.
        password = getattr(event.dialog, "password", None)
        self._close_modal(event.dialog)
        if isinstance(ctx, MkdirRequest):
            name = event.value.strip()
            if not name:
                return
            # VFS-routed: LocalProvider.mkdir wraps mkdir_at; sftp/ftp/zip
            # providers create the directory over their own protocol. One path
            # serves every writable scheme.
            try:
                provider = self._vfs_registry.resolve(ctx.parent_loc)
            except KeyError:
                self._warn_archive_unsupported()
                return
            result = provider.mkdir(ctx.parent_loc, name)
            self._report_op_result("mkdir", result)
            # Land the cursor on the just-created folder (any panel showing the
            # parent dir), so a fresh mkdir is immediately actionable — matters
            # most on slow remotes (gdrive/sftp) where you can't eyeball-scroll.
            new_loc = ctx.parent_loc.child(name) if not result.errors else None
            self._refresh_panels(focus_new=new_loc)
            return
        if isinstance(ctx, OpenDunderRequest):
            spec = event.value.strip()
            # Empty spec is meaningful for providers that expose a "default
            # landing" (Docker → the container index); for host-based ones
            # (FTP/SFTP) it stays a no-op. Providers opt in via
            # ``accepts_empty_open``.
            if spec or self._scheme_accepts_empty_open(ctx.scheme):
                self._do_open_dunder(ctx.scheme, spec, password=password)
            return
        if isinstance(ctx, NewFileRequest):
            name = event.value.strip()
            if not name:
                return
            target = ctx.parent / name
            try:
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch()
            except OSError:
                return
            if target.is_dir():
                return
            self._refresh_panels()
            self._open_editor_window(target, read_only=False)
            return
        if isinstance(ctx, SaveAsRequest):
            raw = event.value.strip()
            if raw:
                target = Path(raw).expanduser()
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    ctx.editor.save_to(str(target))
                except OSError:
                    pass
                else:
                    self._refresh_panels()
            # _close_modal raised the file panel; bring the editor back.
            self._focus_editor_content(ctx.editor)
            return

    def on_pack_dialog_submitted(self, event: PackDialog.Submitted) -> None:
        ctx = event.dialog.context
        # Read every field before the dialog is torn down.
        d = event.dialog
        fmt, level, exclude, password = d.fmt, d.level, d.exclude_masks, d.password
        self._close_modal(d)
        if not isinstance(ctx, PackRequest):
            return
        name = event.value.strip()
        if not name:
            return
        name = archive_name_for(name, fmt)
        self._run_pack(ctx.targets, ctx.base / name, ctx.base,
                       password=password, fmt=fmt, level=level, exclude=exclude)

    def on_pack_dialog_cancelled(self, event: PackDialog.Cancelled) -> None:
        self._close_modal(event.dialog)

    def on_new_file_dialog_cancelled(
        self, event: NewFileDialog.Cancelled
    ) -> None:
        ctx = event.dialog.context
        self._close_modal(event.dialog)
        if isinstance(ctx, SaveAsRequest):
            self._focus_editor_content(ctx.editor)

    def _focus_editor_content(self, editor: EditorContent) -> None:
        """Raise the window hosting `editor` and focus its inner widget.

        ``_close_modal`` unconditionally returns focus to a file panel —
        for editor-scoped modals (Save As) we need to undo that and put
        the keyboard back on the editor instead.
        """
        if self.desktop is None:
            return
        win = self._enclosing_window(editor)
        if win is None or win not in self.desktop.windows:
            return
        try:
            self.desktop.focus_window(win)
        except Exception:
            pass
        inner = getattr(editor, "_editor", None)
        try:
            self.set_focus(inner if inner is not None else editor)
        except Exception:
            pass

    def action_copy(self) -> None:
        if self._has_active_modal():
            return
        self._open_copy_move_dialog("copy")

    def action_move(self) -> None:
        if self._has_active_modal():
            return
        self._open_copy_move_dialog("move")

    def _open_copy_move_dialog(self, op: Literal["copy", "move"]) -> None:
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        # Source may be a non-local panel (e.g. inside a zip) — copy then
        # extracts via the cross-provider transfer engine. VfsPath targets.
        targets = panel.effective_target_locs()
        if not targets:
            return
        opposite = self._opposite_panel(panel)
        if opposite is None:
            return
        dest_loc = opposite.cwd_loc
        into_archive = dest_loc.scheme != "file"
        if into_archive and "write" not in self._vfs_registry.resolve(dest_loc).capabilities:
            self._warn_archive_unsupported()  # destination provider is read-only
            return
        self._remember_active_panel_id()
        dest = opposite.cwd
        verb = "Copy" if op == "copy" else "Move"
        if dest_loc.scheme == "db" and len(targets) == 1:
            # Copying a file INTO a database: the destination is editable and
            # names the TARGET TABLE. Prefill the connection locator with a
            # table segment (the source's stem, or the current table when the
            # panel is already inside one); the user edits the part after "!/"
            # to choose/rename the table. _DbWriter derives the table from the
            # destination basename, so the typed name flows through as a rename.
            stem = _table_stem(targets[0].name)
            base_table = dest_loc.parts[0] if dest_loc.parts else stem
            initial = VfsPath(scheme="db", root=dest_loc.root, parts=(base_table,)).as_uri()
            prompt = f"{verb} '{targets[0].name}' into table (edit after !/):"
        elif into_archive and getattr(
            self._vfs_registry.resolve(dest_loc), "remote_fs", False
        ):
            # A real remote filesystem (sftp/ftp): full editable destination path,
            # so a single file can be renamed on the way in (unlike an archive).
            if len(targets) == 1:
                initial = dest_loc.child(targets[0].name).as_uri()
                prompt = f"{verb} '{targets[0].name}' to:"
            else:
                initial = dest_loc.as_uri()
                prompt = f"{verb} {len(targets)} item(s) to:"
        elif into_archive:
            # Destination is a browsed archive dir; the path isn't user-editable
            # (append at the current sub-path). Show the locator for clarity.
            initial = dest_loc.as_uri()
            n = len(targets)
            prompt = f"{verb} {n} item(s) into archive:"
        elif len(targets) == 1:
            initial = str(dest / targets[0].name)
            prompt = f"{verb} '{targets[0].name}' to:"
        else:
            initial = str(dest) + "/"
            prompt = f"{verb} {len(targets)} item(s) to:"
        dialog = CopyMoveDialog(
            prompt=prompt,
            initial=initial,
            ok_label=verb,
            title=verb,
            context=CopyMoveRequest(
                op=op, targets=targets, dest=dest, base=panel.cwd, dest_loc=dest_loc
            ),
            # A local destination may be retyped as `zip:<name>` (new archive);
            # the password row appears only while the value has that prefix.
            password_field=not into_archive,
        )
        show_modal(self.desktop, dialog, title=verb,
                   size=(72, 15 if into_archive else 17))
        self.call_after_refresh(dialog.focus_input)

    def action_edit(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        if not (0 <= panel.cursor < len(panel.entries)):
            return
        # F4 on selected DB table(s) -> SQL console with each table's CREATE
        # TABLE + indexes (multi-selection supported). Checked before the
        # cursor/is_dir logic since a table is a directory.
        table_locs = self._selected_db_table_locs(panel)
        if table_locs:
            self._open_db_table_query(table_locs, mode="ddl")
            return
        entry = panel.entries[panel.cursor]
        if entry.is_dir:
            return  # F4 on a dir is a no-op
        if not self._is_local_entry(entry):
            self._open_member_edit(entry)  # edit in place via the provider
            return
        self._dispatch_association(entry, "edit")

    @staticmethod
    def _is_local_entry(entry) -> bool:
        """True if `entry` is a real local-filesystem file/dir.

        Inside a non-local source (e.g. a browsed zip) entry.path would raise,
        and view/edit/mkdir there are not wired yet — read-only browse only.
        """
        return entry.loc.scheme == "file"

    def _warn_archive_unsupported(self) -> None:
        self.notify(
            "Not available inside archives yet (read-only browse)",
            severity="warning",
        )

    def action_view(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        if not (0 <= panel.cursor < len(panel.entries)):
            return
        entry = panel.entries[panel.cursor]
        if entry.loc.scheme == "db" and entry.extra.get("db.kind") == "table":
            # F3 on a table -> SQL console prefilled with SELECT * FROM <table>.
            self._open_db_table_query([entry.loc], mode="select")
            return
        prov = self._provider_for_entry(entry)
        if prov is not None and isinstance(prov, ProviderPreview):
            self._open_preview(prov, entry)
            return
        if entry.is_dir:
            self._open_folder_stats(entry.loc)  # F3 on a dir -> statistics modal
            return
        if not self._is_local_entry(entry):
            self._open_member_view(entry)  # read through the VFS provider
            return
        match = self._dunder_for_local_file(entry.path)
        if match is not None:
            self._do_open_dunder(*match)  # navigate the panel into the dunder (e.g. a SQLite DB)
            return
        self._dispatch_association(entry, "view")

    def _open_folder_stats(self, loc: VfsPath) -> None:
        """F3 on a directory: open a modal and total its statistics on a worker
        thread so the Cancel button stays responsive (crucial on sftp, where the
        walk is many round trips). Works for every scheme via provider.scan."""
        if self.desktop is None:
            return
        self._remember_active_panel_id()  # so focus returns here on Cancel/Close
        dialog = FolderStatsDialog(name=loc.name or str(loc))
        show_modal(self.desktop, dialog, title="Folder statistics", size=(64, 13))
        self.call_after_refresh(dialog.focus)
        registry = self._vfs_registry

        def _worker() -> None:
            def _on_progress(stats) -> None:
                self.call_from_thread(dialog.set_stats, stats, False)

            stats = scan_folder_stats(
                registry, loc,
                cancel_event=dialog.cancel_event,
                on_progress=_on_progress,
            )
            self.call_from_thread(dialog.set_stats, stats, True)

        self.run_worker(_worker, thread=True, exclusive=False, group="folderstats")

    def on_folder_stats_dialog_dismissed(
        self, event: "FolderStatsDialog.Dismissed"
    ) -> None:
        """Close the folder-statistics modal via _close_modal so panel focus is
        restored to where F3 was pressed (a raw Window.Closed would strand it)."""
        self._close_modal(event.dialog)

    def action_toggle_hidden(self) -> None:
        """Alt+H / View menu: show or hide dot-files in the active panel."""
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None:
            return
        panel.toggle_show_hidden()
        panel.refresh()

    # Threshold above which F3 switches to the chunked hex viewer instead of
    # slurping the file into a TextBuffer. 4 MiB is a pragmatic cut-off:
    # below it Textual renders text views without noticeable lag; above it
    # both load time and memory pressure get bad fast.
    _HEX_VIEW_SIZE_THRESHOLD = 4 * 1024 * 1024
    # UTF-8/ASCII CSVs open via a lazy mmap source that indexes incrementally
    # (instant open at any size, only visible rows parsed). The cap only bounds
    # the newline-offset array's memory (~8 bytes per line), and that array is
    # built lazily (only as far as the user scrolls), so a multi-GB CSV opens
    # as a table rather than falling into the hex viewer. 64-bit mmap handles
    # files far past 2 GiB, so the cap is generous (16 GiB) — only truly huge
    # files fall through to hex.
    _CSV_MMAP_SIZE_THRESHOLD = 16 * 1024 * 1024 * 1024
    # UTF-16 (Excel) CSVs can't use the byte-level mmap newline scan, so they
    # decode wholly into memory under a smaller cap; beyond it, fall back to hex.
    _CSV_VIEW_SIZE_THRESHOLD = 32 * 1024 * 1024
    # A CSV member of an archive / FTP / SFTP has no local path to mmap, so a
    # large one is streamed to a temp file first (then opened lazily). The
    # stream is disk-bound (not held in memory), so the cap matches the local
    # mmap cap rather than being a tighter "remote" limit.
    _CSV_REMOTE_SIZE_THRESHOLD = _CSV_MMAP_SIZE_THRESHOLD

    @staticmethod
    def _looks_binary(path: Path) -> bool:
        """Sniff the first 8 KiB for NULs as a cheap binary heuristic."""
        try:
            with open(path, "rb") as fh:
                sample = fh.read(8192)
        except OSError:
            return False
        return b"\x00" in sample

    @staticmethod
    def _looks_csv(name: object) -> bool:
        """True for delimited-text extensions (.csv/.tsv). Cheap name-only check;
        the size/binary guards still decide whether it's small enough to parse."""
        return str(name).lower().endswith((".csv", ".tsv"))

    @staticmethod
    def _looks_image(path: Path) -> bool:
        """Sniff the first 16 bytes for a known image magic signature."""
        try:
            with open(path, "rb") as fh:
                head = fh.read(16)
        except OSError:
            return False
        return sniff_image(head)

    def _dunder_for_local_file(self, path: Path) -> tuple[str, str] | None:
        """A registered provider that claims to open ``path`` for viewing, as
        ``(scheme, open_spec)`` — else None. Magic byte-prefixes take precedence
        over filename extensions; schemes are scanned in sorted order so the
        choice is deterministic. A provider participates only if it declares
        ``spec_from_path`` plus at least one of ``view_magic`` / ``view_extensions``.
        """
        providers = [self._vfs_registry.for_scheme(s)
                     for s in sorted(self._vfs_registry.schemes())]
        eligible = [p for p in providers if hasattr(p, "spec_from_path")
                    and (getattr(p, "view_magic", ()) or getattr(p, "view_extensions", ()))]
        if not eligible:
            return None
        max_magic = max((len(m) for p in eligible for m in getattr(p, "view_magic", ())),
                        default=0)
        head = b""
        if max_magic:
            try:
                with open(path, "rb") as fh:
                    head = fh.read(max_magic)
            except OSError:
                head = b""
        for p in eligible:  # magic first
            for sig in getattr(p, "view_magic", ()):
                if sig and head.startswith(sig):
                    return (p.scheme, p.spec_from_path(str(path)))
        name = path.name.lower()
        for p in eligible:  # then extension
            for ext in getattr(p, "view_extensions", ()):
                if ext and name.endswith(ext):
                    return (p.scheme, p.spec_from_path(str(path)))
        return None

    def _should_use_hex_viewer(self, path: Path) -> bool:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size > self._HEX_VIEW_SIZE_THRESHOLD:
            return True
        return self._looks_binary(path)

    def _make_csv_viewer(self, path: Path) -> "CsvViewerContent | None":
        """Cheapest CSV viewer for ``path``, or None if it's too big to tabulate.

        UTF-8/ASCII → lazy mmap source (instant open at any size up to the mmap
        cap). UTF-16 (Excel) → decoded into memory under a smaller cap. Huge
        files return None so the caller falls back to the hex viewer."""
        try:
            size = path.stat().st_size
        except OSError:
            return None
        if size == 0:
            return CsvViewerContent("", display_name=path.name)
        try:
            with open(path, "rb") as fh:
                head = fh.read(4096)
        except OSError:
            return None
        if not looks_utf16(head):
            if size > self._CSV_MMAP_SIZE_THRESHOLD:
                return None
            try:
                return CsvViewerContent.from_path(path)
            except (OSError, ValueError):
                return None
        if size <= self._CSV_VIEW_SIZE_THRESHOLD:
            return CsvViewerContent(
                initial_text=self._read_text_smart(path), display_name=path.name
            )
        return None

    @staticmethod
    def _read_text_smart(path: Path) -> str:
        """Read a text file honouring BOM / UTF-16 (Excel CSVs) — see
        :func:`dunders.fm.csv_viewer.decode_text`."""
        try:
            return decode_text(path.read_bytes())
        except OSError:
            return ""

    def _make_editor_window(
        self,
        path: Path | None,
        *,
        position: tuple[int, int],
        size: tuple[int, int],
        win_id: str,
        text: str | None = None,
    ) -> Window:
        """Build a focusable editor Window for `path` (None -> untitled).

        Single source of truth for editor-window construction, shared by
        `_open_editor_window` and the `we`-mode cascade. Does NOT add the
        window to the desktop. If `text` is given, it is used as-is (the
        caller already read the file); otherwise the file is read here.
        """
        if path is None:
            text = "" if text is None else text
            title = "untitled"
            file_path = None
        else:
            if text is None:
                try:
                    text = path.read_text()
                except OSError:
                    text = ""
            title = path.name
            file_path = str(path)
        content = _FocusableEditorContent(initial_text=text, file_path=file_path)
        return make_window(
            content,
            title=title,
            position=position,
            size=size,
            decorations=Decorations(
                close_box=True, zoom_box=True, minimize_box=True, resize_grip=True,
                # [D]/[N]/[P] — directory, file name, both joined. Only for a
                # buffer that has a path; an untitled one has nothing to copy.
                copy_dir_box=bool(file_path),
                copy_name_box=bool(file_path),
                copy_path_box=bool(file_path),
            ),
            id=win_id,
        )

    def _window_of(self, content) -> Window | None:
        """Walk up from a WindowContent to its enclosing Window (or None)."""
        node = getattr(content, "parent", None)
        while node is not None and not isinstance(node, Window):
            node = getattr(node, "parent", None)
        return node

    def action_project_view(self) -> None:
        """F9: enter Project View. Branches on whether an editor or panel is focused."""
        if self._has_active_modal():
            return
        if self.desktop is None:
            return
        if self._is_editor_focused():
            self._project_view_from_editor()
            return
        panel = self._active_panel()
        if panel is not None:
            # Only enter Project View when the resolved panel's window is
            # actually visible — _active_panel() has a panel-left last-resort
            # fallback that fires even when focus is on the command line or
            # another widget, which would silently enter Project View against a
            # panel the user isn't looking at.
            panel_win = self._window_of(panel)
            if panel_win is None or panel_win not in self.desktop.windows:
                return
            self._project_view_from_panel(panel)

    def _project_view_from_panel(self, panel) -> None:
        from dunders.fm.file_panel import FilePanel
        if not isinstance(panel, FilePanel):
            return
        tree_win = self._window_of(panel)
        if tree_win is None or tree_win.id not in ("panel-left", "panel-right"):
            return
        if not (0 <= panel.cursor < len(panel.entries)):
            return
        entry = panel.entries[panel.cursor]
        if entry.is_dir:
            return  # F9 on a directory is a no-op, mirroring F4.
        tree_id = tree_win.id
        other_id = "panel-right" if tree_id == "panel-left" else "panel-left"
        # Hide the opposite panel.
        try:
            other = self.desktop.query_one(f"#{other_id}", Window)
            if other in self.desktop.windows:
                self.desktop.hide_window(other)
        except Exception:
            pass
        # Minimize any currently-open editor windows to the IconTray.
        for w in list(self.desktop.windows):
            if isinstance(w.content, EditorContent):
                self.desktop.minimize_window(w)
        # Build a fresh, NON-maximized editor for the selected file.
        self._editor_seq += 1
        try:
            text = entry.path.read_text()
        except OSError:
            text = ""
        W, H = self.desktop.usable_size
        editor_win = self._make_editor_window(
            entry.path,
            position=(0, 0),
            size=(max(3, W), max(3, H)),
            win_id=f"editor-{self._editor_seq}",
            text=text,
        )
        self.desktop.add_window(editor_win)
        self._project_tree_panel_id = tree_id
        self._enter_tree_short_mode(panel)
        self._layout_project_view(tree_win=tree_win, editor_win=editor_win)
        self.desktop.focus_window(editor_win)

    def _enter_tree_short_mode(self, panel) -> None:
        """Narrow the project tree to Short view, remembering the old mode.

        The tree only gets 1/4 of the width, so a multi-column or wide listing
        is unusable there; Short (Name + Size, single column) fits. The prior
        mode is restored by _restore_tree_view_mode when Project View exits.
        """
        from dunders.fm.file_panel import FilePanel
        if not isinstance(panel, FilePanel):
            return
        if panel.view_mode is not PanelViewMode.SHORT:
            self._project_prev_view_mode = panel.view_mode
        panel.view_mode = PanelViewMode.SHORT
        panel._ensure_cursor_visible()
        panel.refresh()

    def _restore_tree_view_mode(self) -> None:
        """Restore the tree panel's pre-Project-View mode, if one was saved."""
        if self.desktop is None or self._project_prev_view_mode is None:
            return
        prev = self._project_prev_view_mode
        self._project_prev_view_mode = None
        tree_id = self._project_tree_panel_id or "panel-left"
        try:
            win = self.desktop.query_one(f"#{tree_id}", Window)
        except Exception:
            return
        panel = win.content
        from dunders.fm.file_panel import FilePanel
        if not isinstance(panel, FilePanel):
            return
        panel.view_mode = prev
        panel._ensure_cursor_visible()
        panel.refresh()

    def _enter_launch_project_view(self) -> None:
        """Open an editor launch straight into Project View (tree + editor).

        Unlike the F9 path this leaves focus in the editor: the user asked to
        edit a file, so the first keystroke belongs to the buffer, not to the
        tree.
        """
        if self.desktop is None:
            return
        editor_win = self.desktop.focused_window
        if editor_win is None or not isinstance(editor_win.content, EditorContent):
            return
        # Only the single-file launch. `__ a.py b.py c.py` is the cascade
        # feature — Project View keeps one editor visible and would undo it.
        editors = [
            w for w in self.desktop.windows if isinstance(w.content, EditorContent)
        ]
        if len(editors) != 1:
            return
        self._project_view_from_editor()
        self.desktop.focus_window(editor_win)

    def _project_view_from_editor(self) -> None:
        from dunders.fm.file_panel import FilePanel
        editor_win = self.desktop.focused_window
        if editor_win is None or not isinstance(editor_win.content, EditorContent):
            return
        tree_id = self._project_tree_panel_id or "panel-left"
        other_id = "panel-right" if tree_id == "panel-left" else "panel-left"
        try:
            tree_win = self.desktop.query_one(f"#{tree_id}", Window)
        except Exception:
            return
        if not isinstance(tree_win.content, FilePanel):
            return
        if tree_win not in self.desktop.windows:
            self.desktop.show_window(tree_win)
        try:
            other = self.desktop.query_one(f"#{other_id}", Window)
            if other in self.desktop.windows:
                self.desktop.hide_window(other)
        except Exception:
            pass
        self._project_tree_panel_id = tree_id
        self._enter_tree_short_mode(tree_win.content)
        self._layout_project_view(tree_win=tree_win, editor_win=editor_win)
        # F9 from the editor jumps focus INTO the tree so the user can navigate
        # the file listing immediately (the editor stays open on the right).
        self.desktop.focus_window(tree_win)

    def _claim_post_menu_focus(self, win: Window) -> None:
        """Redirect the post-menu focus restore at `win`.

        A menu item that opens a *window* (rather than a modal) races the
        restore in `_on_menu_active_index_changed`: that handler raises the
        window that was focused before the menu opened, which is normally the
        FilePanel — so the freshly opened window ends up buried under the
        panels. Every action reachable from the menu bar that calls
        `desktop.add_window` must claim the restore for its own window.
        """
        if self._pre_menu_focus is not None or self._pre_menu_window is not None:
            self._pre_menu_window = win
            self._pre_menu_focus = None

    def _mount_maximized_content(self, content, *, title: str, win_id: str) -> None:
        """Wrap a WindowContent in a born-maximized Window and add it.

        Shared by the path-based editor/viewer and the in-archive member
        viewer so window plumbing lives in one place.
        """
        dw, dh = self.desktop.usable_size.width, self.desktop.usable_size.height
        win = make_window(
            content,
            title=title,
            position=(0, 0),
            size=(dw, dh),
            decorations=Decorations(close_box=True, zoom_box=True, minimize_box=True, resize_grip=True),
            id=win_id,
        )
        # Born maximized: pre-seed the restore rect so F5 / [↕] toggles back
        # to a sensible windowed size instead of being a no-op.
        win._saved_rect = (Offset(2, 1), Size(max(1, dw - 4), max(1, dh - 2)))
        win.maximized = True
        self.desktop.add_window(win)
        # If the action was kicked off from the menu (File → View / Edit),
        # the post-menu restore in `_on_menu_active_index_changed` would
        # otherwise raise the original FilePanel back on top of the new
        # editor. Redirect the restore target to the window we just made.
        self._claim_post_menu_focus(win)

    def _read_member_bytes(self, entry) -> bytes | None:
        """Read a VFS member (archive/SFTP/FTP/…) through its provider, returning
        the raw bytes — or None (with a notification) if too large or unreadable.

        Caps reads at the hex-viewer threshold so a huge remote file can't be
        slurped into memory; a local file would lazily mmap, but a VFS member has
        no local path to map, so the whole buffer is read at once."""
        if entry.size > self._HEX_VIEW_SIZE_THRESHOLD:
            self.notify(
                f"{entry.name}: too large to open remotely yet",
                severity="warning",
            )
            return None
        provider = self._vfs_registry.resolve(entry.loc)
        try:
            with provider.open_read(entry.loc) as fh:
                return fh.read()
        except OSError as exc:
            self.notify(f"Cannot read {entry.name}: {exc}", severity="warning")
            return None

    def _read_member_text(self, entry) -> str | None:
        """Read a VFS member as decoded text — or None (with a notification) if
        too large, unreadable, or binary. Used by the in-place editor (F4),
        which can't meaningfully edit binary content."""
        data = self._read_member_bytes(entry)
        if data is None:
            return None
        if b"\x00" in data[:8192]:
            self.notify(
                f"{entry.name}: binary file (not editable yet)",
                severity="warning",
            )
            return None
        return data.decode("utf-8", errors="replace")

    def _open_member_view(self, entry) -> None:
        """F3/Enter on a VFS file (archive/SFTP/…): read-only viewer. Text opens
        in the plain viewer; binary content falls back to the hex viewer fed from
        the bytes we just read (no local path to mmap)."""
        if self.desktop is None:
            return
        # A large CSV member can't be read whole into memory (the 4 MiB member
        # cap below), and has no local path to mmap — stream it to a temp file
        # and open that lazily instead of refusing.
        if self._looks_csv(entry.name) and entry.size > self._HEX_VIEW_SIZE_THRESHOLD:
            self._open_large_csv_member(entry)
            return
        data = self._read_member_bytes(entry)
        if data is None:
            return
        self._remember_active_panel_id()
        self._editor_seq += 1
        # A .form.json member opens the form editor in-memory (no schema_path).
        if looks_form(entry.name):
            try:
                spec = parse_schema(json.loads(bytes(data).decode("utf-8")))
            except (ValueError, SchemaError) as exc:
                self.notify(f"Invalid form schema: {exc}", severity="error")
                return
            self._open_form(spec, selected_text=self._active_editor_selection())
            return
        # Image bytes → ASCII-art viewer (Pillow opt-in). Without the extra,
        # fall through to the hex view below like any other binary.
        if PILLOW_AVAILABLE and sniff_image(data[:16]):
            content = ImageViewerContent.from_bytes(entry.name, data)
            self._mount_maximized_content(
                content,
                title=f"Image: {entry.name}",
                win_id=f"imgviewer-{self._editor_seq}",
            )
            return
        # Office/PDF member → convert to Markdown in a worker (from the bytes
        # we just read, capped by _read_member_bytes). Before the CSV/NUL/hex
        # branches so a binary .pdf/.docx member renders instead of going hex.
        if looks_office(entry.name):
            if MARKITDOWN_AVAILABLE:
                self._convert_office_async(
                    entry.name,
                    data,
                    lambda: HexViewerContent.from_bytes(entry.name, data),
                )
                return
            self.notify(
                "Install dunders[office] to view documents", severity="warning"
            )
        if self._looks_csv(entry.name):
            # Before the NUL check: a UTF-16/Excel CSV member is NUL-heavy but
            # still tabulates (decode_text handles the encoding).
            content = CsvViewerContent.from_bytes(entry.name, data)
            title = f"CSV: {entry.name}"
            win_id = f"csvviewer-{self._editor_seq}"
        elif looks_markdown(entry.name) and b"\x00" not in data[:8192]:
            content = MarkdownViewerContent.from_bytes(entry.name, data)
            title = f"MD: {entry.name}"
            win_id = f"mdviewer-{self._editor_seq}"
        elif b"\x00" in data[:8192]:
            content = HexViewerContent.from_bytes(entry.name, data)
            title = f"Hex: {entry.name}"
            win_id = f"hexviewer-{self._editor_seq}"
        else:
            content = ViewerContent(
                initial_text=data.decode("utf-8", errors="replace"),
                file_path=entry.name,
            )
            title = f"View: {entry.name}"
            win_id = f"viewer-{self._editor_seq}"
        self._mount_maximized_content(content, title=title, win_id=win_id)

    def _convert_office_async(self, name: str, source, fallback_factory) -> None:
        """Convert a document to Markdown, showing a Converting… modal, then
        mount the Markdown viewer. On failure mount ``fallback_factory()``
        content (the hex viewer).

        The conversion runs in a **child process** (driven from a worker
        thread), not just off the UI thread: markitdown is pure-Python and
        CPU-bound, so in-thread it holds the GIL and the modal's Cancel button
        goes dead on a big PDF. See ``convert_to_markdown_subprocess``."""
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        progress = ProgressDialog(title=f"Converting {name}", total=0)
        show_modal(self.desktop, progress, title="Converting", size=(64, 9))
        self.call_after_refresh(progress.focus)

        def _tick() -> None:
            # Indeterminate bar: each call advances the marquee one step, so
            # the modal visibly stays alive for the whole conversion.
            self.call_from_thread(progress.set_progress, 0, 0)

        def _worker() -> None:
            md: str | None = None
            error: Exception | None = None
            try:
                md = convert_to_markdown_subprocess(
                    source,
                    name,
                    cancel_event=progress.cancel_event,
                    on_tick=_tick,
                )
            except ConvertError as exc:
                error = exc
            self.call_from_thread(
                self._finish_office, progress, name, md, error, fallback_factory
            )

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _finish_office(self, progress, name, md, error, fallback_factory) -> None:
        cancelled = progress.cancel_event.is_set()
        self._close_modal(progress)
        if cancelled:
            return
        self._editor_seq += 1
        if md is None:
            if error is not None:
                self.notify(f"Cannot convert {name}: {error}", severity="warning")
            content = fallback_factory()
            self._mount_maximized_content(
                content, title=f"Hex: {name}", win_id=f"hexviewer-{self._editor_seq}"
            )
            return
        content = MarkdownViewerContent.from_text(name, md)
        self._mount_maximized_content(
            content, title=f"Doc: {name}", win_id=f"docviewer-{self._editor_seq}"
        )

    @staticmethod
    def _scratch_dir() -> Path:
        """Dedicated temp dir for downloaded viewer members (kept out of the
        bare system temp so leftovers are identifiable / sweepable)."""
        d = Path(tempfile.gettempdir()) / "dunders"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _sweep_scratch(self) -> None:
        """Remove orphaned member temps from earlier runs (e.g. a crash that
        skipped on_unmount). Safe across instances: a file another live process
        still has open either was already unlinked (POSIX) or won't delete
        (Windows) and is skipped."""
        try:
            scratch = Path(tempfile.gettempdir()) / "dunders"
            if not scratch.is_dir():
                return
            for leftover in scratch.glob("member-*"):
                try:
                    leftover.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _open_large_csv_member(self, entry) -> None:
        """Stream a big CSV member (archive/FTP/SFTP) to a temp file in a worker,
        then open it with the lazy mmap viewer; the temp is deleted on close."""
        if self.desktop is None:
            return
        if entry.size > self._CSV_REMOTE_SIZE_THRESHOLD:
            self.notify(
                f"{entry.name}: too large to open as a table",
                severity="warning",
            )
            return
        provider = self._vfs_registry.resolve(entry.loc)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._scratch_dir(), prefix="member-", suffix=f"-{entry.name}"
        )
        os.close(fd)
        tmp = Path(tmp_name)
        progress = ProgressDialog(title=f"Loading {entry.name}", total=max(entry.size, 1))
        show_modal(self.desktop, progress, title="Loading", size=(64, 11))
        self.call_after_refresh(progress.focus)
        on_status = self._status_marshaller(progress)

        def _worker() -> None:
            done = 0
            cancelled = False
            error: Exception | None = None
            try:
                with provider.open_read(entry.loc) as reader, open(tmp, "wb") as writer:
                    while True:
                        if progress.cancel_event.is_set():
                            cancelled = True
                            break
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        writer.write(chunk)
                        done += len(chunk)
                        on_status(
                            CopyStatus(done, max(entry.size, 1), entry.name, is_bytes=True,
                                       read_bytes=done, written_bytes=done)
                        )
            except OSError as exc:
                error = exc
            self.call_from_thread(
                self._finish_csv_member, progress, tmp, entry, cancelled, error
            )

        self.run_worker(_worker, thread=True, exclusive=False, group="fileop")

    def _finish_csv_member(self, progress, tmp: Path, entry, cancelled, error) -> None:
        self._close_modal(progress)
        if cancelled or error is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
            if error is not None:
                self.notify(f"Cannot read {entry.name}: {error}", severity="warning")
            return
        self._remember_active_panel_id()
        self._editor_seq += 1
        content = CsvViewerContent.from_path(
            tmp, owns_file=True, display_name=entry.name
        )
        self._mount_maximized_content(
            content, title=f"CSV: {entry.name}", win_id=f"csvviewer-{self._editor_seq}"
        )
        # _close_modal sent focus to a panel; put it back on the viewer (deferred
        # so it wins over the modal-close focus reset).
        self.call_after_refresh(self._refocus_content_window, content)

    def _open_member_edit(self, entry) -> None:
        """F4 on a file inside a writable archive: editable editor whose save
        writes the member back through the provider (overwrite in place)."""
        if self.desktop is None:
            return
        provider = self._vfs_registry.resolve(entry.loc)
        if "write" not in getattr(provider, "capabilities", frozenset()):
            self._warn_archive_unsupported()
            return
        text = self._read_member_text(entry)
        if text is None:
            return
        loc = entry.loc

        def _save(buf_text: str) -> bool:
            p = self._vfs_registry.resolve(loc)
            try:
                with p.open_write(loc, overwrite=True) as w:
                    w.write(buf_text.encode("utf-8"))
            except OSError as exc:
                self.notify(f"Cannot save {loc.name}: {exc}", severity="warning")
                return False
            return True

        self._remember_active_panel_id()
        self._editor_seq += 1
        content = _FocusableEditorContent(
            initial_text=text, file_path=entry.name, save_handler=_save
        )
        self._mount_maximized_content(
            content, title=f"Edit: {entry.name}", win_id=f"editor-{self._editor_seq}"
        )

    # ------------------------------------------------------------------ #
    # File-association helpers                                             #
    # ------------------------------------------------------------------ #

    def _assoc_table(self) -> dict:
        table, err = associations_loader.load_table()
        if err is not None:
            self.notify(
                f"associations.toml ignored (parse error): {err}",
                severity="warning",
            )
        return table

    @staticmethod
    def _safe_read_text(path: Path) -> str | None:
        """Read the file as text, or None if it is binary/undecodable."""
        try:
            return path.read_text()
        except (OSError, UnicodeDecodeError):
            return None

    def _dispatch_association(self, entry, verb: str) -> None:
        """Resolve and run the association for ``entry`` under ``verb``."""
        ext = Path(entry.name).suffix.lstrip(".").lower()
        action = resolve_association(self._assoc_table(), ext, verb, current_os_name())
        if isinstance(action, ExternalAction):
            ctx, cwd = self._build_macro_context()
            body = expand_macros(action.command, ctx, {})
            self._run_user_menu_body(body, cwd)
            return
        # BuiltinAction: view is read-only; open/edit are editable for `auto`.
        self._open_with_handler(entry.path, action.handler, read_only=(verb == "view"))

    def _open_with_handler(self, path: Path, handler: str, *, read_only: bool) -> None:
        if self.desktop is None:
            return
        if handler in ("auto", "editor"):
            self._open_editor_window(path, read_only=read_only and handler == "auto")
            return
        if handler == "database":
            match = self._dunder_for_local_file(path)
            if match is not None:
                self._do_open_dunder(*match)
            else:
                self._open_editor_window(path, read_only=read_only)
            return
        if handler == "office":
            if MARKITDOWN_AVAILABLE:
                self._convert_office_async(
                    path.name, path, lambda: HexViewerContent(path)
                )
            else:
                self.notify(
                    "Install dunders[office] to view documents", severity="warning"
                )
                self._open_with_handler(path, "hex", read_only=True)
            return
        self._remember_active_panel_id()
        self._editor_seq += 1
        seq = self._editor_seq
        if handler == "image":
            if PILLOW_AVAILABLE:
                self._mount_maximized_content(
                    ImageViewerContent(path),
                    title=f"Image: {path.name}",
                    win_id=f"imgviewer-{seq}",
                )
                return
            self.notify(
                "Install dunders[image] to view images as ASCII", severity="warning"
            )
            handler = "hex"
        if handler == "csv":
            content = self._make_csv_viewer(path)
            if content is not None:
                self._mount_maximized_content(
                    content, title=f"CSV: {path.name}", win_id=f"csvviewer-{seq}"
                )
                return
            handler = "hex"  # too large to tabulate
        if handler == "markdown":
            if self._should_use_hex_viewer(path):
                handler = "hex"
            else:
                text = self._safe_read_text(path)
                if text is not None:
                    self._mount_maximized_content(
                        MarkdownViewerContent(file_path=path, text=text),
                        title=f"MD: {path.name}",
                        win_id=f"mdviewer-{seq}",
                    )
                    return
                handler = "hex"
        if handler == "viewer":
            if self._should_use_hex_viewer(path):
                handler = "hex"
            else:
                text = self._safe_read_text(path)
                if text is not None:
                    self._mount_maximized_content(
                        ViewerContent(initial_text=text, file_path=str(path)),
                        title=f"View: {path.name}",
                        win_id=f"viewer-{seq}",
                    )
                    return
                handler = "hex"
        if handler == "hex":
            self._mount_maximized_content(
                HexViewerContent(path), title=f"Hex: {path.name}", win_id=f"hexviewer-{seq}"
            )
            return
        # Unknown handler → safe fallback.
        self._open_editor_window(path, read_only=read_only)

    def _open_editor_window(self, path: Path, *, read_only: bool = False, bypass_form: bool = False) -> None:
        if self.desktop is None:
            return
        self._remember_active_panel_id()
        # Each open assigns a unique id so multiple editor / viewer windows
        # can coexist (including ones currently minimized in the IconTray).
        self._editor_seq += 1
        seq = self._editor_seq
        # A .form.json schema opens the form editor, not the text/hex viewer.
        if not bypass_form and read_only and looks_form(path.name):
            self._open_form_from_file(path)
            return
        # F3 on an image → ASCII-art viewer (Pillow opt-in extra). When the
        # extra isn't installed, notify and fall through to the hex/text
        # branch below instead of opening the viewer.
        if read_only and self._looks_image(path):
            if PILLOW_AVAILABLE:
                content = ImageViewerContent(path)
                self._mount_maximized_content(
                    content,
                    title=f"Image: {path.name}",
                    win_id=f"imgviewer-{seq}",
                )
                return
            self.notify(
                "Install dunders[image] to view images as ASCII",
                severity="warning",
            )
        # F3 on delimited text → aligned table viewer. Checked BEFORE the
        # hex/binary guard so a multi-MB CSV or a UTF-16/Excel export (NUL bytes
        # that sniff as "binary") still tabulates instead of opening as hex.
        # Capped by _csv_is_viewable so a giant CSV can't hang the parse.
        if read_only and self._looks_csv(path):
            content = self._make_csv_viewer(path)
            if content is not None:
                self._mount_maximized_content(
                    content, title=f"CSV: {path.name}", win_id=f"csvviewer-{seq}"
                )
                return
            # Too large to tabulate → fall through to the hex viewer below.
        # F3 on a PDF/office doc → convert to Markdown in a worker, then open
        # in the Markdown viewer. Checked BEFORE the hex guard so a binary
        # .pdf/.docx/.xlsx tabulates instead of opening as hex. Missing extra
        # or a conversion error falls through to the hex viewer.
        if read_only and looks_office(path):
            if MARKITDOWN_AVAILABLE:
                self._convert_office_async(
                    path.name, path, lambda: HexViewerContent(path)
                )
                return
            self.notify(
                "Install dunders[office] to view documents", severity="warning"
            )
        # F3 on a large or binary file → hex viewer with chunked mmap reads.
        # Skip the read_text() pre-load entirely so multi-GB files don't hang
        # the UI thread.
        if read_only and self._should_use_hex_viewer(path):
            content = HexViewerContent(path)
            title = f"Hex: {path.name}"
            win_id = f"hexviewer-{seq}"
        else:
            # EditorContent.__init__ does NOT read the file — load the text
            # ourselves. A binary/undecodable file falls back to the hex viewer
            # rather than raising UnicodeDecodeError (the .jpg-on-Enter crash).
            text = self._safe_read_text(path)
            if text is None:
                content = HexViewerContent(path)
                title = f"Hex: {path.name}"
                win_id = f"hexviewer-{seq}"
            elif read_only and looks_markdown(path):
                # F3 on Markdown → rendered document (toggle to raw with `t`).
                # Reached only past the hex guard above, so a huge/binary .md
                # still opens as hex rather than choking the renderer.
                content = MarkdownViewerContent(file_path=path, text=text)
                title = f"MD: {path.name}"
                win_id = f"mdviewer-{seq}"
            elif read_only:
                content = ViewerContent(initial_text=text, file_path=str(path))
                title = f"View: {path.name}"
                win_id = f"viewer-{seq}"
            else:
                # Editable editor: delegate entirely to the shared helper so
                # _make_editor_window is the single source of truth.
                dw, dh = self.desktop.usable_size.width, self.desktop.usable_size.height
                win = self._make_editor_window(
                    path,
                    position=(0, 0),
                    size=(dw, dh),
                    win_id=f"editor-{seq}",
                    text=text,
                )
                win._saved_rect = (
                    Offset(2, 1), Size(max(1, dw - 4), max(1, dh - 2))
                )
                win.maximized = True
                self.desktop.add_window(win)
                self._claim_post_menu_focus(win)
                return
        self._mount_maximized_content(content, title=title, win_id=win_id)

    def on_file_panel_item_activated(
        self, event: FilePanel.ItemActivated
    ) -> None:
        # Enter / double-click on a file. Directories are handled inside
        # FilePanel.activate() (cwd change), so we only see ItemActivated for
        # non-dir entries. An executable / runnable script is launched in the
        # console; everything else opens in the editor.
        if event.entry.is_dir:
            return
        if not self._is_local_entry(event.entry):
            self._open_member_view(event.entry)  # read-only inside archives
            return
        match = self._dunder_for_local_file(event.entry.path)
        if match is not None:
            self._do_open_dunder(*match)  # a SQLite file opens as a database (magic wins)
            return
        cmd = self._executable_command(event.entry.path)
        if cmd is not None and self._run_in_console(cmd):
            return
        self._dispatch_association(event.entry, "open")

    @staticmethod
    def _read_shebang(path: Path) -> str | None:
        """Return the interpreter line of a `#!`-prefixed file, or None.

        e.g. `#!/usr/bin/env python3\\n` → `/usr/bin/env python3`.
        """
        try:
            with path.open("rb") as f:
                first = f.readline(256)
        except OSError:
            return None
        if not first.startswith(b"#!"):
            return None
        try:
            line = first[2:].decode().strip()
        except UnicodeDecodeError:
            return None
        return line or None

    @classmethod
    def _executable_command(cls, path: Path) -> str | None:
        """Build the shell command that runs `path`, or None if it isn't a
        runnable file.

        Detection (mc-style), in order:
        1. The executable bit is set → run the path directly (the kernel
           honours the shebang or runs the binary).
        2. A `#!` shebang is present → invoke the declared interpreter.
        3. A known script extension → invoke the mapped interpreter.
        """
        try:
            if not path.is_file():
                return None
        except OSError:
            return None
        quoted = shlex.quote(str(path))
        try:
            if os.access(path, os.X_OK):
                return quoted
        except OSError:
            pass
        shebang = cls._read_shebang(path)
        if shebang:
            return f"{shebang} {quoted}"
        interp = _SCRIPT_INTERPRETERS.get(path.suffix.lower())
        if interp:
            return f"{interp} {quoted}"
        return None

    def _run_in_console(self, cmd: str) -> bool:
        """Run `cmd` by handing the real terminal to it (mc/NC-style).

        Full-screen programs (claude, vim, htop, …) need a real terminal:
        cursor addressing, scroll regions, the kitty keyboard protocol, etc.
        dunders's embedded relay console only emulates a thin slice of ANSI, so a
        TUI launched there renders garbage (e.g. Shift+Enter in claude). We
        instead suspend the UI and give the program the real tty via the
        handover layer — exactly what mc does when you press Enter on an
        executable.

        Returns True if dispatched, False if no handover is available (so the
        caller can fall back to opening the editor).
        """
        if self._has_active_modal():
            return False
        if self._ensure_handover() is None:
            return False
        self._run_handover_command(cmd)
        return True

    def _ensure_handover(self) -> TerminalHandover | None:
        """Lazily build the terminal-handover strategy.

        we-mc constructs it at mount; the other modes (fm/we/editor/cli) build
        it on first use so running a program from the panel hands over the real
        terminal everywhere, not just in we-mc.
        """
        if self._handover is None:
            try:
                self._handover = make_handover(self, self.terminal_mode)
            except Exception:
                self._handover = None
        return self._handover

    def _run_mode_chip(self) -> tuple[str, str]:
        """(label, tooltip) for the command-line run-mode chip, reflecting the
        current terminal handover mode."""
        if self.terminal_mode == "suspend":
            return (
                "run: tty",
                "Run mode: suspend — programs get the real terminal directly "
                "(full-screen TUIs like claude work). Click to switch.",
            )
        return (
            "run: relay",
            "Run mode: relay — persistent subshell via a nested PTY (may garble "
            "full-screen TUIs like claude). Click to switch to tty.",
        )

    def on_command_line_run_mode_toggle_requested(
        self, event: CommandLine.RunModeToggleRequested
    ) -> None:
        event.stop()
        self._set_terminal_mode(
            "suspend" if self.terminal_mode == "relay" else "relay"
        )

    def _set_terminal_mode(self, mode: TerminalMode) -> None:
        if mode == self.terminal_mode:
            return
        self.terminal_mode = mode
        # Drop the live handover so the next command rebuilds it in the new
        # mode (relay ↔ suspend pick different strategies in make_handover).
        if self._handover is not None:
            try:
                self._handover.shutdown()
            except Exception:
                pass
            self._handover = None
        if self.command_line is not None:
            label, tip = self._run_mode_chip()
            self.command_line.set_run_mode(label, tooltip=tip)
        self.notify(f"Run mode: {mode}", severity="information")

    def action_close_editor(self) -> None:
        """Esc handler — multiple roles in order of precedence:

        1. No-op while a modal is up (dialog owns Esc).
        2. When Textual focus is on the CommandLine input, move focus to
           the active panel so the user can immediately use F-keys /
           cursor without clicking.
        3. Close the topmost editor/viewer window (text, hex, or image) if
           one is open.
        4. Silent no-op otherwise.
        """
        if self.desktop is None or self._has_active_modal():
            return
        # Esc from CommandLine → return to active panel.
        if self._focused_on_command_line(self.focused):
            win = self._last_focused_panel_window
            if win is not None and win.id in ("panel-left", "panel-right"):
                self._focus_panel(win.id)
            else:
                self._focus_panel("panel-left")
            return
        for win in reversed(list(self.desktop.windows)):
            if isinstance(
                win.content,
                (EditorContent, ViewerContent, HexViewerContent, ImageViewerContent, CsvViewerContent, MarkdownViewerContent),
            ) or getattr(win.content, "closes_on_escape", False):
                self.desktop.remove_window(win)
                # on_window_closed isn't fired by remove_window; do the
                # post-close housekeeping inline.
                self._refresh_panels()
                if self._is_panel_mode():
                    target = self._pre_modal_panel_id or "panel-left"
                    self._focus_panel(target)
                return

    def on_toggle_maximize(self, event) -> None:
        # Posted by Window when the [↕] zoom box is clicked. Route to manager
        # so the click and the F5 hotkey share the same code path.
        if self.manager is None:
            return
        self.manager.toggle_maximize(event.window)
        event.stop()

    def on_window_minimized(self, event) -> None:
        # Posted by Window when the [_] minimize box is clicked.
        if self.desktop is None:
            return
        self.desktop.minimize_window(event.window)
        event.stop()

    def on_window_closed(self, event) -> None:
        """Editor window closed: refresh panels (file may have been saved),
        restore focus to the panel that opened the editor."""
        win = getattr(event, "window", None)
        if win is None or not isinstance(getattr(win, "content", None), EditorContent):
            return
        # Window framework removes the closed window itself; ensure panels
        # see any new mtime/size.
        self._refresh_panels()
        if self._is_panel_mode():
            target = self._pre_modal_panel_id or "panel-left"
            self._focus_panel(target)
        # Project View exit: if the last visible editor just closed, clear state
        # and restore the normal two-panel split.  The closed window has already
        # been removed from desktop.windows by the framework at this point.
        if self._project_tree_panel_id is not None and not [
            w for w in self.desktop.windows if isinstance(w.content, EditorContent)
        ]:
            self._restore_tree_view_mode()
            self._project_tree_panel_id = None
            for pid in ("panel-left", "panel-right"):
                try:
                    pw = self.desktop.query_one(f"#{pid}", Window)
                except Exception:
                    continue
                if pw not in self.desktop.windows:
                    self.desktop.show_window(pw)
            self._tile_panels()

    def action_chmod(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        targets = panel.effective_targets()
        if not targets:
            return
        self._remember_active_panel_id()
        if len(targets) == 1:
            label = targets[0].name
        else:
            label = f"<{len(targets)} items>"
        try:
            st = targets[0].stat()
            current_mode = st.st_mode & 0o7777
            full_mode = st.st_mode
        except OSError:
            current_mode = 0o644
            full_mode = 0o100644
        owner_name = ""
        group_name = ""
        try:
            import pwd  # local import: stdlib, only POSIX
            owner_name = pwd.getpwuid(st.st_uid).pw_name
        except (KeyError, OSError, ImportError, NameError):
            pass
        try:
            import grp  # local import: stdlib, only POSIX
            group_name = grp.getgrgid(st.st_gid).gr_name
        except (KeyError, OSError, ImportError, NameError):
            pass
        dialog = ChangeAttributesDialog(
            target_label=label,
            current_mode=current_mode,
            full_st_mode=full_mode,
            owner_name=owner_name,
            group_name=group_name,
            context=ChangeAttributesRequest(targets=targets),
        )
        show_modal(self.desktop, dialog, title="Chmod command", size=(74, 18))
        self.call_after_refresh(dialog.focus_input)

    def on_change_attributes_dialog_submitted(
        self, event: ChangeAttributesDialog.Submitted
    ) -> None:
        ctx = event.dialog.context
        self._close_modal(event.dialog)
        if not isinstance(ctx, ChangeAttributesRequest):
            return
        self._run_chmod(ctx, event.mode)

    def on_change_attributes_dialog_cancelled(
        self, event: ChangeAttributesDialog.Cancelled
    ) -> None:
        self._close_modal(event.dialog)

    def _run_chmod(self, req: ChangeAttributesRequest, mode: int) -> None:
        if self.desktop is None:
            return
        # chmod is essentially instantaneous per file; keep it on the UI
        # thread so the call site stays simple. If a future caller passes
        # thousands of targets we can switch to the run_worker pattern.
        result = chmod_paths(req.targets, mode)
        self._report_op_result("chmod", result)
        self._refresh_panels()

    def action_delete(self) -> None:
        if self._has_active_modal():
            return
        panel = self._active_panel()
        if panel is None or self.desktop is None:
            return
        # Delete works on local files and on members inside a writable archive.
        if panel.cwd_loc.scheme != "file":
            provider = self._vfs_registry.resolve(panel.cwd_loc)
            if "write" not in getattr(provider, "capabilities", frozenset()):
                self._warn_archive_unsupported()
                return
        targets = panel.effective_target_locs()
        if not targets:
            return
        self._remember_active_panel_id()
        prompt = (
            f"Delete {len(targets)} item(s)?"
            if len(targets) > 1
            else f"Delete {targets[0].name}?"
        )
        dialog = ConfirmDialog(
            prompt=prompt,
            context=DeleteRequest(targets=targets),
        )
        show_modal(self.desktop, dialog, title="Delete", size=(56, 9))
        self.call_after_refresh(dialog.focus)

    def action_menu(self) -> None:
        if self.menu_bar is not None:
            # Remember focus so dismiss can route back.
            self._pre_menu_focus = self.focused
            if self.desktop is not None:
                self._pre_menu_window = self.desktop.focused_window
            self.menu_bar.activate(0)
            self.set_focus(self.menu_bar)
            # Drop the first menu open straight away, as if the user pressed
            # Enter on it — F1 should reveal the menu, not just highlight it.
            self.menu_bar.open_active()

    def action_quit(self) -> None:  # noqa: D401 - overrides Textual's built-in
        # F10 / menu Quit / command-line "10" all land here: confirm first so
        # a stray keypress can't drop the user out of the app.
        if self.desktop is None:
            self.exit()
            return
        if self._has_active_modal():
            return
        # Read the directory NOW, while the panel the user is in still has
        # focus. Closing the dialog refocuses _pre_modal_panel_id (or
        # panel-left), so asking for the active panel afterwards reported the
        # wrong one — "Yes, current dir" from the right panel landed in the
        # left panel's directory.
        self._remember_active_panel_id()
        self._quit_current_dir = self._exit_dir()
        note = None
        if not self.shell_wrapper_active:
            note = (
                "\"Yes, current dir\" can't move the shell without the "
                f"wrapper. Add to your shell rc:\n  {shell_init.rc_hint()}"
            )
        show_modal(
            self.desktop, QuitDialog(note=note), title="Exit",
            size=(62, 10 if note else 6),
        )

    def on_quit_dialog_result(self, event: QuitDialog.Result) -> None:
        """Quit, returning the directory the shell should end up in.

        ``App.run()`` returns it; ``main`` writes it to ``$DUNDERS_CWD_FILE``
        for the ``--shell-init`` wrapper to ``cd`` into.
        """
        event.stop()
        self._close_modal(event.dialog)
        if event.choice is None:
            return
        if event.choice == QuitDialog.CURRENT:
            target = getattr(self, "_quit_current_dir", None) or self._exit_dir()
            self.exit(result=str(target))
        else:
            self.exit(result=str(self.start_dir))

    def _exit_dir(self) -> Path:
        """Local directory of the active panel, for "Yes, current dir".

        Inside an archive that is the archive's own directory; a remote panel
        (FTP/SFTP/Docker/DB) has no local directory, so the start dir is kept.
        """
        panel = self._active_panel()
        if panel is None:
            return self.start_dir
        loc = panel.cwd_loc
        if loc.scheme == "file":
            return loc.to_local()
        root = Path(loc.root)
        if root.is_file():
            return root.parent
        if root.is_dir():
            return root
        return self.start_dir

    # --- focus & menu routing ---------------------------------------------

    def on_window_focus_changed(self, message: WindowFocusChanged) -> None:
        if self.menu_bar is not None:
            self.menu_bar.refresh_for_focus()
            self._recompute_menu_bar()
        # Keep _last_focused_panel_window in sync so F-key routing works
        # when Textual widget focus is on the CommandLine input.
        if message.current is not None and isinstance(
            getattr(message.current, "content", None), FilePanel
        ):
            self._last_focused_panel_window = message.current
        message.stop()

    def on_file_panel_unlock_required(self, message: "FilePanel.UnlockRequired") -> None:
        """Ask for an encrypted archive's password before the panel enters it."""
        message.stop()
        self._prompt_archive_password(message.panel, message.loc)

    def _prompt_archive_password(self, panel: "FilePanel", loc: VfsPath) -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        self._remember_active_panel_id()
        name = Path(loc.root).name
        dialog = InputDialog(
            f"Password for {name}:",
            context=ArchiveUnlockRequest(panel=panel, loc=loc),
            password=True,
        )
        show_modal(self.desktop, dialog, title="Password", size=(60, 5))
        self.call_after_refresh(dialog.focus_input)

    def _unlock_archive(self, ctx: ArchiveUnlockRequest, value: str) -> None:
        """Validate a typed archive password; enter on success, re-ask on a
        wrong one. Blank (see ``normalize_password``) behaves like Cancel."""
        from dunders.fm.providers.zip_provider import normalize_password

        password = normalize_password(value)
        if password is None:
            return
        try:
            provider = self._vfs_registry.resolve(ctx.loc)
        except KeyError:
            return
        try:
            ok = provider.check_password(ctx.loc.root, password)
        except (OSError, NotImplementedError) as exc:
            self.notify(f"Cannot open {Path(ctx.loc.root).name}: {exc}",
                        severity="error")
            return
        if not ok:
            self.notify("Wrong password", severity="error")
            # Defer past the closing modal so the modal guard lets it through.
            self.call_after_refresh(self._prompt_archive_password, ctx.panel, ctx.loc)
            return
        provider.set_password(ctx.loc.root, password)
        ctx.panel._change_cwd_loc(ctx.loc)

    def on_file_panel_scheme_changed(self, message: "FilePanel.SchemeChanged") -> None:
        # A panel navigated into/out of a provider (e.g. db:) — its provider-scoped
        # menus (the contextual "Database" menu / SQL console) changed. Window focus
        # didn't move, so on_window_focus_changed never fired; recompute here so the
        # menu appears/disappears with the active scheme.
        self._recompute_menu_bar()
        message.stop()

    def on_menu_bar_open_requested(self, message: MenuBar.OpenRequested) -> None:
        # Mouse-click path: action_menu() wasn't called, so capture the
        # pre-menu desktop window here. Widget focus has already moved to
        # MenuBar at this point — only the window-level state is reliable.
        if self._pre_menu_window is None and self.desktop is not None:
            self._pre_menu_window = self.desktop.focused_window
        # Re-snapshot dynamic content (Windows list) right before opening
        # the dropdown so it reflects the current desktop state, including
        # the now-saved pre-menu window.
        self._refresh_windows_menu()
        self._open_dropdown(message.index)
        message.stop()

    def _open_dropdown(self, index: int) -> None:
        if self.menu_bar is None or self.desktop is None:
            return
        if self._active_dropdown is not None:
            self._active_dropdown.remove()
            self._active_dropdown = None
        menu = self.menu_bar.menus[index]
        spans = self.menu_bar._menu_spans()
        start_x = spans[index][1] if index < len(spans) else 0
        # Clamp the dropdown to the desktop's usable height so a tall menu
        # (e.g. the 20-item "_" menu) never spills past the bottom and loses
        # its border / trailing items; the overflow is reached by scrolling.
        dd = Dropdown(
            menu.items,
            position=(start_x, 0),
            palette=self.desktop.palette,
            dispatcher=self.dispatcher,
            max_height=self.desktop.usable_size.height,
        )
        self.desktop.mount(dd)
        self._active_dropdown = dd

        def _force_focus() -> None:
            if dd.is_mounted:
                self.set_focus(dd)

        self.call_later(_force_focus)

    def _close_dropdown(self) -> None:
        dd = self._active_dropdown
        if dd is None:
            return
        self._active_dropdown = None
        if dd.is_mounted:
            dd.remove()
        if self.menu_bar is not None:
            self.menu_bar.deactivate()

    def on_dropdown_item_chosen(self, message: Dropdown.ItemChosen) -> None:
        self._close_dropdown()
        message.stop()

    def on_dropdown_dismissed(self, message: Dropdown.Dismissed) -> None:
        # Identity check: a Dropdown removed while cycling between menus posts
        # Dismissed (via on_blur) AFTER the new dropdown is already active.
        # Without this guard the late message would tear down the freshly
        # opened sibling dropdown.
        if message.dropdown is self._active_dropdown:
            self._close_dropdown()
        message.stop()

    def on_dropdown_cycle_requested(self, message: Dropdown.CycleRequested) -> None:
        if self._active_dropdown is not None:
            self._active_dropdown.remove()
            self._active_dropdown = None
        if self.menu_bar is not None and self.menu_bar.menus:
            current = self.menu_bar.active_index or 0
            new_index = (current + message.direction) % len(self.menu_bar.menus)
            self.menu_bar.active_index = new_index
            self._open_dropdown(new_index)
        message.stop()

    def on_key(self, event) -> None:
        # Tray-restore chord: Ctrl+W set _tray_chord_pending. Digits 1..9 are
        # consumed earlier by the priority-bound action_tray_restore_digit
        # (so a focused editor can't swallow them), which clears the flag.
        # If a NON-digit key reaches us while pending, the chord wasn't
        # completed -> cancel it and let the key be handled normally.
        if self._tray_chord_pending:
            self._tray_chord_pending = False
            # Fall through: cancel and let the key be handled normally.

        # Far-style letter routing: typing a printable character while a file
        # panel has focus moves focus to the command line and inserts the
        # character there. Active quick-search (Ctrl+S) on the panel keeps
        # its own keystrokes and pre-empts this path.
        from dunders.fm.file_panel import FilePanel
        focused = self.focused
        if (
            isinstance(focused, FilePanel)
            and not getattr(focused, "_qs_active", False)
            and self.command_line is not None
        ):
            ch = getattr(event, "character", None)
            # mc: with an empty command line, + / - / * (main row or keypad)
            # select a group, unselect a group, invert the selection.
            if ch in ("+", "-", "*") and not self.command_line._input.value:
                event.stop()
                {"+": self.action_select_group,
                 "-": self.action_unselect_group,
                 "*": self.action_invert_selection}[ch]()
                return
            if ch is not None and len(ch) == 1 and ch.isprintable():
                inp = self.command_line._input
                inp.value = inp.value + ch
                try:
                    inp.cursor_position = len(inp.value)
                except Exception:
                    pass
                self.set_focus(inp)
                event.stop()
                return

        # Route navigation keys to the open dropdown when one is up.
        dd = self._active_dropdown
        if dd is not None and dd.is_mounted and (
            dd.has_focus or (self.menu_bar and self.menu_bar.has_focus)
        ):
            k = event.key
            if k == "up":
                dd.move_highlight(-1); event.stop(); return
            if k == "down":
                dd.move_highlight(1); event.stop(); return
            if k == "left":
                dd.post_message(Dropdown.CycleRequested(dd, -1)); event.stop(); return
            if k == "right":
                dd.post_message(Dropdown.CycleRequested(dd, 1)); event.stop(); return
            if k == "enter":
                dd.choose_current(); event.stop(); return
            if k == "escape":
                dd.dismiss(); event.stop(); return
        # Fallthrough: dynamic command routing against focused window.
        if self._has_active_modal():
            return
        if self.router is not None and self.router.handle_key(event.key):
            event.stop()

    def _on_menu_active_index_changed(self, new) -> None:
        # Fired on every active_index reactive change. We only care about
        # the closing transition (None means dismissed/no item highlighted).
        if new is not None:
            return
        target = self._pre_menu_focus
        win_target = self._pre_menu_window
        self._pre_menu_focus = None
        self._pre_menu_window = None

        # If the chosen menu item opened a modal (mkdir / new / copy / move
        # / delete confirm / find), the modal is already on top of the stack
        # and its action handler scheduled focus_input(). Restoring the
        # pre-menu window here would raise the panel above the modal and
        # steal keyboard focus from the dialog — bail out instead.
        if self._has_active_modal():
            return

        # Pick the window to raise. Prefer the one enclosing the saved
        # widget focus (F9 path); fall back to the captured pre-menu window
        # (mouse-click path).
        win: Window | None = None
        if target is not None:
            win = self._enclosing_window(target)
        if win is None:
            win = win_target

        if (
            win is not None
            and self.desktop is not None
            and win in self.desktop.windows
        ):
            try:
                self.desktop.focus_window(win)
            except Exception:
                pass

        if target is not None:
            try:
                self.set_focus(target)
                return
            except Exception:
                pass

        # No saved widget focus (mouse-click open). Try to land focus on
        # the window's content/inner editor so it remains keyboard-active.
        if win is not None:
            content = getattr(win, "content", None)
            inner = getattr(content, "_editor", None)
            try:
                self.set_focus(inner if inner is not None else content)
                return
            except Exception:
                pass

        if self._is_panel_mode():
            self._focus_panel("panel-left")

    def _enclosing_window(self, widget) -> Window | None:
        node = widget
        while node is not None:
            if isinstance(node, Window):
                return node
            node = getattr(node, "parent", None)
        return None

    def action_focus_other_panel(self) -> None:
        if self._has_active_modal():
            # Modal is up — Tab must cycle inside the dialog instead of
            # switching panels. The app-level priority binding ate the
            # key before the dialog could see it; forward to Textual's
            # focus_next which walks the DOM-order chain. ModalWindow's
            # _freeze_siblings stripped can_focus from sibling-window
            # widgets, so focus stays inside the modal.
            try:
                self.screen.focus_next()
            except Exception:
                pass
            return
        focused = self.focused
        if self._focused_inside_search_panel(focused):
            try:
                self.screen.focus_next()
            except Exception:
                pass
            return
        # If focus is on the CommandLine input, Tab moves to the active
        # panel window rather than swapping panels.  This mirrors far's
        # behaviour: Esc returns to cmdline, Tab goes to/from panels.
        if self._focused_on_command_line(focused):
            win = self._last_focused_panel_window
            if win is not None and win.id in ("panel-left", "panel-right"):
                self._focus_panel(win.id)
            else:
                self._focus_panel("panel-left")
            return
        target: str | None = None
        node = focused
        while node is not None:
            nid = getattr(node, "id", None)
            if nid == "panel-right":
                target = "panel-left"
                break
            if nid == "panel-left":
                target = "panel-right"
                break
            node = getattr(node, "parent", None)
        if target is None:
            # Tab pressed outside a file panel (e.g. inside an editor or the
            # SQL console). The app-level priority binding consumed the key
            # before the focused widget could see it.
            # First give the enclosing window's content a chance to cycle its
            # own panes (the SQL console toggles SQL editor <-> result grid);
            # duck-typed so app.py needn't import DbConsoleContent (and pull
            # dbset) at startup.
            win = self._enclosing_window(focused) if focused is not None else None
            cycler = getattr(getattr(win, "content", None), "focus_other_pane", None)
            if callable(cycler):
                try:
                    if cycler():
                        return
                except Exception:
                    pass
            # Otherwise forward to the focused widget's own insert_tab action
            # so plain editors keep their tab behaviour.
            insert = getattr(focused, "action_insert_tab", None) if focused is not None else None
            if callable(insert):
                try:
                    insert()
                except Exception:
                    pass
            return
        self._focus_panel(target)

    def action_cycle_window(self) -> None:
        """Shift+Tab: focus the next visible desktop window in cycle order."""
        if self._has_active_modal():
            # Modal is up — Shift+Tab cycles backwards inside the dialog.
            # See action_focus_other_panel for the rationale.
            try:
                self.screen.focus_previous()
            except Exception:
                pass
            return
        if self.desktop is None:
            return
        if self._focused_inside_search_panel(self.focused):
            try:
                self.screen.focus_previous()
            except Exception:
                pass
            return
        # Block unindent: with text selected in an editor, Shift+Tab is the
        # counterpart of Tab and pulls the block back one stop. The key is an
        # app-level priority binding, so the editor never sees it on its own —
        # it has to be handed over here, exactly like Tab in
        # action_focus_other_panel. Without a selection nothing is consumed and
        # Shift+Tab stays the window cycler.
        unindent = getattr(self.focused, "action_unindent_tab", None)
        if callable(unindent):
            try:
                if unindent():
                    return
            except Exception:
                pass
        # If focus is on the CommandLine input, Shift+Tab moves to the
        # active panel (mirrors Tab — both keys yield to the panel from
        # the command line, far-style).
        if self._focused_on_command_line(self.focused):
            win = self._last_focused_panel_window
            if win is not None and win.id in ("panel-left", "panel-right"):
                self._focus_panel(win.id)
            else:
                self._focus_panel("panel-left")
            return
        # restore_minimized: Ctrl+P stashes the editor in the tray, and without
        # this the cycle would loop between the two panels forever with no way
        # back to the buffer short of Ctrl+W.
        self.desktop.cycle_focus(+1, restore_minimized=True)

    @staticmethod
    def _focused_inside_search_panel(focused) -> bool:
        from dunders.windowing.editor.search_panel import SearchPanel
        node = focused
        while node is not None:
            if isinstance(node, SearchPanel):
                return True
            node = getattr(node, "parent", None)
        return False

    def _focused_on_command_line(self, focused) -> bool:
        """Return True when the focused widget is inside the CommandLine."""
        if self.command_line is None:
            return False
        node = focused
        while node is not None:
            if node is self.command_line:
                return True
            node = getattr(node, "parent", None)
        return False

    def action_focus_left_panel(self) -> None:
        if self._has_active_modal():
            return
        self._focus_panel("panel-left")

    def action_focus_right_panel(self) -> None:
        if self._has_active_modal():
            return
        self._focus_panel("panel-right")

    def action_focus_command_line(self) -> None:
        if self._has_active_modal():
            return
        self._focus_command_line()

    def on_window_copy_box_clicked(self, event) -> None:
        """⧉ title-bar button: copy the panel's directory path to the clipboard."""
        from dunders.fm.file_panel import FilePanel

        win = event.window
        content = getattr(win, "content", None)
        if not isinstance(content, FilePanel):
            return
        path = content.cwd_loc.display()  # full clean URL (not the truncated root)
        # System clipboard (pbcopy/xclip) + OSC 52 fallback for SSH.
        clipboard.copy(path, app=self)

    def on_window_copy_part_requested(self, event) -> None:
        """[D]/[N]/[P] in an editor title bar: directory, name, or both.

        The path comes off the buffer rather than the window title — the title
        is only the file name, and Save As changes what the buffer points at.
        """
        content = getattr(event.window, "content", None)
        if not isinstance(content, EditorContent):
            return
        raw = getattr(content._editor.buffer, "file_path", None) or getattr(
            content, "_file_path", None
        )
        if not raw:
            self.notify("Buffer has no file yet", severity="warning")
            return
        text = _copy_part(str(raw), event.part)
        if text is None:
            return
        if not text:
            return
        clipboard.copy(text, app=self)

    def action_insert_current_file(self) -> None:
        """Ctrl+N: insert the active panel's current entry into the command
        line — its name for a file/folder, or the current directory path when
        the cursor is on the synthetic ".." parent row.

        Not a priority binding: while quick-search is active the panel handles
        Ctrl+N itself (next match) and stops the event; otherwise it bubbles
        up here.
        """
        if self._has_active_modal() or self.command_line is None:
            return
        panel = self._active_panel()
        if panel is None:
            return
        self._insert_panel_entry(panel)

    def _insert_panel_entry(self, panel) -> None:
        """Insert ``panel``'s cursor entry into the command line at its cursor
        (shell-quoted, trailing space): the name, or the current directory
        path on the ".." row. Shared by Ctrl+N and the footer's >_ button."""
        if self.command_line is None:
            return
        if not (0 <= panel.cursor < len(panel.entries)):
            return
        entry = panel.entries[panel.cursor]
        raw = str(panel.cwd) if entry.is_parent else entry.path.name
        self.command_line.insert_at_cursor(shlex.quote(raw) + " ")
        self._focus_command_line()

    def on_file_panel_footer_action(self, message: "FilePanel.FooterAction") -> None:
        """Footer buttons of a file panel: ⧉ N copies the cursor entry's
        name, ⧉ P its full path (VFS-aware, like the title-bar ⧉), >_
        inserts the name into the command line. On the ".." row the name and
        path are those of the current directory."""
        if self._has_active_modal():
            return
        panel = message.panel
        if message.action == "insert":
            self._insert_panel_entry(panel)
            return
        if not (0 <= panel.cursor < len(panel.entries)):
            return
        entry = panel.entries[panel.cursor]
        loc = panel.cwd_loc if entry.is_parent else entry.loc
        full = loc.display()
        if message.action == "copy_path":
            text = full
        elif message.action == "copy_name":
            text = full.rstrip("/").rpartition("/")[2] if entry.is_parent else entry.name
        else:
            return
        if not text:
            return
        clipboard.copy(text, app=self)

    def _focused_editor_content(self):
        """Return the focused EditorContent, or None."""
        if self.desktop is None:
            return None
        win = self.desktop.focused_window
        content = getattr(win, "content", None) if win is not None else None
        return content if isinstance(content, EditorContent) else None

    def _build_macro_context(self) -> tuple[MacroContext, Path]:
        """Build the macro context + run cwd from the focused editor or panel.

        A focused editor wins: ``_active_panel()`` falls back to ``panel-left``
        whenever it exists (even when the editor has focus), so the editor
        branch must be checked first or its file would never reach the macros.
        """
        content = self._focused_editor_content()
        if content is not None:
            fp = getattr(content, "_file_path", None)
            if fp:
                p = Path(fp)
                ctx = MacroContext(
                    current_file=p.name, tagged=(), panel_dir=str(p.parent),
                    other_file=None, other_dir=None,
                )
                return ctx, p.parent
        panel = self._active_panel()
        if panel is not None:
            cur = None
            if 0 <= panel.cursor < len(panel.entries):
                e = panel.entries[panel.cursor]
                if not e.is_parent:
                    cur = e.path.name
            tagged = tuple(p.name for p in panel.selected_paths())
            other = self._opposite_panel(panel)
            other_file = other_dir = None
            if other is not None:
                other_dir = str(other.cwd)
                if 0 <= other.cursor < len(other.entries):
                    oe = other.entries[other.cursor]
                    if not oe.is_parent:
                        other_file = oe.path.name
            ctx = MacroContext(
                current_file=cur, tagged=tagged, panel_dir=str(panel.cwd),
                other_file=other_file, other_dir=other_dir,
            )
            return ctx, panel.cwd
        cwd = self._panel_cwd_for_test()
        ctx = MacroContext(
            current_file=None, tagged=(), panel_dir=str(cwd),
            other_file=None, other_dir=None,
        )
        return ctx, cwd

    def action_user_menu(self) -> None:
        """F2: open the mc/far-style User Menu (panel or editor)."""
        if self._has_active_modal() or self.desktop is None:
            return
        ctx, _cwd = self._build_macro_context()
        self._user_menu_ctx = ctx
        loaded = load_menu(Path(ctx.panel_dir))
        if not loaded.has_any and not loaded.any_file_exists:
            path = seed_global_menu()
            self._open_editor_window(path, read_only=False)
            return
        self._remember_active_panel_id()
        dialog = UserMenuDialog(
            loaded.rows, default_source=loaded.local_path or loaded.global_path
        )
        show_modal(self.desktop, dialog, title="User menu", size=(60, 18))

    def on_user_menu_dialog_selected(self, event: UserMenuDialog.Selected) -> None:
        self._close_modal(event.dialog)
        ctx = self._user_menu_ctx
        cwd = Path(ctx.panel_dir) if ctx is not None else self._panel_cwd_for_test()
        self._user_menu_pending = {
            "body": event.entry.body,
            "prompts": collect_prompts(event.entry.body),
            "values": {},
            "cwd": cwd,
        }
        self._advance_user_menu_prompts()

    def on_user_menu_dialog_cancelled(self, event: UserMenuDialog.Cancelled) -> None:
        self._close_modal(event.dialog)

    def on_user_menu_dialog_edit_requested(
        self, event: UserMenuDialog.EditRequested
    ) -> None:
        self._close_modal(event.dialog)
        self._open_editor_window(event.source, read_only=False)

    def _advance_user_menu_prompts(self) -> None:
        pend = self._user_menu_pending
        if pend is None or self.desktop is None:
            return
        remaining = [p for p in pend["prompts"] if p not in pend["values"]]
        if not remaining:
            ctx = self._user_menu_ctx or MacroContext(None, (), str(pend["cwd"]), None, None)
            body = expand_macros(pend["body"], ctx, pend["values"])
            self._user_menu_pending = None
            self._run_user_menu_body(body, pend["cwd"])
            return
        label = remaining[0]
        dialog = InputDialog(label, context=UserMenuPromptRequest(label=label))
        show_modal(self.desktop, dialog, title="User menu", size=(50, 5))
        dialog.focus_input()

    def _run_user_menu_body(self, body: str, cwd: Path) -> None:
        body = body.strip()
        if not body or self._ensure_handover() is None:
            return
        self._handover.run_foreground(body, cwd)
        if self.command_history is not None:
            self.command_history.append(body)
        # A `cd` inside the menu entry runs in the foreground shell; follow it
        # with the active panel (mc User-Menu parity), then refresh listings.
        self._follow_handover_cwd(cwd)
        self._refresh_panels()

    def _follow_handover_cwd(self, prev: Path) -> None:
        """If the last foreground command left its shell in a different
        directory than ``prev``, move the active panel there."""
        new_cwd = getattr(self._handover, "last_cwd", None)
        if new_cwd is None:
            return
        try:
            unchanged = new_cwd.resolve() == prev.resolve()
        except OSError:
            unchanged = str(new_cwd) == str(prev)
        if unchanged or not new_cwd.is_dir():
            return
        self._panel_cd(new_cwd)

    def _restore_tray_at(self, index: int) -> None:
        if self._has_active_modal() or self.desktop is None:
            return
        items = self.desktop.minimized_windows
        if 0 <= index < len(items):
            self.desktop.restore_window(items[index])

    def action_tray_chord_start(self) -> None:
        """Begin the Ctrl+W tray-restore chord; next 1..9 restores Nth icon."""
        if self._has_active_modal():
            return
        self._tray_chord_pending = True

    def action_tray_restore_digit(self, n: int) -> None:
        """Second half of the Ctrl+W chord: restore the Nth tray icon."""
        self._tray_chord_pending = False
        self._restore_tray_at(n - 1)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # The 1..9 digit bindings only exist to complete a Ctrl+W chord.
        # Keep them disabled (None -> binding skipped, key falls through to
        # the focused widget) unless a chord is actually pending, so typing
        # digits into an editor / command line works normally.
        if action == "tray_restore_digit":
            return True if self._tray_chord_pending else None
        return True

    # --- CommandLine message handlers -------------------------------------

    def on_command_line_submitted(self, event: CommandLine.Submitted) -> None:
        event.stop()
        # A `#`/`?` prefix (or AI-command mode) routes the line to NL→command:
        # the intent goes to the LLM, which suggests a shell command to confirm.
        intent = self._nl_intent(event.text)
        if intent is not None:
            # Record the NL line as typed (with its #/? prefix) so it shows up in
            # the command history and recalls verbatim — same as a real command.
            if self.command_history is not None:
                self.command_history.append(event.text.strip())
            self._start_nl_command(intent)
            return
        # Every typed command runs by handing over the real terminal (mc-style)
        # so full-screen TUIs (claude, vim, htop, …) get a proper terminal
        # instead of the thin relay-console ANSI emulator, which renders them as
        # garbage. we-mc always did this; we/fm/editor/cli now do too.
        self._run_handover_command(event.text)

    def _nl_intent(self, text: str) -> str | None:
        """Return the NL intent if ``text`` is a natural-language request
        (``#``/``?`` prefix, or AI-command mode is on), else ``None``."""
        s = text.strip()
        if not s:
            return None
        if s[0] in "#?":
            return s[1:].strip() or None
        if self._ai_cmd_mode:
            return s
        return None

    def action_toggle_ai_cmd_mode(self) -> None:
        """Alt+A: flip AI-command mode (plain lines treated as NL intents)."""
        self._ai_cmd_mode = not self._ai_cmd_mode
        if self.command_line is not None:
            self.command_line.set_ai_mode(self._ai_cmd_mode)
        self.notify(
            "AI command mode ON — type intents in plain language."
            if self._ai_cmd_mode
            else "AI command mode OFF.",
            timeout=3.0,
        )

    def _start_nl_command(self, intent: str) -> None:
        if self._has_active_modal():
            return
        self.notify("Thinking…", timeout=2.0)
        self.run_worker(self._suggest_command(intent), exclusive=True)

    async def _suggest_command(self, intent: str) -> None:
        import platform as _platform

        from dunders.ai import user
        from dunders.fm.nl_command import (
            SYSTEM_PROMPT,
            NlCommandDialog,
            build_prompt,
            parse_suggestion,
        )

        cwd = str(self._panel_cwd_for_test())
        plat = f"{_platform.system()} ({_platform.machine()})"
        try:
            resp = await self.ai.chat(
                [user(build_prompt(intent, cwd, plat))],
                system=SYSTEM_PROMPT, role="default", max_tokens=256,
            )
        except Exception as exc:  # noqa: BLE001 - surface any backend error
            self.notify(f"{exc}", severity="warning", title="NL→command")
            return
        cmd, why = parse_suggestion(resp.text or "")
        if not cmd:
            self.notify("No command suggested.", severity="warning",
                        title="NL→command")
            return
        if self.desktop is None or self._has_active_modal():
            return
        dialog = NlCommandDialog(
            intent=intent, command=cmd, why=why,
            on_run=self._nl_run_command, on_edit=self._nl_edit_command,
        )
        show_modal(self.desktop, dialog, title="AI command", size=(80, 14))
        self.call_after_refresh(dialog.focus_run)

    def _nl_run_command(self, cmd: str) -> None:
        # Defer until the dialog's Window.Closed has been processed, so the
        # handover path's modal guard doesn't see the (just-dismissed) dialog.
        self.call_after_refresh(lambda: self._run_handover_command(cmd))

    def _nl_edit_command(self, cmd: str) -> None:
        if self.command_line is not None:
            self.command_line.set_text(cmd)
        self.call_after_refresh(self._focus_command_line)

    def _run_handover_command(self, text: str) -> None:
        """Run a typed command by handing over the real terminal (mc-style)."""
        text = text.strip()
        if not text or self._has_active_modal():
            return
        if text == "cd" or text.startswith("cd "):
            self._handover_cd(text[2:].strip())
            return
        if self._ensure_handover() is None:
            return
        # A foreground command (e.g. claude) may still be running, detached via
        # Ctrl+O. Sending a new command now would inject its bytes — including
        # the cwd-sync `cd` — as keystrokes into that running child. Refuse and
        # point the user back to it (mc parity).
        if getattr(self._handover, "has_suspended_command", False):
            self.notify(
                "A command is still running — press Ctrl+O to return to it.",
                severity="warning",
            )
            return
        cwd = self._panel_cwd_for_test()
        self._handover.run_foreground(text, cwd)
        if self.command_history is not None:
            self.command_history.append(text)
        # A command that changes directory (e.g. `pushd`, or a script ending in
        # a `cd`) moves the active panel too — same as the literal `cd` above,
        # and as User Menu entries.
        self._follow_handover_cwd(cwd)
        self._refresh_panels()

    def _handover_cd(self, arg: str) -> None:
        """`cd` in we-mc: move the active panel to the target directory."""
        if not arg:
            target = Path.home()
        else:
            target = Path(arg).expanduser()
            if not target.is_absolute():
                target = (self._panel_cwd_for_test() / target).resolve()
        if not target.is_dir():
            self.notify(f"cd: {target}: not a directory", severity="warning")
            return
        err = self._panel_cd(target)
        if err is not None:
            self.notify(f"cd: {err}", severity="warning")

    def on_command_line_cancel_requested(self, event: CommandLine.CancelRequested) -> None:
        event.stop()
        if self.command_runner is not None:
            self.command_runner.cancel_current()

    def on_command_line_eof_requested(self, event: CommandLine.EofRequested) -> None:
        event.stop()
        if self.command_runner is not None:
            self.command_runner.send_eof()

    def on_command_line_kill_requested(self, event: CommandLine.KillRequested) -> None:
        event.stop()
        if self.command_runner is not None:
            self.command_runner.kill_current()

    def _on_console_busy_changed(self, target_id: str, busy: bool) -> None:
        """Hook from CommandRunner; update the cmdline hint to reflect that
        the active console target is running an interactive child."""
        if self.command_line is None:
            return
        # Only react to the target the cmdline is currently routing to.
        active_id = (
            "console-default"
            if self.command_runner is None or self.command_runner._current_target is None
            else f"console-{self.command_runner._current_target}"
        )
        if target_id != active_id:
            return
        self.command_line.set_busy(busy)

    # --- Console helpers --------------------------------------------------

    def _panel_cwd_for_test(self) -> Path:
        """Return the active panel's CWD (live, not just the initial path)."""
        panel = self._active_panel()
        if panel is not None:
            return panel.cwd
        # Fall back to initial_path logic from _panel_cwd
        if self.initial_path is not None:
            return self.initial_path if self.initial_path.is_dir() else self.initial_path.parent
        return Path.cwd()

    def _active_panel_side(self) -> str:
        """Return 'left' or 'right' based on the focused panel's window id."""
        panel = self._active_panel()
        if panel is None:
            return "left"
        node = panel.parent
        while node is not None:
            nid = getattr(node, "id", None)
            if nid == "panel-right":
                return "right"
            if nid == "panel-left":
                return "left"
            node = getattr(node, "parent", None)
        return "left"

    def _panel_cd(self, path: Path) -> str | None:
        """Change the active panel's CWD. Returns error string or None."""
        if not path.exists():
            return f"{path}: No such file or directory"
        if not path.is_dir():
            return f"{path}: Not a directory"
        side = self._active_panel_side()
        self.set_panel_cwd(side, path)
        return None

    def set_panel_cwd(self, side: str, path: Path) -> None:
        """Change the CWD of the named panel ('left' or 'right')."""
        panel_id = "panel-left" if side == "left" else "panel-right"
        if self.desktop is None:
            return
        try:
            win = self.desktop.query_one(f"#{panel_id}", Window)
        except Exception:
            return
        panel = win.content
        if isinstance(panel, FilePanel):
            panel._change_cwd(path)

    def _create_console_content(self, target_id: str) -> ConsoleContent:
        content = ConsoleContent(window_id=target_id)
        self._mount_console_window(content)
        return content

    def _mount_console_window(self, content: ConsoleContent) -> None:
        if self.desktop is None:
            return
        w = make_window(
            content,
            title="",
            position=(0, 0),
            size=(40, 8),
            border_focused=BorderStyle.NONE,
            border_unfocused=BorderStyle.NONE,
            id=f"win-{content.id}",
        )
        self.desktop.add_window(w)
        if content.id == "console-default":
            self._console_default_window = w
        self._fit_console_window(w)

    def _fit_console_window(self, w: Window) -> None:
        """Place a console window to occupy the bottom half of the desktop."""
        if self.desktop is None:
            return
        W, H = self.desktop.usable_size
        if W <= 0 or H <= 0:
            return
        h = max(3, H // 2)
        w.styles.offset = Offset(0, max(0, H - h))
        w.styles.width = W
        w.styles.height = h

    def _ensure_console_visible(self) -> bool:
        """Re-surface the default console window if it was stashed away.

        After ``action_panels_fullscreen`` (Ctrl+P) the console is minimized to
        the tray. Running a command or toggling the console must bring it back
        into the visible split. No-op when the console is absent or already
        visible. Restores the bottom-half split layout. Returns True when it
        actually restored the console.
        """
        if self.desktop is None:
            return False
        win = self._console_default_window
        if win is None or win in self.desktop.windows:
            return False
        self.desktop.show_window(win)
        self._fit_console_window(win)
        self._tile_panels()
        return True

    def action_toggle_console(self) -> None:
        """Ctrl+O: panel layouts drop into the mc-style command screen; other
        modes toggle the embedded console window.

        Every typed command already runs through the handover (full-screen,
        real tty), so in fm/we-mc the embedded console window would only ever be
        empty — Ctrl+O there hands the real terminal to the live subshell
        instead, matching Midnight Commander.
        """
        if self._is_panel_mode():
            handover = self._ensure_handover()
            if handover is not None:
                cwd = self._panel_cwd_for_test()
                handover.command_screen(cwd)
                # A reattached command that finished (or a subshell `cd`) may have
                # moved the shell; follow it and refresh listings (mc parity).
                self._follow_handover_cwd(cwd)
                self._refresh_panels()
            return
        # Lazily create the console-default window if it doesn't exist yet.
        self.console_registry.get_or_create(None)
        win = self._console_default_window
        if win is None or self.manager is None or self.desktop is None:
            return
        # If the console was stashed (e.g. by Ctrl+P panels-fullscreen), bring
        # it back into the visible stack before toggling its maximize state.
        if win not in self.desktop.windows:
            self._ensure_console_visible()
        if win.maximized:
            self.manager.toggle_maximize(win)
            if self._pre_console_focus is not None:
                try:
                    self.desktop.focus_window(self._pre_console_focus)
                except Exception:
                    pass
                self._pre_console_focus = None
        else:
            self._pre_console_focus = self.desktop.focused_window
            self.manager.toggle_maximize(win)
            try:
                self.desktop.focus_window(win)
            except Exception:
                pass
            self._focus_command_line()

    def _on_command_submitted_for_test(self, text: str, *, anonymous: bool) -> None:
        """Test entry point: execute a command as if typed into CommandLine."""
        if self.command_runner is None:
            return
        self.command_runner.execute(text, anonymous=anonymous)
