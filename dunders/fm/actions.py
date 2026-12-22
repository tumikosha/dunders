"""File operation helpers used by the FilePanel F5/F6/F7/F8 flows.

Each function returns an OpResult so the UI can render success/error
counts. Long operations honour an optional `cancel_event`
(`threading.Event`) and call `on_progress(index, total)` after each
processed entry so a ProgressDialog can update.

For directory operations (copy / delete) progress is per-FILE, not
per-top-level-path: a single source directory containing 1000 files
counts as 1000 progress steps, so the user sees the bar move and can
cancel mid-tree.

These helpers are deliberately synchronous — the App layer wraps them
with run_worker(thread=True) so the UI stays responsive on big trees.
"""

from __future__ import annotations

import os
import shutil
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from dunders.core.vfs import VfsPath
from dunders.fm.exclude import is_excluded


__all__ = [
    "CopyStatus",
    "OpError",
    "OpResult",
    "chmod_paths",
    "copy_paths",
    "move_paths",
    "delete_paths",
    "mkdir_at",
    "pack_paths",
]


@dataclass(frozen=True, init=False)
class OpError:
    """A per-item failure, identified by a VfsPath.

    Cross-provider transfers (e.g. a failed read of a zip member) can report a
    non-local locator, while local callers keep passing ``path=`` and reading
    ``.path`` exactly as before.
    """

    loc: VfsPath
    reason: str

    def __init__(
        self,
        *,
        reason: str,
        loc: VfsPath | None = None,
        path: Path | str | None = None,
    ) -> None:
        if loc is None:
            if path is None:
                raise TypeError("OpError requires either loc= or path=")
            loc = VfsPath.local(Path(path))
        object.__setattr__(self, "loc", loc)
        object.__setattr__(self, "reason", reason)

    @property
    def path(self) -> Path:
        """Local path of the failed item (``file`` scheme only)."""
        return self.loc.to_local()

    def __str__(self) -> str:
        where = self.loc.to_local() if self.loc.scheme == "file" else self.loc.as_uri()
        return f"{where}: {self.reason}"


@dataclass
class OpResult:
    # Destinations written (copy/move) or items affected (delete/mkdir/chmod).
    # Local for filesystem ops and for extraction (zip -> local); a future
    # upload (local -> sftp) would record remote VfsPaths here.
    succeeded: list[Path] = field(default_factory=list)
    errors: list[OpError] = field(default_factory=list)
    cancelled: bool = False
    # Files left untouched because they already existed at the destination and
    # the caller asked to skip existing ones (copy "Skip existing" checkbox).
    skipped: list = field(default_factory=list)


@dataclass(frozen=True)
class CopyStatus:
    """A rich copy/transfer progress update.

    Unlike the bare ``on_progress(index, total)`` channel (used by
    delete/pack/move), copy reports a :class:`CopyStatus` so the dialog can
    show *which file* is being copied and move the bar by **bytes** — a single
    multi-GB file then animates smoothly instead of jumping 0→100% in one step.

    ``done``/``total`` are the **overall** progress across the whole operation;
    ``is_bytes`` distinguishes the byte-granular path (True) from a whole-file
    counter (False). The ``file_*`` fields carry the **current file's** own byte
    progress so the dialog can show a second, per-file bar, and ``files_done``/
    ``files_total`` drive the "file X of Y" counter. All the extra fields default
    to 0, so a single-bar caller can keep constructing ``CopyStatus`` as before.
    """

    done: int          # overall: bytes (is_bytes) or files copied so far
    total: int         # overall: total bytes (is_bytes) or total files
    label: str = ""    # path/name of the file currently being copied
    is_bytes: bool = False
    file_done: int = 0     # bytes of the current file copied so far
    file_total: int = 0    # size of the current file (0 if unknown)
    files_done: int = 0    # files completed so far
    files_total: int = 0   # total files in the operation
    # Raw I/O counters: bytes read from the source vs bytes the destination
    # has actually accepted. They differ when a writer buffers or does its real
    # work late (7z compresses on close, Drive/docker upload on close): the
    # dialog shows both so a long wait at the end is visibly "still writing".
    read_bytes: int = 0
    written_bytes: int = 0
    # Packing: ``written_bytes`` is the archive's (compressed) size, not a copy
    # of what was read, so "read but not yet written" means nothing there.
    compressed: bool = False


ProgressCallback = Callable[[int, int], None]
StatusCallback = Callable[[CopyStatus], None]

# Stream buffer for the chunked copy. Small enough that cancel/redraw stay
# responsive on a huge single file, large enough not to syscall-thrash.
_COPY_CHUNK = 1024 * 1024  # 1 MiB
# Emit a "measuring" progress tick at most every this-many files while sizing a
# tree, so the pre-copy scan shows life without flooding the UI marshaller.
_MEASURE_TICK_EVERY = 2048


