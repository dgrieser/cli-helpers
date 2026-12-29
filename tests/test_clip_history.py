"""Exercise clip-history in the running fzf picker."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

pexpect = pytest.importorskip("pexpect")
ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "lib/cli-helpers/clip-plugins"
ORIGINAL = b"older entry\nsecond line"
EDITED = b"older copy\nsecond line"


@pytest.fixture
def env(tmp_path):
    return dict(os.environ, HOME=str(tmp_path), TMPDIR=str(tmp_path), XDG_RUNTIME_DIR=str(tmp_path),
                XDG_CONFIG_HOME=str(tmp_path), XDG_SESSION_TYPE="x11", WAYLAND_DISPLAY="",
                PATH=f"{tmp_path}:{ROOT}:{os.environ['PATH']}", CLIP_HISTORY_DIR=str(tmp_path / "history"),
                CLIP_HISTORY="1", TERM="xterm-256color", LC_ALL="C.UTF-8", FZF_DEFAULT_OPTS="",
                FZF_DEFAULT_OPTS_FILE="", NO_COLOR="1")


def executable(path, script):
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(0o755)


def plugin(tmp_path, name, key, **options):
    folder = tmp_path / "cli-helpers/clip-history/plugins"
    folder.mkdir(parents=True, exist_ok=True)
    info = dict(name=name, description="Test plugin", shortcut=key, **options)
    executable(folder / name, f"""if [ "$1" = describe ]; then
    cat <<'EOF'
{json.dumps(info)}
EOF
else
    echo "$CLIP_PLUGIN_ANSWER_WORD" > "$CLIP_PLUGIN_OUTPUT"
    echo '{{"action":"new"}}'
fi""")


def fzf_has_transform(env):
    return not subprocess.run(["fzf", "--bind", "ctrl-e:transform(true)", "--filter", "row"],
                              input=b"row\n", capture_output=True, env=env).returncode


def test_shortcuts_validate_keys_without_hiding_plugins(tmp_path, env):
    plugin(tmp_path, "mr-message", "alt-m", available=False)
    plugin(tmp_path, "first", "ctrl-x", types=["json"])
    plugin(tmp_path, "second", "ctrl-x")
    plugin(tmp_path, "other", "f4")
    defaults = tmp_path / "fzf-defaults"
    defaults.write_text("# Don't bind these keys\n# --bind=ctrl-x:abort\n"
                        "--color=fg:#ffffff --bind='alt-w:ignore,alt-r:abort' # --expect f4\n")
    env.update(FZF_DEFAULT_OPTS_FILE=str(defaults), FZF_DEFAULT_OPTS="--expect f3,alt-q --toggle-sort=alt-s")
    for i, key in enumerate(["alt-p", "ctrl-o", "ctrl-e", "ctrl-p", "ctrl-g", "ctrl-r", "ctrl-m", "ctrl-i",
                             "alt-b", "alt-r", "alt-q", "alt-s", "enter", "esc", "start", "a", "f13", [],
                             "alt-x:abort,alt-y", "alt-x\nctrl-d"]):
        plugin(tmp_path, f"invalid{i}", key)
    result = subprocess.run([PLUGINS, "shortcuts"], env=env, text=True, capture_output=True, check=True)
    keys = [line.split("\t") for line in result.stdout.splitlines()]
    assert [(key, label) for key, _, label in keys] == [("ctrl-x", "first"), ("f4", "other")]
    assert "already in use" in result.stderr and "invalid shortcut" in result.stderr
    listed = subprocess.check_output([PLUGINS, "list"], env=env, text=True)
    assert "invalid0\t" in listed and "second\t" in listed
    assert "mr-message\t" not in listed
    entry = tmp_path / "entry"
    entry.write_text("plain text")
    choose = [PLUGINS, "choose", "text", entry, tmp_path / "output", *keys[0][:2]]
    assert subprocess.run(choose, env=env).returncode == 3
    # If the first plugin goes away, a running picker must not run the second one.
    plugin(tmp_path, "first", "ctrl-x", available=False)
    assert subprocess.run(choose, env=env).returncode == 3
    assert not (tmp_path / "output").exists()


@pytest.mark.skipif(not shutil.which("fzf"), reason="fzf required")
def test_plugin_shortcut_asks_questions_and_skips_unsupported_keys(tmp_path, env):
    plugin(tmp_path, "custom", "alt-k", match="^hello$",
           questions=[{"id": "word", "prompt": "New word:"}])
    plugin(tmp_path, "unsupported", "f9")
    # Simulate an older fzf that rejects one of the proposed keys.
    executable(tmp_path / "fzf", f"""case "$*" in *f9:*) exit 2 ;; esac
