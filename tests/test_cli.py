import subprocess

import pytest

from annex_pl.archive import open_tar_read
from annex_pl.cli import main


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    return tmp_path


def test_init_sets_largefiles(repo):
    ga = (repo / ".gitattributes").read_text()
    assert "**/data/** annex.largefiles=anything" in ga
    assert (repo / ".git" / "annex").exists()
    assert main(["init"]) == 0  # idempotent
    assert (repo / ".gitattributes").read_text() == ga


def test_init_keeps_pack_index_out_of_annex(repo):
    ga = (repo / ".gitattributes").read_text().splitlines()
    everything = ga.index("**/data/** annex.largefiles=anything")
    index_rule = ga.index("**/data/**/packed-index.json annex.largefiles=nothing")
    assert everything < index_rule  # last matching rule wins


def test_pipeline_and_procedure(repo):
    assert main(["pipeline", "add", "design"]) == 0
    assert main(["pipeline", "add", "design"]) == 1
    assert main(["procedure", "add", "design", "fold"]) == 0
    assert main(["procedure", "add", "design", "rank"]) == 0
    assert main(["procedure", "add", "design", "rank"]) == 1
    p = repo / "pipelines/design/01-fold"
    for d in ("scripts", "library", "node", "data", "report"):
        assert (p / d).is_dir()
    assert (p / "README.md").is_file()
    assert (repo / "pipelines/design/README.md").is_file()
    main_sh = p / "scripts" / "main.sh"
    assert main_sh.is_file() and main_sh.stat().st_mode & 0o111
    assert "git-annex" in (p / "README.md").read_text()
    assert (repo / "pipelines/design/02-rank").is_dir()
    assert main(["procedure", "add", "nope", "x"]) == 1


