"""TarProvider — browse, read, write and delete inside tar archives (stdlib)."""

from __future__ import annotations

import io
import tarfile
import time
from pathlib import Path

import pytest

from dunders.core.vfs import VfsPath
from dunders.core.vfs.provider import VfsProvider
from dunders.fm.actions import pack_paths
from dunders.fm.providers.tar_provider import (
    TarProvider,
    compression_for_name,
    looks_tar,
)
from dunders.fm.vfs_engine import transfer
from dunders.fm.vfs_local import default_registry

# (filename, tarfile write mode)
FLAVOURS = [
    ("t.tar", "w"),
    ("t.tar.gz", "w:gz"),
    ("t.tgz", "w:gz"),
    ("t.tar.bz2", "w:bz2"),
    ("t.tar.xz", "w:xz"),
]


def _add(tf: tarfile.TarFile, name: str, data: bytes | None = None, *,
         kind: bytes = tarfile.REGTYPE, linkname: str = "") -> None:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mtime = 1_700_000_000
    info.linkname = linkname
    if data is not None:
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    else:
        tf.addfile(info)


def _make(tmp_path: Path, name: str = "t.tar.gz", mode: str = "w:gz") -> Path:
    """Archive with ./-prefixed names, an implied directory and a symlink."""
    path = tmp_path / name
    with tarfile.open(path, mode) as tf:
        _add(tf, "./a.txt", b"alpha")
        _add(tf, "./dir", kind=tarfile.DIRTYPE)
        _add(tf, "./dir/b.txt", b"bravo")
        _add(tf, "implied/sub/c.txt", b"charlie")  # no directory entries
        _add(tf, "dir/link", kind=tarfile.SYMTYPE, linkname="b.txt")
        _add(tf, ".hidden", b"h")
    return path


def _root(archive: Path, *parts: str) -> VfsPath:
    return VfsPath(scheme="tar", root=str(archive), parts=parts)


def _names(archive: Path, *parts: str) -> set[str]:
    return {e.name for e in TarProvider().scan(
        _root(archive, *parts), include_parent=False, show_hidden=True)}


def _read(archive: Path, *parts: str) -> bytes:
    with TarProvider().open_read(_root(archive, *parts)) as fh:
        return fh.read()


class TestHelpers:
    def test_suffixes(self):
        assert looks_tar("x.TAR.GZ") and looks_tar("x.tgz") and looks_tar("x.tar")
        assert not looks_tar("x.gz") and not looks_tar("x.zip")
        assert compression_for_name("x.tbz2") == "bz2"
        assert compression_for_name("x.txz") == "xz"
        assert compression_for_name("x.tar") == ""

    def test_protocol_and_registry(self):
        assert isinstance(TarProvider(), VfsProvider)
        assert "tar" in default_registry().schemes()


