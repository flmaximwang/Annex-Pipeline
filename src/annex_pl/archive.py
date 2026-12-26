"""Archive I/O backend with streaming zstd/pigz support and stdlib fallbacks."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

FORMATS = ("tar", "tar.gz", "tar.zst", "tar.xz", "zip")
ARCHIVE_SUFFIXES = (".tar.gz", ".tar.zst", ".tar.xz", ".tar", ".zip")
STREAM_BUFSIZE = 1024 * 1024
DEFAULT_COMPRESS_LEVELS: dict[str, int | None] = {
    "tar": None,
    "tar.gz": 6,
    "tar.zst": 3,
    "tar.xz": 6,
    "zip": 6,
}
COMPRESS_LEVEL_RANGES: dict[str, tuple[int, int]] = {
    "tar.gz": (1, 9),
    "tar.zst": (1, 19),
    "tar.xz": (0, 9),
    "zip": (0, 9),
}

_NO_ZSTD_MSG = "tar.zst requires the `zstd` command on PATH (or Python 3.14+)"
_DRAIN_CHUNK = 65536


class ArchiveError(Exception):
    """Raised on invalid archive configuration or archive I/O failures."""


def archive_suffix(fmt: str) -> str:
    return ".zip" if fmt == "zip" else f".{fmt}"


def archive_fmt(name: str) -> str | None:
    for suffix in ARCHIVE_SUFFIXES:
        if name.endswith(suffix):
            return suffix[1:]
    return None


def is_packed(name: str) -> bool:
    return name.startswith("packed-") and archive_fmt(name) is not None


def parse_compress_level(val) -> int | str:
    if val is None:
        return "auto"
    if isinstance(val, bool):
        raise ArchiveError(f"invalid compress_level {val!r}: expected int or 'auto'")
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.lower() == "auto":
            return "auto"
        try:
            return int(s)
        except ValueError as exc:
            raise ArchiveError(
                f"invalid compress_level {val!r}: expected int or 'auto'"
            ) from exc
    raise ArchiveError(f"invalid compress_level {val!r}: expected int or 'auto'")


def resolve_compress_level(fmt: str, level: int | str) -> int | None:
    norm = parse_compress_level(level)
    if fmt not in FORMATS:
        raise ArchiveError(
            f"unsupported format {fmt!r}: choose from {', '.join(FORMATS)}"
        )
    if fmt == "tar":
        return None
    if norm == "auto":
        return DEFAULT_COMPRESS_LEVELS[fmt]
    lo, hi = COMPRESS_LEVEL_RANGES[fmt]
    if not (lo <= norm <= hi):
        raise ArchiveError(
            f"compress_level {norm} out of range for {fmt}: expected {lo}..{hi} or 'auto'"
        )
    return norm


def parse_jobs(val) -> int:
    if val is None:
        return 0
    if isinstance(val, bool):
        raise ArchiveError(f"invalid jobs {val!r}: expected non-negative int or 'auto'")
    if isinstance(val, int):
        if val < 0:
            raise ArchiveError(
                f"invalid jobs {val!r}: expected non-negative int or 'auto'"
            )
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.lower() == "auto":
            return 0
        try:
            n = int(s)
        except ValueError as exc:
            raise ArchiveError(
                f"invalid jobs {val!r}: expected non-negative int or 'auto'"
            ) from exc
        if n < 0:
            raise ArchiveError(
                f"invalid jobs {val!r}: expected non-negative int or 'auto'"
            )
        return n
    raise ArchiveError(f"invalid jobs {val!r}: expected non-negative int or 'auto'")


def effective_jobs(jobs: int) -> int:
    if jobs == 0:
        return max(1, os.cpu_count() or 1)
    return max(1, jobs)


def plan_parallelism(num_chunks: int, jobs: int) -> tuple[int, int]:
    budget = effective_jobs(jobs)
    workers = max(1, min(budget, max(1, num_chunks)))
    compressor_threads = max(1, budget // workers)
    return (workers, compressor_threads)


def has_stdlib_zstd() -> bool:
    return hasattr(tarfile.TarFile, "zstopen")


def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _write_tar_via_cli(
    archive: Path,
    items: list[tuple[str, Path]],
    cmd: list[str],
    tool_name: str,
) -> None:
    with archive.open("wb") as out_f:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=out_f,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stderr is not None
        tar_obj: tarfile.TarFile | None = None
        try:
            tar_obj = tarfile.open(
                fileobj=proc.stdin, mode="w|", bufsize=STREAM_BUFSIZE
            )
            for name, p in items:
                tar_obj.add(p.resolve(), arcname=name)
            tar_obj.close()
            tar_obj = None
            proc.stdin.close()
        except BaseException:
            if tar_obj is not None:
                try:
                    tar_obj.close()
                except OSError:
                    pass
            if not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.stderr.close()
            except OSError:
                pass
            _terminate_proc(proc)
            raise
        try:
            stderr_data = proc.stderr.read()
        finally:
            proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            msg = stderr_data.decode("utf-8", errors="replace").strip()
            detail = msg or f"exit {rc}"
            raise ArchiveError(
                f"{tool_name} failed writing {archive.name}: {detail}"
            )


def write_archive(
    archive: Path,
    items: list[tuple[str, Path]],
    fmt: str,
    compress_level: int | str = "auto",
    threads: int = 0,
) -> None:
    """Write (archive member name, source path) pairs.

    Sources are resolved so that annex pointer symlinks contribute their content
    instead of being stored as symlinks.
    """
    level = resolve_compress_level(fmt, compress_level)
    if fmt == "zip":
        with zipfile.ZipFile(
            archive, "w", zipfile.ZIP_DEFLATED, compresslevel=level
        ) as z:
            for name, p in items:
                z.write(p.resolve(), name)
    elif fmt == "tar":
        with tarfile.open(archive, "w", bufsize=STREAM_BUFSIZE) as t:
            for name, p in items:
                t.add(p.resolve(), arcname=name)
    elif fmt == "tar.xz":
        with tarfile.open(
            archive, "w:xz", preset=level, bufsize=STREAM_BUFSIZE
        ) as t:
            for name, p in items:
                t.add(p.resolve(), arcname=name)
    elif fmt == "tar.gz":
        pigz = shutil.which("pigz")
        if pigz:
            cmd = [pigz, "-c", f"-{level}"]
            if threads > 0:
                cmd.extend(["-p", str(threads)])
            _write_tar_via_cli(archive, items, cmd, "pigz")
        else:
            with tarfile.open(
                archive, "w:gz", compresslevel=level, bufsize=STREAM_BUFSIZE
            ) as t:
                for name, p in items:
                    t.add(p.resolve(), arcname=name)
    elif fmt == "tar.zst":
        zstd = shutil.which("zstd")
        if zstd:
            tflag = f"-T{threads if threads > 0 else 0}"
            cmd = [zstd, "-q", "-c", f"-{level}", tflag]
            _write_tar_via_cli(archive, items, cmd, "zstd")
        elif has_stdlib_zstd():
            with tarfile.open(
                archive, "w:zst", level=level, bufsize=STREAM_BUFSIZE
            ) as t:
                for name, p in items:
                    t.add(p.resolve(), arcname=name)
        else:
            raise ArchiveError(_NO_ZSTD_MSG)


@contextmanager
def _open_tar_via_cli(
    path: Path, cmd: list[str], tool_name: str
) -> Iterator[tarfile.TarFile]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    tar_obj: tarfile.TarFile | None = None
    failed = False
    try:
        tar_obj = tarfile.open(
            fileobj=proc.stdout, mode="r|", bufsize=STREAM_BUFSIZE
        )
        yield tar_obj
    except BaseException:
        failed = True
        raise
    finally:
        close_err: BaseException | None = None
        if tar_obj is not None:
            try:
                tar_obj.close()
            except BaseException as exc:
                if not failed:
                    close_err = exc
                    failed = True
        if not failed:
            try:
                while proc.stdout.read(_DRAIN_CHUNK):
                    pass
            except BaseException as exc:
                close_err = exc
                failed = True
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        else:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if failed:
            try:
                proc.stderr.close()
            except OSError:
                pass
            _terminate_proc(proc)
            if close_err is not None:
                raise close_err
        else:
            try:
                stderr_data = proc.stderr.read()
            finally:
                proc.stderr.close()
            rc = proc.wait()
            if rc != 0:
                msg = stderr_data.decode("utf-8", errors="replace").strip()
                detail = msg or f"exit {rc}"
                raise tarfile.ReadError(
                    f"{tool_name} failed for {path.name}: {detail}"
                )


@contextmanager
def _open_tar_stdlib(path: Path, mode: str, fmt: str) -> Iterator[tarfile.TarFile]:
    try:
        with tarfile.open(path, mode, bufsize=STREAM_BUFSIZE) as t:
            yield t
    except EOFError as exc:
        raise tarfile.ReadError(
            f"truncated {fmt} archive {path.name}: {exc}"
        ) from exc


@contextmanager
def open_tar_read(path: Path, fmt: str) -> Iterator[tarfile.TarFile]:
    """Open a tar archive for single-pass forward iteration."""
    if fmt == "tar":
        with tarfile.open(path, "r:", bufsize=STREAM_BUFSIZE) as t:
            yield t
    elif fmt == "tar.xz":
        with _open_tar_stdlib(path, "r:xz", fmt) as t:
            yield t
    elif fmt == "tar.gz":
        pigz = shutil.which("pigz")
        if pigz:
            with _open_tar_via_cli(path, [pigz, "-dc", str(path)], "pigz") as t:
                yield t
        else:
            with _open_tar_stdlib(path, "r:gz", fmt) as t:
                yield t
    elif fmt == "tar.zst":
        zstd = shutil.which("zstd")
        if zstd:
            with _open_tar_via_cli(
                path, [zstd, "-q", "-dc", str(path)], "zstd"
            ) as t:
                yield t
        elif has_stdlib_zstd():
            with _open_tar_stdlib(path, "r:zst", fmt) as t:
                yield t
        else:
            raise ArchiveError(_NO_ZSTD_MSG)
    else:
        raise ArchiveError(f"unsupported tar format {fmt!r}")


def verify_archive(archive: Path, fmt: str, names: list[str]) -> bool:
    if fmt not in FORMATS:
        raise ArchiveError(
            f"unsupported format {fmt!r}: choose from {', '.join(FORMATS)}"
        )
    if fmt == "zip":
        with zipfile.ZipFile(archive) as z:
            got = z.namelist()
    else:
        with open_tar_read(archive, fmt) as t:
            got = [m.name for m in t]
    return sorted(got) == sorted(names)


def archive_members(path: Path) -> dict[str, int]:
    fmt = archive_fmt(path.name)
    if fmt is None:
        return {}
    if fmt == "zip":
        with zipfile.ZipFile(path) as z:
            return {
                i.filename: i.file_size
                for i in z.infolist()
                if not i.is_dir() and not stat.S_ISLNK(i.external_attr >> 16)
            }
    with open_tar_read(path, fmt) as t:
        return {m.name: m.size for m in t if m.isfile()}


def hash_stream(stream, chunk_size: int = 65536) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        h.update(chunk)
    return total, h.hexdigest()


def iter_archive_member_sigs(
    archive: Path, fmt: str
) -> list[tuple[str, int, str]]:
    """Return [(member_name, size, sha256)] for regular file members inside archive."""
    if fmt not in FORMATS:
        raise ArchiveError(
            f"unsupported format {fmt!r}: choose from {', '.join(FORMATS)}"
        )
    src_path = archive.resolve()
    out: list[tuple[str, int, str]] = []
    if fmt == "zip":
        with zipfile.ZipFile(src_path) as z:
            for info in z.infolist():
                if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
                    continue
                with z.open(info) as f:
                    sz, digest = hash_stream(f)
                out.append((info.filename, sz, digest))
    else:
        with open_tar_read(src_path, fmt) as t:
            for m in t:
                if not m.isfile():
                    continue
                f = t.extractfile(m)
                if f is None:
                    continue
                with f:
                    sz, digest = hash_stream(f)
                out.append((m.name, sz, digest))
    return out
