"""TarProvider — browse and edit tar archives via the stdlib :mod:`tarfile`.

Handles plain ``.tar`` and the compressed variants tarfile knows
(``.tar.gz``/``.tgz``, ``.tar.bz2``/``.tbz2``/``.tbz``, ``.tar.xz``/``.txz``).
Reading always opens with ``"r:*"`` (compression sniffed from the bytes, not the
name); writing keeps the archive's existing compression.

Writes follow the zip provider's contract (append-only by default, ``overwrite``
replaces a member, ``mkdir`` adds an explicit directory entry, ``delete`` drops
members and whole subtrees). A tar header needs the member size up front, so a
writer spools to a temp file and lands the member on ``close``:

- plain ``.tar``, new member → appended in place (``tarfile`` mode ``"a"``);
- anything else (compressed archive, replacing or deleting a member) → the
  archive is rewritten into a sibling temp file and swapped in atomically.

Known cost: compressed tar has no in-place append, so copying N files into a
``.tar.gz`` rewrites it N times. Fine for the usual handful of files; slow for
a large tree.

Member names are normalised to path parts: ``./a/b`` and ``a/b`` are the same
member, and a member whose name climbs out with ``..`` is skipped (never shown,
never extracted). Nothing here ever calls ``extractall``.
"""

from __future__ import annotations

import copy
import io
import lzma
import os
import shutil
import tarfile
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

from dunders.core.vfs import VfsPath
from dunders.core.vfs.provider import ProgressCallback
from dunders.fm.actions import OpError, OpResult
from dunders.fm.file_entry import FileEntry


__all__ = [
    "TAR_SUFFIXES",
    "TarProvider",
    "compression_for_name",
    "looks_tar",
]

#: Filename suffix -> tarfile compression ("" = plain tar). Longest first, so
#: ``x.tar.gz`` never matches the bare ``.tar`` entry... which it can't anyway,
#: but ``.tgz`` vs ``.gz``-style lookups stay unambiguous.
TAR_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".tar.gz", "gz"), (".tgz", "gz"),
    (".tar.bz2", "bz2"), (".tbz2", "bz2"), (".tbz", "bz2"),
    (".tar.xz", "xz"), (".txz", "xz"),
    (".tar", ""),
)

# Errors a damaged or truncated archive raises that are not OSError subclasses.
# Callers (panel, transfer engine) catch OSError, so these are re-raised as one.
_ARCHIVE_ERRORS = (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError)

_SPOOL_MAX = 32 * 1024 * 1024  # member bytes kept in memory before spilling to disk


def looks_tar(name: str) -> bool:
    """True when ``name`` carries a tar suffix (pure, extension-only)."""
    low = name.lower()
    return any(low.endswith(s) for s, _ in TAR_SUFFIXES)


def compression_for_name(name: str) -> str:
    """tarfile compression implied by the filename (``""`` when plain/unknown)."""
    low = name.lower()
    for suffix, comp in TAR_SUFFIXES:
        if low.endswith(suffix):
            return comp
    return ""


