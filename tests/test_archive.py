"""Unit tests for annex_pl.archive."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from annex_pl import archive as arc

HAS_PIGZ = shutil.which("pigz") is not None
HAS_ZSTD = shutil.which("zstd") is not None


def _make_sample_items(tmp_path: Path) -> tuple[list[tuple[str, Path]], dict[str, bytes]]:
    src = tmp_path / "src"
    src.mkdir()
    real_target = tmp_path / "annex_object"
    real_target.write_bytes(b"annexed payload " * 128)

    link = src / "linked.bin"
    link.symlink_to(real_target)

    small = src / "alpha.txt"
    small.write_bytes(b"hello world\n")

    empty = src / "empty.dat"
    empty.write_bytes(b"")

    nested_dir = src / "sub"
    nested_dir.mkdir()
    binary = nested_dir / "data.bin"
    binary.write_bytes(bytes(range(256)) * 16)

    items = [
        ("alpha.txt", small),
        ("empty.dat", empty),
        ("linked.bin", link),
        ("sub/data.bin", binary),
    ]
    expected = {name: p.resolve().read_bytes() for name, p in items}
    return items, expected


def _assert_roundtrip(path: Path, fmt: str, expected: dict[str, bytes]) -> None:
    names = list(expected.keys())
    assert arc.verify_archive(path, fmt, names) is True
    assert arc.verify_archive(path, fmt, names[:-1]) is False
    assert arc.verify_archive(path, fmt, names + ["extra.txt"]) is False

    members = arc.archive_members(path)
    assert members == {k: len(v) for k, v in expected.items()}

    sigs = arc.iter_archive_member_sigs(path, fmt)
    expected_sigs = sorted(
        (k, len(v), hashlib.sha256(v).hexdigest()) for k, v in expected.items()
    )
    assert sorted(sigs) == expected_sigs


class TestFormatHelpers:
    def test_constants(self):
        assert arc.FORMATS == ("tar", "tar.gz", "tar.zst", "tar.xz", "zip")
        assert arc.ARCHIVE_SUFFIXES == (".tar.gz", ".tar.zst", ".tar.xz", ".tar", ".zip")
        assert arc.STREAM_BUFSIZE == 1024 * 1024
        assert arc.DEFAULT_COMPRESS_LEVELS == {
            "tar": None,
            "tar.gz": 6,
            "tar.zst": 3,
            "tar.xz": 6,
            "zip": 6,
        }
        assert arc.COMPRESS_LEVEL_RANGES == {
            "tar.gz": (1, 9),
            "tar.zst": (1, 19),
            "tar.xz": (0, 9),
            "zip": (0, 9),
        }

    @pytest.mark.parametrize(
        ("fmt", "suffix"),
        [
            ("tar", ".tar"),
            ("tar.gz", ".tar.gz"),
            ("tar.zst", ".tar.zst"),
            ("tar.xz", ".tar.xz"),
            ("zip", ".zip"),
        ],
    )
    def test_archive_suffix(self, fmt: str, suffix: str):
        assert arc.archive_suffix(fmt) == suffix

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("packed-001.tar", "tar"),
            ("packed-001.tar.gz", "tar.gz"),
            ("packed-001.tar.zst", "tar.zst"),
            ("packed-001.tar.xz", "tar.xz"),
            ("packed-001.zip", "zip"),
            ("data.tar.bz2", None),
            ("notes.txt", None),
            ("packed-001.tar.gz.bak", None),
        ],
    )
    def test_archive_fmt(self, name: str, expected: str | None):
        assert arc.archive_fmt(name) == expected

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("packed-0001.tar", True),
            ("packed-0001.tar.gz", True),
            ("packed-0001.tar.zst", True),
            ("packed-0001.tar.xz", True),
            ("packed-0001.zip", True),
            ("other-0001.tar.zst", False),
            ("packed-0001.txt", False),
            ("packed-0001.tar.bz2", False),
        ],
    )
    def test_is_packed(self, name: str, expected: bool):
        assert arc.is_packed(name) is expected

    def test_archive_members_unknown_suffix(self, tmp_path: Path):
        p = tmp_path / "unknown.bin"
        p.write_bytes(b"abc")
        assert arc.archive_members(p) == {}


class TestConfigAndParallelism:
    @pytest.mark.parametrize(
        ("val", "expected"),
        [
            (None, "auto"),
            ("auto", "auto"),
            ("  AUTO  ", "auto"),
            (0, 0),
            (1, 1),
            (3, 3),
            (19, 19),
            (-1, -1),
            ("6", 6),
            (" 12 ", 12),
        ],
    )
    def test_parse_compress_level_valid(self, val, expected):
        assert arc.parse_compress_level(val) == expected

    @pytest.mark.parametrize(
        "val",
        [True, False, 3.5, "", "fast", [], {}],
    )
    def test_parse_compress_level_invalid(self, val):
        with pytest.raises(arc.ArchiveError):
            arc.parse_compress_level(val)

    @pytest.mark.parametrize("fmt", arc.FORMATS)
    def test_resolve_compress_level_auto(self, fmt: str):
        assert arc.resolve_compress_level(fmt, "auto") == arc.DEFAULT_COMPRESS_LEVELS[fmt]
        assert arc.resolve_compress_level(fmt, None) == arc.DEFAULT_COMPRESS_LEVELS[fmt]

    @pytest.mark.parametrize("level", ["auto", 0, 1, 99, -5, "19"])
    def test_resolve_compress_level_tar_ignores_int(self, level):
        assert arc.resolve_compress_level("tar", level) is None

    def test_resolve_compress_level_invalid_format(self):
        with pytest.raises(arc.ArchiveError):
            arc.resolve_compress_level("tar.bz2", "auto")

    @pytest.mark.parametrize(
        ("fmt", "lo", "hi"),
        [
            ("tar.gz", 1, 9),
            ("tar.zst", 1, 19),
            ("tar.xz", 0, 9),
            ("zip", 0, 9),
        ],
    )
    def test_resolve_compress_level_bounds(self, fmt: str, lo: int, hi: int):
        assert arc.resolve_compress_level(fmt, lo) == lo
        assert arc.resolve_compress_level(fmt, hi) == hi
        assert arc.resolve_compress_level(fmt, str(hi)) == hi
        with pytest.raises(arc.ArchiveError):
            arc.resolve_compress_level(fmt, lo - 1)
        with pytest.raises(arc.ArchiveError):
            arc.resolve_compress_level(fmt, hi + 1)

    @pytest.mark.parametrize(
        ("val", "expected"),
        [
            (None, 0),
            (0, 0),
            ("0", 0),
            ("auto", 0),
            ("  AUTO ", 0),
            (1, 1),
            (8, 8),
            ("4", 4),
        ],
    )
    def test_parse_jobs_valid(self, val, expected):
        assert arc.parse_jobs(val) == expected

    @pytest.mark.parametrize(
        "val",
        [True, False, -1, "-2", 2.5, "", "many", []],
    )
    def test_parse_jobs_invalid(self, val):
        with pytest.raises(arc.ArchiveError):
            arc.parse_jobs(val)

    def test_effective_jobs(self, monkeypatch):
        monkeypatch.setattr(os, "cpu_count", lambda: 8)
        assert arc.effective_jobs(0) == 8
        assert arc.effective_jobs(3) == 3
        assert arc.effective_jobs(-2) == 1

        monkeypatch.setattr(os, "cpu_count", lambda: None)
        assert arc.effective_jobs(0) == 1

    @pytest.mark.parametrize(
        ("num_chunks", "jobs", "expected"),
        [
            (0, 8, (1, 8)),
            (1, 8, (1, 8)),
            (2, 8, (2, 4)),
            (3, 8, (3, 2)),
            (8, 8, (8, 1)),
            (20, 8, (8, 1)),
            (4, 1, (1, 1)),
        ],
    )
    def test_plan_parallelism(self, monkeypatch, num_chunks, jobs, expected):
        monkeypatch.setattr(os, "cpu_count", lambda: 8)
        assert arc.plan_parallelism(num_chunks, jobs) == expected


class TestRoundTrips:
    def test_hash_stream(self):
        payload = b"0123456789abcdef" * 500
        size, digest = arc.hash_stream(io.BytesIO(payload), chunk_size=128)
        assert size == len(payload)
        assert digest == hashlib.sha256(payload).hexdigest()

    @pytest.mark.parametrize("fmt", arc.FORMATS)
    def test_write_and_read_all_formats(self, tmp_path: Path, fmt: str):
        if fmt == "tar.zst" and not HAS_ZSTD and not arc.has_stdlib_zstd():
            pytest.skip("neither zstd CLI nor Python 3.14 stdlib zstd available")
        items, expected = _make_sample_items(tmp_path)
        out = tmp_path / f"packed-001{arc.archive_suffix(fmt)}"
        arc.write_archive(out, items, fmt)
        _assert_roundtrip(out, fmt, expected)

        # Confirm symlinks were dereferenced and stored as regular files.
        if fmt != "zip":
            with arc.open_tar_read(out, fmt) as t:
                by_name = {m.name: m for m in t}
                assert by_name["linked.bin"].isfile()
                assert not by_name["linked.bin"].issym()

    def test_invalid_format_errors(self, tmp_path: Path):
        dummy = tmp_path / "x.tar.bz2"
        with pytest.raises(arc.ArchiveError):
            arc.write_archive(dummy, [], "tar.bz2")
        with pytest.raises(arc.ArchiveError):
            with arc.open_tar_read(dummy, "tar.bz2"):
                pass
        with pytest.raises(arc.ArchiveError):
            with arc.open_tar_read(dummy, "zip"):
                pass
        with pytest.raises(arc.ArchiveError):
            arc.verify_archive(dummy, "tar.bz2", [])
        with pytest.raises(arc.ArchiveError):
            arc.iter_archive_member_sigs(dummy, "tar.bz2")


class TestCliAndFallbackBackends:
    @pytest.mark.skipif(not HAS_PIGZ, reason="pigz not installed")
    def test_tar_gz_pigz_and_stdlib_cross_compat(self, tmp_path: Path, monkeypatch):
        items, expected = _make_sample_items(tmp_path)
        cli_path = tmp_path / "packed-cli.tar.gz"
        std_path = tmp_path / "packed-std.tar.gz"

        # Record pigz CLI flags.
        seen_cmds: list[list[str]] = []
        real_popen = subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", spy_popen)
        arc.write_archive(cli_path, items, "tar.gz", compress_level=1, threads=2)
        assert any(
            Path(cmd[0]).name == "pigz" and "-1" in cmd and "-p" in cmd and "2" in cmd
            for cmd in seen_cmds
        )
        _assert_roundtrip(cli_path, "tar.gz", expected)

        # Disable pigz -> stdlib fallback writes and reads pigz archive.
        monkeypatch.setattr(shutil, "which", lambda _: None)
        _assert_roundtrip(cli_path, "tar.gz", expected)
        arc.write_archive(std_path, items, "tar.gz", compress_level=5, threads=2)
        _assert_roundtrip(std_path, "tar.gz", expected)

        # Re-enable pigz -> pigz reads stdlib archive.
        monkeypatch.undo()
        _assert_roundtrip(std_path, "tar.gz", expected)

    def test_tar_gz_stdlib_only(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda _: None)
        items, expected = _make_sample_items(tmp_path)
        out = tmp_path / "packed-std.tar.gz"
        arc.write_archive(out, items, "tar.gz", compress_level=3)
        _assert_roundtrip(out, "tar.gz", expected)

    @pytest.mark.skipif(not HAS_ZSTD, reason="zstd not installed")
    def test_tar_zst_cli_args_and_roundtrip(self, tmp_path: Path, monkeypatch):
        items, expected = _make_sample_items(tmp_path)
        seen_cmds: list[list[str]] = []
        real_popen = subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", spy_popen)

        out1 = tmp_path / "packed-t2.tar.zst"
        arc.write_archive(out1, items, "tar.zst", compress_level=1, threads=2)
        assert any(
            Path(cmd[0]).name == "zstd" and "-1" in cmd and "-T2" in cmd
            for cmd in seen_cmds
        )
        _assert_roundtrip(out1, "tar.zst", expected)

        seen_cmds.clear()
        out0 = tmp_path / "packed-t0.tar.zst"
        arc.write_archive(out0, items, "tar.zst", compress_level="auto", threads=0)
        assert any(
            Path(cmd[0]).name == "zstd" and "-3" in cmd and "-T0" in cmd
            for cmd in seen_cmds
        )
        _assert_roundtrip(out0, "tar.zst", expected)

    @pytest.mark.skipif(not arc.has_stdlib_zstd(), reason="requires Python 3.14+ stdlib zstd")
    def test_tar_zst_stdlib_and_cross_compat(self, tmp_path: Path, monkeypatch):
        items, expected = _make_sample_items(tmp_path)
        cli_path = tmp_path / "packed-cli.tar.zst"
        std_path = tmp_path / "packed-std.tar.zst"

        if HAS_ZSTD:
            arc.write_archive(cli_path, items, "tar.zst", compress_level=2, threads=1)

        monkeypatch.setattr(shutil, "which", lambda _: None)
        if HAS_ZSTD:
            _assert_roundtrip(cli_path, "tar.zst", expected)
        arc.write_archive(std_path, items, "tar.zst", compress_level=2)
        _assert_roundtrip(std_path, "tar.zst", expected)

        if HAS_ZSTD:
            monkeypatch.undo()
            _assert_roundtrip(std_path, "tar.zst", expected)

    def test_tar_zst_unavailable_raises_archive_error(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda _: None)
        monkeypatch.setattr(arc, "has_stdlib_zstd", lambda: False)
        out = tmp_path / "packed.tar.zst"
        with pytest.raises(arc.ArchiveError, match=r"zstd.*3\.14"):
            arc.write_archive(out, [], "tar.zst")
        with pytest.raises(arc.ArchiveError, match=r"zstd.*3\.14"):
            with arc.open_tar_read(out, "tar.zst"):
                pass

    def test_cli_nonzero_exit_raises_archive_error(self, tmp_path: Path, monkeypatch):
        fake_tool = tmp_path / "zstd"
        fake_tool.write_text("#!/bin/sh\necho 'boom stderr' >&2\nexit 7\n")
        fake_tool.chmod(fake_tool.stat().st_mode | stat.S_IXUSR)

        monkeypatch.setattr(
            shutil, "which", lambda name: str(fake_tool) if name == "zstd" else None
        )
        src = tmp_path / "a.txt"
        src.write_bytes(b"hello")
        out = tmp_path / "packed.tar.zst"
        with pytest.raises(arc.ArchiveError, match="boom stderr"):
            arc.write_archive(out, [("a.txt", src)], "tar.zst")

    @pytest.mark.skipif(not HAS_ZSTD, reason="zstd not installed")
    def test_write_archive_missing_source_reaps_subprocess(
        self, tmp_path: Path, monkeypatch
    ):
        procs: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spy_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            procs.append(proc)
            return proc

        monkeypatch.setattr(subprocess, "Popen", spy_popen)
        out = tmp_path / "packed.tar.zst"
        with pytest.raises(FileNotFoundError):
            arc.write_archive(out, [("missing.txt", tmp_path / "nope.txt")], "tar.zst")
        assert len(procs) == 1
        assert procs[0].poll() is not None


class TestCorruptAndEarlyExit:
    def _make_corrupt_and_truncated(
        self, tmp_path: Path, fmt: str
    ) -> tuple[Path, Path]:
        src = tmp_path / f"big-{fmt}.bin"
        # Deterministic pseudo-random-ish incompressible-enough bytes so truncation
        # cuts inside payload/frame rather than trailing zero blocks.
        src.write_bytes(
            b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(4096))
        )
        good = tmp_path / f"good{arc.archive_suffix(fmt)}"
        arc.write_archive(good, [("big.bin", src)], fmt)
        raw = good.read_bytes()

        corrupt = tmp_path / f"corrupt{arc.archive_suffix(fmt)}"
        corrupt.write_bytes(b"definitely not a valid archive payload")

        truncated = tmp_path / f"truncated{arc.archive_suffix(fmt)}"
        truncated.write_bytes(raw[: max(1, len(raw) // 2)])
        return corrupt, truncated

    @pytest.mark.parametrize("use_cli", [True, False])
    def test_corrupt_and_truncated_tar_gz(
        self, tmp_path: Path, monkeypatch, use_cli: bool
    ):
        if use_cli and not HAS_PIGZ:
            pytest.skip("pigz not installed")
        if not use_cli:
            monkeypatch.setattr(shutil, "which", lambda _: None)
        corrupt, truncated = self._make_corrupt_and_truncated(tmp_path, "tar.gz")
        for p in (corrupt, truncated):
            with pytest.raises(tarfile.TarError):
                arc.iter_archive_member_sigs(p, "tar.gz")

    @pytest.mark.parametrize("use_cli", [True, False])
    def test_corrupt_and_truncated_tar_zst(
        self, tmp_path: Path, monkeypatch, use_cli: bool
    ):
        if use_cli and not HAS_ZSTD:
            pytest.skip("zstd not installed")
        if not use_cli:
            if not arc.has_stdlib_zstd():
                pytest.skip("requires Python 3.14+ stdlib zstd")
            monkeypatch.setattr(shutil, "which", lambda _: None)
        corrupt, truncated = self._make_corrupt_and_truncated(tmp_path, "tar.zst")
        for p in (corrupt, truncated):
            with pytest.raises(tarfile.TarError):
                arc.iter_archive_member_sigs(p, "tar.zst")

    @pytest.mark.parametrize(
        ("fmt", "tool_available"),
        [("tar.gz", HAS_PIGZ), ("tar.zst", HAS_ZSTD)],
    )
    def test_early_exception_terminates_subprocess(
        self, tmp_path: Path, monkeypatch, fmt: str, tool_available: bool
    ):
        if not tool_available:
            pytest.skip(f"CLI backend for {fmt} not installed")
        # Create a multi-MiB archive so the decompressor is still blocked writing
        # to the pipe when the caller raises early.
        big = tmp_path / "payload.bin"
        big.write_bytes(b"A" * (4 * 1024 * 1024))
        packed = tmp_path / f"big{arc.archive_suffix(fmt)}"
        arc.write_archive(packed, [("payload.bin", big)], fmt, compress_level=1)

        procs: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spy_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            procs.append(proc)
            return proc

        monkeypatch.setattr(subprocess, "Popen", spy_popen)

        class SentinelError(RuntimeError):
            pass

        with pytest.raises(SentinelError, match="abort early"):
            with arc.open_tar_read(packed, fmt) as t:
                first = next(iter(t))
                assert first.name == "payload.bin"
                raise SentinelError("abort early")

        assert len(procs) == 1
        proc = procs[0]
        assert proc.poll() is not None
        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
