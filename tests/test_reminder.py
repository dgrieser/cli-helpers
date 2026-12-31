"""Exercise save notices in a private terminal and reminder directory."""
import os
from pathlib import Path
import re

import pytest

pexpect = pytest.importorskip("pexpect")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def reminders(tmp_path):
    directory = tmp_path / ".cache/reminder"
    directory.mkdir(parents=True)
    (directory / "open.md").write_text("# Original\n")
    (directory / "past.md_2025-01-02T03-04-05").write_text("# Past\n")
    for name, script in {
        "glow": "cat",
        "vim": """if grep -q '^# Original' "$1"; then
    echo '# Edited' > "$1"
else
    echo '# New 100%' > "$1"
fi""",
    }.items():
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\n" + script + "\n")
        stub.chmod(0o755)
    return directory


def run_reminder(home, *args, keys=None, expected_status=0, **settings):
    env = dict(HOME=str(home), TMPDIR=str(home), TERM="xterm-256color", LC_ALL="C.UTF-8",
               PATH=f"{home}:{os.environ['PATH']}", **settings)
    command = ["-c", 'exec "$@" 2>"$HOME/summary"', "bash", str(ROOT / "reminder"), *args]
    with pexpect.spawn("bash", command, cwd=str(home), env=env, encoding="utf-8", timeout=5) as child:
        if keys:
            child.expect_exact("Original")
            child.send(keys)
        child.expect(pexpect.EOF)
    assert child.exitstatus == expected_status, (home / "summary").read_text()
    return (home / "summary").read_text()


@pytest.mark.parametrize("color,bootstrap", [("never", "0"), ("always", "0"), ("always", "1")])
def test_save_summary(tmp_path, reminders, color, bootstrap):
    # Edit the active reminder, add and complete a new one, reopen the old one.
    output = run_reminder(tmp_path, keys="en \t \r", CLI_NOTICE_COLOR=color, CLI_LOG_BOOTSTRAP=bootstrap)
    assert re.sub(r"\033\[[0-9;]*m", "", output).splitlines() == [
        "+ added    New 100%",
        "✓ done     New 100%",
        "~ edited   Edited",
        "↺ reopened Past",
    ]
    assert (reminders / "open.md").read_text() == "# Edited\n"
    assert (reminders / "past.md").exists()
    assert list(reminders.glob("new-100.md_*"))
    if color == "never" or bootstrap == "1":
        assert "\033" not in output
    elif (ROOT / "lib/cli-helpers/cli-notice").is_file():
        for label in ("+ added", "✓ done", "~ edited", "↺ reopened"):
            assert f"m{label}\033[0m" in output


def test_single_add_uses_one_label(tmp_path, reminders):
    output = run_reminder(tmp_path, "--add", CLI_NOTICE_COLOR="never")
    assert output == f"Saved: {reminders}/new-100.md\n"


@pytest.mark.parametrize("args,keys", [(["--add"], None), ([], "n\r")])
def test_failed_add_keeps_draft(tmp_path, reminders, args, keys):
    stub = tmp_path / "cp"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    output = run_reminder(tmp_path, *args, keys=keys, expected_status=1, CLI_NOTICE_COLOR="never")
    assert "+ added" not in output and "Saved:" not in output
    assert "Draft kept at " in output
    draft = Path(output.split("Draft kept at ")[1].strip())
    assert draft.read_text() == "# New 100%\n"
    assert not (reminders / "new-100.md").exists()
