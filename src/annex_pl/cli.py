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
import os
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

PIPELINES_DIR = "pipelines"
PROCEDURE_SUBDIRS = ("scripts", "library", "node", "data", "report")
GITATTRIBUTES_LINES = (
    "# annex-pl: everything under a data/ folder is stored in git-annex",
    "**/data/** annex.largefiles=anything",
    "**/data/.gitkeep annex.largefiles=nothing",
)
CONFIG_NAME = "config.toml"
PACK_DEFAULTS = {
    "max_size": "1MiB",  # a file at or below this size counts as "small"
    "target_size": "32MiB",  # target uncompressed bytes per archive
    "target_files": 1000,  # max files per archive
    "min_files": 100,  # auto mode: only pack folders with at least this many small files
    "format": "tar.gz",  # tar | tar.gz | tar.xz | zip
    "group_by_size": True,  # bucket files by size before packing
    "delete_originals": False,  # remove packed files after the archive is verified
}
FORMATS = ("tar", "tar.gz", "tar.xz", "zip")
CONFIG_TEMPLATE = """# annex-pl configuration
# [pack] defaults for `annex-pl pack`

[pack]
max_size = "1MiB"        # files at or below this size are packed
target_size = "32MiB"    # target uncompressed size per archive
target_files = 1000      # max files per archive
min_files = 100          # auto mode: skip folders with fewer small files
format = "tar.gz"        # tar | tar.gz | tar.xz | zip
group_by_size = true     # bucket files by size before packing
delete_originals = false # remove originals once the archive is verified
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
    ga = path / ".gitattributes"
    existing = ga.read_text().splitlines() if ga.exists() else []
    missing = [l for l in GITATTRIBUTES_LINES if l not in existing]
    if missing:
        ga.write_text("\n".join(existing + missing) + "\n")
    (path / PIPELINES_DIR).mkdir(exist_ok=True)
    keep = path / PIPELINES_DIR / ".gitkeep"
    keep.touch()
    cfg = path / CONFIG_NAME
    if not cfg.exists():
        cfg.write_text(CONFIG_TEMPLATE)
    return f"initialized annex-pl repository at {path}"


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


def _count_files(top: Path, limit: int) -> int:
    """Count files (symlinks included, not followed) under top; stop at limit+1."""
    n = 0
    stack = [top]
    while stack:
        with os.scandir(stack.pop()) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
                elif e.name != ".gitkeep":
                    n += 1
                    if n > limit:
                        return n
    return n


def cmd_check(root: Path, max_files: int) -> tuple[bool, str]:
    """Safety check before `git annex add`: no data/ folder may hold too many files."""
    lines, bad = [], False
    data_dirs = sorted(
        d for d in (root / PIPELINES_DIR).rglob("data") if d.is_dir()
    )
    for d in data_dirs:
        n = _count_files(d, max_files)
        rel = d.relative_to(root)
        if n > max_files:
            bad = True
            lines.append(f"FAIL {rel}: more than {max_files} files")
        else:
            lines.append(f"ok   {rel}: {n} files")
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
        section = data.get("pack", {})
        unknown = set(section) - set(PACK_DEFAULTS)
        if unknown:
            raise AnnexPlError(
                f"unknown [pack] keys in {CONFIG_NAME}: {', '.join(sorted(unknown))}"
            )
        cfg.update(section)
    if cfg["format"] not in FORMATS:
        raise AnnexPlError(f"unsupported format {cfg['format']!r}: choose from {', '.join(FORMATS)}")
    if int(cfg["target_files"]) < 1:
        raise AnnexPlError("[pack] target_files must be >= 1")
    return cfg


def _archive_suffix(fmt: str) -> str:
    return ".zip" if fmt == "zip" else "." + fmt


def _is_packed(name: str) -> bool:
    return name.startswith("packed-") and name.endswith(
        (".tar", ".tar.gz", ".tar.xz", ".zip")
    )


def _scan_dir(dirpath: Path, max_size: int) -> tuple[list[tuple[int, str]], int, int]:
    """Return (small files as (size, name), skipped symlinks, big files)."""
    small, links, big = [], 0, 0
    for e in os.scandir(dirpath):
        if e.is_symlink():
            links += 1
            continue
        if not e.is_file() or e.name == ".gitkeep" or _is_packed(e.name):
            continue
        size = e.stat().st_size
        if size <= max_size:
            small.append((size, e.name))
        else:
            big += 1
    small.sort(key=lambda t: (t[0], t[1]))
    return small, links, big


def _bucket(size: int) -> int:
    return 0 if size <= 1 else size.bit_length() - 1


def _bucket_label(size: int) -> str:
    if size < 1024:
        return "lt1k"
    lo = 1 << _bucket(size)
    return f"{human_size(lo)}-{human_size(lo * 2)}".lower()


def _chunks(files: list[tuple[int, str]], target_size: int, target_files: int):
    chunk, chunk_size = [], 0
    for size, name in files:
        if chunk and (chunk_size + size > target_size or len(chunk) >= target_files):
            yield chunk
            chunk, chunk_size = [], 0
        chunk.append((size, name))
        chunk_size += size
    if chunk:
        yield chunk


def _verify(archive: Path, fmt: str, names: list[str]) -> bool:
    if fmt == "zip":
        with zipfile.ZipFile(archive) as z:
            got = z.namelist()
    else:
        with tarfile.open(archive, "r:*") as t:
            got = t.getnames()
    return sorted(got) == sorted(names)


def _write_archive(archive: Path, src: Path, names: list[str], fmt: str) -> None:
    if fmt == "zip":
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for n in names:
                z.write(src / n, n)
    else:
        mode = {"tar": "w", "tar.gz": "w:gz", "tar.xz": "w:xz"}[fmt]
        with tarfile.open(archive, mode) as t:
            for n in names:
                t.add(src / n, arcname=n)


def cmd_pack(
    root: Path,
    targets: list[str],
    cfg: dict,
    dry_run: bool = False,
    delete: bool | None = None,
    recursive: bool = True,
) -> tuple[bool, str]:
    """Pack many small files in a directory into a few size-bounded archives."""
    max_size = parse_size(cfg["max_size"])
    target_size = parse_size(cfg["target_size"])
    target_files = int(cfg["target_files"])
    fmt = cfg["format"]
    suffix = _archive_suffix(fmt)
    if delete is None:
        delete = bool(cfg["delete_originals"])
    do_delete = delete

    if targets:
        dirs = []
        for t in targets:
            p = Path(t)
            p = (p if p.is_absolute() else Path.cwd() / p).resolve()
            if not p.is_dir():
                raise AnnexPlError(f"not a directory: {t}")
            dirs.append(p)
        auto = False
    else:
        dirs, auto = [], True
        for d in sorted((root / PIPELINES_DIR).rglob("data")):
            if not d.is_dir():
                continue
            dirs.append(d)
            if recursive:
                dirs.extend(sorted(x for x in d.rglob("*") if x.is_dir()))

    min_files = int(cfg["min_files"])
    lines, touched, failed = [], 0, False
    for d in dirs:
        small, links, big = _scan_dir(d, max_size)
        if not small:
            continue
        if auto and len(small) < min_files:
            continue
        rel = d.relative_to(root) if d.is_relative_to(root) else d
        # group by size bucket, then chunk into size/count-bounded archives
        if cfg["group_by_size"]:
            groups: dict[str, list[tuple[int, str]]] = {}
            for size, name in small:
                groups.setdefault(_bucket_label(size), []).append((size, name))
        else:
            groups = {"": small}

        planned = []
        for label, files in sorted(groups.items()):
            for i, chunk in enumerate(_chunks(files, target_size, target_files), 1):
                stem = f"packed-{label}-{i:03d}" if label else f"packed-{i:03d}"
                archive = d / (stem + suffix)
                n = 2
                while archive.exists():
                    archive = d / (f"{stem}-{n}" + suffix)
                    n += 1
                planned.append((archive, [name for _, name in chunk]))
        if not planned:
            continue
        total = sum(len(names) for _, names in planned)
        detail = ", ".join(f"{a.name}({len(n)} files)" for a, n in planned)
        if dry_run:
            lines.append(f"would pack {rel}: {total} files -> {len(planned)} archive(s): {detail}")
            continue
        for archive, names in planned:
            try:
                _write_archive(archive, d, names, fmt)
                verified = _verify(archive, fmt, names)
            except OSError as e:
                archive.unlink(missing_ok=True)
                raise AnnexPlError(f"failed writing {archive}: {e}")
            if not verified:
                archive.unlink(missing_ok=True)
                failed = True
                lines.append(f"FAIL {rel}: verification failed for {archive.name}")
                continue
            if do_delete:
                for n in names:
                    (d / n).unlink(missing_ok=True)
        touched += 1
        lines.append(
            f"packed {rel}: {total} files -> {len(planned)} archive(s) {detail}"
            + ("" if do_delete else " (originals kept)")
        )
        skipped = []
        if links:
            skipped.append(f"{links} symlink(s)")
        if big:
            skipped.append(f"{big} file(s) larger than {cfg['max_size']}")
        if skipped:
            lines.append(f"  skipped in {rel}: {', '.join(skipped)}")

    if not touched and not dry_run and not failed:
        lines.append("nothing to pack")
    if not do_delete and touched and not dry_run:
        lines.append("originals kept; rerun with --delete to remove them once verified")
    return (not failed), "\n".join(lines)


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
        help=f"max files allowed per data/ folder (default {DEFAULT_MAX_FILES})",
    )

    pp = sub.add_parser(
        "pack", help="pack many small files in a directory into a few archives"
    )
    pp.add_argument("dirs", nargs="*", help="directories to pack (default: all pipelines/**/data)")
    pp.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    pp.add_argument("--delete", action="store_true", help="delete originals after verification")
    pp.add_argument("--keep", action="store_true", help="keep originals even if config says delete")
    pp.add_argument("--format", choices=FORMATS, help="archive format")
    pp.add_argument("--max-size", help="files at or below this size are packed (e.g. 1MiB)")
    pp.add_argument("--target-size", help="target uncompressed size per archive")
    pp.add_argument("--target-files", type=int, help="max files per archive")
    pp.add_argument("--min-files", type=int, help="auto mode: skip folders below this count")
    pp.add_argument(
        "--no-group-by-size", action="store_true", help="do not bucket files by size"
    )
    pp.add_argument("--no-recursive", action="store_true", help="auto mode: top data/ dir only")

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
                ok, msg = cmd_check(root, args.max_files)
                print(msg)
                return 0 if ok else 1
            if args.cmd == "pack":
                cfg = load_pack_config(root)
                if args.format:
                    cfg["format"] = args.format
                if args.max_size:
                    cfg["max_size"] = args.max_size
                if args.target_size:
                    cfg["target_size"] = args.target_size
                if args.target_files:
                    cfg["target_files"] = args.target_files
                if args.min_files is not None:
                    cfg["min_files"] = args.min_files
                if args.no_group_by_size:
                    cfg["group_by_size"] = False
                delete = True if args.delete else (False if args.keep else None)
                ok, msg = cmd_pack(
                    root,
                    args.dirs,
                    cfg,
                    dry_run=args.dry_run,
                    delete=delete,
                    recursive=not args.no_recursive,
                )
                print(msg)
                return 0 if ok else 1
            if args.cmd == "pipeline":
                msg = cmd_pipeline_add(root, args.name)
            else:
                msg = cmd_procedure_add(root, args.pipeline, args.name)
    except AnnexPlError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