def test_data_goes_to_annex(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    f = repo / "pipelines/d/01-s/data/big.bin"
    f.write_bytes(b"x" * 1000)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    out = subprocess.run(
        ["git", "annex", "list"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "big.bin" in out


def test_bad_name(repo):
    assert main(["pipeline", "add", "../x"]) == 1


def test_outside_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pipeline", "add", "x"]) == 1


def test_check_ok_and_empty(repo):
    assert main(["check"]) == 0
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    assert main(["check"]) == 0


def test_check_fails_on_too_many_files(repo, capsys):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(5):
        (data / f"f{i}.bin").write_bytes(b"x")
    assert main(["check", "--max-files", "4"]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert main(["check", "--max-files", "5"]) == 0


def test_check_ignores_gitkeep_and_nested(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    (data / "sub").mkdir()
    for i in range(3):
        (data / "sub" / f"n{i}.bin").write_bytes(b"x")
    assert main(["check", "--max-files", "3"]) == 0
    (data / "sub" / "n3.bin").write_bytes(b"x")
    assert main(["check", "--max-files", "3"]) == 1


from annex_pl.cli import human_size, parse_size  # noqa: E402


def _make_data(repo, pdir="pipelines/d/01-s/data", n=5, size=lambda i: 10, sub=""):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / pdir
    target = data / sub if sub else data
    target.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (target / f"f{i:04d}.bin").write_bytes(b"x" * size(i))
    return target


def test_parse_and_human_size():
    assert parse_size("1MiB") == 1024**2
    assert parse_size("512k") == 512 * 1024
    assert parse_size("2") == 2
    assert human_size(1024) == "1K"
    assert human_size(1536) == "1.5K"


def test_init_writes_config(repo):
    text = (repo / "config.toml").read_text()
    assert "[pack]" in text and "min_pack_files" in text and "max_pack_size" in text
    assert 'format = "tar.zst"' in text
    assert 'compress_level = "auto"' in text
    assert "jobs = 0" in text


def test_pack_creates_one_archive_and_keeps_originals(repo, capsys):
    data = _make_data(repo, n=40)
    assert main(["pack", "--min-pack-files", "10"]) == 0
    out = capsys.readouterr().out
    archives = list(data.glob("packed-*.tar.zst"))
    assert len(archives) == 1
    assert len(list(data.glob("f*.bin"))) == 40  # originals kept by default
    assert "originals kept" in out
    assert "40 files" in out


def test_pack_delete_and_check(repo):
    data = _make_data(repo, n=40)
    assert main(["pack", "--delete", "--min-pack-files", "10"]) == 0
    assert not list(data.glob("f*.bin"))
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert main(["check", "--max-files", "2"]) == 0


def test_pack_aggregates_small_subdirs(repo):
    """A pile of small subdirs aggregates at the ancestor once direct A/B entries >= min_pack_files."""
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(5):
        sub = data / f"run{i}"
        sub.mkdir()
        (sub / "a.bin").write_bytes(b"x" * 400)
        (sub / "b.bin").write_bytes(b"y" * 400)
    # 10 recursive files across 5 subdirs, but only 5 direct A/B entries and min_pack_size=-1
    assert main(["pack", "--min-pack-files", "8", "--delete"]) == 0
    assert not list(data.glob("packed-*"))

    for i in range(5, 8):
        sub = data / f"run{i}"
        sub.mkdir()
        (sub / "a.bin").write_bytes(b"x" * 400)
        (sub / "b.bin").write_bytes(b"y" * 400)
    assert main(["pack", "--min-pack-files", "8", "--delete"]) == 0
    assert not list(data.glob("run*"))
    arc = next(data.glob("packed-*.tar.zst"))
    with open_tar_read(arc, "tar.zst") as t:
        names = [m.name for m in t]
    assert "run0/a.bin" in names and "run7/b.bin" in names
    assert (data / "packed-index.json").exists()


def test_pack_nested_run_is_idempotent(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(8):
        sub = data / f"run{i}"
        sub.mkdir()
        (sub / "a.bin").write_bytes(b"x" * 500)
    args = ["pack", "--min-pack-files", "8"]
    assert main(args) == 0
    assert main(args) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1


def test_pack_then_delete_prunes_nested_empty_dirs(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(8):
        sub = data / f"run{i}" / "inner"
        sub.mkdir(parents=True)
        (sub / "a.bin").write_bytes(b"x" * 100)
    assert main(["pack", "--min-pack-files", "8"]) == 0
    assert (data / "run0" / "inner" / "a.bin").exists()
    assert main(["pack", "--min-pack-files", "8", "--delete"]) == 0
    assert not list(data.glob("run*"))
    assert len(list(data.glob("packed-*.tar.zst"))) == 1


def test_pack_writes_index(repo):
    import json

    data = _make_data(repo, n=40)
    assert main(["pack", "--min-pack-files", "10"]) == 0
    index = json.loads((data / "packed-index.json").read_text())
    arc = next(data.glob("packed-*.tar.zst")).name
    assert index["archives"][arc]["files"] == 40
    assert index["archives"][arc]["bytes"] == 400
    assert index["archives"][arc]["members"]["f0000.bin"] == 10
    assert not (repo / "packed-index.json").exists()


def test_pack_index_forgets_deleted_archives(repo):
    import json

    data = _make_data(repo, n=4)
    assert main(["pack", "--min-pack-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.zst"))
    arc.unlink()
    for f in data.glob("*.bin"):
        f.unlink()
    assert main(["pack", "--min-pack-files", "1"]) == 0
    index = json.loads((data / "packed-index.json").read_text())
    assert index["archives"] == {}


def test_pack_does_not_repack_archived_files(repo):
    data = _make_data(repo, n=4)
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert len(list(data.glob("*.bin"))) == 4
    assert main(["pack", "--min-pack-files", "1", "--delete"]) == 0
    assert not list(data.glob("*.bin"))
    assert len(list(data.glob("packed-*.tar.zst"))) == 1


def test_pack_splits_on_max_pack_files(repo):
    data = _make_data(repo, n=12)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "5"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 3


def test_pack_splits_on_max_pack_size(repo):
    data = _make_data(repo, n=6, size=lambda i: 1000)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-size", "2500"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 3


def test_pack_min_size_alone_is_enough(repo):
    data = _make_data(repo, n=2, size=lambda i: 2048)
    assert main(["pack", "--min-pack-files", "100", "--min-pack-size", "1KiB"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1


def test_pack_default_min_size_is_disabled(repo):
    data = _make_data(repo, n=2, size=lambda i: 1024 * 1024)
    assert main(["pack"]) == 0
    assert not list(data.glob("packed-*"))


def test_pack_counts_direct_entries_not_recursive_files(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(5):
        sub = data / f"sub{i}"
        sub.mkdir()
        for j in range(5):
            (sub / f"f{j}.bin").write_bytes(b"x" * 10)
    # 25 recursive files (>= 10), but only 5 direct A/B entries (< 10)
    assert main(["pack", "--min-pack-files", "10"]) == 0
    assert not list(data.glob("packed-*"))


def test_pack_cli_min_size_minus_one_disables_config_size(repo):
    data = _make_data(repo, n=2, size=lambda i: 2048)
    cfg = repo / "config.toml"
    cfg.write_text(cfg.read_text().replace("min_pack_size = -1", 'min_pack_size = "1KiB"'))
    assert main(["pack", "--min-pack-files", "100", "--min-pack-size", "-1"]) == 0
    assert not list(data.glob("packed-*"))


def test_pack_below_both_minimums_is_left_alone(repo, capsys):
    data = _make_data(repo, n=2, size=lambda i: 10)
    assert main(["pack", "--min-pack-files", "100", "--min-pack-size", "1MiB"]) == 0
    assert not list(data.glob("packed-*"))
    assert "below the thresholds on their own" in capsys.readouterr().out


def test_pack_keeps_archives_next_to_the_originals(repo):
    data = _make_data(repo, n=0)
    for sub in ("a", "b"):
        d = data / sub
        d.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (d / f"x{i}.bin").write_bytes(b"y" * 10)
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    a_arc = list((data / "a").glob("packed-*.tar.zst"))
    assert a_arc, "archive must sit in the directory holding the originals"
    assert list((data / "b").glob("packed-*.tar.zst"))
    assert not list(data.glob("packed-*")), "nothing is hoisted to the data root"
    with open_tar_read(a_arc[0], "tar.zst") as t:
        assert [m.name for m in t] == ["x0.bin", "x1.bin", "x2.bin"]


def test_pack_dry_run_writes_nothing(repo, capsys):
    data = _make_data(repo, n=10)
    assert main(["pack", "--dry-run", "--min-pack-files", "1"]) == 0
    assert not list(data.glob("packed-*"))
    assert len(list(data.glob("f*.bin"))) == 10
    assert "would pack" in capsys.readouterr().out


def test_pack_dereferences_annex_pointers(repo, capsys):
    """After `git annex add` the data files are symlinks; pack must take their content."""
    data = _make_data(repo, n=3)
    (data / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    (data / "link.bin").symlink_to(data / "f0000.bin")
    (data / "broken.bin").symlink_to(data / "missing.bin")
    assert main(["pack", str(data), "--delete", "--min-pack-files", "1"]) == 0
    out = capsys.readouterr().out
    assert "1 symlink(s) followed" in out
    assert "1 broken symlink(s) skipped" in out
    assert (data / "broken.bin").is_symlink()  # dangling: untouched
    assert not list(data.glob("f*.bin"))
    assert not (data / "link.bin").exists()
    found = False
    for arc in data.glob("packed-*.tar.zst"):
        with open_tar_read(arc, "tar.zst") as t:
            for m in t:
                if m.name == "link.bin":
                    found = True
                    assert m.issym() is False
                    assert t.extractfile(m).read() == b"x" * 10
    assert found, "the pointer must be archived as content"


def test_pack_zip_and_config_override(repo):
    data = _make_data(repo, n=4)
    cfg = repo / "config.toml"
    cfg.write_text(cfg.read_text().replace('format = "tar.zst"', 'format = "zip"'))
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    assert len(list(data.glob("packed-*.zip"))) == 1


def test_legacy_pack_keys_still_load(repo):
    (repo / "config.toml").write_text(
        '[pack]\nmin_files = 3\ntarget_files = 7\ntarget_size = "4MiB"\nmax_size = "1MiB"\n'
    )
    data = _make_data(repo, n=4)
    assert main(["pack", "--delete"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1


def test_pack_nothing(repo, capsys):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert "nothing to pack" in capsys.readouterr().out


def test_pack_archive_contents_roundtrip(repo, tmp_path_factory):
    import hashlib

    data = _make_data(repo, n=6, size=lambda i: 100 + i * 10)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in data.glob("f*.bin")}
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.zst"))
    out = tmp_path_factory.mktemp("x")
    with open_tar_read(arc, "tar.zst") as t:
        for m in t:
            if m.isfile():
                (out / m.name).write_bytes(t.extractfile(m).read())
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("f*.bin")}
    assert before == after


def test_check_total_files(repo, capsys):
    main(["pipeline", "add", "d"])
    for proc in ("a", "b"):
        main(["procedure", "add", "d", proc])
    for proc, n in (("01-a", 3), ("02-b", 4)):
        for i in range(n):
            (repo / f"pipelines/d/{proc}/data/f{i}.bin").write_bytes(b"x")
    # each folder is under the per-folder limit, but the total is not
    assert main(["check", "--max-files", "5", "--max-total-files", "5"]) == 1
    out = capsys.readouterr().out
    assert "FAIL total: 7 files" in out
    assert main(["check", "--max-files", "5", "--max-total-files", "7"]) == 0


def test_init_unignores_data_dirs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gitignore").write_text("data\ndatabase\nbatch\n*.bin\n")
    assert main(["init"]) == 0
    lines = (tmp_path / ".gitignore").read_text().splitlines()
    # negations must come after ignore rules, last match wins
    assert lines.index("data") < lines.index("!**/data/")
    assert lines.index("batch") < lines.index("!**/data/**")
    assert lines.index("database") < lines.index("!**/data/**")
    assert lines.index("*.bin") < lines.index("!**/data/**")
    for rel in (
        "data",
        "data/batch",
        "data/database",
        "pipelines/d/01-s/data",
        "pipelines/d/01-s/data/batch",
        "pipelines/d/01-s/data/database/sub",
    ):
        d = tmp_path / rel
        d.mkdir(parents=True, exist_ok=True)
        f = d / "f.bin"
        f.write_bytes(b"x" * 10)
        assert subprocess.run(
            ["git", "check-ignore", "-q", str(f)], cwd=tmp_path
        ).returncode == 1
        subprocess.run(["git", "annex", "add", str(f)], cwd=tmp_path, check=True)
        assert f.is_symlink()  # annex really took it, not silently skipped
    # outside data/, batch/database/bin stay ignored
    for rel in ("pipelines/d/01-s/node/batch/f.bin", "pipelines/d/01-s/node/database/f.bin"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        assert subprocess.run(
            ["git", "check-ignore", "-q", str(f)], cwd=tmp_path
        ).returncode == 0
    # idempotent on re-init
    gi_before = (tmp_path / ".gitignore").read_text()
    assert main(["init"]) == 0
    assert (tmp_path / ".gitignore").read_text() == gi_before


def test_pack_skips_broken_and_unreadable_abs_symlinks(repo, tmp_path_factory, capsys):
    noperm = tmp_path_factory.mktemp("noperm")
    secret_file = noperm / "secret.bin"
    secret_file.write_bytes(b"secret")
    secret_dir = noperm / "secretdir"
    secret_dir.mkdir()
    noperm.chmod(0o000)
    try:
        try:
            secret_file.stat()
        except PermissionError:
            pass
        else:
            pytest.skip("filesystem does not enforce chmod 0o000 (running as root?)")

        data = _make_data(repo, n=2)
        (data / "broken_abs.bin").symlink_to("/nonexistent/annex_pl_missing.bin")
        (data / "noperm_abs.bin").symlink_to(secret_file)
        (data / "noperm_dir").symlink_to(secret_dir)
        (data / "packed-noperm.tar.zst").symlink_to(secret_file)
        sub = data / "sub"
        sub.mkdir()
        (sub / "sub_noperm.bin").symlink_to(secret_file)

        assert main(["pack", str(data), "--delete", "--min-pack-files", "1"]) == 0
        out = capsys.readouterr().out
        assert "broken symlink(s) skipped" in out
        assert not list(data.glob("f*.bin"))
        arcs = list(data.glob("packed-*.tar.zst"))
        assert len([a for a in arcs if a.name != "packed-noperm.tar.zst"]) == 1
        for p in (
            data / "broken_abs.bin",
            data / "noperm_abs.bin",
            data / "noperm_dir",
            data / "packed-noperm.tar.zst",
            sub / "sub_noperm.bin",
        ):
            assert p.is_symlink()
    finally:
        noperm.chmod(0o755)


def test_check_minus_one_means_unlimited(repo, capsys):
    data = _make_data(repo, n=5)
    assert main(["check", "--max-files", "-1", "--max-total-files", "-1"]) == 0
    out = capsys.readouterr().out
    assert "5 files" in out and "unlimited" in out
    # per-dir unlimited, total still enforced
    assert main(["check", "--max-files", "-1", "--max-total-files", "4"]) == 1
    # total unlimited, per-dir still enforced
    assert main(["check", "--max-files", "4", "--max-total-files", "-1"]) == 1
    assert data.exists()


def test_pack_all_limits_support_minus_one(repo):
    cfg = repo / "config.toml"
    cfg.write_text(
        cfg.read_text()
        .replace("max_pack_files = 1000", "max_pack_files = 5")
        .replace('max_pack_size = "256MiB"', 'max_pack_size = "2500"')
    )
    data = _make_data(repo, n=12, size=lambda i: 1000)
    # min_pack_files=-1 disables count trigger; size trigger still works
    assert main(["pack", "--min-pack-files", "-1", "--min-pack-size", "5KiB"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 6
    for p in data.glob("packed-*"):
        p.unlink()

    # both min thresholds -1 => no threshold, still bottom-up recursive
    sub = data / "nested"
    sub.mkdir()
    (sub / "extra.bin").write_bytes(b"y" * 600)
    assert main(["pack", "--min-pack-files", "-1", "--min-pack-size", "-1"]) == 0
    assert len(list(sub.glob("packed-*.tar.zst"))) == 1
    assert len(list(data.glob("packed-*.tar.zst"))) == 6
    for p in data.rglob("packed-*"):
        p.unlink()

    # --whole with both min -1 => pack entire target dir at data/ without splitting subdirs
    assert main(["pack", "--whole", "--min-pack-files", "-1", "--min-pack-size", "-1"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 7
    assert not list(sub.glob("packed-*"))
    for p in data.glob("packed-*"):
        p.unlink()

    # --whole + both min -1 + both max -1 => unconditionally pack entire tree into 1 archive
    assert main([
        "pack", "--whole", "--delete",
        "--min-pack-files", "-1",
        "--min-pack-size", "-1",
        "--max-pack-files", "-1",
        "--max-pack-size", "-1",
    ]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert not sub.exists()


def test_pack_whole_respects_min_thresholds(repo):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    data = repo / "pipelines/d/01-s/data"
    for i in range(5):
        sub = data / f"sub{i}"
        sub.mkdir()
        (sub / "a.bin").write_bytes(b"a" * 100)
        (sub / "b.bin").write_bytes(b"b" * 100)

    # --whole still obeys min_pack_files (5 direct entries < 10 -> does not pack)
    assert main(["pack", "--whole", "--min-pack-files", "10"]) == 0
    assert not list(data.rglob("packed-*"))

    # with threshold met (5 >= 5), --whole packs all 10 files at data/ even if subdirs were >= 2
    assert main(["pack", "--whole", "--min-pack-files", "5", "--delete"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert not list(data.glob("sub*"))


def test_pack_config_all_minus_one_loads_and_rejects_invalid(repo):
    cfg = repo / "config.toml"
    cfg.write_text(
        "[pack]\n"
        "min_pack_files = -1\n"
        "min_pack_size = -1\n"
        "max_pack_files = -1\n"
        "max_pack_size = -1\n"
    )
    data = _make_data(repo, n=5)
    assert main(["pack", "--delete"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1

    # 0 or -2 are rejected cleanly
    assert main(["pack", "--min-pack-files", "0"]) == 1
    assert main(["pack", "--max-pack-files", "-2"]) == 1
    assert main(["pack", "--max-pack-size", "-2"]) == 1
    assert main(["check", "--max-files", "0"]) == 1


def test_unpack_restores_all_formats_and_deletes_archives_and_index(repo):
    for fmt in ("tar", "tar.gz", "tar.zst", "tar.xz", "zip"):
        p_name = fmt.replace(".", "_")
        main(["pipeline", "add", p_name])
        main(["procedure", "add", p_name, "step"])
        data = repo / f"pipelines/{p_name}/01-step/data"
        sub = data / "nested" / "deep"
        sub.mkdir(parents=True)
        (data / "root.txt").write_text("hello-" + fmt)
        (sub / "leaf.bin").write_bytes(b"\x01\x02" * 50)

        assert main([
            "pack", "--delete", "--format", fmt,
            "--min-pack-files", "1", "--max-pack-files", "1",
        ]) == 0
        assert not (data / "root.txt").exists()
        assert not (sub / "leaf.bin").exists()
        assert (data / "packed-index.json").exists()
        assert (sub / "packed-index.json").exists()
        assert len(list(data.rglob("packed-*"))) == 4  # 2 archives + 2 indexes

        assert main(["unpack", str(data)]) == 0
        assert (data / "root.txt").read_text() == "hello-" + fmt
        assert (sub / "leaf.bin").read_bytes() == b"\x01\x02" * 50
        assert not list(data.rglob("packed-*"))


def test_unpack_dry_run_and_keep(repo):
    data = _make_data(repo, n=6)
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    assert main(["unpack", "--dry-run"]) == 0
    assert not (data / "f0000.bin").exists()
    assert (data / "packed-index.json").exists()

    assert main(["unpack", "--keep"]) == 0
    assert (data / "f0000.bin").exists()
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert (data / "packed-index.json").exists()

    assert main(["unpack"]) == 0
    assert not list(data.glob("packed-*"))


def test_unpack_conflict_requires_overwrite_and_identical_skips(repo):
    data = _make_data(repo, n=4)
    # pack without --delete -> originals identical on disk
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert main(["unpack"]) == 0
    assert not list(data.glob("packed-*"))
    assert (data / "f0000.bin").read_bytes() == b"x" * 10

    # now pack with --delete, then write a conflicting file on disk
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    (data / "f0000.bin").write_bytes(b"MODIFIED")
    assert main(["unpack"]) == 1
    assert (data / "f0000.bin").read_bytes() == b"MODIFIED"
    assert (data / "packed-index.json").exists()

    assert main(["unpack", "--overwrite"]) == 0
    assert (data / "f0000.bin").read_bytes() == b"x" * 10
    assert not list(data.glob("packed-*"))


def test_unpack_single_archive_updates_index_and_orphan_index_removed(repo):
    import json

    data = _make_data(repo, n=4)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "2"]) == 0
    arcs = sorted(data.glob("packed-*.tar.zst"))
    assert len(arcs) == 2

    # unpack just the first archive -> second archive and updated index remain
    assert main(["unpack", str(arcs[0])]) == 0
    assert not arcs[0].exists()
    assert arcs[1].exists()
    idx = json.loads((data / "packed-index.json").read_text())
    assert list(idx["archives"]) == [arcs[1].name]

    # unpack the second archive -> index is deleted too
    assert main(["unpack", str(arcs[1])]) == 0
    assert not (data / "packed-index.json").exists()

    # orphan packed-index.json with no archives is cleaned up
    (data / "packed-index.json").write_text('{"version": 1, "archives": {}}\n')
    assert main(["unpack", str(data)]) == 0
    assert not (data / "packed-index.json").exists()


def test_unpack_annex_symlink_and_missing_content(repo):
    data = _make_data(repo, n=3)
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.zst"))
    subprocess.run(["git", "annex", "add", str(arc)], cwd=repo, check=True)
    assert arc.is_symlink()

    # With annex object present locally, unpack extracts and removes pointer + index
    assert main(["unpack", str(data)]) == 0
    assert (data / "f0000.bin").read_bytes() == b"x" * 10
    assert not list(data.glob("packed-*"))

    # Broken annex pointer (missing content) fails without deleting pointer/index
    broken = data / "packed-999.tar.gz"
    broken.symlink_to(repo / ".git/annex/objects/missing/object")
    (data / "packed-index.json").write_text('{"version": 1, "archives": {}}\n')
    assert main(["unpack", str(data)]) == 1
    assert broken.is_symlink()
    assert (data / "packed-index.json").exists()


def test_unpack_rejects_path_traversal(repo):
    import tarfile

    data = _make_data(repo, n=1)
    bad_arc = data / "packed-001.tar.gz"
    evil = repo / "evil.txt"
    evil.write_text("bad")
    with tarfile.open(bad_arc, "w:gz") as t:
        t.add(evil, arcname="../escaped.txt")
    evil.unlink()

    assert main(["unpack", str(data)]) == 1
    assert not (data.parent / "escaped.txt").exists()
    assert bad_arc.exists()


def test_unused_empty_and_no_annex_error(repo, tmp_path, monkeypatch, capsys):
    assert main(["unused"]) == 0
    assert "no unused annex objects" in capsys.readouterr().out

    no_annex = tmp_path / "plain"
    no_annex.mkdir()
    monkeypatch.chdir(no_annex)
    assert main(["init", "--no-annex"]) == 0
    assert main(["unused"]) == 1


def test_unused_all_in_archives_and_drop_safe(repo, capsys):
    data = _make_data(repo, n=4, size=lambda i: 50 + i)
    subprocess.run(["git", "annex", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "add raw"],
        cwd=repo,
        check=True,
    )

    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "pack"],
        cwd=repo,
        check=True,
    )

    capsys.readouterr()
    assert main(["unused"]) == 0
    out = capsys.readouterr().out
    assert "all 4 unused object(s) are in active packed archives" in out
    assert "in active archives (direct): 4" in out
    assert "git annex dropunused --force all" in out

    subprocess.run(["git", "annex", "dropunused", "--force", "all"], cwd=repo, check=True)
    capsys.readouterr()
    assert main(["unused"]) == 0
    assert "no unused annex objects" in capsys.readouterr().out


def test_unused_detects_missing_and_reports_safe_subset(repo, capsys):
    import json

    data = _make_data(repo, n=3, size=lambda i: 40 + i)
    extra = repo / "pipelines/d/01-s/node_extra.bin"
    extra.write_bytes(b"never-packed")
    subprocess.run(["git", "annex", "add", str(data), str(extra)], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "add"],
        cwd=repo,
        check=True,
    )

    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    extra.unlink()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "pack and rm"],
        cwd=repo,
        check=True,
    )

    capsys.readouterr()
    assert main(["check-unused"]) == 1
    out = capsys.readouterr().out
    assert "FAIL 1 missing out of 4 unused object(s)" in out
    assert "safe subset (3/4): git annex dropunused --force" in out

    assert main(["unused", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["archived_direct"] == 3
    assert payload["missing"] == 1
    assert len(payload["safe_drop_numbers"]) == 3


def test_unused_non_sha256_backend_fallback(repo, capsys):
    data = _make_data(repo, n=2, size=lambda i: 30 + i)
    subprocess.run(
        ["git", "annex", "add", "--backend=MD5E", str(data)],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "md5e"],
        cwd=repo,
        check=True,
    )
    assert main(["pack", "--delete", "--min-pack-files", "1", "--format", "zip"]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "pack zip"],
        cwd=repo,
        check=True,
    )
    capsys.readouterr()
    assert main(["unused"]) == 0
    assert "in active archives (direct): 2" in capsys.readouterr().out


def test_unused_superseded_archives_and_allow_legacy_pack(repo, capsys):
    data = _make_data(repo, n=4, size=lambda i: 20 + i)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "2"]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "first pack"],
        cwd=repo,
        check=True,
    )

    # Unpack the old annexed archives and repack into 1 archive -> old 2 archives are unused
    assert main(["unpack", str(data)]) == 0
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "-1"]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "repack"],
        cwd=repo,
        check=True,
    )

    capsys.readouterr()
    assert main(["unused"]) == 0
    out = capsys.readouterr().out
    assert "superseded archives (all members in active archives): 2" in out

    # Now unpack again without repacking -> archive is unused, members sit in working tree (legacy-pack)
    assert main(["unpack", str(data)]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "unpacked"],
        cwd=repo,
        check=True,
    )

    capsys.readouterr()
    assert main(["unused"]) == 1
    out = capsys.readouterr().out
    assert "are legacy-pack (unpacked in working tree, not in active archives" in out

    assert main(["unused", "--allow-legacy-pack"]) == 0
    out2 = capsys.readouterr().out
    assert "all 3 unused object(s) verified (active archives + legacy-pack)" in out2


def test_unused_reports_unreadable_archive_symlink(repo, capsys):
    data = _make_data(repo, n=2)
    subprocess.run(["git", "annex", "add", str(data)], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "add"],
        cwd=repo,
        check=True,
    )
    for f in data.glob("*.bin"):
        f.unlink()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "rm"],
        cwd=repo,
        check=True,
    )
    (data / "packed-999.tar.gz").symlink_to(repo / ".git/annex/objects/missing/arc")

    capsys.readouterr()
    assert main(["unused"]) == 1
    out = capsys.readouterr().out
    assert "unreadable active archives (1):" in out
    assert "missing annex content" in out


def test_legacy_config_tar_gz_only(repo):
    (repo / "config.toml").write_text('[pack]\nformat = "tar.gz"\n')
    data = _make_data(repo, n=4)
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
    assert not list(data.glob("packed-*.tar.zst"))


def test_unpack_legacy_formats_dry_run_skip_conflict_overwrite(repo):
    for fmt in ("tar", "tar.gz", "tar.xz", "zip"):
        p_name = "leg_" + fmt.replace(".", "_")
        main(["pipeline", "add", p_name])
        main(["procedure", "add", p_name, "step"])
        data = repo / f"pipelines/{p_name}/01-step/data"
        (data / "a.bin").write_bytes(b"payload-" + fmt.encode())

        # Pack keeping original -> unpack skips identical file and cleans up archive
        assert main(["pack", "--format", fmt, "--min-pack-files", "1"]) == 0
        assert main(["unpack", "--dry-run", str(data)]) == 0
        assert list(data.glob("packed-*"))
        assert main(["unpack", str(data)]) == 0
        assert not list(data.glob("packed-*"))
        assert (data / "a.bin").read_bytes() == b"payload-" + fmt.encode()

        # Pack deleting original -> conflicting file blocks unpack until --overwrite
        assert main(["pack", "--format", fmt, "--delete", "--min-pack-files", "1"]) == 0
        (data / "a.bin").write_bytes(b"CHANGED")
        assert main(["unpack", str(data)]) == 1
        assert (data / "a.bin").read_bytes() == b"CHANGED"
        assert (data / "packed-index.json").exists()
        assert main(["unpack", "--overwrite", str(data)]) == 0
        assert (data / "a.bin").read_bytes() == b"payload-" + fmt.encode()
        assert not list(data.glob("packed-*"))


def test_mixed_format_directory_and_superseded_tar_gz_in_tar_zst(repo, capsys):
    import json

    data = _make_data(repo, n=2, size=lambda i: 30 + i)
    assert main(["pack", "--format", "tar.gz", "--delete", "--min-pack-files", "1"]) == 0
    gz_arc = next(data.glob("packed-*.tar.gz"))
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "batch gz"],
        cwd=repo,
        check=True,
    )

    # Add new files and pack with default tar.zst in the same directory
    (data / "g0000.bin").write_bytes(b"y" * 40)
    (data / "g0001.bin").write_bytes(b"z" * 41)
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    zst_arc = next(data.glob("packed-*.tar.zst"))
    idx = json.loads((data / "packed-index.json").read_text())
    assert gz_arc.name in idx["archives"]
    assert zst_arc.name in idx["archives"]

    # Unpack restores both batches cleanly
    assert main(["unpack", str(data)]) == 0
    assert (data / "f0000.bin").read_bytes() == b"x" * 30
    assert (data / "g0001.bin").read_bytes() == b"z" * 41
    assert not list(data.glob("packed-*"))

    # Repack everything into one tar.zst; unused recognizes superseded tar.gz
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "-1"]) == 0
    assert len(list(data.glob("packed-*.tar.zst"))) == 1
    assert not list(data.glob("packed-*.tar.gz"))
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "repack zst"],
        cwd=repo,
        check=True,
    )

    capsys.readouterr()
    assert main(["unused"]) == 0
    out = capsys.readouterr().out
    assert "superseded archives (all members in active archives): 1" in out


