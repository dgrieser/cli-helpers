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
    for name in ("lib-notice", "cli-notice", "cli_notice.py"):
        shutil.copy(renderer / name, lib)
    for name in ("lib-log", "lib-curl", "local-config", "config-merge", "cli_log.py"):
        shutil.copy(LIB / name, lib)
    installer = tmp_path / "install-git-release"
    installer.write_text((ROOT / installer.name).read_text().replace(
        'INSTALL_PATH="/usr/local/bin"', 'INSTALL_PATH="$HOME"'))
    installer.chmod(0o755)
    updater = (ROOT / "updater").read_text().replace('/var/log/${APP_NAME}.log', '${HOME}/update.log')
    updater = updater.replace("/usr/local/lib/cli-helpers", str(lib))
    updater = updater.replace("/usr/share/bash-completion/completions", str(tmp_path / "completions"))
    (tmp_path / "completions").mkdir()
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


@pytest.fixture
def claude(commands):
    settings = commands / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text('{"env":{"WAYLAND_DISPLAY":"wayland-1"},"model":"opus"}')
    shipped = commands / "lib/cli-helpers/claude"
    shipped.mkdir()
    (shipped / "settings.json").write_text('{}')
    for name, body in {
        "systemctl": 'echo "WAYLAND_DISPLAY=${DISPLAY_NAME:-wayland-1}"',
        "curl": 'while [ "$1" != -o ]; do shift || exit 1; done; echo : > "$2"',
        ".local/bin/claude": 'echo "[]"',
    }.items():
        exe = commands / name
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/bash\n" + body + "\n")
        exe.chmod(0o755)
    return commands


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
    assert " Artifact  tool-linux-amd64.deb" in ANSI.sub("", output)
    assert "Install with apt" in log and "Install with apt" not in output
    assert "0 failed" not in output and "0 skipped" not in output


def test_nested_release_preview_keeps_one_heading(commands):
    (commands / "dpkg-deb").write_text(
        '#!/bin/bash\ncase "$3" in Package) echo tool;; Version) echo 1.2.3;; esac\n')
    rc, output = run(commands, "bash updater --dry-run dive")
    assert rc == 0 and "Release preview" not in output
    assert " Version   tool · (not installed) → 1.2.3" in ANSI.sub("", output)
    assert not (commands / "update.log").read_text()


def test_nested_release_details_follow_custom_padding(commands):
    rc, output = run(commands, "bash updater --verbose dive", CLI_NOTICE_PADDING="2,3")
    assert rc == 0, output
    display = ANSI.sub("", output)
    assert "  1/1         dive" in display
    assert "  Artifact    tool-linux-amd64.deb" in display
    assert "  Package     Install with apt" in display
    assert "  Ready       dive · package installed" in display


@pytest.mark.parametrize("verbose", [False, True])
def test_claude_settings_and_display_report_once(claude, verbose):
    rc, output = run(claude, "bash updater claude" + (" --verbose" if verbose else ""))
    assert rc == 0, output
    log = (claude / "update.log").read_text()
    message = f"{claude}/.claude is up to date"
    assert log.count(message) == 1 and "\033" not in log
    display = ANSI.sub("", output)
    assert display.count(message) == int(verbose)
    assert " 1/1       claude" in display
    assert " OK " not in display and " INFO " not in display


def test_plain_claude_preview_reports_directory_once(claude):
    rc, output = run(claude, "bash updater --dry-run claude", NO_COLOR="1")
    assert rc == 0 and "\033" not in output
    assert output.count(".claude is up to date") == 1


@pytest.mark.parametrize("theme,column", [("badge", 15), ("line", 13)])
def test_changed_display_alignment_and_preview(claude, theme, column):
    settings = claude / ".claude/settings.json"
    original = settings.read_text()
    options = dict(CLI_NOTICE_THEME=theme, CLI_NOTICE_LABEL_WIDTH="12", DISPLAY_NAME="wayland-2")
    rc, output = run(claude, "bash updater --dry-run claude", **options)
    assert rc == 0 and settings.read_text() == original
    assert ANSI.sub("", output).count(".claude is up to date") == 1
    assert "Would update" in output and "WAYLAND_DISPLAY" in output
    rc, output = run(claude, "bash updater claude", **options)
    assert rc == 0 and "wayland-2" in settings.read_text()
    rows = ANSI.sub("", output).splitlines()
    for label, value in (("1/1", "claude"), ("Config", "Updating"), ("Done", "1 completed"), ("Log", "/")):
        row = next(r for r in rows if r.lstrip().startswith(label + " "))
        assert row.index(value) == column, row


def test_helper_failure_reaches_summary_and_log(claude):
    (claude / ".claude/settings.json").write_text("{")
    rc, output = run(claude, "bash updater claude")
    log = (claude / "update.log").read_text()
    assert rc == 1 and "1 failed" in output, output
    assert "ERROR" in output and "ERROR" in log and "\033" not in log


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
