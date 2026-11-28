"""User-preference persistence: ``$XDG_CONFIG_HOME/dunders/config.json``.

A tiny, dependency-free (stdlib ``json``) key/value store for preferences that
must survive restarts — currently just the selected theme. Reads are
fault-tolerant (missing or corrupt file → ``{}``); writes are best-effort and
atomic, and never raise into the UI so a read-only home directory can't crash
the app. Honours ``XDG_CONFIG_HOME`` (falling back to ``~/.config``), so the
test suite can redirect it to a tmp dir.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "dunders"


def config_path() -> Path:
    return config_dir() / "config.json"


def load_config() -> dict:
    """Return the parsed config, or ``{}`` if missing/unreadable/malformed."""
    try:
        with open(config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(data: dict) -> bool:
    """Atomically write ``data`` as JSON. Returns False on any I/O error."""
    path = config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def get_theme() -> str | None:
    """Return the persisted theme name, or None if unset."""
    value = load_config().get("theme")
    return value if isinstance(value, str) else None


def set_theme(name: str) -> bool:
    """Persist ``name`` as the active theme, preserving other keys."""
    data = load_config()
    data["theme"] = name
    return save_config(data)


#: How many past exclude masks the copy/pack dialogs keep.
EXCLUDE_HISTORY_CAP = 20


def get_exclude_history() -> list[str]:
    """Past "Exclude names matching" values, newest first (``[]`` if none).

    Shared by the copy/move and "Create archive…" dialogs: it is the same
    field with the same mask syntax, so a mask typed in one is offered in the
    other.
    """
    value = load_config().get("exclude_history")
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()]


def remember_exclude(mask: str) -> bool:
    """Move ``mask`` to the top of the exclude history (dedup, capped).

    A blank mask is not recorded. Returns False on an I/O error, like
    :func:`save_config`.
    """
    mask = mask.strip()
    if not mask:
        return False
    hist = [m for m in get_exclude_history() if m != mask]
    hist.insert(0, mask)
    data = load_config()
    data["exclude_history"] = hist[:EXCLUDE_HISTORY_CAP]
    return save_config(data)