@pytest.mark.parametrize("name,mode", FLAVOURS)
class TestBrowse:
    def test_root_listing(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        assert _names(arc) == {"a.txt", "dir", "implied", ".hidden"}

    def test_implied_and_dot_prefixed_dirs(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        assert _names(arc, "dir") == {"b.txt", "link"}
        assert _names(arc, "implied", "sub") == {"c.txt"}
        p = TarProvider()
        assert p.is_dir(_root(arc, "implied"))
        assert not p.is_dir(_root(arc, "a.txt"))

    def test_read_members(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        assert _read(arc, "a.txt") == b"alpha"
        assert _read(arc, "implied", "sub", "c.txt") == b"charlie"
        assert _read(arc, "dir", "link") == b"bravo"  # symlink resolved in-archive


class TestBrowseDetails:
    def test_hidden_filtered_by_default(self, tmp_path):
        arc = _make(tmp_path)
        names = {e.name for e in TarProvider().scan(_root(arc), include_parent=False)}
        assert ".hidden" not in names

    def test_parent_entry_leaves_archive(self, tmp_path):
        arc = _make(tmp_path)
        first = TarProvider().scan(_root(arc), include_parent=True)[0]
        assert first.is_parent
        assert first.loc == VfsPath.local(tmp_path)

    def test_symlink_flag_and_sizes(self, tmp_path):
        arc = _make(tmp_path)
        rows = {e.name: e for e in TarProvider().scan(
            _root(arc, "dir"), include_parent=False)}
        assert rows["link"].is_symlink
        assert rows["b.txt"].size == 5
        assert rows["b.txt"].mtime == 1_700_000_000

    def test_unsafe_names_skipped(self, tmp_path):
        arc = tmp_path / "evil.tar"
        with tarfile.open(arc, "w") as tf:
            _add(tf, "../escape.txt", b"x")
            _add(tf, "ok/../../up.txt", b"x")
            _add(tf, "/abs/root.txt", b"r")
            _add(tf, "fine.txt", b"f")
        assert _names(arc) == {"abs", "fine.txt"}  # leading "/" dropped, ".." gone

    def test_reading_a_directory_fails(self, tmp_path):
        arc = _make(tmp_path)
        with pytest.raises(IsADirectoryError):
            TarProvider().open_read(_root(arc, "dir"))

    def test_missing_member(self, tmp_path):
        arc = _make(tmp_path)
        with pytest.raises(FileNotFoundError):
            TarProvider().open_read(_root(arc, "nope"))

    def test_corrupt_archive_raises_oserror(self, tmp_path):
        arc = tmp_path / "bad.tar.gz"
        arc.write_bytes(b"\x1f\x8b" + b"garbage" * 50)
        with pytest.raises(OSError):
            TarProvider().scan(_root(arc))

    def test_empty_file_is_empty_archive(self, tmp_path):
        arc = tmp_path / "empty.tar"
        arc.touch()
        assert TarProvider().scan(_root(arc), include_parent=False) == []

    def test_concurrent_readers(self, tmp_path):
        arc = _make(tmp_path)
        p = TarProvider()
        with p.open_read(_root(arc, "a.txt")) as one, \
                p.open_read(_root(arc, "dir", "b.txt")) as two:
            assert two.read() == b"bravo"
            assert one.read() == b"alpha"


@pytest.mark.parametrize("name,mode", FLAVOURS)
class TestWrite:
    def test_copy_in_and_out(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        src = tmp_path / "src"
        (src / "deep" / "empty").mkdir(parents=True)
        (src / "deep" / "f.txt").write_text("file")
        (tmp_path / "solo.txt").write_text("solo")
        reg = default_registry()
        res = transfer(reg, [VfsPath.local(src), VfsPath.local(tmp_path / "solo.txt")],
                       _root(arc, "dir"), mode="copy")
        assert not res.errors
        assert _names(arc, "dir") == {"b.txt", "link", "src", "solo.txt"}
        assert _names(arc, "dir", "src", "deep") == {"empty", "f.txt"}
        assert _read(arc, "dir", "solo.txt") == b"solo"
        # Compression is kept: tarfile can still open it with the original mode.
        with tarfile.open(arc, "r:" + (mode.partition(":")[2] or "")):
            pass

        out = tmp_path / "out"
        out.mkdir()
        res = transfer(reg, [_root(arc, "dir")], VfsPath.local(out), mode="copy")
        assert not res.errors
        assert (out / "dir" / "src" / "deep" / "f.txt").read_text() == "file"
        assert (out / "dir" / "src" / "deep" / "empty").is_dir()
        assert (out / "dir" / "link").read_bytes() == b"bravo"

    def test_append_refuses_existing(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        with pytest.raises(FileExistsError):
            TarProvider().open_write(_root(arc, "a.txt"))

    def test_overwrite_replaces_member(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        p = TarProvider()
        with p.open_write(_root(arc, "a.txt"), overwrite=True) as w:
            w.write(b"edited")
        assert _read(arc, "a.txt") == b"edited"
        with tarfile.open(arc) as tf:  # replaced, not duplicated
            assert [n for n in tf.getnames() if n.endswith("a.txt")] == ["a.txt"]
        assert _read(arc, "dir", "b.txt") == b"bravo"  # others untouched

    def test_mkdir_and_delete(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        p = TarProvider()
        assert not p.mkdir(_root(arc), "newdir").errors
        assert not p.mkdir(_root(arc), "newdir").errors  # tolerated twice
        assert p.is_dir(_root(arc, "newdir"))
        res = p.delete([_root(arc, "dir"), _root(arc, "a.txt")])
        assert not res.errors
        assert _names(arc) == {"implied", ".hidden", "newdir"}

    def test_mkdir_over_file_is_an_error(self, tmp_path, name, mode):
        arc = _make(tmp_path, name, mode)
        assert TarProvider().mkdir(_root(arc), "a.txt").errors

    def test_edit_seen_by_same_provider(self, tmp_path, name, mode):
        # The provider caches the index and a shared read handle; a write must
        # invalidate both, even when the archive's size/mtime would not change.
        arc = _make(tmp_path, name, mode)
        p = TarProvider()
        assert p.open_read(_root(arc, "a.txt")).read() == b"alpha"
        with p.open_write(_root(arc, "a.txt"), overwrite=True) as w:
            w.write(b"ALPHA")
        with p.open_read(_root(arc, "a.txt")) as fh:
            assert fh.read() == b"ALPHA"


class TestResolveTarget:
    @pytest.mark.parametrize("spec,fname,comp", [
        ("fresh", "fresh.tar", ""),
        ("fresh.tgz", "fresh.tgz", "gz"),
        ("fresh.tar.xz", "fresh.tar.xz", "xz"),
    ])
    def test_creates_empty_archive(self, tmp_path, spec, fname, comp):
        loc = TarProvider().resolve_target(spec, base=VfsPath.local(tmp_path))
        assert loc == _root(tmp_path / fname)
        assert TarProvider().scan(loc, include_parent=False) == []
        with tarfile.open(tmp_path / fname, "r:" + comp):
            pass

    def test_opens_existing(self, tmp_path):
        arc = _make(tmp_path)
        loc = TarProvider().resolve_target("t.tar.gz", base=VfsPath.local(tmp_path))
        assert loc == _root(arc)
        assert "a.txt" in _names(arc)

    def test_not_inside_another_archive(self, tmp_path):
        assert TarProvider().resolve_target("x.tar", base=_root(tmp_path / "y.tar")) is None


class TestExtractionCost:
    def test_many_members_extract_in_one_pass(self, tmp_path):
        """Reading members in archive order reuses one decompression stream;
        reopening per member would decompress the prefix every time."""
        arc = tmp_path / "many.tar.gz"
        blob = bytes(range(256)) * 400  # ~100 KiB, compresses poorly enough
        with tarfile.open(arc, "w:gz") as tf:
            for i in range(300):
                _add(tf, f"d/f{i:03}.bin", blob)
        out = tmp_path / "out"
        out.mkdir()
        t0 = time.perf_counter()
        res = transfer(default_registry(), [_root(arc, "d")], VfsPath.local(out),
                       mode="copy")
        elapsed = time.perf_counter() - t0
        assert not res.errors
        assert len(list((out / "d").iterdir())) == 300
        assert elapsed < 10, f"extraction took {elapsed:.1f}s"


class TestPack:
    @pytest.mark.parametrize("fmt", ["tar", "tar.gz", "tar.xz", "tar.bz2"])
    def test_pack_roundtrip(self, tmp_path, fmt):
        src = tmp_path / "src"
        (src / "empty").mkdir(parents=True)
        (src / "keep.txt").write_text("keep")
        (src / "skip.log").write_text("skip")
        dest = tmp_path / f"out.{fmt}"
        res = pack_paths([src], dest, base=tmp_path, fmt=fmt, level=0,
                         exclude=("*.log",), on_status=lambda _s: None)
        assert not res.errors and res.succeeded == [dest]
        with tarfile.open(dest) as tf:
            assert sorted(tf.getnames()) == ["src", "src/empty", "src/keep.txt"]
        assert _read(dest, "src", "keep.txt") == b"keep"

    def test_pack_refuses_existing(self, tmp_path):
        (tmp_path / "f").write_text("x")
        dest = tmp_path / "o.tar"
        dest.write_text("old")
        res = pack_paths([tmp_path / "f"], dest, base=tmp_path, fmt="tar")
        assert res.errors and dest.read_text() == "old"

    def test_pack_cancel_removes_partial(self, tmp_path):
        import threading

        (tmp_path / "f").write_bytes(b"x" * 100_000)
        ev = threading.Event()
        ev.set()
        dest = tmp_path / "o.tar.gz"
        res = pack_paths([tmp_path / "f"], dest, base=tmp_path, fmt="tar.gz",
                         cancel_event=ev)
        assert res.cancelled and not dest.exists()


class TestPanelEntersTar:
    @pytest.mark.parametrize("name,mode", [("t.tar", "w"), ("t.tgz", "w:gz"),
                                           ("t.tar.xz", "w:xz")])
    def test_enter_and_leave(self, tmp_path, name, mode):
        from dunders.fm.file_panel import FilePanel

        _make(tmp_path, name, mode)
        panel = FilePanel(cwd=tmp_path)
        panel.refresh_listing()
        panel.cursor = next(i for i, e in enumerate(panel.entries) if e.name == name)
        panel.activate()
        assert panel.cwd_loc == _root(tmp_path / name)
        assert {e.name for e in panel.entries if not e.is_parent} >= {"a.txt", "dir"}
        panel.ascend()
        assert panel.cwd_loc == VfsPath.local(tmp_path)
        assert panel.entries[panel.cursor].name == name


class TestReviewRegressions:
    def test_dangling_link_read_is_oserror(self, tmp_path):
        arc = tmp_path / "d.tar"
        with tarfile.open(arc, "w") as tf:
            _add(tf, "ln", kind=tarfile.SYMTYPE, linkname="nope")
            _add(tf, "hl", kind=tarfile.LNKTYPE, linkname="nope")
        for name in ("ln", "hl"):
            with pytest.raises(OSError):
                TarProvider().open_read(_root(arc, name))

    @pytest.mark.parametrize("name,mode", [("h.tar", "w"), ("h.tgz", "w:gz")])
    def test_hardlink_survives_delete_and_edit_of_target(self, tmp_path, name, mode):
        arc = tmp_path / name
        with tarfile.open(arc, mode) as tf:
            _add(tf, "a", b"data")
            _add(tf, "b", kind=tarfile.LNKTYPE, linkname="a")
            _add(tf, "c", kind=tarfile.LNKTYPE, linkname="a")
        assert {e.name: e.size for e in TarProvider().scan(
            _root(arc), include_parent=False)}["b"] == 4
        p = TarProvider()
        with p.open_write(_root(arc, "a"), overwrite=True) as w:
            w.write(b"new")
        assert _read(arc, "a") == b"new"
        assert _read(arc, "b") == b"data" and _read(arc, "c") == b"data"
        assert not p.delete([_root(arc, "a")]).errors
        assert _read(arc, "b") == b"data"

    def test_aborted_overwrite_keeps_original(self, tmp_path):
        arc = _make(tmp_path)
        p = TarProvider()
        with pytest.raises(RuntimeError):
            with p.open_write(_root(arc, "a.txt"), overwrite=True) as w:
                w.write(b"half")
                raise RuntimeError("cancel")
        # The engine's cleanup delete after a cancel must not remove it either.
        assert not p.delete([_root(arc, "a.txt")]).errors
        assert _read(arc, "a.txt") == b"alpha"
        # ...but only once: a real delete afterwards works.
        p.delete([_root(arc, "a.txt")])
        assert "a.txt" not in _names(arc)

    def test_cancelled_copy_into_archive(self, tmp_path):
        import threading

        arc = _make(tmp_path)
        (tmp_path / "a.txt").write_text("replacement")
        ev = threading.Event()
        ev.set()
        res = transfer(default_registry(), [VfsPath.local(tmp_path / "a.txt")],
                       _root(arc), mode="copy", cancel_event=ev)
        assert res.cancelled
        assert _read(arc, "a.txt") == b"alpha"

    def test_plain_tar_named_like_bz2_magic_stays_plain(self, tmp_path):
        arc = tmp_path / "p.tar"
        with tarfile.open(arc, "w") as tf:
            _add(tf, "BZh91AY", b"x")
        assert TarProvider().mkdir(_root(arc), "d").errors == []
        with tarfile.open(arc, "r:") as tf:
            assert set(tf.getnames()) == {"BZh91AY", "d"}

    def test_write_into_zero_byte_tar(self, tmp_path):
        arc = tmp_path / "z.tar"
        arc.touch()
        p = TarProvider()
        assert not p.mkdir(_root(arc), "d").errors
        with p.open_write(_root(arc, "f")) as w:
            w.write(b"f")
        assert _names(arc) == {"d", "f"}

    def test_symlinked_archive_rewrites_target(self, tmp_path):
        real = _make(tmp_path)
        link = tmp_path / "link.tgz"
        link.symlink_to(real.name)
        assert not TarProvider().delete([_root(link, "a.txt")]).errors
        assert link.is_symlink()
        assert "a.txt" not in _names(real)

    def test_pack_aborts_when_file_shrinks(self, tmp_path, monkeypatch):
        import dunders.fm.actions as actions

        (tmp_path / "f").write_bytes(b"x" * 1000)
        (tmp_path / "g").write_bytes(b"y")
        orig = actions._ProgressReader.read
        monkeypatch.setattr(actions._ProgressReader, "read",
                            lambda self, n=-1: orig(self, n)[:10])
        dest = tmp_path / "o.tar"
        res = pack_paths([tmp_path / "f", tmp_path / "g"], dest, base=tmp_path,
                         fmt="tar")
        assert res.errors and not res.succeeded
        assert not dest.exists()


class TestPackNames:
    @pytest.mark.parametrize("name,fmt,expected", [
        ("foo", "tar.gz", "foo.tar.gz"),
        ("foo.tgz", "tar.gz", "foo.tgz"),
        ("foo.tar", "tar.gz", "foo.tar.gz"),
        ("foo.tgz", "zip", "foo.zip"),
        ("foo.zip", "zip", "foo.zip"),
        ("foo.tar.gz", "tar", "foo.tar"),
        ("x.v2", "7z", "x.v2.7z"),
    ])
    def test_archive_name_for(self, name, fmt, expected):
        from dunders.fm.dialogs import archive_name_for

        assert archive_name_for(name, fmt) == expected