def _sniff_compression(path: str) -> str:
    """Compression of an existing archive from its magic bytes; falls back to
    the name for an empty/unreadable file."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(6)
    except OSError:
        head = b""
    if not head:
        return compression_for_name(path)
    if head.startswith(b"\x1f\x8b"):
        comp = "gz"
    elif head.startswith(b"BZh"):
        comp = "bz2"
    elif head.startswith(b"\xfd7zXZ\x00"):
        comp = "xz"
    else:
        return ""
    # A plain tar starts with its first member's name, which may well begin
    # with "BZh": confirm the magic by actually reading a header through it.
    try:
        with tarfile.open(path, f"r:{comp}") as tf:
            tf.next()
    except (*_ARCHIVE_ERRORS, OSError):
        return ""
    return comp


def _norm_parts(name: str) -> tuple[str, ...] | None:
    """Member name -> path parts; ``None`` for a name escaping with ``..``.

    A leading ``/`` is dropped like GNU tar does, ``.`` segments vanish.
    """
    parts = tuple(p for p in name.replace("\\", "/").split("/") if p not in ("", "."))
    if ".." in parts:
        return None
    return parts


def _as_oserror(exc: BaseException, path: str) -> OSError:
    if isinstance(exc, OSError):
        return exc
    return OSError(f"{Path(path).name}: {exc or type(exc).__name__}")


@dataclass(frozen=True)
class _Node:
    name: str
    is_dir: bool
    size: int
    mtime: float
    info: tarfile.TarInfo | None = None  # None for an implied directory

    @property
    def is_symlink(self) -> bool:
        return self.info is not None and self.info.issym()


# parent-parts tuple -> {child name: node}
_Index = dict[tuple[str, ...], dict[str, _Node]]


def _build_index(members) -> _Index:
    index: _Index = {(): {}}
    sizes: dict[tuple[str, ...], int] = {}  # resolves a hardlink's size

    def ensure_dir(parts: tuple[str, ...]) -> None:
        for i in range(len(parts)):
            bucket = index.setdefault(parts[:i], {})
            node = bucket.get(parts[i])
            if node is None or not node.is_dir:
                bucket[parts[i]] = _Node(name=parts[i], is_dir=True, size=0, mtime=0.0)
            index.setdefault(parts[: i + 1], {})

    for m in members:
        parts = _norm_parts(m.name)
        if not parts:
            continue  # "." root entry, or an unsafe ".." name
        ensure_dir(parts[:-1])
        if m.isdir():
            ensure_dir(parts)
            bucket = index[parts[:-1]]
            bucket[parts[-1]] = _Node(parts[-1], True, 0, float(m.mtime), m)
            continue
        size = int(m.size)
        if m.islnk():  # a hardlink stores no data; show its target's size
            size = sizes.get(_norm_parts(m.linkname) or (), 0)
        sizes[parts] = size
        # A later duplicate wins, as on extraction.
        index.setdefault(parts[:-1], {})[parts[-1]] = _Node(
            name=parts[-1], is_dir=False, size=size, mtime=float(m.mtime), info=m,
        )
    return index


def _sig(path: str) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size)


class _SharedTar:
    """One open ``TarFile`` per archive reused across ``open_read`` calls.

    A compressed tar has no index: opening it afresh per member and seeking to
    the member's offset decompresses everything before it, which makes
    extracting N members O(N²). Reusing one handle keeps the stream position,
    so members read in archive order cost one forward pass. One reader at a
    time holds it (``lock``); a concurrent reader opens a private handle.
    """

    def __init__(self, path: str, sig: tuple[int, int],
                 mutex: threading.Lock) -> None:
        self.sig = sig
        self.tf = tarfile.open(path, "r:*")
        self.busy = False
        self.stale = False
        self._mutex = mutex  # the provider's; guards busy/stale and closing

    def release(self) -> None:
        with self._mutex:
            self.busy = False
            if self.stale:
                self.tf.close()

    def retire(self) -> None:
        """Superseded (archive changed or another archive opened): close now
        if idle, else when its reader releases it. Call with the mutex held."""
        if self.busy:
            self.stale = True
        else:
            self.tf.close()


class _MemberReader(io.RawIOBase):
    """Read-only stream over one member; runs ``on_close`` when closed."""

    def __init__(self, fh, on_close: Callable[[], None]) -> None:
        super().__init__()
        self._fh = fh
        self._on_close = on_close

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        data = self._fh.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def read(self, size: int = -1) -> bytes:
        return self._fh.read(size)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._fh.seek(offset, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:
        if not self.closed:
            try:
                self._fh.close()
            finally:
                self._on_close()
        super().close()


class _TarMemberWriter(io.RawIOBase):
    """Spools a member's bytes, then lands it in the archive on ``close``.

    The tar header carries the size, so nothing reaches the archive until the
    whole member is known.
    """

    def __init__(self, provider: "TarProvider", root: str,
                 parts: tuple[str, ...], *, replaces: bool = False) -> None:
        super().__init__()
        self._replaces = replaces  # an existing member would be overwritten
        self._provider = provider
        self._root = root
        self._parts = parts
        self._spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX)

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        return self._spool.write(b)

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.abort()
        return super().__exit__(exc_type, exc, tb)

    def abort(self) -> None:
        """Drop the spooled bytes: the archive is left exactly as it was.

        The transfer engine follows a cancelled copy with ``delete(dest)``; the
        provider is told to ignore that once so a member this write would have
        *replaced* survives."""
        if self.closed:
            return
        if self._replaces:
            self._provider._spare_once.add((self._root, self._parts))
        self._spool.close()
        super().close()

    def close(self) -> None:
        if self.closed:
            return
        try:
            size = self._spool.tell()
            self._spool.seek(0)
            info = tarfile.TarInfo("/".join(self._parts))
            info.size = size
            info.mtime = int(time.time())
            info.mode = 0o644
            self._provider._put(self._root, info, self._spool)
        finally:
            self._spool.close()
            super().close()


def _copy_member(src: tarfile.TarFile, dst: tarfile.TarFile,
                 m: tarfile.TarInfo, drop: Callable[[tuple[str, ...]], bool]) -> None:
    """Copy one member during a rewrite.

    A hardlink whose target is being dropped (deleted, or replaced by a new
    member appended at the end) would be left pointing at nothing, so it is
    materialised as a regular file carrying the target's data. Sparse members
    are written back expanded, as regular files."""
    target = _norm_parts(m.linkname) if m.islnk() else None
    if target and drop(target):
        try:
            data = src.extractfile(m)
        except KeyError:
            data = None  # already dangling: keep the link as it was
        if data is not None:
            new = copy.copy(m)
            new.type, new.linkname = tarfile.REGTYPE, ""
            new.size = src.getmember(m.linkname).size
            dst.addfile(new, data)
            return
    if m.isreg():
        if m.issparse():
            new = copy.copy(m)
            new.type, new.sparse = tarfile.REGTYPE, None
            dst.addfile(new, src.extractfile(m))
        else:
            dst.addfile(m, src.extractfile(m))
    else:
        dst.addfile(m)


class TarProvider:
    """``VfsProvider`` for tar archives (plain and gz/bz2/xz-compressed)."""

    scheme = "tar"
    display_name = "Tar archive"
    capabilities = frozenset({"read", "stream", "write"})

    def __init__(self) -> None:
        # archive path -> (signature, index)
        self._cache: dict[str, tuple[tuple[int, int], _Index]] = {}
        self._shared: dict[str, _SharedTar] = {}
        self._lock = threading.Lock()
        # (root, parts) of aborted writes: the engine's follow-up cleanup
        # delete must not remove the original member they left untouched.
        self._spare_once: set[tuple[str, tuple[str, ...]]] = set()

    # -- index ------------------------------------------------------------

    def _index(self, root: str) -> _Index:
        try:
            sig = _sig(root)
            cached = self._cache.get(root)
            if cached is not None and cached[0] == sig:
                return cached[1]
            if sig[1] == 0:
                index: _Index = {(): {}}  # zero-byte file: an empty archive
            else:
                with tarfile.open(root, "r:*") as tf:
                    index = _build_index(tf.getmembers())
        except _ARCHIVE_ERRORS as exc:
            raise _as_oserror(exc, root) from exc
        self._cache[root] = (sig, index)
        return index

    def _invalidate(self, root: str) -> None:
        self._cache.pop(root, None)
        with self._lock:
            sh = self._shared.pop(root, None)
            if sh is not None:
                sh.retire()

    def _node(self, loc: VfsPath) -> _Node | None:
        if not loc.parts:
            return None
        return self._index(loc.root).get(loc.parts[:-1], {}).get(loc.parts[-1])

    # -- VfsProvider: read --------------------------------------------------

    def scan(
        self,
        loc: VfsPath,
        *,
        show_hidden: bool = False,
        include_parent: bool = True,
    ) -> list[FileEntry]:
        index = self._index(loc.root)
        if loc.parts and loc.parts not in index:
            raise NotADirectoryError(f"{'/'.join(loc.parts)}: not a directory in archive")
        entries: list[FileEntry] = []
        if include_parent:
            entries.append(self._parent_entry(loc))
        for node in index.get(loc.parts, {}).values():
            if not show_hidden and node.name.startswith("."):
                continue
            entries.append(FileEntry(
                loc=loc.child(node.name),
                name=node.name,
                size=node.size,
                mtime=node.mtime,
                is_dir=node.is_dir,
                is_symlink=node.is_symlink,
                mode=node.info.mode if node.info is not None else 0,
            ))
        return entries

    def _parent_entry(self, loc: VfsPath) -> FileEntry:
        parent = loc.parent
        if parent is None:
            parent = VfsPath.local(Path(loc.root).parent)
        return FileEntry(loc=parent, name="..", size=0, mtime=0.0, is_dir=True)

    def is_dir(self, loc: VfsPath) -> bool:
        if not loc.parts:
            return True
        return loc.parts in self._index(loc.root)

    def open_read(self, loc: VfsPath) -> BinaryIO:
        node = self._node(loc)
        if node is None:
            raise FileNotFoundError(f"{'/'.join(loc.parts)}: not in archive")
        if node.is_dir or node.info is None:
            raise IsADirectoryError(f"{'/'.join(loc.parts)}: is a directory")
        root = loc.root
        try:
            sig = _sig(root)
            with self._lock:
                sh = self._shared.get(root)
                if sh is None or sh.sig != sig:
                    # Keep at most one idle handle (one fd) around.
                    for old in self._shared.values():
                        old.retire()
                    self._shared.clear()
                    sh = _SharedTar(root, sig, self._lock)
                    self._shared[root] = sh
                if not sh.busy:
                    sh.busy = True
                    tf, release = sh.tf, sh.release
                else:
                    tf = None
            if tf is None:
                tf = tarfile.open(root, "r:*")
                release = tf.close
            try:
                fh = tf.extractfile(node.info)
            except KeyError as exc:  # link whose target is not in the archive
                release()
                raise FileNotFoundError(
                    f"{'/'.join(loc.parts)}: link target missing ({exc})") from exc
            except BaseException:
                release()
                raise
            if fh is None:
                release()
                raise OSError(f"{'/'.join(loc.parts)}: not a regular file")
            return _MemberReader(fh, release)
        except _ARCHIVE_ERRORS as exc:
            raise _as_oserror(exc, root) from exc

    # -- VfsProvider: write -------------------------------------------------

    def resolve_target(
        self, spec: str, *, base: VfsPath, password: str | None = None
    ) -> VfsPath | None:
        """``tar:<name>`` → a locator for a tar under ``base`` (create-or-open).

        The suffix picks the compression (``.tar.gz``/``.tgz``, ``.tar.bz2``,
        ``.tar.xz``); a name without a tar suffix gets ``.tar``. An absent
        archive is created empty so the panel can browse it at once.
        ``password`` is ignored — tar has no encryption.
        """
        if base.scheme != "file":
            return None
        name = (spec or "").strip() or "archive.tar"
        if not looks_tar(name):
            name += ".tar"
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = base.to_local() / path
        if not path.exists():
            comp = compression_for_name(path.name)
            try:
                tarfile.open(path, f"w:{comp}" if comp else "w").close()
            except OSError:
                return None
        return VfsPath(scheme="tar", root=str(path), parts=())

    def open_write(
        self, loc: VfsPath, *, size_hint: int | None = None, overwrite: bool = False
    ) -> BinaryIO:
        """A writer that lands ``loc`` in the archive on close.

        Append-only by default: an existing member is refused with
        ``FileExistsError``. ``overwrite=True`` replaces it.
        """
        inner = "/".join(loc.parts)
        if not inner:
            raise OSError("cannot write the archive root as a member")
        node = self._node(loc) if Path(loc.root).exists() else None
        if node is not None:
            if node.is_dir:
                raise IsADirectoryError(f"{inner}: is a directory in archive")
            if not overwrite:
                raise FileExistsError(f"{inner} already exists in archive")
        return _TarMemberWriter(self, loc.root, loc.parts, replaces=node is not None)

    def _put(self, root: str, info: tarfile.TarInfo, fileobj) -> None:
        """Add one member (file or directory), replacing a same-named one."""
        parts = _norm_parts(info.name) or ()
        exists = (Path(root).exists()
                  and self._index(root).get(parts[:-1], {}).get(parts[-1]) is not None)
        plain = not Path(root).exists() or _sniff_compression(root) == ""
        try:
            if plain and not exists:
                empty = not Path(root).exists() or os.path.getsize(root) == 0
                with tarfile.open(root, "w" if empty else "a") as tf:
                    tf.addfile(info, fileobj)
            else:
                self._rewrite(root, drop=lambda p: p == parts, add=[(info, fileobj)])
        except _ARCHIVE_ERRORS as exc:
            raise _as_oserror(exc, root) from exc
        finally:
            self._invalidate(root)

    def _rewrite(self, root: str, *, drop: Callable[[tuple[str, ...]], bool],
                 add: list[tuple[tarfile.TarInfo, BinaryIO | None]] = ()) -> None:
        """Rewrite ``root`` without the members ``drop`` selects, plus ``add``,
        keeping its compression; the new archive is swapped in atomically."""
        # A symlinked archive: rewrite the file it points at, keep the link.
        real = os.path.realpath(root)
        comp = _sniff_compression(real)
        fd, tmp = tempfile.mkstemp(prefix=".dunders-", suffix=".tartmp",
                                   dir=os.path.dirname(real) or ".")
        os.close(fd)
        try:
            with tarfile.open(tmp, f"w:{comp}" if comp else "w") as dst:
                if os.path.getsize(real) > 0:
                    with tarfile.open(real, "r:*") as src:
                        # Iterate (not getmembers) so a compressed source is read
                        # in one forward pass, member data right after its header.
                        for m in src:
                            parts = _norm_parts(m.name)
                            if parts and drop(parts):
                                continue
                            _copy_member(src, dst, m, drop)
                for info, fileobj in add:
                    dst.addfile(info, fileobj)
            shutil.copymode(real, tmp)
            os.replace(tmp, real)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        finally:
            self._invalidate(root)

    def mkdir(self, parent: VfsPath, name: str) -> OpResult:
        """Add an explicit ``dir/`` entry so an empty directory survives.

        Tolerates a pre-existing directory (the transfer engine creates the
        same parent more than once)."""
        result = OpResult()
        parts = (*parent.parts, name)
        if not name:
            return result
        if self._index(parent.root).get(parts[:-1], {}).get(name) is not None:
            if not self.is_dir(VfsPath(scheme="tar", root=parent.root, parts=parts)):
                result.errors.append(OpError(
                    loc=parent.child(name), reason="a file with that name exists"))
            return result
        info = tarfile.TarInfo("/".join(parts))
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        info.mtime = int(time.time())
        try:
            self._put(parent.root, info, None)
        except OSError as exc:
            result.errors.append(OpError(loc=parent.child(name), reason=str(exc)))
        return result

    def delete(
        self,
        targets: list[VfsPath],
        *,
        on_progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> OpResult:
        """Remove members (a directory drops its whole subtree) by rewriting
        the archive. All targets must share one archive."""
        result = OpResult()
        doomed = []
        for t in targets:
            if not t.parts:
                continue
            if (t.root, t.parts) in self._spare_once:
                self._spare_once.discard((t.root, t.parts))
                continue
            try:
                if not (self._node(t) or self.is_dir(t)):
                    continue  # nothing there (e.g. a cancelled new member)
            except OSError:
                pass  # let the rewrite report it
            doomed.append(t.parts)
        if not doomed:
            return result

        def drop(parts: tuple[str, ...]) -> bool:
            return any(parts[: len(d)] == d for d in doomed)

        archive = targets[0].root
        try:
            self._rewrite(archive, drop=drop)
        except (OSError, *_ARCHIVE_ERRORS) as exc:
            result.errors.append(OpError(loc=targets[0], reason=str(exc)))
            return result
        if on_progress is not None:
            on_progress(len(doomed), len(doomed))
        return result

    def copy_within(self, sources, dest, *, rename_to=None, on_progress=None,
                    on_status=None, cancel_event=None,
                    skip_existing=False) -> OpResult | None:
        return None  # no intra-tar fast path; the generic engine streams it

    def move_within(self, sources, dest, *, rename_to=None, on_progress=None,
                    cancel_event=None) -> OpResult | None:
        return None
