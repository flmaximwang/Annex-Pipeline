"""annex-pl: manage data-heavy design pipelines with git-annex.

Layout produced::

    <repo>/
      .gitattributes                 # data/ folders go into annex
      pipelines/
        <pipeline>/
          README.md
          pipeline.toml              # ordered procedure list
          01-<procedure>/
            scripts/ node/ data/ report/ README.md
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path, PurePosixPath

from annex_pl.archive import (
    ArchiveError,
    FORMATS,
    archive_fmt,
    archive_members,
    archive_suffix,
    effective_jobs,
    hash_stream,
    is_packed,
    iter_archive_member_sigs,
    open_tar_read,
    parse_compress_level,
    parse_jobs,
    plan_parallelism,
    resolve_compress_level,
    verify_archive,
    write_archive,
)

PIPELINES_DIR = "pipelines"
PROCEDURE_SUBDIRS = ("scripts", "library", "node", "data", "report")
GITATTRIBUTES_LINES = (
    "# annex-pl: everything under a data/ folder is stored in git-annex",
    "**/data/** annex.largefiles=anything",
    "**/data/.gitkeep annex.largefiles=nothing",
    "# annex-pl: pack bookkeeping stays in plain git so it can be grepped",
    "**/data/**/packed-index.json annex.largefiles=nothing",
)
GITIGNORE_LINES = (
    "# annex-pl: data/ folders are git-annex managed, so they must not be ignored",
    "!**/data/",
    "!**/data/**",
)
CONFIG_NAME = "config.toml"
INDEX_NAME = "packed-index.json"
# keys from before the min/max split; None means the setting no longer exists
_LEGACY_PACK_KEYS = {
    "max_size": None,
    "group_by_size": None,
    "target_size": "max_pack_size",
    "target_files": "max_pack_files",
    "min_files": "min_pack_files",
}
PACK_DEFAULTS = {
    "min_pack_files": 100,  # pack a directory holding at least this many direct entries (A/B)
    "min_pack_size": -1,  # ... or at least this many bytes (-1 disables size threshold)
    "max_pack_files": 1000,  # no archive holds more files than this (-1 = unlimited)
    "max_pack_size": "256MiB",  # ... and none is larger than this uncompressed (-1 = unlimited)
    "format": "tar.zst",  # tar | tar.gz | tar.zst | tar.xz | zip
    "compress_level": "auto",  # "auto" (zstd=3, gzip=6, xz=6, zip=6) or integer level
    "jobs": 0,  # 0 = auto (CPU cores), 1 = single worker
    "delete_originals": False,  # remove packed files after the archive is verified
}
CONFIG_TEMPLATE = """# annex-pl configuration
# [pack] defaults for `annex-pl pack` (-1 disables any threshold or limit)

[pack]
min_pack_files = 100      # pack a dir with at least this many direct entries (A/B)
min_pack_size = -1        # ... or at least this much data (-1 = disabled)
max_pack_files = 1000     # stop an archive at this file count (-1 = unlimited)
max_pack_size = "256MiB"  # ... or at this uncompressed size (-1 = unlimited)
format = "tar.zst"        # tar | tar.gz | tar.zst | tar.xz | zip
compress_level = "auto"   # "auto" (zstd=3, gzip=6, xz=6, zip=6) or integer level
jobs = 0                  # 0 = auto (CPU cores), 1 = single worker
delete_originals = false  # remove originals once the archive is verified
"""
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgGtT]?)(?:i?[bB])?\s*$")
_SIZE_MULT = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}

MAIN_SH_TEMPLATE = """#!/usr/bin/env bash
# Orchestrator for procedure "{name}" (pipeline "{pipeline}").
# Call the other scripts in this folder in order; inputs/outputs live in
# ../node (small key data) and ../data (bulk data, annex), reports in ../report.
set -euo pipefail
cd "$(dirname "$0")"

# ./step1.sh
# ./step2.sh
"""

README_TEMPLATE = """# {name}

Pipeline: {pipeline}

## Purpose

(Describe what this procedure does.)

## Layout

- `scripts/`: scripts that record the actual operations; `main.sh` is the orchestrator that runs them in order.
- `library/`: modules shared between the scripts (import/source them from `scripts/`).
- `node/`: small-size, important node data (committed to git directly).
- `data/`: bulk scan data, synced with git-annex.
- `report/`: data analysis reports.
- `README.md`: this file, the description of the procedure.
"""

PIPELINE_README_TEMPLATE = """# {name}

## Purpose

(Describe the goal of this pipeline.)

## Procedures