def test_pack_parallel_jobs_and_single_worker(repo):
    import hashlib
    import json

    for jobs_flag in ("4", "1"):
        p_name = f"par_j{jobs_flag}"
        main(["pipeline", "add", p_name])
        main(["procedure", "add", p_name, "s"])
        data = repo / f"pipelines/{p_name}/01-s/data"
        expected = {}
        for i in range(12):
            payload = f"chunk-{jobs_flag}-{i}".encode() * 64
            (data / f"f{i:02d}.bin").write_bytes(payload)
            expected[f"f{i:02d}.bin"] = hashlib.sha256(payload).hexdigest()

        assert main([
            "pack", str(data), "--delete",
            "--min-pack-files", "1", "--max-pack-files", "2",
            "--jobs", jobs_flag,
        ]) == 0
        arcs = sorted(data.glob("packed-*.tar.zst"))
        assert len(arcs) == 6
        idx = json.loads((data / "packed-index.json").read_text())
        assert set(idx["archives"]) == {a.name for a in arcs}
        assert not list(data.glob("f*.bin"))

        assert main(["unpack", str(data)]) == 0
        got = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in data.glob("f*.bin")
        }
        assert got == expected
        assert not list(data.glob("packed-*"))


def test_unused_parallel_jobs_mixed_formats(repo, capsys):
    main(["pipeline", "add", "mix"])
    main(["procedure", "add", "mix", "s"])
    data = repo / "pipelines/mix/01-s/data"
    for sub_name, fmt in (("a", "tar.gz"), ("b", "tar.zst"), ("c", "zip")):
        sub = data / sub_name
        sub.mkdir()
        (sub / f"{sub_name}0.bin").write_bytes(sub_name.encode() * 100)
        (sub / f"{sub_name}1.bin").write_bytes(sub_name.encode() * 110)

    subprocess.run(["git", "annex", "add", str(data)], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "raw mix"],
        cwd=repo,
        check=True,
    )
    for sub_name, fmt in (("a", "tar.gz"), ("b", "tar.zst"), ("c", "zip")):
        assert main([
            "pack", str(data / sub_name), "--format", fmt,
            "--delete", "--min-pack-files", "1",
        ]) == 0
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "packed mix"],
        cwd=repo,
        check=True,
    )

    for j in ("4", "1"):
        capsys.readouterr()
        assert main(["unused", "--jobs", j]) == 0
        out = capsys.readouterr().out
        assert "archives scanned: 3" in out
        assert "in active archives (direct): 6" in out


