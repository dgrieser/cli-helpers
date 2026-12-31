"""Run real helpers in a private terminal with fake package managers and a private log."""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib/cli-helpers"
ANSI = re.compile(r"\033\[[0-9;]*[a-zA-Z]")


@pytest.fixture
def commands(tmp_path):
    renderer = Path(os.environ.get("TEST_NOTICE_DIR", LIB))
    if not (renderer / "lib-notice").is_file() or "notice_roll()" not in (renderer / "lib-notice").read_text():
        pytest.skip("requires cli-notice with rolling windows")
    lib = tmp_path / "lib/cli-helpers"
    lib.mkdir(parents=True)
    for name in ("lib-notice", "cli-notice"):
        shutil.copy(renderer / name, lib)
    for name in ("lib-log", "lib-curl", "local-config"):
        shutil.copy(LIB / name, lib)
    shutil.copy(ROOT / "install-git-release", tmp_path)
    updater = (ROOT / "updater").read_text().replace('/var/log/${APP_NAME}.log', '${HOME}/update.log')
    assert '/var/log/' not in updater.split('LOGFILE_PATH="')[1].split('"')[0]
    (tmp_path / "updater").write_text(updater)
    (tmp_path / "update.log").touch()
    for name, body in {
        "loggedin": 'echo "$(id -u):$(id -un)"',
        "getent": 'echo "tester:x:1:1::$HOME:/bin/bash"',
        "sudo": 'case "$1" in env|apt|fwupdmgr|apt-get) exec "$@" ;; *) exit 88 ;; esac',
        "logger": 'cat >/dev/null',
        "fwupdmgr": 'echo "$1"; seq 1 16; echo "package $1" >&2; exit "${STATUS:-0}"',
        "apt-get": 'seq 1 16; echo "package $*"; exit "${STATUS:-0}"',
        "npm-pkg-dir": 'exit 2',
        "npm": 'seq 1 16; echo "npm $*"',
        "flatpak": 'if [ "$1" = remotes ]; then echo flathub; else seq 1 16; echo "flatpak $*"; fi',
        "gh": ('[ "$1" = auth ] && exit 0; while [ "$1" != -D ]; do shift || exit 1; done; '
               'touch "$2/tool-linux-amd64.deb"; seq 1 16'),
        "curl": 'exit 88',
        "unzip": 'exit 88',
        "file": 'exit 88',
        "dpkg": 'echo amd64',
        "apt": 'seq 1 16; echo installed',
        "dpkg-deb": 'exit 0',
    }.items():
        exe = tmp_path / name
        exe.write_text("#!/bin/bash\n" + body + "\n")
        exe.chmod(0o755)
    return tmp_path


def run(root, command, **settings):
    env = dict(PATH=f"{root}:/usr/bin:/bin", HOME=str(root), TERM="xterm-256color",
               SHELL="/bin/bash", LC_ALL="C.UTF-8", **settings)
    result = subprocess.run(["script", "-qec", "stty rows 24 cols 110; " + command, "/dev/null"],
                            cwd=root, env=env, text=True, capture_output=True, timeout=15)
    return result.returncode, result.stdout


@pytest.mark.parametrize("status", [0, 7])
def test_updater_terminal_and_plain_log(commands, status):
    rc, output = run(commands, "bash updater firmware", STATUS=str(status))
    log = (commands / "update.log").read_text()
    assert rc == int(bool(status)), output
    assert "Software updates" in output and "Updating" in output and "\033[J" in output
    assert "  + package get-devices" in ANSI.sub("", output)
    assert "package get-devices" in log and "1\n2\n3\n" in log and "\033" not in log
    assert "firmware" in log
    if status:
        assert "1 failed" in log and "package refresh" not in log
        assert "package get-devices" in output.rsplit("\033[J", 1)[-1]
    else:
        assert "1 completed" in log and "package update" in log
        assert "package update" not in output.rsplit("\033[J", 1)[-1]


@pytest.mark.parametrize("settings", [{"CI": "true"}, {"NO_COLOR": ""}, {"CLI_NOTICE_COLOR": "never"}])
def test_updater_no_pretty(commands, settings):
    rc, output = run(commands, "bash updater --dry-run firmware", **settings)
    assert rc == 0 and "\033" not in output and "Software updates" not in output
    assert "package get-devices" in output and "package get-updates" in output


def test_dry_run_keeps_full_preview_after_diagnostics_clear(commands):
    rc, output = run(commands, "bash updater --dry-run firmware")
    assert rc == 0 and "\033[J" in output
    preview = ANSI.sub("", output.rsplit("\033[J", 1)[-1])
    assert "get-updates\n1\n2\n3\n" in preview and "16\npackage get-updates" in preview
    assert "package refresh" not in preview and "package update\n" not in preview
    assert not (commands / "update.log").read_text()


def test_redirected_output(commands):
    rc, output = run(commands, "bash updater -d firmware >out", CLI_NOTICE_COLOR="always")
    assert rc == 0 and "\033" not in output
    assert "1\n2\n3\n" in (commands / "out").read_text()


def test_update_sources_and_nested_installer(commands):
    rc, output = run(commands, "bash updater apt flatpak wscat dive")
    log = (commands / "update.log").read_text()
    assert rc == 0, output
    for action in ("package update", "autoremove", "flatpak update -y", "npm install -g wscat", "installed"):
        assert action in log and action in output
    assert "4 completed" in log and "Artifact" in log and "\033" not in log
    assert "  + installed" in ANSI.sub("", output)


def test_release_installer(commands):
    command = 'bash install-git-release -a amd64 --no-cache -y https://github.com/example/tool'
    rc, output = run(commands, command)
    assert rc == 0, output
    assert "Install release" in output and "Artifact" in output and "Ready" in output
    assert "  + installed" in ANSI.sub("", output) and "\033[J" in output
    rc, output = run(commands, command+" 2>log", CLI_NOTICE_COLOR="always")
    assert rc == 0, output
    log = (commands / "log").read_text()
    assert "\033" not in log and "Installing from" in log and "1\n2\n3\n" in log