Ordered list lives in `pipeline.toml`; each procedure folder (`NN-<name>/`)
holds `scripts/` (with `main.sh` orchestrator), `library/` (modules shared
between scripts), `node/`, `data/` (annex),
`report/` and its own `README.md`.
"""

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class AnnexPlError(Exception):
    pass


def _run(args: list[str], cwd: Path) -> None:
    try:
        subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise AnnexPlError(f"command not found: {args[0]}")
    except subprocess.CalledProcessError as e:
        raise AnnexPlError(f"{' '.join(args)} failed: {e.stderr.strip()}")


def _check_name(kind: str, name: str) -> None:
    if not NAME_RE.match(name):
        raise AnnexPlError(
            f"invalid {kind} name {name!r}: use letters, digits, '.', '_', '-'"
        )


def find_root(start: Path) -> Path:
    """Nearest ancestor holding a .gitattributes written by `init` and a .git."""
    for p in [start, *start.parents]:
        if (p / ".git").exists() and (p / PIPELINES_DIR).is_dir():
            return p
    raise AnnexPlError("not in an annex-pl repository (run `annex-pl init` first)")


def cmd_init(path: Path, annex: bool = True) -> str:
    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").exists():
        _run(["git", "init", "-b", "main"], path)
    if annex and not (path / ".git" / "annex").exists():
        _run(["git", "annex", "init", "annex-pl"], path)
    _append_lines(path / ".gitattributes", GITATTRIBUTES_LINES)
    _append_lines(path / ".gitignore", GITIGNORE_LINES)
    (path / PIPELINES_DIR).mkdir(exist_ok=True)
    keep = path / PIPELINES_DIR / ".gitkeep"
    keep.touch()
    cfg = path / CONFIG_NAME
    if not cfg.exists():
        cfg.write_text(CONFIG_TEMPLATE)
    return f"initialized annex-pl repository at {path}"


def _append_lines(target: Path, lines: tuple[str, ...]) -> None:
    """Append the lines a repo still lacks; keep existing content untouched."""
    existing = target.read_text().splitlines() if target.exists() else []
    missing = [line for line in lines if line not in existing]
    if missing:
        target.write_text("\n".join(existing + missing) + "\n")


def cmd_pipeline_add(root: Path, name: str) -> str:
    _check_name("pipeline", name)
    pdir = root / PIPELINES_DIR / name
    if pdir.exists():
        raise AnnexPlError(f"pipeline {name!r} already exists")
    pdir.mkdir(parents=True)
    (pdir / "README.md").write_text(PIPELINE_README_TEMPLATE.format(name=name))
    (pdir / "pipeline.toml").write_text(f'name = "{name}"\nprocedures = []\n')
    return f"added pipeline {name} at {pdir.relative_to(root)}"


def _read_procedures(toml: Path) -> list[str]:
    m = re.search(r"procedures\s*=\s*\[(.*?)\]", toml.read_text(), re.S)
    return re.findall(r'"([^"]+)"', m.group(1)) if m else []


def _write_procedures(toml: Path, name: str, procs: list[str]) -> None:
    body = "".join(f'  "{p}",\n' for p in procs)
    toml.write_text(f'name = "{name}"\nprocedures = [\n{body}]\n')


def cmd_procedure_add(root: Path, pipeline: str, name: str) -> str:
    _check_name("procedure", name)
    pdir = root / PIPELINES_DIR / pipeline
    toml = pdir / "pipeline.toml"
    if not toml.exists():
        raise AnnexPlError(f"pipeline {pipeline!r} not found (use `annex-pl pipeline add`)")
    procs = _read_procedures(toml)
    if any(p.split("-", 1)[1] == name for p in procs):
        raise AnnexPlError(f"procedure {name!r} already exists in {pipeline!r}")
    folder = f"{len(procs) + 1:02d}-{name}"
    sdir = pdir / folder
    for sub in PROCEDURE_SUBDIRS:
        (sdir / sub).mkdir(parents=True)
        if sub == "scripts":
            main_sh = sdir / sub / "main.sh"
            main_sh.write_text(MAIN_SH_TEMPLATE.format(name=name, pipeline=pipeline))
            main_sh.chmod(0o755)
        else:
            (sdir / sub / ".gitkeep").touch()
    (sdir / "README.md").write_text(
        README_TEMPLATE.format(name=name, pipeline=pipeline)
    )
    _write_procedures(toml, pipeline, procs + [folder])
    return f"added procedure {folder} to {pipeline}"


DEFAULT_MAX_FILES = 10_000


def _count_files(top: Path, limit: int | None) -> int:
    """Count files (symlinks included, not followed) under top; stop at limit+1 when limited."""
    n = 0
    stack = [top]
    while stack:
        with os.scandir(stack.pop()) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
                elif e.name != ".gitkeep":
                    n += 1
                    if limit is not None and limit >= 0 and n > limit:
                        return n
    return n


def cmd_check(root: Path, max_files: int, max_total: int | None = None) -> tuple[bool, str]:
    """Safety check before `git annex add`: no data/ folder, and not the whole
    tree, may hold too many files - past that point the repository itself breaks."""
    max_files = _parse_limit_count(max_files, "--max-files")
    if max_total is not None:
        max_total = _parse_limit_count(max_total, "--max-total-files")
    lines, bad, total = [], False, 0
    data_dirs = sorted(
        d for d in (root / PIPELINES_DIR).rglob("data") if d.is_dir()
    )
    for d in data_dirs:
        n = _count_files(d, None if max_files < 0 else max_files)
        total += n
        rel = d.relative_to(root)
        if max_files >= 0 and n > max_files:
            bad = True
            lines.append(f"FAIL {rel}: more than {max_files} files")
        else:
            lines.append(f"ok   {rel}: {n} files")
    if max_total is not None:
        if max_total < 0:
            lines.append(f"ok   total: {total} files in data/ (unlimited)")
        elif total > max_total:
            bad = True
            lines.append(f"FAIL total: {total} files in data/ (limit {max_total})")
        else:
            lines.append(f"ok   total: {total} files in data/ (limit {max_total})")
    if bad:
        lines.append(
            "too many files in data/ will cripple the git repository; pack them "
            "into archives (tar/zip/zarr/hdf5) before `git annex add`"
        )
    elif not data_dirs:
        lines.append("no data/ folders found")
    return (not bad), "\n".join(lines)


def parse_size(text) -> int:
    m = _SIZE_RE.match(str(text))
    if not m:
        raise AnnexPlError(f"invalid size {text!r}: use e.g. 512K, 1MiB, 2G")
    return int(float(m.group(1)) * _SIZE_MULT[m.group(2).lower()])


def _parse_size_or_unlimited(val) -> int:
    if isinstance(val, bool):
        raise AnnexPlError(f"invalid size {val!r}: use -1 or e.g. 512K, 1MiB")
    if (isinstance(val, int) and val == -1) or (isinstance(val, str) and val.strip() == "-1"):
        return -1
    return parse_size(val)


def _parse_limit_count(val, name: str) -> int:
    if isinstance(val, bool):
        raise AnnexPlError(f"{name} must be >= 1 or -1")
    try:
        n = int(val)
    except (TypeError, ValueError):
        raise AnnexPlError(f"invalid {name} {val!r}: must be >= 1 or -1")
    if n == -1 or n >= 1:
        return n
    raise AnnexPlError(f"{name} must be >= 1 or -1")


def human_size(n: int) -> str:
    for unit, mult in (("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if n >= mult:
            return f"{n / mult:.1f}{unit}".replace(".0", "")
    return f"{n}B"


def load_pack_config(root: Path) -> dict:
    cfg = dict(PACK_DEFAULTS)
    path = root / CONFIG_NAME
    if path.exists():
        try:
            data = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise AnnexPlError(f"invalid {CONFIG_NAME}: {e}")
        section = {}
        for key, value in data.get("pack", {}).items():
            key = _LEGACY_PACK_KEYS.get(key, key)
            if key is None:  # dropped setting, silently ignored
                continue
            section[key] = value
        unknown = set(section) - set(PACK_DEFAULTS)
        if unknown:
            raise AnnexPlError(
                f"unknown [pack] keys in {CONFIG_NAME}: {', '.join(sorted(unknown))}"
            )
        cfg.update(section)
    if cfg["format"] not in FORMATS:
        raise AnnexPlError(f"unsupported format {cfg['format']!r}: choose from {', '.join(FORMATS)}")
    try:
        cfg["compress_level"] = parse_compress_level(cfg["compress_level"])
        resolve_compress_level(cfg["format"], cfg["compress_level"])
        cfg["jobs"] = parse_jobs(cfg["jobs"])
    except ArchiveError as e:
        raise AnnexPlError(str(e)) from e
    for key in ("min_pack_files", "max_pack_files"):
        _parse_limit_count(cfg[key], f"[pack] {key}")
    _parse_size_or_unlimited(cfg["min_pack_size"])
    _parse_size_or_unlimited(cfg["max_pack_size"])
    return cfg


def _archive_suffix(fmt: str) -> str:
    return archive_suffix(fmt)


def _is_packed(name: str) -> bool:
    return is_packed(name)


def _dir_files(d: Path) -> tuple[list[tuple[int, str, Path]], int, int]:
    """Return (size, name, path) for every regular file directly in d.

    Symlinks are followed and contribute their target's content: after
    `git annex add` the data itself is a pointer and the object behind it is what
    gets packed. Broken links are counted and skipped. `.gitkeep` and previously
    written archives are ignored.
    """
    files: list[tuple[int, str, Path]] = []
    links = broken = 0
    try:
        entries = list(os.scandir(d))
    except OSError:
        return [], 0, 1
    for e in entries:
        if e.name in (".gitkeep", INDEX_NAME) or _is_packed(e.name):
            continue
        try:
            st = e.stat()  # follows symlinks
        except OSError:
            broken += 1
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        files.append((st.st_size, e.name, Path(e.path)))
        if e.is_symlink():
            links += 1
    files.sort(key=lambda t: (t[0], t[1]))
    return files, links, broken


def _walk_dirs(root: Path, recursive: bool):
    """Yield root and (when recursive) every real subdirectory beneath it."""
    if not recursive:
        yield root
        return
    for dirpath, dirnames, _files in os.walk(root):
        dirnames.sort()
        yield Path(dirpath)


def _chunks(files, max_pack_size: int, max_pack_files: int):
    """Split by size then count: an archive stops at whichever limit comes first (-1 = unlimited)."""
    chunk, chunk_size = [], 0
    for size, name, path in files:
        hit_size = max_pack_size >= 0 and chunk_size + size > max_pack_size
        hit_files = max_pack_files >= 0 and len(chunk) >= max_pack_files
        if chunk and (hit_size or hit_files):
            yield chunk
            chunk, chunk_size = [], 0
        chunk.append((size, name, path))
        chunk_size += size
    if chunk:
        yield chunk


def _verify(archive: Path, fmt: str, names: list[str]) -> bool:
    return verify_archive(archive, fmt, names)


def _write_archive(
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
    write_archive(archive, items, fmt, compress_level=compress_level, threads=threads)


def _archive_fmt(name: str) -> str | None:
    return archive_fmt(name)


def _archive_members(path: Path) -> dict[str, int]:
    return archive_members(path)


def _archive_entry(path: Path) -> dict:
    members = _archive_members(path)
    return {"files": len(members), "bytes": sum(members.values()), "members": members}


def _load_index(d: Path) -> dict:
    """Per-directory index: which archives live here, and what each one holds."""
    index = {"version": 1, "archives": {}}
    path = d / INDEX_NAME
    if not path.exists():
        return index
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return index
    if isinstance(loaded, dict) and isinstance(loaded.get("archives"), dict):
        index["archives"] = loaded["archives"]
    return index


def _write_index(d: Path, index: dict) -> tuple[int, int]:
    """Write `packed-index.json` next to the archives; return (files, archives)."""
    index["version"] = 1
    index["generated"] = datetime.now().astimezone().isoformat(timespec="seconds")
    (d / INDEX_NAME).write_text(
        json.dumps(index, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    )
    return (
        sum(len(v.get("members", {})) for v in index["archives"].values()),
        len(index["archives"]),
    )


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _dirs_deepest_first(root: Path):
    """Yield root and its subdirectories, deepest first (children before parents)."""
    dirs = [Path(dp) for dp, _dn, _fn in os.walk(root)]
    dirs.sort(key=lambda p: (-len(p.parts), str(p)))
    yield from dirs


def _scan_subtree(d: Path) -> tuple[list[tuple[int, str, Path]], int, int]:
    """Every data file under d as (size, path-relative-to-d, absolute path).

    Archives, indexes and `.gitkeep` are skipped; symlinks (annex pointers) are
    followed and count their target's size, broken ones are counted separately.
    """
    files: list[tuple[int, str, Path]] = []
    links = broken = 0
    for dirpath, dirnames, filenames in os.walk(d):
        dirnames.sort()
        base = Path(dirpath)
        for name in sorted(filenames):
            if name in (".gitkeep", INDEX_NAME) or _is_packed(name):
                continue
            p = base / name
            link = p.is_symlink()
            try:
                st = p.stat()
            except OSError:
                broken += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if link:
                links += 1
            files.append((st.st_size, p.relative_to(d).as_posix(), p))
    return files, links, broken


def _indexed_files(pack_root: Path) -> dict[Path, int]:
    """Files already recorded by a `packed-index.json` whose archive still exists."""
    known: dict[Path, int] = {}
    for dirpath, dirnames, filenames in os.walk(pack_root):
        dirnames.sort()
        if INDEX_NAME not in filenames:
            continue
        d = Path(dirpath)
        index = _load_index(d)
        for arc, entry in index["archives"].items():
            if not _safe_is_file(d / arc):
                continue
            for member, size in entry.get("members", {}).items():
                known[d / member] = size
    return known


def _prune_empty_dirs(d: Path) -> int:
    """Remove now-empty directories below d; return how many went away."""
    removed = 0
    for dirpath, _dirnames, _filenames in os.walk(d, topdown=False):
        p = Path(dirpath)
        if p == d:
            continue
        try:
            if not any(p.iterdir()):
                p.rmdir()
                removed += 1
        except OSError:
            continue
    return removed


def _pack_one_chunk(
    archive: Path,
    items: list[tuple[str, Path]],
    fmt: str,
    compress_level: int | str | None,
    threads: int,
) -> bool:
    try:
        _write_archive(
            archive,
            items,
            fmt,
            compress_level="auto" if compress_level is None else compress_level,
            threads=threads,
        )
    except (OSError, ArchiveError) as e:
        archive.unlink(missing_ok=True)
        raise AnnexPlError(f"failed writing {archive}: {e}") from e
    try:
        ok = _verify(archive, fmt, [name for name, _p in items])
    except (OSError, ArchiveError, tarfile.TarError, zipfile.BadZipFile):
        archive.unlink(missing_ok=True)
        return False
    if not ok:
        archive.unlink(missing_ok=True)
        return False
    return True


def cmd_pack(
    root: Path,
    targets: list[str],
    cfg: dict,
    dry_run: bool = False,
    delete: bool | None = None,
    whole: bool = False,
) -> tuple[bool, str]:
    """Pack a directory's files into archives sitting in that directory.

    Directories are visited deepest first. Each directory `d` is judged by its
    direct unpacked entries (`d/entry` — direct files plus direct subdirectories
    still holding unpacked files, NOT recursive file count): `d` is packed when
    it has at least `min_pack_files` direct entries OR (when `min_pack_size >= 0`)
    at least `min_pack_size` total bytes below it. A deep directory that
    qualifies keeps its archives; leftovers bubble up until an ancestor
    qualifies. Archives stop before exceeding `max_pack_size` bytes or
    `max_pack_files` members. Members keep their path relative to the archive's
    directory, so extracting the archive in place restores the tree. Each packed
    directory gets its own `packed-index.json` mapping archive -> members.
    """
    min_pack_files = _parse_limit_count(cfg["min_pack_files"], "min_pack_files")
    min_pack_size = _parse_size_or_unlimited(cfg["min_pack_size"])
    max_pack_files = _parse_limit_count(cfg["max_pack_files"], "max_pack_files")
    max_pack_size = _parse_size_or_unlimited(cfg["max_pack_size"])
    fmt = cfg["format"]
    suffix = _archive_suffix(fmt)
    try:
        jobs = parse_jobs(cfg.get("jobs", 0))
        compress_level = resolve_compress_level(fmt, cfg.get("compress_level", "auto"))
    except ArchiveError as e:
        raise AnnexPlError(str(e)) from e
    if delete is None:
        delete = bool(cfg["delete_originals"])
    do_delete = delete

    if targets:
        roots = []
        for t in targets:
            p = Path(t)
            p = (p if p.is_absolute() else Path.cwd() / p).resolve()
            if not _safe_is_dir(p):
                raise AnnexPlError(f"not a directory: {t}")
            roots.append(p)
    else:
        roots = []
        for d in sorted((root / PIPELINES_DIR).rglob("data")):
            if _safe_is_dir(d) and not any(d.is_relative_to(r) for r in roots):
                roots.append(d)

    detail: list[str] = []
    touched = archives = skipped_dirs = failed = 0
    links = broken = 0
    indexed_dirs = indexed_files = indexed_archives = 0
    deleted = 0
    claimed: set[Path] = set()
    for pack_root in roots:
        archived = _indexed_files(pack_root)
        for d in _dirs_deepest_first(pack_root):
            found, d_links, d_broken = _scan_subtree(d)
            links += d_links
            broken += d_broken
            found = [f for f in found if f[2] not in claimed]
            present = sorted(
                p.name for p in d.iterdir() if _is_packed(p.name) and _safe_is_file(p)
            )
            if not found and not present and not _safe_exists(d / INDEX_NAME):
                continue
            rel = d.relative_to(root) if d.is_relative_to(root) else d

            index = _load_index(d)
            dirty = False
            for name in present:
                if name not in index["archives"]:
                    index["archives"][name] = _archive_entry(d / name)
                    dirty = True
            for name in [n for n in index["archives"] if n not in present]:
                del index["archives"][name]
                dirty = True

            done: list[tuple[int, str, Path]] = []
            fresh: list[tuple[int, str, Path]] = []
            for item in found:
                size, _rel, path = item
                (done if archived.get(path) == size else fresh).append(item)
            claimed.update(path for _size, _rel, path in done)

            total = sum(size for size, _rel, _path in fresh)
            direct_entries = len({mrel.split("/", 1)[0] for _size, mrel, _path in fresh})
            no_min = min_pack_files == -1 and min_pack_size == -1
            if whole and d != pack_root:
                qualifies = False
            elif no_min:
                qualifies = bool(fresh)
            else:
                count_ok = min_pack_files >= 0 and direct_entries >= min_pack_files
                size_ok = min_pack_size >= 0 and total >= min_pack_size
                qualifies = bool(fresh) and (count_ok or size_ok)
            if found and not qualifies and not no_min and not (whole and d != pack_root):
                skipped_dirs += 1

            planned: list[tuple[Path, list[tuple[int, str, Path]]]] = []
            if qualifies:
                for i, chunk in enumerate(_chunks(fresh, max_pack_size, max_pack_files), 1):
                    archive = d / (f"packed-{i:03d}" + suffix)
                    n = 2
                    while _safe_exists(archive) or archive.is_symlink():
                        archive = d / (f"packed-{i:03d}-{n}" + suffix)
                        n += 1
                    planned.append((archive, chunk))
            if dry_run:
                if qualifies:
                    detail.append(
                        f"would pack {rel}: {len(fresh)} files -> {len(planned)} archive(s)"
                    )
                    touched += 1
                    archives += len(planned)
                    # pretend the files are gone so ancestors are not counted twice
                    claimed.update(path for _size, _rel, path in fresh)
                continue

            ok_dir = True
            workers, compressor_threads = plan_parallelism(len(planned), jobs)
            chunk_args = [
                (archive, [(mrel, path) for _size, mrel, path in chunk])
                for archive, chunk in planned
            ]
            if workers <= 1 or len(chunk_args) <= 1:
                results = [
                    _pack_one_chunk(
                        archive, items, fmt, compress_level, compressor_threads
                    )
                    for archive, items in chunk_args
                ]
            else:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futures = [
                        ex.submit(
                            _pack_one_chunk,
                            archive,
                            items,
                            fmt,
                            compress_level,
                            compressor_threads,
                        )
                        for archive, items in chunk_args
                    ]
                    try:
                        results = [f.result() for f in futures]
                    except BaseException:
                        for f in futures:
                            f.cancel()
                        raise

            for (archive, chunk), ok in zip(planned, results):
                if not ok:
                    failed += 1
                    ok_dir = False
                    detail.append(f"FAIL {rel}: verification failed for {archive.name}")
                    continue
                index["archives"][archive.name] = {
                    "files": len(chunk),
                    "bytes": sum(size for size, _rel, _path in chunk),
                    "members": {mrel: size for size, mrel, _path in chunk},
                }
                dirty = True
                claimed.update(path for _size, _rel, path in chunk)
                if do_delete:
                    for _size, _rel, path in chunk:
                        path.unlink(missing_ok=True)
                    deleted += len(chunk)

            if do_delete:
                for _size, _rel, path in done:
                    path.unlink(missing_ok=True)
                    deleted += 1
                if done or planned:
                    _prune_empty_dirs(d)

            if dirty:
                n_files, n_archives = _write_index(d, index)
                indexed_dirs += 1
                indexed_files += n_files
                indexed_archives += n_archives
            if do_delete and d != pack_root and not index["archives"]:
                (d / INDEX_NAME).unlink(missing_ok=True)
            if qualifies and ok_dir:
                touched += 1
                archives += len(planned)
                detail.append(f"packed {rel}: {len(fresh)} files -> {len(planned)} archive(s)")
        if do_delete and not dry_run:
            _prune_empty_dirs(pack_root)

    lines = []
    if skipped_dirs:
        lines.append(
            f"{skipped_dirs} dir(s) below the thresholds on their own "
            "(merged into an ancestor when one qualified)"
        )
    if deleted:
        lines.append(f"{deleted} file(s) already in a verified archive were deleted")
    if links:
        lines.append(f"{links} symlink(s) followed: annex pointer content is what gets packed")
    if broken:
        lines.append(f"{broken} broken symlink(s) skipped")
    if touched and not dry_run:
        lines.insert(0, f"packed {touched} dir(s) -> {archives} archive(s)")
    elif not touched:
        lines.insert(0, "nothing to pack")
    if indexed_dirs:
        lines.append(
            f"index: {indexed_dirs} {INDEX_NAME} file(s) "
            f"({indexed_files} files, {indexed_archives} archives)"
        )
    if not dry_run and len(detail) > 40:
        lines.append(f"({len(detail)} dirs changed; per-dir detail suppressed)")
    else:
        lines.extend(detail)
    if do_delete and touched and not dry_run:
        lines.append(
            "annex pointers removed; the objects stay in .git/annex/objects until "
            "`git annex unused` + `git annex dropunused` (or `git annex drop`)"
        )
    elif touched and not dry_run:
        lines.append("originals kept; rerun with --delete once the archives look right")
    return (failed == 0), "\n".join(lines)


def _safe_member_path(base: Path, name: str) -> Path:
    p = PurePosixPath(name)
    if not name or p.is_absolute() or ".." in p.parts:
        raise AnnexPlError(f"unsafe archive member path: {name!r}")
    dest = (base / p).resolve()
    base_res = base.resolve()
    if dest != base_res and not dest.is_relative_to(base_res):
        raise AnnexPlError(f"unsafe archive member path escaping target: {name!r}")
    return dest


def _streams_equal(a, b, chunk_size: int = 65536) -> bool:
    while True:
        ca = a.read(chunk_size)
        cb = b.read(chunk_size)
        if ca != cb:
            return False
        if not ca:
            return True


def _check_existing_dest(dest: Path, expected_size: int, open_member, overwrite: bool) -> str:
    """Return 'extract', 'skip', or raise AnnexPlError on conflict."""
    if not dest.exists() and not dest.is_symlink():
        return "extract"
    if overwrite:
        return "extract"
    if dest.is_symlink() and not dest.exists():
        raise AnnexPlError(
            f"destination exists as broken symlink: {dest} (pass --overwrite to replace)"
        )
    if not dest.is_file():
        raise AnnexPlError(
            f"destination exists and is not a regular file: {dest} (pass --overwrite to replace)"
        )
    if dest.stat().st_size == expected_size:
        with open_member() as src, dest.open("rb") as dst:
            if _streams_equal(src, dst):
                return "skip"
    raise AnnexPlError(
        f"destination already exists and differs: {dest} (pass --overwrite to replace)"
    )


def _extract_archive(archive: Path, dest_dir: Path, overwrite: bool, dry_run: bool) -> int:
    """Extract and verify one archive into dest_dir; return member file count."""
    fmt = _archive_fmt(archive.name)
    if fmt is None:
        raise AnnexPlError(f"unsupported archive format: {archive.name}")
    src_path = archive.resolve()
    planned: list[tuple[str, Path, int, str, int | None]] = []

    if fmt == "zip":
        with zipfile.ZipFile(src_path) as z:
            for info in z.infolist():
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise AnnexPlError(f"unsafe symlink in archive {archive.name}: {info.filename!r}")
                dest = _safe_member_path(dest_dir, info.filename)
                if info.is_dir():
                    continue
                action = _check_existing_dest(
                    dest, info.file_size, lambda i=info: z.open(i), overwrite
                )
                mode = (info.external_attr >> 16) & 0o777
                planned.append((info.filename, dest, info.file_size, action, mode or None))
            if dry_run:
                return len(planned)
            for name, dest, size, action, mode in planned:
                if action == "skip":
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.is_symlink() or dest.exists():
                    if dest.is_dir() and not dest.is_symlink():
                        shutil.rmtree(dest)
                    else:
                        dest.unlink()
                with z.open(name) as src, dest.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                if mode:
                    try:
                        dest.chmod(mode)
                    except OSError:
                        pass
    else:
        with open_tar_read(src_path, fmt) as t:
            for m in t:
                if m.issym() or m.islnk() or not (m.isfile() or m.isdir()):
                    raise AnnexPlError(f"unsafe entry in archive {archive.name}: {m.name!r}")
                dest = _safe_member_path(dest_dir, m.name)
                if m.isdir():
                    continue
                action = _check_existing_dest(
                    dest, m.size, lambda mem=m: t.extractfile(mem), overwrite
                )
                planned.append((m.name, dest, m.size, action, m.mode & 0o777))
        if dry_run:
            return len(planned)
        if any(action != "skip" for _name, _dest, _size, action, _mode in planned):
            with open_tar_read(src_path, fmt) as t:
                idx = 0
                for m in t:
                    if not m.isfile():
                        continue
                    name, dest, _size, action, mode = planned[idx]
                    idx += 1
                    if action == "skip":
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_symlink() or dest.exists():
                        if dest.is_dir() and not dest.is_symlink():
                            shutil.rmtree(dest)
                        else:
                            dest.unlink()
                    src = t.extractfile(m)
                    if src is None:
                        raise AnnexPlError(f"failed reading {name!r} from {archive.name}")
                    with src, dest.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    try:
                        dest.chmod(mode if mode is not None else 0)
                    except OSError:
                        pass

    for name, dest, size, _action, _mode in planned:
        if not dest.is_file() or dest.stat().st_size != size:
            raise AnnexPlError(f"verification failed after extracting {name} from {archive.name}")
    return len(planned)


def cmd_unpack(
    root: Path,
    targets: list[str],
    dry_run: bool = False,
    keep: bool = False,
    overwrite: bool = False,
    recursive: bool = True,
) -> tuple[bool, str]:
    """Unpack `packed-*` archives in place and delete them along with `packed-index.json`."""
    dir_jobs: dict[Path, list[Path] | None] = {}
    if targets:
        for t in targets:
            p = Path(t)
            p = p if p.is_absolute() else Path.cwd() / p
            if p.is_symlink() and not p.exists():
                if _is_packed(p.name):
                    raise AnnexPlError(f"archive content not present (run `git annex get`): {t}")
                raise AnnexPlError(f"broken symlink: {t}")
            if p.is_dir():
                res = p.resolve()
                dir_jobs.setdefault(res, None)
            elif p.is_file() and _is_packed(p.name):
                parent = p.parent.resolve()
                arc = parent / p.name
                existing = dir_jobs.get(parent, [])
                if existing is not None:
                    if arc not in existing:
                        existing.append(arc)
                    dir_jobs[parent] = existing
            else:
                if p.exists():
                    raise AnnexPlError(f"not a directory or packed archive: {t}")
                raise AnnexPlError(f"not found: {t}")
    else:
        for d in sorted((root / PIPELINES_DIR).rglob("data")):
            if d.is_dir():
                res = d.resolve()
                if not any(res.is_relative_to(r) for r in dir_jobs):
                    dir_jobs[res] = None

    work_dirs: dict[Path, list[Path] | None] = {}
    for base, explicit_archives in dir_jobs.items():
        if explicit_archives is not None:
            work_dirs[base] = sorted(explicit_archives)
        else:
            for d in _walk_dirs(base, recursive):
                if d not in work_dirs:
                    work_dirs[d] = None

    detail: list[str] = []
    unpacked_dirs = unpacked_archives = unpacked_files = 0
    removed_archives = removed_indexes = failed = 0
    annex_links = 0

    for d, explicit in sorted(work_dirs.items(), key=lambda kv: str(kv[0])):
        if explicit is not None:
            candidates = explicit
        else:
            candidates = sorted(
                p for p in d.iterdir()
                if _is_packed(p.name) and (p.is_file() or p.is_symlink())
            )
        has_index = (d / INDEX_NAME).is_file()
        if not candidates and not has_index:
            continue
        rel = d.relative_to(root) if d.is_relative_to(root) else d

        dir_ok_archives = 0
        dir_files = 0
        dir_failed = False
        unpacked_names: list[str] = []

        for arc in candidates:
            if arc.is_symlink() and not arc.exists():
                failed += 1
                dir_failed = True
                detail.append(
                    f"FAIL {rel}: missing annex content for {arc.name} (run `git annex get`)"
                )
                continue
            try:
                n = _extract_archive(arc, d, overwrite=overwrite, dry_run=dry_run)
            except (AnnexPlError, ArchiveError, OSError, tarfile.TarError, zipfile.BadZipFile) as e:
                failed += 1
                dir_failed = True
                detail.append(f"FAIL {rel}: {arc.name}: {e}")
                continue
            dir_ok_archives += 1
            dir_files += n
            unpacked_names.append(arc.name)
            if not dry_run and not keep:
                if arc.is_symlink():
                    annex_links += 1
                arc.unlink(missing_ok=True)
                removed_archives += 1

        if dir_ok_archives:
            unpacked_dirs += 1
            unpacked_archives += dir_ok_archives
            unpacked_files += dir_files
            verb = "would unpack" if dry_run else "unpacked"
            detail.append(f"{verb} {rel}: {dir_ok_archives} archive(s) -> {dir_files} file(s)")

        if has_index:
            remaining = [
                p.name for p in d.iterdir()
                if _is_packed(p.name) and (p.is_file() or p.is_symlink())
            ]
            if dry_run:
                # Predict whether index would be removed after extracting all candidates
                predicted_remaining = remaining if keep else [
                    n for n in remaining if n not in unpacked_names
                ]
                if not predicted_remaining and not dir_failed:
                    removed_indexes += 1
                    if not dir_ok_archives:
                        detail.append(f"would remove orphan index {rel / INDEX_NAME}")
            elif not keep:
                if not remaining:
                    (d / INDEX_NAME).unlink(missing_ok=True)
                    removed_indexes += 1
                    if not dir_ok_archives and not dir_failed:
                        detail.append(f"removed orphan index {rel / INDEX_NAME}")
                elif unpacked_names:
                    index = _load_index(d)
                    changed = False
                    for name in unpacked_names:
                        if name in index["archives"]:
                            del index["archives"][name]
                            changed = True
                    if changed:
                        _write_index(d, index)

    lines: list[str] = []
    if dry_run:
        if unpacked_dirs or removed_indexes:
            lines.append(
                f"would unpack {unpacked_dirs} dir(s) <- {unpacked_archives} archive(s) "
                f"({unpacked_files} file(s))"
            )
            if not keep:
                lines.append(
                    f"would remove {unpacked_archives} archive(s) and "
                    f"{removed_indexes} {INDEX_NAME} file(s)"
                )
        else:
            lines.append("nothing to unpack")
    else:
        if unpacked_dirs or removed_indexes:
            lines.append(
                f"unpacked {unpacked_dirs} dir(s) <- {unpacked_archives} archive(s) "
                f"({unpacked_files} file(s))"
            )
            if keep:
                lines.append("archives kept (--keep)")
            else:
                lines.append(
                    f"removed {removed_archives} archive(s) and "
                    f"{removed_indexes} {INDEX_NAME} file(s)"
                )
        else:
            lines.append("nothing to unpack")
    lines.extend(detail)
    if annex_links and not dry_run:
        lines.append(
            "annex archive pointers removed; the archive objects stay in .git/annex/objects "
            "until `git annex unused` + `git annex dropunused`"
        )
    return (failed == 0), "\n".join(lines)


_SHA256_KEY_RE = re.compile(r"^SHA256E?-s(\d+)--([0-9a-f]{64})(?:\..*)?$")


def _parse_sha256_key(key: str) -> tuple[int, str] | None:
    m = _SHA256_KEY_RE.match(key)
    return (int(m.group(1)), m.group(2)) if m else None


def _hash_stream(stream, chunk_size: int = 65536) -> tuple[int, str]:
    return hash_stream(stream, chunk_size=chunk_size)


def _hash_file(path: Path) -> tuple[int, str]:
    with path.open("rb") as f:
        return _hash_stream(f)


def _iter_archive_member_sigs(archive: Path, fmt: str) -> list[tuple[str, int, str]]:
    """Return [(member_name, size, sha256)] for regular file members inside archive."""
    return iter_archive_member_sigs(archive, fmt)


def _git_annex_unused(root: Path) -> list[tuple[int, str]]:
    """Run `git annex unused --json` and return sorted [(number, key)]."""
    try:
        r = subprocess.run(
            ["git", "annex", "unused", "--json"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise AnnexPlError("command not found: git")
    if r.returncode != 0:
        msg = r.stderr.strip() or r.stdout.strip() or f"exit code {r.returncode}"
        raise AnnexPlError(f"git annex unused failed: {msg}")
    unused_map: dict[int, str] = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError as e:
            raise AnnexPlError(f"invalid JSON from git annex unused: {e}")
        if isinstance(obj, dict):
            if obj.get("error-messages"):
                raise AnnexPlError(
                    f"git annex unused reported errors: {'; '.join(map(str, obj['error-messages']))}"
                )
            for num_str, key in (obj.get("unused-list") or {}).items():
                unused_map[int(num_str)] = key
    return sorted(unused_map.items())


def _content_locations(root: Path, keys: list[str]) -> dict[str, Path]:
    """Batch-resolve local `.git/annex/objects/...` paths for annex keys."""
    if not keys:
        return {}
    try:
        r = subprocess.run(
            ["git", "annex", "contentlocation", "--batch"],
            cwd=root,
            input="\n".join(keys) + "\n",
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise AnnexPlError("command not found: git")
    if r.returncode != 0:
        msg = r.stderr.strip() or r.stdout.strip() or f"exit code {r.returncode}"
        raise AnnexPlError(f"git annex contentlocation failed: {msg}")
    raw_lines = r.stdout[:-1].split("\n") if r.stdout.endswith("\n") else r.stdout.splitlines()
    out: dict[str, Path] = {}
    for key, rel in zip(keys, raw_lines):
        if rel:
            out[key] = root / rel
    return out


def _collect_archive_targets(
    root: Path, targets: list[str]
) -> tuple[list[Path], list[tuple[Path, str]], list[Path]]:
    """Return (active_archives, unreadable_archives, worktree_scan_roots)."""
    archives: list[Path] = []
    seen_archives: set[Path] = set()
    unreadable: list[tuple[Path, str]] = []
    wt_roots: list[Path] = []

    def _add_archive(p: Path) -> None:
        norm = p.parent.resolve() / p.name
        if norm not in seen_archives:
            seen_archives.add(norm)
            archives.append(norm)

    def _walk_for_archives(base: Path) -> None:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            dp = Path(dirpath)
            for name in sorted(filenames):
                if not _is_packed(name):
                    continue
                p = dp / name
                if p.is_symlink() and not p.exists():
                    unreadable.append((p, "missing annex content (run `git annex get`)"))
                elif p.is_file():
                    _add_archive(p)

    if targets:
        for t in targets:
            p = Path(t)
            p = p if p.is_absolute() else Path.cwd() / p
            if p.is_symlink() and not p.exists():
                if _is_packed(p.name):
                    unreadable.append((p, "missing annex content (run `git annex get`)"))
                    continue
                raise AnnexPlError(f"broken symlink: {t}")
            if p.is_dir():
                res = p.resolve()
                if res not in wt_roots:
                    wt_roots.append(res)
                _walk_for_archives(res)
            elif p.is_file() and _is_packed(p.name):
                _add_archive(p)
                parent = p.parent.resolve()
                if parent not in wt_roots:
                    wt_roots.append(parent)
            elif p.exists():
                raise AnnexPlError(f"not a directory or packed archive: {t}")
            else:
                raise AnnexPlError(f"not found: {t}")
    else:
        wt_roots.append(root)
        _walk_for_archives(root)

    archives.sort()
    return archives, unreadable, wt_roots


def _format_number_ranges(nums: list[int]) -> list[str]:
    if not nums:
        return []
    tokens: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            tokens.append(f"{start}-{prev}" if prev > start else str(start))
            start = prev = n
    tokens.append(f"{start}-{prev}" if prev > start else str(start))
    return tokens


def cmd_unused(
    root: Path,
    targets: list[str],
    allow_legacy_pack: bool = False,
    verbose: bool = False,
    as_json: bool = False,
    jobs: int = 0,
) -> tuple[bool, str]:
    """Check whether `git annex unused` objects are safely preserved in packed archives."""
    if not (root / ".git" / "annex").exists():
        raise AnnexPlError("not a git-annex repository (no .git/annex)")
    try:
        jobs = parse_jobs(jobs)
    except ArchiveError as e:
        raise AnnexPlError(str(e)) from e
    budget = effective_jobs(jobs)

    unused_items = _git_annex_unused(root)
    if not unused_items:
        if as_json:
            return True, json.dumps(
                {
                    "ok": True,
                    "allow_legacy_pack": allow_legacy_pack,
                    "total": 0,
                    "archives_scanned": 0,
                    "unique_archived_members": 0,
                    "archived_direct": 0,
                    "archived_via_members": 0,
                    "legacy_pack": 0,
                    "missing": 0,
                    "unreadable_archives": [],
                    "safe_drop_numbers": [],
                    "safe_drop_ranges": [],
                    "legacy_pack_items": [],
                    "missing_items": [],
                },
                indent=2,
                ensure_ascii=False,
            )
        return True, "ok   no unused annex objects"

    archives, unreadable_archives, wt_roots = _collect_archive_targets(root, targets)
    def _scan_one_archive(
        arc: Path,
    ) -> tuple[list[tuple[str, int, str]] | None, str | None]:
        fmt = _archive_fmt(arc.name)
        if fmt is None:
            return None, None
        try:
            return _iter_archive_member_sigs(arc, fmt), None
        except (OSError, ArchiveError, tarfile.TarError, zipfile.BadZipFile) as e:
            return None, str(e)

    if len(archives) > 1 and budget > 1:
        with ThreadPoolExecutor(max_workers=min(budget, len(archives))) as ex:
            scan_results = list(ex.map(_scan_one_archive, archives))
    else:
        scan_results = [_scan_one_archive(arc) for arc in archives]

    archived_sigs: set[tuple[int, str]] = set()
    readable_archives = 0
    for arc, (members, err) in zip(archives, scan_results):
        if err is not None:
            unreadable_archives.append((arc, err))
            continue
        if members is None:
            continue
        readable_archives += 1
        for _name, sz, digest in members:
            archived_sigs.add((sz, digest))

    # Resolve (size, sha256) for every unused key
    key_sigs: dict[str, tuple[int, str] | None] = {}
    need_hash_keys: list[str] = []
    for _num, key in unused_items:
        if key in key_sigs:
            continue
        parsed = _parse_sha256_key(key)
        if parsed is not None:
            key_sigs[key] = parsed
        else:
            key_sigs[key] = None
            need_hash_keys.append(key)

    if need_hash_keys:
        locs = _content_locations(root, need_hash_keys)
        for key in need_hash_keys:
            p = locs.get(key)
            if p is not None and p.is_file():
                try:
                    key_sigs[key] = _hash_file(p)
                except OSError:
                    key_sigs[key] = None

    # Pass 1: direct match against active archives
    archived_direct: list[tuple[int, str, int]] = []
    remaining: list[tuple[int, str, tuple[int, str] | None]] = []
    for num, key in unused_items:
        sig = key_sigs.get(key)
        if sig is not None and sig in archived_sigs:
            archived_direct.append((num, key, sig[0]))
        else:
            remaining.append((num, key, sig))

    # Pass 2: for remaining keys that are themselves archives, inspect their members
    archived_via_members: list[tuple[int, str, int, int]] = []
    arc_candidates = [
        (num, key, sig)
        for num, key, sig in remaining
        if sig is not None and _archive_fmt(key) is not None
    ]
    arc_locs = _content_locations(root, [key for _n, key, _s in arc_candidates])
    arc_member_sigs: dict[int, list[tuple[int, str]]] = {}

    def _inspect_candidate(
        item: tuple[int, str, tuple[int, str] | None],
    ) -> list[tuple[int, str]] | None:
        _num, key, _sig = item
        fmt = _archive_fmt(key)
        p = arc_locs.get(key)
        if fmt is None or p is None or not p.is_file():
            return None
        try:
            members = _iter_archive_member_sigs(p, fmt)
        except (OSError, ArchiveError, tarfile.TarError, zipfile.BadZipFile):
            return None
        if not members:
            return None
        return [(sz, digest) for _name, sz, digest in members]

    if len(arc_candidates) > 1 and budget > 1:
        with ThreadPoolExecutor(max_workers=min(budget, len(arc_candidates))) as ex:
            cand_results = list(ex.map(_inspect_candidate, arc_candidates))
    else:
        cand_results = [_inspect_candidate(item) for item in arc_candidates]

    for (num, key, sig), sigs in zip(arc_candidates, cand_results):
        if sigs is None:
            continue
        if all(s in archived_sigs for s in sigs):
            archived_via_members.append((num, key, sig[0], len(sigs)))
        else:
            arc_member_sigs[num] = sigs

    covered_in_pass2 = {num for num, _k, _sz, _cnt in archived_via_members}
    unresolved = [
        (num, key, sig) for num, key, sig in remaining if num not in covered_in_pass2
    ]

    # Pass 3: lazy size-filtered scan of the working tree for any unresolved items (legacy-pack)
    legacy_pack: list[tuple[int, str, int, str]] = []
    missing: list[tuple[int, str, int | None, str]] = []
    if unresolved:
        needed_sizes: set[int] = set()
        for num, _key, sig in unresolved:
            if num in arc_member_sigs:
                for msz, mhash in arc_member_sigs[num]:
                    if (msz, mhash) not in archived_sigs:
                        needed_sizes.add(msz)
            elif sig is not None:
                needed_sizes.add(sig[0])

        wt_sigs: set[tuple[int, str]] = set()
        if needed_sizes:
            seen_wt_paths: set[Path] = set()
            for wt_root in wt_roots:
                for dirpath, dirnames, filenames in os.walk(wt_root):
                    dirnames[:] = sorted(d for d in dirnames if d != ".git")
                    dp = Path(dirpath)
                    for name in sorted(filenames):
                        if _is_packed(name):
                            continue
                        p = dp / name
                        if p in seen_wt_paths:
                            continue
                        seen_wt_paths.add(p)
                        try:
                            st = p.stat()
                        except OSError:
                            continue
                        if not stat.S_ISREG(st.st_mode) or st.st_size not in needed_sizes:
                            continue
                        try:
                            wt_sigs.add(_hash_file(p))
                        except OSError:
                            continue

        for num, key, sig in unresolved:
            if num in arc_member_sigs:
                sigs = arc_member_sigs[num]
                n_arc = sum(1 for s in sigs if s in archived_sigs)
                n_wt = sum(1 for s in sigs if s not in archived_sigs and s in wt_sigs)
                n_miss = len(sigs) - n_arc - n_wt
                if n_miss == 0:
                    legacy_pack.append(
                        (
                            num,
                            key,
                            sig[0],
                            f"archive members: {n_arc} in active archives, {n_wt} unpacked in working tree",
                        )
                    )
                else:
                    missing.append(
                        (num, key, sig[0], f"archive missing {n_miss}/{len(sigs)} member(s)")
                    )
            else:
                if sig is not None and sig in wt_sigs:
                    legacy_pack.append((num, key, sig[0], "unpacked in working tree"))
                elif sig is None:
                    missing.append((num, key, None, "object content missing locally"))
                else:
                    missing.append((num, key, sig[0], "not in any active archive or working tree"))

    total = len(unused_items)
    safe_archive_nums = sorted(
        [n for n, _k, _sz in archived_direct] + [n for n, _k, _sz, _cnt in archived_via_members]
    )
    safe_with_legacy_nums = sorted(safe_archive_nums + [n for n, _k, _sz, _d in legacy_pack])
    droppable = safe_with_legacy_nums if allow_legacy_pack else safe_archive_nums
    ok = (len(missing) == 0) and (allow_legacy_pack or len(legacy_pack) == 0)

    if as_json:
        payload = {
            "ok": ok,
            "allow_legacy_pack": allow_legacy_pack,
            "total": total,
            "archives_scanned": readable_archives,
            "unique_archived_members": len(archived_sigs),
            "archived_direct": len(archived_direct),
            "archived_via_members": len(archived_via_members),
            "legacy_pack": len(legacy_pack),
            "missing": len(missing),
            "unreadable_archives": [
                {
                    "path": str(p.relative_to(root) if p.is_relative_to(root) else p),
                    "reason": reason,
                }
                for p, reason in unreadable_archives
            ],
            "safe_drop_numbers": droppable,
            "safe_drop_ranges": _format_number_ranges(droppable),
            "legacy_pack_items": [
                {"number": n, "key": k, "bytes": sz, "detail": d}
                for n, k, sz, d in legacy_pack
            ],
            "missing_items": [
                {"number": n, "key": k, "bytes": sz, "detail": d}
                for n, k, sz, d in missing
            ],
        }
        return ok, json.dumps(payload, indent=2, ensure_ascii=False)

    lines: list[str] = []
    if ok:
        if allow_legacy_pack and legacy_pack:
            lines.append(
                f"ok   all {total} unused object(s) verified "
                "(active archives + legacy-pack)"
            )
        else:
            lines.append(f"ok   all {total} unused object(s) are in active packed archives")
    elif not missing and legacy_pack:
        lines.append(
            f"FAIL {len(legacy_pack)} of {total} unused object(s) are legacy-pack "
            "(unpacked in working tree, not in active archives; pass --allow-legacy-pack to allow)"
        )
    else:
        parts = [f"{len(missing)} missing"]
        if legacy_pack:
            parts.append(f"{len(legacy_pack)} legacy-pack")
        lines.append(f"FAIL {', '.join(parts)} out of {total} unused object(s)")

    lines.append(
        f"  archives scanned: {readable_archives} ({len(archived_sigs)} unique member files)"
    )
    lines.append(f"  in active archives (direct): {len(archived_direct)}")
    if archived_via_members:
        lines.append(
            f"  superseded archives (all members in active archives): {len(archived_via_members)}"
        )
    if legacy_pack:
        lines.append(
            f"  legacy-pack (unpacked in working tree, not in active archives): {len(legacy_pack)}"
        )
    if missing:
        lines.append(f"  missing (not in archives or working tree): {len(missing)}")

    limit = None if verbose else 20
    if unreadable_archives:
        lines.append(f"  unreadable active archives ({len(unreadable_archives)}):")
        shown = unreadable_archives if limit is None else unreadable_archives[:limit]
        for p, reason in shown:
            rel = p.relative_to(root) if p.is_relative_to(root) else p
            lines.append(f"    {rel}: {reason}")
        if limit is not None and len(unreadable_archives) > limit:
            lines.append(
                f"    ... +{len(unreadable_archives) - limit} more (pass --verbose to list all)"
            )

    if legacy_pack and (verbose or not allow_legacy_pack):
        shown = legacy_pack if limit is None else legacy_pack[:limit]
        for num, key, sz, detail in shown:
            lines.append(f"  legacy-pack #{num} ({human_size(sz)}) {key} [{detail}]")
        if limit is not None and len(legacy_pack) > limit:
            lines.append(f"  ... +{len(legacy_pack) - limit} more legacy-pack item(s) (--verbose)")

    if missing:
        shown = missing if limit is None else missing[:limit]
        for num, key, sz, detail in shown:
            sz_str = human_size(sz) if sz is not None else "?"
            lines.append(f"  missing  #{num} ({sz_str}) {key} [{detail}]")
        if limit is not None and len(missing) > limit:
            lines.append(f"  ... +{len(missing) - limit} more missing item(s) (--verbose)")

    if droppable:
        if len(droppable) == total:
            lines.append(
                "safe to drop: git annex dropunused --force all  "
                "(omit --force if copies exist on a remote)"
            )
        else:
            ranges = _format_number_ranges(droppable)
            if len(ranges) <= 100:
                lines.append(
                    f"safe subset ({len(droppable)}/{total}): "
                    f"git annex dropunused --force {' '.join(ranges)}"
                )
            else:
                lines.append(
                    f"safe subset ({len(droppable)}/{total}): "
                    f"git annex dropunused --force {' '.join(ranges[:40])} "
                    f"... (+{len(ranges) - 40} ranges; pass --json for all)"
                )

    return ok, "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="annex-pl", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="initialize repository (git + git-annex)")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("--no-annex", action="store_true", help="skip `git annex init`")

    pc = sub.add_parser(
        "check", help="safety check before `git annex add`: data/ must not hold huge numbers of files"
    )
    pc.add_argument(
        "--max-files", type=int, default=DEFAULT_MAX_FILES,
        help=f"max files allowed per data/ folder (default {DEFAULT_MAX_FILES}; -1 = unlimited)",
    )
    pc.add_argument(
        "--max-total-files", type=int, default=DEFAULT_MAX_FILES,
        help=f"max files allowed across all data/ folders (default {DEFAULT_MAX_FILES}; -1 = unlimited)",
    )

    pp = sub.add_parser(
        "pack", help="pack many small files in a directory into a few archives"
    )
    pp.add_argument("dirs", nargs="*", help="directories to pack (default: all pipelines/**/data)")
    pp.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    pp.add_argument("--delete", action="store_true", help="delete originals after verification")
    pp.add_argument("--keep", action="store_true", help="keep originals even if config says delete")
    pp.add_argument("--format", choices=FORMATS, help="archive format")
    pp.add_argument(
        "--compress-level",
        help='compression level: "auto" (zstd=3, gzip=6, xz=6, zip=6) or integer level',
    )
    pp.add_argument(
        "-j",
        "--jobs",
        help='parallelism budget: 0 or "auto" (CPU cores), or integer >= 1',
    )
    pp.add_argument("--min-pack-files", type=int, help="pack a directory holding at least this many direct entries (-1 = disable; both min -1 = no threshold)")
    pp.add_argument("--min-pack-size", help="... or at least this many bytes (e.g. 1MiB; -1 = disable; both min -1 = no threshold)")
    pp.add_argument("--max-pack-files", type=int, help="stop an archive at this file count (-1 = unlimited)")
    pp.add_argument("--max-pack-size", help="... or at this uncompressed size (e.g. 256MiB; -1 = unlimited)")
    pp.add_argument("--whole", action="store_true", help="pack each target directory as a whole unit without packing subdirs separately")

    pu = sub.add_parser(
        "unpack", help="unpack packed-* archives in place and remove their packed-index.json"
    )
    pu.add_argument("targets", nargs="*", help="directories or packed-* archives to unpack (default: all pipelines/**/data)")
    pu.add_argument("--dry-run", action="store_true", help="report only, write or delete nothing")
    pu.add_argument("--keep", action="store_true", help="keep archive files and index after unpacking")
    pu.add_argument("--overwrite", action="store_true", help="overwrite existing destination files that differ")
    pu.add_argument("--no-recursive", action="store_true", help="only unpack archives directly in the target dir")

    pun = sub.add_parser(
        "unused",
        aliases=["check-unused"],
        help="verify whether git-annex unused objects are already stored in packed archives",
    )
    pun.add_argument(
        "targets",
        nargs="*",
        help="directories or packed-* archives to check against (default: all packed-* in repo)",
    )
    pun.add_argument(
        "--allow-legacy-pack",
        action="store_true",
        help="also treat legacy-pack items (unused objects/archives whose remaining content is unpacked in the working tree) as covered",
    )
    pun.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="list all legacy-pack/missing items instead of truncating at 20",
    )
    pun.add_argument(
        "--json",
        action="store_true",
        help="output machine-readable JSON summary",
    )
    pun.add_argument(
        "-j",
        "--jobs",
        default=0,
        help='parallelism budget: 0 or "auto" (CPU cores), or integer >= 1',
    )

    pl = sub.add_parser("pipeline", help="pipeline commands").add_subparsers(
        dest="sub", required=True
    )
    pa = pl.add_parser("add", help="add a pipeline")
    pa.add_argument("name")

    pr = sub.add_parser("procedure", help="procedure commands").add_subparsers(
        dest="sub", required=True
    )
    pra = pr.add_parser("add", help="add a procedure to a pipeline")
    pra.add_argument("pipeline")
    pra.add_argument("name")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "init":
            msg = cmd_init(Path(args.path).resolve(), annex=not args.no_annex)
        else:
            root = find_root(Path.cwd())
            if args.cmd == "check":
                ok, msg = cmd_check(root, args.max_files, args.max_total_files)
                print(msg)
                return 0 if ok else 1
            if args.cmd == "pack":
                cfg = load_pack_config(root)
                if args.format:
                    cfg["format"] = args.format
                if args.compress_level is not None:
                    cfg["compress_level"] = args.compress_level
                if args.jobs is not None:
                    cfg["jobs"] = args.jobs
                if args.min_pack_files is not None:
                    cfg["min_pack_files"] = args.min_pack_files
                if args.min_pack_size is not None:
                    cfg["min_pack_size"] = args.min_pack_size
                if args.max_pack_files is not None:
                    cfg["max_pack_files"] = args.max_pack_files
                if args.max_pack_size is not None:
                    cfg["max_pack_size"] = args.max_pack_size
                delete = True if args.delete else (False if args.keep else None)
                ok, msg = cmd_pack(
                    root,
                    args.dirs,
                    cfg,
                    dry_run=args.dry_run,
                    delete=delete,
                    whole=args.whole,
                )
                print(msg)
                return 0 if ok else 1
            if args.cmd == "unpack":
                ok, msg = cmd_unpack(
                    root,
                    args.targets,
                    dry_run=args.dry_run,
                    keep=args.keep,
                    overwrite=args.overwrite,
                    recursive=not args.no_recursive,
                )
                print(msg)
                return 0 if ok else 1
            if args.cmd in ("unused", "check-unused"):
                ok, msg = cmd_unused(
                    root,
                    args.targets,
                    allow_legacy_pack=args.allow_legacy_pack,
                    verbose=args.verbose,
                    as_json=args.json,
                    jobs=args.jobs,
                )
                print(msg)
                return 0 if ok else 1
            if args.cmd == "pipeline":
                msg = cmd_pipeline_add(root, args.name)
            else:
                msg = cmd_procedure_add(root, args.pipeline, args.name)
    except (AnnexPlError, ArchiveError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
