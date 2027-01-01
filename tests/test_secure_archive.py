"""Round trips with scripted passwords and throwaway data, no real drive."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "correct horse $battery 'staple"

pytestmark = pytest.mark.skipif(
    not all(map(shutil.which, ("gpg", "zstd", "tar"))), reason="needs gpg, zstd and tar")


@pytest.fixture
def tool(tmp_path):
    bin_dir = tmp_path / "bin"
    work = tmp_path / "work"
    gnupg = tmp_path / "gnupg"
    for folder in (bin_dir, work, gnupg):
        folder.mkdir(mode=0o700)
    shutil.copy(ROOT / "secure-archive", bin_dir)
    (bin_dir / "lib").symlink_to(ROOT / "lib")
    # each call takes the next line of the answers
    (bin_dir / "prompt-password").write_text(
        '#!/bin/sh\nhead -n 1 "$ANSWERS"\nsed -i 1d "$ANSWERS"\n')
    (bin_dir / "prompt-no-yes").write_text("#!/bin/sh\nexit 1\n")
    for stub in ("prompt-password", "prompt-no-yes"):
        (bin_dir / stub).chmod(0o755)
    answers = tmp_path / "answers"

    def run(*args, passwords=(PASSWORD, PASSWORD)):
        answers.write_text("".join(f"{p}\n" for p in passwords))
        env = {**os.environ, "ANSWERS": str(answers), "GNUPGHOME": str(gnupg),
               "CLI_NOTICE_COLOR": "never"}
        return subprocess.run([bin_dir / "secure-archive", *args], cwd=work, env=env,
                              text=True, capture_output=True, timeout=60)

    return work, run


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "my drive"
    (folder / "sub" / "empty").mkdir(parents=True)
    (folder / ".hidden").write_text("hidden")
    (folder / "sub" / "odd\nname").write_bytes(os.urandom(300_000))
    (folder / "sub" / "secret.txt").write_text("TOPSECRET" * 1000)
    (folder / "sub" / "secret.txt").chmod(0o640)
    (folder / "broken link").symlink_to("nowhere")
    return folder


def tree(folder):
    return {str(p.relative_to(folder)): (
        p.lstat().st_mode, p.lstat().st_mtime_ns,
        os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
        for p in folder.rglob("*")}


def create(run, source, work):
    result = run("create", "-o", "a.tar.zst.gpg", str(source))
    assert result.returncode == 0, result.stderr
    return work / "a.tar.zst.gpg"


def test_round_trip(tool, source):
    work, run = tool
    before = tree(source)
    archive = create(run, source, work)
    assert archive.stat().st_mode & 0o777 == 0o600
    assert archive.stat().st_nlink == 1
    assert b"TOPSECRET" not in archive.read_bytes()
    assert b"secret.txt" not in archive.read_bytes()
    assert run("verify", archive.name).returncode == 0
    assert "sub/secret.txt" in run("list", archive.name).stdout
    result = run("extract", archive.name)
    assert result.returncode == 0, result.stderr
    assert tree(work / "a") == before == tree(source)
    assert sorted(os.listdir(work)) == ["a", "a.tar.zst.gpg"]


def test_read_only_root(tool, source):
    work, run = tool
    source.chmod(0o555)
    try:
        create(run, source, work)
        result = run("extract", "a.tar.zst.gpg")
        assert result.returncode == 0, result.stderr
        assert (work / "a").stat().st_mode & 0o777 == 0o555
    finally:
        source.chmod(0o755)
        if (work / "a").exists():
            (work / "a").chmod(0o755)


@pytest.mark.parametrize("command", ["extract", "verify", "list"])
def test_wrong_password(tool, source, command):
    work, run = tool
    create(run, source, work)
    result = run(command, "a.tar.zst.gpg", passwords=["wrong password"])
    assert result.returncode == 1
    assert "wrong password" in result.stderr
    assert os.listdir(work) == ["a.tar.zst.gpg"]


@pytest.mark.parametrize("damage", ["flip", "truncate"])
def test_damaged_archive_leaves_nothing(tool, source, damage):
    work, run = tool
    archive = create(run, source, work)
    data = bytearray(archive.read_bytes())
    if damage == "flip":
        data[-10] ^= 1
    else:
        del data[-1000:]
    archive.write_bytes(data)
    assert run("verify", archive.name).returncode == 1
    assert run("extract", archive.name).returncode == 1
    assert os.listdir(work) == [archive.name]


@pytest.mark.parametrize("passwords", [(PASSWORD, "different"), ("",), ("short", "short")])
def test_rejected_passwords(tool, source, passwords):
    work, run = tool
    assert run("create", str(source), passwords=passwords).returncode == 1
    assert os.listdir(work) == []


def test_never_overwrites(tool, source):
    work, run = tool
    archive = create(run, source, work)
    before = archive.read_bytes()
    assert run("create", "-o", archive.name, str(source)).returncode == 1
    assert archive.read_bytes() == before
    (work / "a").mkdir()
    assert run("extract", archive.name).returncode == 1
    assert os.listdir(work / "a") == []


def test_refuses_archive_inside_source(tool, source):
    _, run = tool
    result = run("create", "-o", str(source / "sub" / "x.gpg"), str(source))
    assert result.returncode == 1
    assert "cannot be inside" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_unreadable_entries(tool, source):
    work, run = tool
    (source / "lost+found").mkdir(mode=0o000)
    result = run("create", "-o", "ok.gpg", str(source))
    assert result.returncode == 0, result.stderr
    assert "Skipping lost+found" in result.stderr
    # pytest cannot remove a folder without permissions
    (source / "lost+found").chmod(0o700)
    (source / "sub" / "secret.txt").chmod(0o000)
    result = run("create", "-o", "bad.gpg", str(source))
    assert result.returncode == 1
    assert "secret.txt" in result.stderr
    assert os.listdir(work) == ["ok.gpg"]


def test_sparse_files_stay_sparse(tool, source):
    work, run = tool
    with open(source / "disk.img", "wb") as image:
        image.write(b"start")
        image.truncate(50_000_000)
    create(run, source, work)
    assert run("extract", "a.tar.zst.gpg").returncode == 0
    restored = (work / "a" / "disk.img").stat()
    assert restored.st_size == 50_000_000
    assert restored.st_blocks * 512 < 1_000_000


def test_list_into_closed_pipe(tool, source):
    work, run = tool
    for number in range(3000):
        (source / f"{number:04}-{'x' * 200}").touch()
    create(run, source, work)
    script = work.parent / "bin" / "head-list"
    script.write_text('#!/bin/bash\n"${0%/*}/secure-archive" list "$1" | head -n 1\n')
    script.chmod(0o755)
    (work.parent / "answers").write_text(PASSWORD + "\n")
    result = subprocess.run(
        [script, "a.tar.zst.gpg"], cwd=work, text=True, capture_output=True, timeout=60,
        env={**os.environ, "ANSWERS": str(work.parent / "answers"),
             "GNUPGHOME": str(work.parent / "gnupg"), "CLI_NOTICE_COLOR": "never"})
    assert result.stdout.count("\n") == 1
    assert "damaged" not in result.stderr


@pytest.mark.skipif(not shutil.which("jq"), reason="needs jq")
def test_picked_folder_expands_home(tool, source, monkeypatch):
    work, run = tool
    monkeypatch.setenv("HOME", str(source.parent))
    for name, answer in (("prompt-select", "Other folder..."), ("prompt-folder", "~/my drive/")):
        stub = work.parent / "bin" / name
        stub.write_text(f"#!/bin/sh\necho '{answer}'\n")
        stub.chmod(0o755)
    result = run("create", "-o", "a.gpg")
    assert result.returncode == 0, result.stderr
    assert os.listdir(work) == ["a.gpg"]
