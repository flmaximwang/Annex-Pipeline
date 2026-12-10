import subprocess

import pytest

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


def test_pack_creates_one_archive_and_keeps_originals(repo, capsys):
    data = _make_data(repo, n=40)
    assert main(["pack", "--min-pack-files", "10"]) == 0
    out = capsys.readouterr().out
    archives = list(data.glob("packed-*.tar.gz"))
    assert len(archives) == 1
    assert len(list(data.glob("f*.bin"))) == 40  # originals kept by default
    assert "originals kept" in out
    assert "40 files" in out


def test_pack_delete_and_check(repo):
    data = _make_data(repo, n=40)
    assert main(["pack", "--delete", "--min-pack-files", "10"]) == 0
    assert not list(data.glob("f*.bin"))
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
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
    arc = next(data.glob("packed-*.tar.gz"))
    import tarfile as tf

    with tf.open(arc) as t:
        names = t.getnames()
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1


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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1


def test_pack_writes_index(repo):
    import json

    data = _make_data(repo, n=40)
    assert main(["pack", "--min-pack-files", "10"]) == 0
    index = json.loads((data / "packed-index.json").read_text())
    arc = next(data.glob("packed-*.tar.gz")).name
    assert index["archives"][arc]["files"] == 40
    assert index["archives"][arc]["bytes"] == 400
    assert index["archives"][arc]["members"]["f0000.bin"] == 10
    assert not (repo / "packed-index.json").exists()


def test_pack_index_forgets_deleted_archives(repo):
    import json

    data = _make_data(repo, n=4)
    assert main(["pack", "--min-pack-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.gz"))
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
    assert len(list(data.glob("*.bin"))) == 4
    assert main(["pack", "--min-pack-files", "1", "--delete"]) == 0
    assert not list(data.glob("*.bin"))
    assert len(list(data.glob("packed-*.tar.gz"))) == 1


def test_pack_splits_on_max_pack_files(repo):
    data = _make_data(repo, n=12)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-files", "5"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 3


def test_pack_splits_on_max_pack_size(repo):
    data = _make_data(repo, n=6, size=lambda i: 1000)
    assert main(["pack", "--delete", "--min-pack-files", "1", "--max-pack-size", "2500"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 3


def test_pack_min_size_alone_is_enough(repo):
    data = _make_data(repo, n=2, size=lambda i: 2048)
    assert main(["pack", "--min-pack-files", "100", "--min-pack-size", "1KiB"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 1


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
    a_arc = list((data / "a").glob("packed-*.tar.gz"))
    assert a_arc, "archive must sit in the directory holding the originals"
    assert list((data / "b").glob("packed-*.tar.gz"))
    assert not list(data.glob("packed-*")), "nothing is hoisted to the data root"
    import tarfile as tf

    with tf.open(a_arc[0]) as t:
        assert t.getnames() == ["x0.bin", "x1.bin", "x2.bin"]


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
    import tarfile as tf

    found = None
    for arc in data.glob("packed-*.tar.gz"):
        with tf.open(arc) as t:
            if "link.bin" in t.getnames():
                found = (arc, t)
                assert t.getmember("link.bin").issym() is False
                assert t.extractfile("link.bin").read() == b"x" * 10
    assert found, "the pointer must be archived as content"


def test_pack_zip_and_config_override(repo):
    data = _make_data(repo, n=4)
    cfg = repo / "config.toml"
    cfg.write_text(cfg.read_text().replace('format = "tar.gz"', 'format = "zip"'))
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    assert len(list(data.glob("packed-*.zip"))) == 1


def test_legacy_pack_keys_still_load(repo):
    (repo / "config.toml").write_text(
        '[pack]\nmin_files = 3\ntarget_files = 7\ntarget_size = "4MiB"\nmax_size = "1MiB"\n'
    )
    data = _make_data(repo, n=4)
    assert main(["pack", "--delete"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 1


def test_pack_nothing(repo, capsys):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    assert main(["pack", "--min-pack-files", "1"]) == 0
    assert "nothing to pack" in capsys.readouterr().out


def test_pack_archive_contents_roundtrip(repo, tmp_path_factory):
    import hashlib
    import tarfile as tf

    data = _make_data(repo, n=6, size=lambda i: 100 + i * 10)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in data.glob("f*.bin")}
    assert main(["pack", "--delete", "--min-pack-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.gz"))
    out = tmp_path_factory.mktemp("x")
    with tf.open(arc) as t:
        t.extractall(out)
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
    (tmp_path / ".gitignore").write_text("data\ndatabase\n")
    assert main(["init"]) == 0
    lines = (tmp_path / ".gitignore").read_text().splitlines()
    # the negation must come after the ignore rule, last match wins
    assert lines.index("data") < lines.index("!**/data/")
    for rel in ("data", "pipelines/d/01-s/data"):
        d = tmp_path / rel
        d.mkdir(parents=True, exist_ok=True)
        f = d / "f.bin"
        f.write_bytes(b"x" * 10)
        assert subprocess.run(
            ["git", "check-ignore", "-q", str(f)], cwd=tmp_path
        ).returncode == 1
        subprocess.run(["git", "annex", "add", str(f)], cwd=tmp_path, check=True)
        assert f.is_symlink()  # annex really took it, not silently skipped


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
    assert len(list(data.glob("packed-*.tar.gz"))) == 6
    for p in data.glob("packed-*"):
        p.unlink()

    # both min thresholds -1 => no threshold, still bottom-up recursive
    sub = data / "nested"
    sub.mkdir()
    (sub / "extra.bin").write_bytes(b"y" * 600)
    assert main(["pack", "--min-pack-files", "-1", "--min-pack-size", "-1"]) == 0
    assert len(list(sub.glob("packed-*.tar.gz"))) == 1
    assert len(list(data.glob("packed-*.tar.gz"))) == 6
    for p in data.rglob("packed-*"):
        p.unlink()

    # --whole with both min -1 => pack entire target dir at data/ without splitting subdirs
    assert main(["pack", "--whole", "--min-pack-files", "-1", "--min-pack-size", "-1"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 7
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1

    # 0 or -2 are rejected cleanly
    assert main(["pack", "--min-pack-files", "0"]) == 1
    assert main(["pack", "--max-pack-files", "-2"]) == 1
    assert main(["pack", "--max-pack-size", "-2"]) == 1
    assert main(["check", "--max-files", "0"]) == 1


def test_unpack_restores_all_formats_and_deletes_archives_and_index(repo):
    for fmt in ("tar", "tar.gz", "tar.xz", "zip"):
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
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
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
    arcs = sorted(data.glob("packed-*.tar.gz"))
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
    arc = next(data.glob("packed-*.tar.gz"))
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
