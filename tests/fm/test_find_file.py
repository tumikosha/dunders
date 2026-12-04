"""Pure-logic tests for dunders.fm.find_file.walk."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from dunders.fm.find_file import FindOptions, parse_masks, walk


def _opts(
    masks: tuple[str, ...] = ("*",),
    *,
    case_sensitive_mask: bool = False,
    contains: str = "",
    case_sensitive_text: bool = False,
    whole_words: bool = False,
    search_for_folders: bool = False,
    follow_symlinks: bool = False,
    exclude_masks: tuple[str, ...] = (),
) -> FindOptions:
    return FindOptions(
        masks=masks,
        case_sensitive_mask=case_sensitive_mask,
        contains=contains,
        case_sensitive_text=case_sensitive_text,
        whole_words=whole_words,
        search_for_folders=search_for_folders,
        follow_symlinks=follow_symlinks,
        exclude_masks=exclude_masks,
    )


# --- parse_masks ----------------------------------------------------------

def test_parse_masks_empty():
    assert parse_masks("") == ()
    assert parse_masks("   ") == ()


def test_parse_masks_separators():
    # comma, semicolon, whitespace all accepted
    assert parse_masks("*.py,*.md") == ("*.py", "*.md")
    assert parse_masks("*.py; *.md") == ("*.py", "*.md")
    assert parse_masks("*.py *.md  *.txt") == ("*.py", "*.md", "*.txt")


# --- mask matching --------------------------------------------------------

def test_walk_matches_single_mask(tmp_path: Path):
    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.txt").write_text("")
    res = walk(tmp_path, _opts(masks=("*.py",)))
    assert sorted(p.name for p in res.matches) == ["a.py"]
    assert res.cancelled is False


def test_walk_matches_multiple_masks(tmp_path: Path):
    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.md").write_text("")
    (tmp_path / "c.txt").write_text("")
    res = walk(tmp_path, _opts(masks=("*.py", "*.md")))
    assert sorted(p.name for p in res.matches) == ["a.py", "b.md"]


def test_walk_case_insensitive_mask_default(tmp_path: Path):
    (tmp_path / "FOO.PY").write_text("")
    res = walk(tmp_path, _opts(masks=("*.py",), case_sensitive_mask=False))
    assert [p.name for p in res.matches] == ["FOO.PY"]


def test_walk_case_sensitive_mask(tmp_path: Path):
    (tmp_path / "FOO.PY").write_text("")
    (tmp_path / "bar.py").write_text("")
    res = walk(tmp_path, _opts(masks=("*.py",), case_sensitive_mask=True))
    assert [p.name for p in res.matches] == ["bar.py"]


def test_walk_descends_subdirs(tmp_path: Path):
    sub = tmp_path / "sub" / "deeper"
    sub.mkdir(parents=True)
    (sub / "x.py").write_text("")
    res = walk(tmp_path, _opts(masks=("*.py",)))
    assert [p.name for p in res.matches] == ["x.py"]


# --- contents-text --------------------------------------------------------

def test_walk_contains_text(tmp_path: Path):
    (tmp_path / "hit.txt").write_text("hello world")
    (tmp_path / "miss.txt").write_text("nothing here")
    res = walk(tmp_path, _opts(contains="hello"))
    assert [p.name for p in res.matches] == ["hit.txt"]


def test_walk_contains_case_insensitive(tmp_path: Path):
    (tmp_path / "hit.txt").write_text("Hello World")
    res = walk(tmp_path, _opts(contains="hello", case_sensitive_text=False))
    assert [p.name for p in res.matches] == ["hit.txt"]


def test_walk_contains_case_sensitive(tmp_path: Path):
    (tmp_path / "hit.txt").write_text("Hello World")
    res = walk(tmp_path, _opts(contains="hello", case_sensitive_text=True))
    assert res.matches == []


def test_walk_whole_words(tmp_path: Path):
    (tmp_path / "exact.txt").write_text("the cat sat")
    (tmp_path / "partial.txt").write_text("category lives here")
    res = walk(tmp_path, _opts(contains="cat", whole_words=True))
    assert [p.name for p in res.matches] == ["exact.txt"]


def test_walk_skips_binary_for_contains(tmp_path: Path):
    """Files with NUL in the first 8 KiB are treated as binary and skipped."""
    bin_file = tmp_path / "blob.bin"
    bin_file.write_bytes(b"hello\x00world")
    txt_file = tmp_path / "note.txt"
    txt_file.write_text("hello world")
    res = walk(tmp_path, _opts(contains="hello"))
    assert [p.name for p in res.matches] == ["note.txt"]


def test_walk_contains_across_chunk_boundary(tmp_path: Path):
    """Substrings spanning a 64 KiB read boundary still match."""
    target = tmp_path / "big.txt"
    chunk = 64 * 1024
    # Put "MARKER" exactly straddling a chunk boundary.
    needle = "MARKER"
    payload = ("a" * (chunk - 3)) + needle + ("b" * 100)
    target.write_text(payload)
    res = walk(tmp_path, _opts(contains=needle))
    assert [p.name for p in res.matches] == ["big.txt"]


# --- search_for_folders ---------------------------------------------------

def test_walk_finds_folder_when_enabled(tmp_path: Path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "x.txt").write_text("")
    res = walk(
        tmp_path,
        _opts(masks=("logs",), search_for_folders=True),
    )
    names = [p.name for p in res.matches]
    assert "logs" in names


def test_walk_skips_folder_when_disabled(tmp_path: Path):
    (tmp_path / "logs").mkdir()
    res = walk(
        tmp_path,
        _opts(masks=("logs",), search_for_folders=False),
    )
    assert res.matches == []


def test_walk_folder_with_contains_text_is_skipped(tmp_path: Path):
    """Folders match by name only — contains-text filters them out."""
    (tmp_path / "logs").mkdir()
    res = walk(
        tmp_path,
        _opts(
            masks=("logs",),
            search_for_folders=True,
            contains="anything",
        ),
    )
    assert res.matches == []


# --- cancel_event ---------------------------------------------------------

def test_walk_cancel_midway(tmp_path: Path):
    """Setting cancel_event during the walk stops further traversal."""
    # Build a wide tree so the walker has work to do.
    for i in range(20):
        sub = tmp_path / f"d{i:02d}"
        sub.mkdir()
        for j in range(10):
            (sub / f"f{j}.txt").write_text("")

    cancel = threading.Event()
    seen_dirs: list[Path] = []

    def on_progress(d: Path, files: int, folders: int) -> None:
        seen_dirs.append(d)
        if folders >= 3:
            cancel.set()

    res = walk(
        tmp_path,
        _opts(masks=("*.txt",)),
        on_progress=on_progress,
        cancel_event=cancel,
    )
    assert res.cancelled is True
    # Sanity: we stopped before scanning all 20 subdirs.
    assert res.folders_scanned < 21


# --- on_match streaming ---------------------------------------------------

def test_walk_on_match_called_per_hit(tmp_path: Path):
    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.py").write_text("")
    (tmp_path / "c.txt").write_text("")
    streamed: list[Path] = []
    res = walk(
        tmp_path,
        _opts(masks=("*.py",)),
        on_match=streamed.append,
    )
    assert sorted(p.name for p in streamed) == ["a.py", "b.py"]
    assert sorted(p.name for p in res.matches) == ["a.py", "b.py"]


# --- symlinks -------------------------------------------------------------

def test_walk_does_not_follow_symlink_dirs_by_default(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "x.py").write_text("")
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return  # platform without symlink support; skip silently
    res = walk(tmp_path, _opts(masks=("*.py",), follow_symlinks=False))
    # Should find x.py exactly once via the real path, not twice.
    assert len(res.matches) == 1
    assert res.matches[0].parent.name == "real"


def test_walk_symlink_cycle_protected(tmp_path: Path):
    """A symlink pointing back to an ancestor must not cause infinite loop."""
    a = tmp_path / "a"
    a.mkdir()
    (a / "f.py").write_text("")
    cycle = a / "loop"
    try:
        # `loop` -> tmp_path (parent of `a`); descending into it would
        # otherwise re-enter `a` forever.
        os.symlink(tmp_path, cycle, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    res = walk(tmp_path, _opts(masks=("*.py",), follow_symlinks=True))
    # The walker terminates and finds f.py exactly once.
    assert len(res.matches) == 1
    assert res.matches[0].name == "f.py"


# --- exclude masks --------------------------------------------------------

def _tree(root: Path) -> None:
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "build").mkdir()
    (root / "src" / "a.py").write_text("pipe here\n")
    (root / "build" / "a.py").write_text("pipe here\n")
    (root / ".venv" / "lib" / "b.py").write_text("pipe here\n")


def test_exclude_prunes_directory_subtree(tmp_path):
    _tree(tmp_path)
    res = walk(tmp_path, _opts(("*.py",), contains="pipe", exclude_masks=(".venv",)))
    names = sorted(p.name for p in res.matches)
    assert names == ["a.py", "a.py"]
    assert all(".venv" not in p.parts for p in res.matches)
    # The pruned subtree is never entered, so its folders are not counted.
    assert res.folders_scanned == 3


def test_exclude_matches_files_too(tmp_path):
    _tree(tmp_path)
    res = walk(tmp_path, _opts(("*.py",), exclude_masks=("b.*", "build")))
    assert sorted(str(p.relative_to(tmp_path)) for p in res.matches) == [
        "src/a.py"
    ]


def test_exclude_relative_path_pattern(tmp_path):
    _tree(tmp_path)
    res = walk(tmp_path, _opts(("*.py",), exclude_masks=("build/*.py",)))
    got = sorted(str(p.relative_to(tmp_path)) for p in res.matches)
    assert got == [".venv/lib/b.py", "src/a.py"]


def test_exclude_is_always_case_sensitive(tmp_path):
    """Same rule as copy/move: an over-eager exclusion hides hits silently."""
    _tree(tmp_path)
    res = walk(tmp_path, _opts(("*.py",), exclude_masks=(".VENV", "BUILD")))
    assert len(res.matches) == 3
    # ...and the mask case flag does not loosen it either.
    res = walk(
        tmp_path,
        _opts(("*.py",), case_sensitive_mask=False, exclude_masks=(".venv",)),
    )
    assert sorted(str(p.relative_to(tmp_path)) for p in res.matches) == [
        "build/a.py",
        "src/a.py",
    ]


def test_no_exclude_masks_changes_nothing(tmp_path):
    _tree(tmp_path)
    assert len(walk(tmp_path, _opts(("*.py",))).matches) == 3


def test_exclude_hides_folder_matches(tmp_path):
    _tree(tmp_path)
    res = walk(
        tmp_path,
        _opts(("*",), search_for_folders=True, exclude_masks=(".venv",)),
    )
    assert not any(p.name == ".venv" for p in res.matches)


def test_exclude_dash_exception_beats_exclusion(tmp_path):
    """`-pattern` keeps an entry a broader mask would have dropped."""
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "keep.py").write_text("pipe\n")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "drop.py").write_text("pipe\n")
    res = walk(tmp_path, _opts(("*.py",), exclude_masks=(".*", "-.config")))
    assert sorted(str(p.relative_to(tmp_path)) for p in res.matches) == [
        ".config/keep.py"
    ]


def test_exclude_exception_wins_regardless_of_order(tmp_path):
    _tree(tmp_path)
    ordered = walk(tmp_path, _opts(("*.py",), exclude_masks=("-b.py", "*.py")))
    reversed_ = walk(tmp_path, _opts(("*.py",), exclude_masks=("*.py", "-b.py")))
    assert [p.name for p in ordered.matches] == ["b.py"]
    assert [p.name for p in reversed_.matches] == ["b.py"]


def test_exclude_bare_dash_is_dropped(tmp_path):
    _tree(tmp_path)
    res = walk(tmp_path, _opts(("*.py",), exclude_masks=("-", "build")))
    assert sorted(str(p.relative_to(tmp_path)) for p in res.matches) == [
        ".venv/lib/b.py",
        "src/a.py",
    ]


def test_exclude_exception_applies_to_path_patterns(tmp_path):
    _tree(tmp_path)
    res = walk(
        tmp_path,
        _opts(("*.py",), exclude_masks=("*.py", "-src/*.py")),
    )
    assert sorted(str(p.relative_to(tmp_path)) for p in res.matches) == ["src/a.py"]


def test_walk_contains_skips_fifo_instead_of_blocking(tmp_path: Path):
    """Content search must not open FIFOs/devices: the read blocks forever."""
    if not hasattr(os, "mkfifo"):
        return
    (tmp_path / "a.txt").write_text("needle")
    os.mkfifo(tmp_path / "pipe")
    out: list = []
    t = threading.Thread(
        target=lambda: out.append(walk(tmp_path, _opts(contains="needle"))),
        daemon=True,
    )
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "content search blocked on a FIFO"
    assert [p.name for p in out[0].matches] == ["a.txt"]


def test_walk_survives_scandir_iterator_error(tmp_path: Path, monkeypatch):
    """An OSError from scandir's next() must not escape and kill the worker."""
    import dunders.fm.find_file as ff

    (tmp_path / "a.txt").write_text("x")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("x")
    real_scandir = os.scandir

    class _Failing:
        def __init__(self, path):
            self._it = real_scandir(path)
            self._fail = Path(path) == sub

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            if self._fail:
                raise PermissionError(13, "Permission denied", str(sub))
            return next(self._it)

    monkeypatch.setattr(ff.os, "scandir", _Failing)
    result = walk(tmp_path, _opts(masks=("*.txt",)))
    assert [p.name for p in result.matches] == ["a.txt"]
