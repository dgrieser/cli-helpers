"""Exercise clip-history's editor in the running fzf picker."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

pexpect = pytest.importorskip("pexpect")
ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = b"older entry\nsecond line"
EDITED = b"older copy\nsecond line"


@pytest.mark.parametrize("commands,expected", [
    (":s/entry/copy/\r:wq\r", EDITED),
    (":s/entry/copy/\r:q!\r", ORIGINAL),
    (":s/entry/copy/\r:w\r:cq\r", ORIGINAL),
    (":wq\r", ORIGINAL),
])
def test_edit_in_picker(tmp_path, commands, expected):
    history = tmp_path / "history"
    env = dict(os.environ, HOME=str(tmp_path), TMPDIR=str(tmp_path), XDG_RUNTIME_DIR=str(tmp_path),
               PATH=f"{ROOT}:{os.environ['PATH']}", CLIP_HISTORY_DIR=str(history), CLIP_HISTORY="1",
               TERM="xterm-256color", LC_ALL="C.UTF-8", FZF_DEFAULT_OPTS="", FZF_DEFAULT_OPTS_FILE="")
    if not shutil.which("vim") or not shutil.which("fzf") or subprocess.run(
        ["fzf", "--bind", "ctrl-e:transform(true)", "--filter", "row"],
        input=b"row\n", capture_output=True, env=env,
    ).returncode:
        pytest.skip("Vim and fzf with transform support required")

    for text in (ORIGINAL, b"recent entry", b"unrelated"):
        subprocess.run(["clip-history", "add"], input=text, env=env, check=True)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in history.iterdir()}

    # Edit the older match. The saved copy no longer matches the original query.
    child = pexpect.spawn("/bin/bash", ["-c", "clip-history select --print entry > result"],
                          cwd=str(tmp_path), env=env, timeout=5, dimensions=(32, 132))
    try:
        child.expect_exact(b"2/3")
        child.send(b"\x1b[A")
        child.expect_exact(b"second line")
        child.sendcontrol("e")
        child.expect_exact(b"edit.")
        child.expect_exact(b"older entry")
        child.send(commands.encode())
        child.expect_exact(b"4/4" if expected == EDITED else b"2/3")
        child.send(b"\r")
        child.expect(pexpect.EOF)
    finally:
        child.close(force=True)

    assert child.exitstatus == 0
    assert (tmp_path / "result").read_bytes() == expected
    assert len(list(history.iterdir())) == (4 if expected == EDITED else 3)
    for path, state in before.items():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == state
    assert not list((tmp_path / "cli-helpers/clip").iterdir())