exec "{shutil.which('fzf')}" "$@"
""")
    subprocess.run(["clip-history", "add"], input=b"hello", env=env, check=True)
    with pexpect.spawn("/bin/bash", ["-c", "clip-history select --print > result"],
                       cwd=str(tmp_path), env=env, timeout=6, dimensions=(32, 140)) as child:
        child.expect_exact(b"fzf does not support plugin shortcut f9")
        child.expect_exact(b"1/1")
        child.send(b"\x1bk")
        child.expect_exact(b"New word:")
        child.send(b"world\r")
        child.expect_exact(b"2/2")
        child.send(b"\x1bk")
        child.expect_exact(b"does not fit this entry")
        child.send(b" ")
        child.expect_exact(b"2/2")
        child.send(b"\r")
        child.expect(pexpect.EOF)
    assert (tmp_path / "result").read_bytes() == b"world\n"


@pytest.mark.skipif(not shutil.which("fzf"), reason="fzf required")
@pytest.mark.parametrize("target", ["https://example.org/a?x=1&y=$(false)#part", "~/a file's name.txt"])
def test_open_in_picker(tmp_path, env, target):
    (tmp_path / "a file's name.txt").touch()
    # The dialog may still be waiting for confirmation when the popup closes.
    executable(tmp_path / "open-confirm", """[ "$#" = 1 ] && [ "$1" = - ] || exit 1