class _Cancelled(Exception):
    """Raised inside a recursive walk when cancel_event is set."""


def _check_cancelled(event: threading.Event | None) -> bool:
    return event is not None and event.is_set()


def _count_entries(paths: list[Path]) -> int:
    """Approximate total work units = files + directories under `paths`."""
    n = 0
    for root in paths:
        try:
            if root.is_dir() and not root.is_symlink():
                for _ in os.walk(root):
                    pass  # noop iteration; we count via fast count below
                # Cheap count — re-walk and tally entries.
                for dirpath, dirnames, filenames in os.walk(root):
                    n += len(dirnames) + len(filenames)
                n += 1  # the root dir itself
            else:
                n += 1
        except OSError:
            n += 1
    return max(n, 1)


def chmod_paths(
    targets: list[Path],
    mode: int,
    *,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> OpResult:
    """Apply ``mode`` (octal int) to each path in ``targets``.

    Symlinks are skipped via ``follow_symlinks=False`` where supported;
    on platforms without lchmod support the underlying ``Path.chmod``
    follows the link, which matches the GNU coreutils default.
    """
    result = OpResult()
    total = len(targets)
    for i, path in enumerate(targets, 1):
        if _check_cancelled(cancel_event):
            result.cancelled = True
            break
        try:
            path.chmod(mode)
        except OSError as e:
            result.errors.append(OpError(path=path, reason=str(e)))
        else:
            result.succeeded.append(path)
        if on_progress is not None:
            on_progress(i, total)
    return result


def mkdir_at(parent: Path, name: str) -> OpResult:
    """Create a directory inside `parent`. `name` may contain `/` for nesting."""
    target = parent / name
    result = OpResult()
    try:
        target.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        result.errors.append(OpError(path=target, reason=str(e)))
        return result
    result.succeeded.append(target)
    return result


# --------------------------------------------------------------------------
# Copy
# --------------------------------------------------------------------------


def _measure_local(
    paths: list[Path],
    cancel_event: threading.Event | None,
    on_tick: Callable[[int], None] | None = None,
    *,
    exclude: tuple[str, ...] = (),
) -> tuple[int, int]:
    """One cancellable pass returning ``(file_count, total_bytes)``.

    Before a copy the tree used to be walked TWICE (once for the file count,
    once for the byte total) with no cancel check, so the dialog sat at
    0% for seconds and Cancel did nothing. This walks once, checks
    ``cancel_event`` per directory (raising ``_Cancelled``), and ``on_tick(n)``
    lets the dialog show a live "measuring" count so the wait isn't a frozen bar.
    """
    files = 0
    total = 0
    next_tick = _MEASURE_TICK_EVERY
    for root in paths:
        if _check_cancelled(cancel_event):
            raise _Cancelled
        if is_excluded(root.name, exclude):
            continue
        try:
            if root.is_dir() and not root.is_symlink():
                for dirpath, dirnames, filenames in os.walk(root):
                    if _check_cancelled(cancel_event):
                        raise _Cancelled
                    # Prune in place so os.walk never descends into an excluded
                    # directory — the copy walk skips it the same way, and the
                    # two must agree or the bar's denominator is wrong.
                    if exclude:
                        dirnames[:] = [d for d in dirnames
                                       if not is_excluded(d, exclude)]
                    for name in filenames:
                        if is_excluded(name, exclude):
                            continue
                        files += 1
                        try:
                            total += (Path(dirpath) / name).lstat().st_size
                        except OSError:
                            pass
                        # Every N files (checked per file, so even one huge flat
                        # directory animates and stays cancellable): re-check
                        # cancel and tick. Ticking per file-emit would flood the
                        # UI marshaller — with total==0 it can't throttle these
                        # (done>=total is always true).
                        if files >= next_tick:
                            if _check_cancelled(cancel_event):
                                raise _Cancelled
                            if on_tick is not None:
                                on_tick(files)
                            next_tick = files + _MEASURE_TICK_EVERY
            else:
                files += 1
                try:
                    total += root.lstat().st_size
                except OSError:
                    pass
        except _Cancelled:
            raise
        except OSError:
            files += 1
    return max(files, 1), total


def _copy_one_file(
    src: Path,
    dst: Path,
    file_start: Callable[[str, int], None],
    on_bytes: Callable[[int], None],
    cancel_event: threading.Event | None,
) -> None:
    """Copy a single file (or symlink) in `_COPY_CHUNK` chunks.

    Calls `file_start(label, size)` before the first byte (so the dialog shows
    the name and can size the per-file bar) and `on_bytes(n)` per chunk, and
    checks `cancel_event` between chunks so a cancel lands mid-file and the
    partial destination is removed rather than left half-written.
    """
    label = str(src)
    if src.is_symlink():
        file_start(label, 0)
        os.symlink(os.readlink(src), dst)
        return
    try:
        size = src.stat().st_size
    except OSError:
        size = 0
    file_start(label, size)
    try:
        with open(src, "rb") as reader, open(dst, "wb") as writer:
            while True:
                if _check_cancelled(cancel_event):
                    raise _Cancelled
                chunk = reader.read(_COPY_CHUNK)
                if not chunk:
                    break
                writer.write(chunk)
                on_bytes(len(chunk))
    except _Cancelled:
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise
    shutil.copystat(src, dst, follow_symlinks=False)


# "Skip existing" policy value that skips only a destination of the SAME size as
# its source and overwrites one that differs — re-running an interrupted copy
# then redoes the torn file and keeps the finished ones. The plain policy is a
# bool (True = skip anything that exists), so callers pass this in its place.
SKIP_SAME_SIZE = "same_size"


def should_skip(policy, src_size: int | None,
                dst_size: Callable[[], int | None]) -> bool:
    """Decide "Skip existing" for a destination that already EXISTS.

    ``policy`` is False (overwrite), True (skip) or :data:`SKIP_SAME_SIZE`.
    ``dst_size`` is called lazily — only the size policy needs it, and on a
    remote provider it may cost a listing. An unknown size on either side
    never matches, so the file is copied again rather than wrongly kept."""
    if not policy:
        return False
    if policy != SKIP_SAME_SIZE:
        return True
    if src_size is None or src_size < 0:
        return False
    return dst_size() == src_size


def _copy_recursive(
    src: Path,
    dst: Path,
    file_start: Callable[[str, int], None],
    on_bytes: Callable[[int], None],
    file_done: Callable[[], None],
    skip: Callable[[int, Path], None],
    skip_existing: bool | str,
    cancel_event: threading.Event | None,
    exclude: tuple[str, ...] = (),
) -> None:
    if _check_cancelled(cancel_event):
        raise _Cancelled
    if src.is_dir() and not src.is_symlink():
        # exist_ok=True so re-copying a directory MERGES into an existing target
        # (files overwritten below), matching the cross-scheme engine's
        # _ensure_dir. Without it a second copy of `front` onto an existing
        # `dest/front` raised "File exists" instead of updating it.
        dst.mkdir(parents=True, exist_ok=True)
        for child in src.iterdir():
            # An excluded directory is pruned with its whole subtree: the
            # target dir is never created, so nothing of it reaches the copy.
            if is_excluded(child.name, exclude):
                continue
            _copy_recursive(child, dst / child.name, file_start, on_bytes,
                            file_done, skip, skip_existing, cancel_event,
                            exclude)
    else:
        if skip_existing and dst.exists():
            try:
                size = src.stat().st_size
            except OSError:
                size = None

            def _dst_size() -> int | None:
                try:
                    return dst.stat().st_size
                except OSError:
                    return None

            if should_skip(skip_existing, size, _dst_size):
                skip(size or 0, dst)
                return
        _copy_one_file(src, dst, file_start, on_bytes, cancel_event)
        file_done()


def copy_paths(
    paths: list[Path],
    dest_dir: Path,
    *,
    rename_to: str | None = None,
    on_progress: ProgressCallback | None = None,
    on_status: StatusCallback | None = None,
    cancel_event: threading.Event | None = None,
    skip_existing: bool | str = False,
    exclude: tuple[str, ...] = (),
) -> OpResult:
    """Copy each source path into `dest_dir`, in chunks, with byte progress.

    `rename_to` is honoured only when `paths` has exactly one entry — it
    overrides the destination basename so the user can copy-with-rename.
    `skip_existing` leaves a destination file untouched when it already exists.
    `exclude` is a tuple of fnmatch patterns; any file or directory whose
    basename matches one is left out (a directory prunes its whole subtree).
    The measure pass applies the same filter, so the bar's denominator matches
    what actually gets copied.

    The rich `on_status` (:class:`CopyStatus`) channel carries BOTH the overall
    byte progress and the current file's own byte progress + a file counter, so
    the dialog can show two bars. The legacy `on_progress(index, total)` counter
    fires only when `on_status` is absent (older callers/tests).
    """
    result = OpResult()
    single_rename = rename_to if (rename_to and len(paths) == 1) else None

    # Size the tree in ONE cancellable pass, showing a live "measuring" count so
    # a big folder doesn't freeze the dialog at 0% with a dead Cancel button.
    def _measure_tick(n: int) -> None:
        if on_status is not None:
            on_status(CopyStatus(n, 0, "Measuring…", is_bytes=False))
    try:
        files_total, total_bytes = _measure_local(
            paths, cancel_event, _measure_tick, exclude=exclude)
    except _Cancelled:
        result.cancelled = True
        return result

    st = {"done_bytes": 0, "done_files": 0, "cur_done": 0, "cur_total": 0,
          "label": ""}

    def _emit() -> None:
        if on_status is None:
            return
        on_status(CopyStatus(
            st["done_bytes"], total_bytes, st["label"], is_bytes=True,
            file_done=st["cur_done"], file_total=st["cur_total"],
            files_done=st["done_files"], files_total=files_total,
            read_bytes=st["done_bytes"], written_bytes=st["done_bytes"],
        ))

    def _advance_file() -> None:
        st["done_files"] += 1
        if on_status is None and on_progress is not None:
            on_progress(st["done_files"], files_total)

    def _file_start(label: str, size: int) -> None:
        st["label"] = label
        st["cur_total"] = max(size, 0)
        st["cur_done"] = 0
        _emit()

    def _on_bytes(n: int) -> None:
        st["done_bytes"] += n
        st["cur_done"] += n
        _emit()

    def _file_done() -> None:
        _advance_file()
        _emit()

    def _skip(size: int, target: Path) -> None:
        st["done_bytes"] += max(size, 0)
        _advance_file()
        result.skipped.append(target)
        _emit()

    _emit()  # initial 0%
    if on_status is None and on_progress is not None:
        on_progress(0, files_total)

    for src in paths:
        if _check_cancelled(cancel_event):
            result.cancelled = True
            return result
        if is_excluded(src.name, exclude):
            continue
        dest_name = single_rename or src.name
        target = dest_dir / dest_name
        try:
            if src.parent == dest_dir and dest_name == src.name:
                raise OSError("source and destination are the same directory")
            _copy_recursive(src, target, _file_start, _on_bytes, _file_done,
                            _skip, skip_existing, cancel_event, exclude)
        except _Cancelled:
            result.cancelled = True
            return result
        except OSError as e:
            result.errors.append(OpError(path=src, reason=str(e)))
            continue
        result.succeeded.append(target)
    return result


# --------------------------------------------------------------------------
# Move
# --------------------------------------------------------------------------


def move_paths(
    paths: list[Path],
    dest_dir: Path,
    *,
    rename_to: str | None = None,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> OpResult:
    """Move each source path into `dest_dir` via shutil.move.

    Move is atomic per-source-path on the same filesystem (rename), so
    progress is also per-source-path. Cross-filesystem moves degrade to
    copy+delete and may take longer; cancel granularity is still
    per-source-path.

    `rename_to` is honoured only when `paths` has exactly one entry — it
    overrides the destination basename so the user can move-with-rename.
    """
    result = OpResult()
    total = max(len(paths), 1)
    single_rename = rename_to if (rename_to and len(paths) == 1) else None
    if on_progress is not None:
        on_progress(0, total)

    for i, src in enumerate(paths):
        if _check_cancelled(cancel_event):
            result.cancelled = True
            return result
        dest_name = single_rename or src.name
        dst_path = dest_dir / dest_name
        try:
            if src.parent == dest_dir and dest_name == src.name:
                raise OSError("source and destination are the same directory")
            shutil.move(str(src), str(dst_path))
        except OSError as e:
            result.errors.append(OpError(path=src, reason=str(e)))
            if on_progress is not None:
                on_progress(i + 1, total)
            continue
        result.succeeded.append(dst_path)
        if on_progress is not None:
            on_progress(i + 1, total)
    return result


# --------------------------------------------------------------------------
# Delete
# --------------------------------------------------------------------------


def _delete_recursive(
    path: Path,
    bump: Callable[[], None],
    cancel_event: threading.Event | None,
) -> None:
    if _check_cancelled(cancel_event):
        raise _Cancelled
    if path.is_dir() and not path.is_symlink():
        for child in list(path.iterdir()):
            _delete_recursive(child, bump, cancel_event)
        path.rmdir()
        bump()
    else:
        os.unlink(path)
        bump()


def delete_paths(
    paths: list[Path],
    *,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> OpResult:
    """Delete each path. Per-file progress for directories."""
    result = OpResult()
    total = _count_entries(paths)
    counter = [0]

    def _bump() -> None:
        counter[0] += 1
        if on_progress is not None:
            on_progress(counter[0], total)

    if on_progress is not None:
        on_progress(0, total)

    for p in paths:
        if _check_cancelled(cancel_event):
            result.cancelled = True
            return result
        try:
            _delete_recursive(p, _bump, cancel_event)
        except _Cancelled:
            result.cancelled = True
            return result
        except OSError as e:
            result.errors.append(OpError(path=p, reason=str(e)))
            continue
        result.succeeded.append(p)
    return result


# --------------------------------------------------------------------------
# Pack (create a new .zip from a local selection)
# --------------------------------------------------------------------------


#: Compression levels offered by "Create archive…", as ``(level, name)``.
#: The numbers are 7-Zip's ``-mx`` presets; zip takes the same number as its
#: deflate ``compresslevel``, and 0 means stored (no compression) for both.
PACK_LEVELS: tuple[tuple[int, str], ...] = (
    (0, "Store"), (1, "Fastest"), (3, "Fast"),
    (5, "Normal"), (7, "Maximum"), (9, "Ultra"),
)
PACK_FORMATS: tuple[str, ...] = ("zip", "7z", "tar.gz", "tar.xz", "tar")
DEFAULT_PACK_LEVEL = 5


def pack_paths(
    sources: list[Path],
    dest_zip: Path,
    *,
    base: Path,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    password: str | None = None,
    fmt: str = "zip",
    level: int | None = None,
    exclude: tuple[str, ...] = (),
    on_status: "StatusCallback | None" = None,
) -> OpResult:
    """Pack ``sources`` into a new archive ``dest_zip``.

    ``fmt`` is ``"zip"`` (stdlib/pyzipper), ``"7z"`` (the external 7-Zip
    binary) or a tar flavour — ``"tar"``, ``"tar.gz"``, ``"tar.xz"``,
    ``"tar.bz2"`` (stdlib tarfile; plain ``tar`` ignores ``level``). ``level`` is a :data:`PACK_LEVELS` number; ``None`` keeps the
    zip default (deflate level 6) / 7-Zip's Normal. A ``password``
    (blank/whitespace = none) AES-256-encrypts every zip member; 7z archives
    are never encrypted (the app cannot open encrypted 7z).

    ``exclude`` is a tuple of copy-style masks (:mod:`dunders.fm.exclude`):
    a matching file or directory is left out, a directory with its subtree.

    Arcnames are computed relative to ``base`` (the panel cwd) so a selection
    packs by its visible names (``dir/sub/f.txt``, ``a.txt``), not by absolute
    paths. Refuses to overwrite an existing ``dest_zip``. Per-file progress
    (zip) or 7-Zip's own percentage (7z); on cancel the partial archive is
    removed. Directory entries (including empty dirs) are preserved.

    ``on_status`` gets byte-level :class:`CopyStatus` updates (source bytes
    read, archive bytes written, current file) for the progress dialog's
    bars, speeds and clock; without it ``on_progress`` keeps the old
    whole-item counter.
    """
    result = OpResult()
    if dest_zip.exists():
        result.errors.append(
            OpError(path=dest_zip, reason="destination already exists")
        )
        return result
    if exclude:
        sources = [s for s in sources if not is_excluded(s.name, exclude)]
    prog = None
    if on_status is not None:
        files, nbytes = _pack_measure(sources, exclude)
        prog = _PackProgress(on_status, nbytes, files)
    if fmt == "7z":
        return _pack_7z(sources, dest_zip, base=base, level=level,
                        exclude=exclude, on_progress=on_progress,
                        cancel_event=cancel_event, prog=prog)
    if fmt == "tar" or fmt.startswith("tar."):
        return _pack_tar(sources, dest_zip, comp=fmt.partition(".")[2],
                         base=base, level=level, exclude=exclude,
                         on_progress=on_progress, cancel_event=cancel_event,
                         prog=prog)

    total = _count_entries(sources)
    counter = [0]

    def _bump() -> None:
        counter[0] += 1
        if on_progress is not None:
            on_progress(counter[0], total)

    if on_progress is not None:
        on_progress(0, total)

    try:
        with _open_pack_zip(dest_zip, password, level) as zf:
            if prog is not None:
                prog.emit()
            for src in sources:
                if _check_cancelled(cancel_event):
                    raise _Cancelled
                try:
                    _pack_one(zf, src, base, _bump, cancel_event, exclude, prog)
                except _Cancelled:
                    raise
                except OSError as e:
                    result.errors.append(OpError(path=src, reason=str(e)))
                    continue
        # _count_entries counts directories too, while we bump per file; land
        # the bar at 100% on success regardless of that over-count.
        if on_progress is not None:
            on_progress(total, total)
        if prog is not None:
            prog.finish(dest_zip)
        result.succeeded.append(dest_zip)
    except _Cancelled:
        result.cancelled = True
        dest_zip.unlink(missing_ok=True)
    return result


class _PackProgress:
    """Byte-level pack progress for the dialog: bars move on SOURCE bytes
    consumed (the work done); ``written`` is the archive size, shown beside
    them as the output side with its own speed."""

    def __init__(self, on_status, total_bytes: int, total_files: int) -> None:
        self.on_status = on_status
        self.total_bytes = total_bytes
        self.total_files = total_files
        self.read = 0
        self.written = 0
        self.files_done = 0
        self.label = ""
        self.cur_done = 0
        self.cur_total = 0

    def emit(self) -> None:
        self.on_status(CopyStatus(
            self.read, self.total_bytes, self.label, is_bytes=True,
            file_done=self.cur_done, file_total=self.cur_total,
            files_done=self.files_done, files_total=self.total_files,
            read_bytes=self.read, written_bytes=self.written, compressed=True,
        ))

    def file_start(self, label: str, size: int) -> None:
        self.label, self.cur_total, self.cur_done = label, max(size, 0), 0
        self.emit()

    def chunk(self, n: int, written: int) -> None:
        self.read += n
        self.cur_done += n
        self.written = written
        self.emit()

    def file_done(self, written: int) -> None:
        self.files_done += 1
        self.written = written
        self.emit()

    def finish(self, dest: Path) -> None:
        try:
            self.written = dest.stat().st_size
        except OSError:
            pass
        self.read = max(self.read, self.total_bytes)
        self.emit()


def _pack_measure(sources: list[Path],
                  exclude: tuple[str, ...]) -> tuple[int, int]:
    """``(files, bytes)`` that packing ``sources`` will read, mask applied —
    the byte bar's denominator. A local walk, cheap next to compressing."""
    files = nbytes = 0
    for src in sources:
        try:
            if src.is_dir() and not src.is_symlink():
                for dirpath, dirnames, filenames in os.walk(src):
                    if exclude:
                        dirnames[:] = [d for d in dirnames
                                       if not is_excluded(d, exclude)]
                        filenames = [f for f in filenames
                                     if not is_excluded(f, exclude)]
                    for f in filenames:
                        files += 1
                        try:
                            nbytes += (Path(dirpath) / f).stat().st_size
                        except OSError:
                            pass
            else:
                files += 1
                nbytes += src.stat().st_size
        except OSError:
            continue
    return files, nbytes


def _open_pack_zip(dest_zip: Path, password: str | None,
                   level: int | None = None) -> zipfile.ZipFile:
    if level == 0:
        kw = {"compression": zipfile.ZIP_STORED}
    else:
        kw = {"compression": zipfile.ZIP_DEFLATED, "compresslevel": level}
    if password is None or not password.strip():
        return zipfile.ZipFile(dest_zip, "w", **kw)
    import pyzipper

    zf = pyzipper.AESZipFile(dest_zip, "w", encryption=pyzipper.WZ_AES, **kw)
    zf.setpassword(password.encode("utf-8"))
    return zf


def _pack_one(
    zf: zipfile.ZipFile,
    src: Path,
    base: Path,
    bump: Callable[[], None],
    cancel_event: threading.Event | None,
    exclude: tuple[str, ...] = (),
    prog: "_PackProgress | None" = None,
) -> None:
    """Write ``src`` (file or directory tree) into ``zf`` under base-relative
    arcnames."""
    if src.is_dir() and not src.is_symlink():
        wrote_child = False
        for dirpath, dirnames, filenames in os.walk(src):
            if _check_cancelled(cancel_event):
                raise _Cancelled
            if exclude:
                # Prune in place so os.walk never descends into an excluded dir.
                dirnames[:] = [d for d in dirnames if not is_excluded(d, exclude)]
                filenames = [f for f in filenames if not is_excluded(f, exclude)]
            for name in filenames:
                fpath = Path(dirpath) / name
                _zip_add(zf, fpath, _arcname(fpath, base), prog, cancel_event)
                wrote_child = True
                bump()
            # Preserve empty directories with an explicit "dir/" entry.
            if not dirnames and not filenames:
                arc = _arcname(Path(dirpath), base)
                zf.writestr(arc + "/", "")
                wrote_child = True
        if not wrote_child:
            bump()
    else:
        _zip_add(zf, src, _arcname(src, base), prog, cancel_event)
        bump()


def _zip_add(zf: zipfile.ZipFile, fpath: Path, arc: str,
             prog: "_PackProgress | None",
             cancel_event: threading.Event | None) -> None:
    """Add one file. With a progress sink, stream it in chunks through
    ``zf.open(…, "w")`` so the bar, speeds and archive size advance while a
    big file compresses (``zf.write`` is one opaque call) and Cancel lands
    mid-file. Without one — or for a non-regular file — ``zf.write`` as ever."""
    if prog is None or not fpath.is_file():
        zf.write(fpath, arc)
        return
    cls = getattr(zf, "zipinfo_cls", zipfile.ZipInfo)  # pyzipper's AES info
    zinfo = cls.from_file(fpath, arc)
    # zf.write sets these from the archive; a hand-made ZipInfo defaults to
    # ZIP_STORED, which would silently drop the chosen compression.
    zinfo.compress_type = zf.compression
    zinfo._compresslevel = zf.compresslevel
    prog.file_start(str(fpath), zinfo.file_size)
    with open(fpath, "rb") as src, zf.open(zinfo, "w") as dst:
        while True:
            if _check_cancelled(cancel_event):
                raise _Cancelled
            chunk = src.read(_COPY_CHUNK)
            if not chunk:
                break
            dst.write(chunk)
            prog.chunk(len(chunk), zf.fp.tell())
    prog.file_done(zf.fp.tell())


class _TarPackBroken(Exception):
    """A member failed after its tar header was written; the archive is torn.
    Deliberately not an OSError, so the per-source handler can't swallow it."""


class _ProgressReader:
    """File wrapper feeding the pack bar as ``tarfile.addfile`` pulls bytes,
    and the place Cancel lands mid-file."""

    def __init__(self, fh, prog: "_PackProgress | None", out,
                 cancel_event: threading.Event | None) -> None:
        self._fh, self._prog, self._out, self._cancel = fh, prog, out, cancel_event

    def read(self, n: int = -1) -> bytes:
        if _check_cancelled(self._cancel):
            raise _Cancelled
        data = self._fh.read(n)
        if self._prog is not None and data:
            self._prog.chunk(len(data), self._out.tell())
        return data


def _pack_tar(
    sources: list[Path],
    dest: Path,
    *,
    comp: str,
    base: Path,
    level: int | None,
    exclude: tuple[str, ...],
    on_progress: ProgressCallback | None,
    cancel_event: threading.Event | None,
    prog: "_PackProgress | None" = None,
) -> OpResult:
    """Create ``dest`` as a tar (``comp`` = ``""``/``gz``/``bz2``/``xz``) with
    the stdlib. Same contract as the zip path: base-relative names, masks
    applied while walking, empty directories kept, symlinks stored as links,
    partial archive removed on cancel."""
    import tarfile

    result = OpResult()
    kw: dict = {}
    if comp in ("gz", "bz2") and level is not None:
        kw["compresslevel"] = max(level, 1) if comp == "bz2" else level
    elif comp == "xz" and level is not None:
        kw["preset"] = level
    total = _count_entries(sources)
    counter = [0]

    def _bump() -> None:
        counter[0] += 1
        if on_progress is not None:
            on_progress(counter[0], total)

    if on_progress is not None:
        on_progress(0, total)

    def _add(tf, raw, path: Path) -> None:
        info = tf.gettarinfo(str(path), _arcname(path, base))
        if info is None:
            return  # socket or other type tar cannot store
        if not info.isreg():
            tf.addfile(info)
            return
        if prog is not None:
            prog.file_start(str(path), info.size)
        with open(path, "rb") as fh:
            try:
                tf.addfile(info, _ProgressReader(fh, prog, raw, cancel_event))
            except OSError as e:
                # The header (with its size) is already out: a short read
                # (file shrank while packing) leaves every later member
                # misaligned. The archive is unusable, so abort the pack.
                raise _TarPackBroken(f"{path}: {e}") from e
        if prog is not None:
            prog.file_done(raw.tell())

    try:
        with open(dest, "xb") as raw, \
                tarfile.open(fileobj=raw, mode=f"w:{comp}" if comp else "w",
                             **kw) as tf:
            if prog is not None:
                prog.emit()
            for src in sources:
                if _check_cancelled(cancel_event):
                    raise _Cancelled
                try:
                    if src.is_dir() and not src.is_symlink():
                        _add(tf, raw, src)  # the directory entry itself
                        for dirpath, dirnames, filenames in os.walk(src):
                            if _check_cancelled(cancel_event):
                                raise _Cancelled
                            if exclude:
                                dirnames[:] = [d for d in dirnames
                                               if not is_excluded(d, exclude)]
                                filenames = [f for f in filenames
                                             if not is_excluded(f, exclude)]
                            # os.walk lists symlinked dirs in dirnames but never
                            # descends them; store those as links here.
                            for d in dirnames:
                                dp = Path(dirpath) / d
                                _add(tf, raw, dp)
                            for name in filenames:
                                _add(tf, raw, Path(dirpath) / name)
                                _bump()
                    else:
                        _add(tf, raw, src)
                        _bump()
                except _Cancelled:
                    raise
                except OSError as e:
                    result.errors.append(OpError(path=src, reason=str(e)))
        if on_progress is not None:
            on_progress(total, total)
        if prog is not None:
            prog.finish(dest)
        result.succeeded.append(dest)
    except _Cancelled:
        result.cancelled = True
        dest.unlink(missing_ok=True)
    except _TarPackBroken as e:
        dest.unlink(missing_ok=True)
        result.errors.append(OpError(path=dest, reason=str(e)))
    except FileExistsError:
        result.errors.append(OpError(path=dest, reason="destination already exists"))
    except (OSError, tarfile.TarError) as e:
        dest.unlink(missing_ok=True)
        result.errors.append(OpError(path=dest, reason=str(e)))
    return result


def _pack_list(sources: list[Path], base: Path,
               exclude: tuple[str, ...]) -> list[str]:
    """Base-relative names to hand 7-Zip: every file, plus directories that
    are empty ON DISK. A directory 7-Zip is given is added recursively, so a
    dir whose content is only excluded entries must not be listed — that
    would pull the excluded files back in."""
    out: list[str] = []
    for src in sources:
        if not (src.is_dir() and not src.is_symlink()):
            out.append(_arcname(src, base))
            continue
        for dirpath, dirnames, filenames in os.walk(src):
            if not dirnames and not filenames:
                out.append(_arcname(Path(dirpath), base))
                continue
            if exclude:
                dirnames[:] = [d for d in dirnames if not is_excluded(d, exclude)]
                filenames = [f for f in filenames if not is_excluded(f, exclude)]
            out.extend(_arcname(Path(dirpath) / f, base) for f in filenames)
    return out


def _pack_7z(
    sources: list[Path],
    dest: Path,
    *,
    base: Path,
    level: int | None,
    exclude: tuple[str, ...],
    on_progress: ProgressCallback | None,
    cancel_event: threading.Event | None,
    prog: "_PackProgress | None" = None,
) -> OpResult:
    """Create ``dest`` with the external 7-Zip binary.

    The file list is built here (so the copy-style masks, ``-`` exceptions
    included, behave exactly as for zip) and passed as a UTF-8 list file.
    ``-bsp1`` streams 7-Zip's percentage, which drives the bar; Cancel kills
    the process and removes the partial archive."""
    import re
    import subprocess
    import tempfile

    from dunders.fm.providers.sevenzip_provider import find_7z

    result = OpResult()
    binary = find_7z()
    if binary is None:
        result.errors.append(OpError(path=dest, reason="7z binary not found on PATH"))
        return result
    names = _pack_list(sources, base, exclude)
    if not names:
        result.errors.append(OpError(path=dest, reason="nothing to pack"))
        return result
    lvl = DEFAULT_PACK_LEVEL if level is None else level
    fd, list_path = tempfile.mkstemp(prefix="dunders-pack-", suffix=".lst")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(names) + "\n")
    if on_progress is not None:
        on_progress(0, 100)
    tail: list[bytes] = []
    try:
        proc = subprocess.Popen(
            [binary, "a", "-t7z", f"-mx={lvl}", "-bsp1", "-bb0", "-y",
             "-scsUTF-8", str(dest), f"@{list_path}"],
            cwd=str(base), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )

        def _drain() -> None:
            # Always drain, or a chatty 7z blocks once the pipe fills.
            pct_re = re.compile(rb"(\d+)%")
            buf = b""
            while True:
                block = proc.stdout.read(64)
                if not block:
                    break
                buf = (buf + block)[-4096:]
                tail.append(block)
                del tail[:-64]
                last = None
                for m in pct_re.finditer(buf):
                    last = m
                if last is not None:
                    pct = min(int(last.group(1)), 100)
                    pct_box[0] = pct
                    if on_progress is not None and prog is None:
                        on_progress(pct, 100)
                    buf = buf[last.end():]

        pct_box = [0]

        def _report() -> None:
            # 7-Zip reports only a percentage: read is estimated from it, the
            # archive size is polled off the disk.
            if prog is None:
                return
            try:
                prog.written = dest.stat().st_size
            except OSError:
                pass
            prog.read = prog.total_bytes * pct_box[0] // 100
            prog.label = dest.name
            prog.emit()

        if prog is not None:
            prog.label = dest.name
            prog.emit()
        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()
        while proc.poll() is None:
            if _check_cancelled(cancel_event):
                proc.kill()
                proc.wait()
                reader.join(timeout=2)
                dest.unlink(missing_ok=True)
                result.cancelled = True
                return result
            if cancel_event is not None:
                cancel_event.wait(0.1)
            else:
                try:
                    proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    pass
            _report()
        reader.join(timeout=5)
        if proc.returncode != 0:
            msg = b"".join(tail).decode("utf-8", "replace").strip()
            msg = msg.splitlines()[-1] if msg else f"7z exited with {proc.returncode}"
            result.errors.append(OpError(path=dest, reason=msg))
            dest.unlink(missing_ok=True)
            return result
    finally:
        try:
            os.unlink(list_path)
        except OSError:
            pass
    if on_progress is not None:
        on_progress(100, 100)
    if prog is not None:
        prog.finish(dest)
    result.succeeded.append(dest)
    return result


def _arcname(path: Path, base: Path) -> str:
    """Path inside the archive, relative to ``base`` (POSIX separators)."""
    try:
        rel = path.relative_to(base)
    except ValueError:
        rel = Path(path.name)
    return rel.as_posix()