def test_compress_level_and_jobs_overrides_and_validation(repo):
    data = _make_data(repo, n=3)
    cfg = repo / "config.toml"
    cfg.write_text(
        cfg.read_text()
        .replace('compress_level = "auto"', "compress_level = 1")
        .replace("jobs = 0", "jobs = 2")
    )
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert main(["pack", "--compress-level", "auto", "--jobs", "auto", "--min-pack-files", "1"]) == 0
    (data / "extra_tar.bin").write_bytes(b"tar-payload")
    assert main(["pack", "--format", "tar", "--compress-level", "15", "--min-pack-files", "1"]) == 0
    assert list(data.glob("packed-*.tar.zst"))
    assert list(data.glob("packed-*.tar"))

    # Validation errors return exit code 1
    assert main(["pack", "--format", "tar.gz", "--compress-level", "15"]) == 1
    assert main(["pack", "--format", "tar.zst", "--compress-level", "25"]) == 1
    assert main(["pack", "--compress-level", "fast"]) == 1
    assert main(["pack", "--jobs", "-1"]) == 1
    assert main(["pack", "--jobs", "many"]) == 1
    assert main(["unused", "--jobs", "-1"]) == 1


def test_corrupt_archives_unpack_and_unused(repo, capsys):
    import json

    data = _make_data(repo, n=2, size=lambda i: 40 + i)
    subprocess.run(["git", "annex", "add", str(data)], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "add raw"],
        cwd=repo,
        check=True,
    )
    for f in data.glob("*.bin"):
        f.unlink()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-m", "drop refs"],
        cwd=repo,
        check=True,
    )

    bad_zst = data / "packed-001.tar.zst"
    bad_gz = data / "packed-002.tar.gz"
    bad_zst.write_bytes(b"corrupt zstd bytes")
    bad_gz.write_bytes(b"corrupt gzip bytes")

    assert main(["unpack", str(data)]) == 1
    assert bad_zst.exists()
    assert bad_gz.exists()

    capsys.readouterr()
    assert main(["unused", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    unreadable_paths = {item["path"] for item in payload["unreadable_archives"]}
    assert any(p.endswith("packed-001.tar.zst") for p in unreadable_paths)
    assert any(p.endswith("packed-002.tar.gz") for p in unreadable_paths)