cat > "$HOME/opened"
while [ -f "$HOME/wait" ]; do sleep 0.1; done""")
    plugin(tmp_path, "conflict", "ctrl-o")
    for entry in (target, "unrelated"):
        subprocess.run(["clip-history", "add"], input=entry, text=True, env=env, check=True)
    (tmp_path / "wait").touch()
    try:
        with pexpect.spawn("/bin/bash", ["-c", "clip-history select --print > result"],
                           cwd=str(tmp_path), env=env, timeout=6, dimensions=(32, 140)) as child:
            child.expect_exact(b"2/2")
            child.send(b"\x1b[A")
            child.sendcontrol("o")
            child.expect(pexpect.EOF)
        deadline = time.monotonic() + 3
        while not (tmp_path / "opened").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        (tmp_path / "wait").unlink()
    assert (tmp_path / "opened").read_text() == target
    assert (tmp_path / "result").read_bytes() == b""
    assert len(list((tmp_path / "history").iterdir())) == 2


@pytest.mark.skipif(not shutil.which("fzf"), reason="fzf required")
def test_open_rejects_secret(tmp_path, env):
    executable(tmp_path / "open-confirm", 'touch "$HOME/opened"')
    target = b"https://example.org?token=abcd12345678"
    subprocess.run(["clip-history", "add"], input=target, env=env, check=True)
    with pexpect.spawn("/bin/bash", ["-c", "clip-history select --print > result"],
                       cwd=str(tmp_path), env=env, timeout=6, dimensions=(32, 140)) as child:
        child.expect_exact(b"1/1")
        child.sendcontrol("o")
        child.expect_exact(b"Select a path or URL")
        child.expect_exact(b"Press any key to go back")
        child.send(b" ")
        child.expect_exact(b"1/1")
        child.send(b"\r")
        child.expect(pexpect.EOF)
    assert (tmp_path / "result").read_bytes() == target
    assert not (tmp_path / "opened").exists()


@pytest.mark.skipif(not shutil.which("fzf"), reason="fzf required")
def test_plugin_menu_and_preview_keys(tmp_path, env):
    plugin(tmp_path, "conflict", "ctrl-p")
    subprocess.run(["clip-history", "add"], input=b"history text", env=env, check=True)
    with pexpect.spawn("/bin/bash", ["-c", "clip-history select --print > result"],
                       cwd=str(tmp_path), env=env, timeout=6, dimensions=(32, 140)) as child:
        child.expect_exact(b"1/1")
        child.send(b"\x1bp")
        child.sendcontrol("p")
        child.expect_exact(b"Plugin:")
        child.expect_exact(b"Replace")
        child.send(b"\x1b")
        child.expect_exact(b"1/1")
        child.send(b"\r")
        child.expect(pexpect.EOF)
    assert (tmp_path / "result").read_bytes() == b"history text"


@pytest.mark.skipif(not shutil.which("fzf"), reason="fzf required")
@pytest.mark.parametrize("url,menu,transform", [
    ("https://gitlab.example/team/repo/-/merge_requests/12", False, True),
    ("https://github.example/team/repo/pull/34", True, True),
    ("https://github.example/team/repo/pull/34", False, False),
])
def test_mr_message_copies_closes_and_keeps_url(tmp_path, env, url, menu, transform):
    if transform and not fzf_has_transform(env):
        pytest.skip("fzf with transform support required")
    if not transform:
        # An older fzf cannot close the picker for a plugin: it stays open.
        executable(tmp_path / "fzf", f"""case "$*" in *"ctrl-e:transform(true)"*) exit 2 ;; esac
exec "{shutil.which('fzf')}" "$@"
""")
    plugin(tmp_path, "another", "alt-m")
    for command in ("git-find-repo", "git-default", "gh", "git", "jq"):
        executable(tmp_path / command, "exit 1")
    executable(tmp_path / "git-mr", """case "$1" in
    --help) echo --print-message ;;
    --print-message) echo "Review $2" ;;
    *) exit 1 ;;
esac""")
    executable(tmp_path / "xclip", 'cat > "$HOME/$3"')
    subprocess.run(["clip-history", "add"], input=url, env=env, text=True, check=True)
    with pexpect.spawn("/bin/bash", ["-c", "clip-history select --print > result"],
                       cwd=str(tmp_path), env=env, timeout=6, dimensions=(32, 140)) as child:
        child.expect_exact(b"1/1")
        if menu:
            child.sendcontrol("p")
            child.expect_exact(b"Replace")
            # The second one by name, after "another".
            child.send(b"\x1b[B\r")
        else:
            child.send(b"\x1bm")
        if not transform:
            child.expect_exact(b"2/2")
            child.send(b"\x1b")
        child.expect(pexpect.EOF)
        assert (b"Abort." in child.before) == (not transform)
    assert child.exitstatus == (0 if transform else 1)
    message = f"Review {url}"
    assert (tmp_path / "clipboard").read_text() == (tmp_path / "primary").read_text() == message
    assert (tmp_path / "result").read_bytes() == b""
    assert {file.read_text() for file in (tmp_path / "history").iterdir()} == {url, message}


@pytest.mark.parametrize("commands,expected", [
    (":s/entry/copy/\r:wq\r", EDITED),
    (":s/entry/copy/\r:q!\r", ORIGINAL),
    (":s/entry/copy/\r:w\r:cq\r", ORIGINAL),
    (":wq\r", ORIGINAL),
])
def test_edit_in_picker(tmp_path, env, commands, expected):
    history = tmp_path / "history"
    if not shutil.which("vim") or not shutil.which("fzf") or not fzf_has_transform(env):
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
