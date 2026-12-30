"""Install optional cli-kit archives without network access or a Go compiler."""
import hashlib
import io
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import tarfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
LIB = Path("lib/cli-helpers")
FILES = ("cli-notice", "cli-notice.LICENSE", "lib-notice", "cli_notice.py")


def stage_archive(directory):
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "armv7"}.get(machine, machine)
    path = directory / f"cli-notice-1.2.3-{platform.system().lower()}-{arch}.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for name, data in {
            "cli-notice": b"#!/bin/sh\nexit 0\n",
            "lib-notice": b"notice_available() { return 0; }\nnotice_error() { echo \"error $1\" >&2; }\n",
            "cli_notice.py": b"import sys\ndef available(): return True\ndef info(s): print('info', s, file=sys.stderr)\n",
            "LICENSE": b"license",
            "README.md": b"unused",
        }.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (directory / "checksums.txt").write_text(f"{digest}  {path.name}\n")
    return path


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTICE_VERSION", raising=False)
    monkeypatch.delenv("NOTICE_ARCHIVE", raising=False)
    shutil.copy(ROOT / "Makefile", tmp_path)
    shutil.copy(ROOT / "vim-fzf", tmp_path)
    shutil.copytree(ROOT / "bash_completion", tmp_path / "bash_completion")
    shutil.copytree(ROOT / LIB, tmp_path / LIB, ignore=shutil.ignore_patterns(*FILES, "__pycache__"))
    return tmp_path


def test_bad_checksum_preserves_existing_files(checkout):
    archive = stage_archive(checkout)
    archive.write_bytes(b"corrupt")
    (checkout / LIB / "cli-notice").write_bytes(b"installed")
    result = subprocess.run(["make", "notice", f"NOTICE_ARCHIVE={archive}"], cwd=checkout, capture_output=True)
    assert result.returncode and b"SHA-256" in result.stderr
    assert (checkout / LIB / "cli-notice").read_bytes() == b"installed"
    assert not (checkout / LIB / "lib-notice").exists()


def test_default_download_uses_pinned_checksum(checkout, monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    archive = stage_archive(checkout)
    name = archive.name.replace("1.2.3", "0.18.0")
    url = f"https://github.com/mittwald/cli-kit/releases/download/v0.18.0/{name}"
    installer = checkout / LIB / "install-notice"
    manifest = installer.with_name("cli-notice-v0.18.0.sha256")
    assert name in manifest.read_text()

    def download(request, timeout):
        assert request == url
        return io.BytesIO(archive.read_bytes())

    monkeypatch.setattr("urllib.request.urlopen", download)
    with pytest.raises(SystemExit, match="SHA-256"):
        runpy.run_path(str(installer), run_name="__main__")
    assert not (checkout / LIB / "cli-notice").exists()
    manifest.write_text((checkout / "checksums.txt").read_text().replace(archive.name, name))
    runpy.run_path(str(installer), run_name="__main__")
    assert os.access(checkout / LIB / "cli-notice", os.X_OK)


def test_version_override_downloads_its_own_checksums(checkout, monkeypatch):
    archive = stage_archive(checkout)
    monkeypatch.setenv("NOTICE_VERSION", "v1.2.3")
    base = "https://github.com/mittwald/cli-kit/releases/download/v1.2.3/"
    responses = {base + archive.name: archive, base + "checksums.txt": checkout / "checksums.txt"}

    def download(request, timeout):
        return io.BytesIO(responses.pop(request).read_bytes())

    monkeypatch.setattr("urllib.request.urlopen", download)
    runpy.run_path(str(checkout / LIB / "install-notice"), run_name="__main__")
    assert not responses
    assert os.access(checkout / LIB / "cli-notice", os.X_OK)


@pytest.mark.parametrize("target", ["install", "install-links"])
@pytest.mark.parametrize("with_notices", [False, True])
def test_install_and_uninstall(checkout, target, with_notices):
    dest = checkout / "stage"
    installed = dest / "usr/local/lib/cli-helpers"
    make = ["make", "-s", f"DESTDIR={dest}", "PREFIX=/usr/local", "MODULES=", "INSTALL_USER_ASSETS=0"]
    extra = ["notice", f"NOTICE_ARCHIVE={stage_archive(checkout)}"] if with_notices else []
    subprocess.run(make + ["-j2", target] + extra, cwd=checkout, check=True, capture_output=True)
    for name in FILES:
        assert (installed / name).is_file() == with_notices
        if with_notices:
            assert (installed / name).is_symlink() == (target == "install-links")
    if with_notices:
        assert os.access(installed / "cli-notice", os.X_OK)
        assert not (installed / "README.md").exists()
        result = subprocess.run(["bash", "vim-fzf", "one", "two"], cwd=checkout, capture_output=True)
        assert result.returncode == 1 and result.stderr == b"error Unknown option: two\n"
    result = subprocess.run([installed / "chrome-profile", "--profile", checkout / "missing", checkout],
                            capture_output=True, check=True)
    assert result.stderr.startswith(b"info ") == with_notices
    assert b"start Chrome once" in result.stderr
    subprocess.run(make + ["uninstall"], cwd=checkout, check=True, capture_output=True)
    for name in FILES:
        assert not os.path.lexists(installed / name)


def test_broken_renderer_keeps_existing_diagnostics(checkout):
    helpers = checkout / LIB
    (helpers / "cli_notice.py").write_text("""
def available(): return True
def info(message): raise BrokenPipeError()
def error(message): raise RuntimeError("handshake failed")
""")
    profile = helpers / "chrome-profile"
    result = subprocess.run([profile, "--profile", checkout / "missing", checkout],
                            capture_output=True, check=True)
    assert result.stderr == f"{checkout}/missing does not exist yet, start Chrome once\n".encode()
    result = subprocess.run(["python3", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])['fail']('test')",
                             profile], capture_output=True)
    assert result.returncode == 1 and result.stderr == b"ERROR: test\n"

    (helpers / "lib-notice").write_text("""
notice_available() { return 0; }
notice_info() { return 1; }
notice_error() { return 1; }
""")
    for command, script in {
        "print-text-error": 'echo "$1"',
        "print-text-info": 'echo "$1"',
        "fzf": "echo 'a file'",
        "vi": 'test "$1" = "a file"',
        "history_append": "cat >/dev/null",
    }.items():
        tool = checkout / command
        tool.write_text("#!/bin/sh\n" + script + "\n")
        tool.chmod(0o755)
    (checkout / "a file").touch()
    env = dict(os.environ, PATH=f"{checkout}:{os.environ['PATH']}")
    result = subprocess.run(["bash", "vim-fzf", "one", "two"], cwd=checkout, env=env, capture_output=True)
    assert result.returncode == 1 and result.stderr == b"ERROR: Unknown option: two\n"
    result = subprocess.run(["bash", "vim-fzf"], cwd=checkout, env=env, capture_output=True, check=True)
    assert result.stderr == b"Editing a file...\n"
