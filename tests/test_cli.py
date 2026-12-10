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
    assert "[pack]" in text and "target_files" in text


def test_pack_creates_one_archive_and_keeps_originals(repo, capsys):
    data = _make_data(repo, n=40)
    assert main(["pack", "--min-files", "10"]) == 0
    out = capsys.readouterr().out
    archives = list(data.glob("packed-*.tar.gz"))
    assert len(archives) == 1
    assert len(list(data.glob("f*.bin"))) == 40  # originals kept by default
    assert "originals kept" in out
    assert "40 files" in out


def test_pack_delete_and_check(repo):
    data = _make_data(repo, n=40)
    assert main(["pack", "--delete", "--min-files", "10"]) == 0
    assert not list(data.glob("f*.bin"))
    assert len(list(data.glob("packed-*.tar.gz"))) == 1
    assert main(["check", "--max-files", "2"]) == 0


def test_pack_groups_by_size(repo):
    data = _make_data(repo, n=6, size=lambda i: 10 if i < 3 else 5000)
    assert main(["pack", "--delete", "--min-files", "1", "--target-files", "100"]) == 0
    archives = sorted(p.name for p in data.glob("packed-*.tar.gz"))
    assert len(archives) == 2, archives
    assert archives[0] != archives[1]


def test_pack_splits_on_target_files(repo):
    data = _make_data(repo, n=12)
    assert main(["pack", "--delete", "--min-files", "1", "--target-files", "5"]) == 0
    assert len(list(data.glob("packed-*.tar.gz"))) == 3


def test_pack_dry_run_writes_nothing(repo, capsys):
    data = _make_data(repo, n=10)
    assert main(["pack", "--dry-run", "--min-files", "1"]) == 0
    assert not list(data.glob("packed-*"))
    assert len(list(data.glob("f*.bin"))) == 10
    assert "would pack" in capsys.readouterr().out


def test_pack_explicit_dir_and_skips(repo):
    data = _make_data(repo, n=3)
    (data / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    (data / "link.bin").symlink_to(data / "f0000.bin")
    (repo / "pipelines/d/01-s/node/plain.bin").write_bytes(b"x")
    assert main(["pack", str(data), "--delete", "--max-size", "1MiB"]) == 0
    # only the three small files packed; big file and symlink untouched
    assert (data / "big.bin").exists()
    assert (data / "link.bin").is_symlink()
    assert not (data / "f0000.bin").exists()
    import tarfile as tf
    arc = next(data.glob("packed-*.tar.gz"))
    with tf.open(arc) as t:
        assert t.getnames() == ["f0000.bin", "f0001.bin", "f0002.bin"]


def test_pack_zip_and_config_override(repo):
    data = _make_data(repo, n=4)
    cfg = repo / "config.toml"
    cfg.write_text(cfg.read_text().replace('format = "tar.gz"', 'format = "zip"'))
    assert main(["pack", "--delete", "--min-files", "1"]) == 0
    assert len(list(data.glob("packed-*.zip"))) == 1


def test_pack_nothing(repo, capsys):
    main(["pipeline", "add", "d"])
    main(["procedure", "add", "d", "s"])
    assert main(["pack", "--min-files", "1"]) == 0
    assert "nothing to pack" in capsys.readouterr().out


def test_pack_archive_contents_roundtrip(repo, tmp_path_factory):
    import hashlib
    import tarfile as tf

    data = _make_data(repo, n=6, size=lambda i: 100 + i * 10)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in data.glob("f*.bin")}
    assert main(["pack", "--delete", "--min-files", "1"]) == 0
    arc = next(data.glob("packed-*.tar.gz"))
    out = tmp_path_factory.mktemp("x")
    with tf.open(arc) as t:
        t.extractall(out)
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("f*.bin")}
    assert before == after
