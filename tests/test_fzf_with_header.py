"""Exercise the actual fzf key bindings on a pseudo-terminal."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

pexpect = pytest.importorskip("pexpect")
PICKER = Path(__file__).resolve().parents[1] / "fzf-with-header"
ENV = dict(os.environ, TERM="xterm-256color", FZF_DEFAULT_OPTS="", FZF_DEFAULT_OPTS_FILE="")
pytestmark = pytest.mark.skipif(
    not shutil.which("fzf") or subprocess.run(
        ["fzf", "--bind", "/:trigger(enter)", "--filter", "row"],
        input=b"row\n", capture_output=True, env=ENV,
    ).returncode != 0, reason="fzf with trigger support required",
)


@pytest.fixture
def picker(tmp_path):
    children = []

    def start(*args, defaults=""):
        result = tmp_path / "output"
        command = 'printf "NAME\\nfirst\\nsecond/path\\n" | "$@" > output'
        child = pexpect.spawn(
            "/bin/bash", ["-c", command, "bash", str(PICKER), *args],
            env=dict(ENV, TMPDIR=str(tmp_path), FZF_DEFAULT_OPTS=defaults),
            cwd=str(tmp_path), encoding="utf-8", timeout=5, dimensions=(32, 132),
        )
        children.append(child)
        child.expect_exact("NAME")
        return child, result

    yield start
    for child in children:
        child.close(force=True)


def finish(child, result, keys):
    child.send(keys)
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 0
    return result.read_text()


@pytest.mark.parametrize("keys,expected", [
    ("/revert\r", "alt-r"), ("/revert-on-branch\r", "alt-b"),
    ("/rev\t\t\r", "alt-b"), ("/rev\x1b[Z\r", "alt-b"),
    ("/rev\t\t\t\r", "alt-r"), ("/pick\r", "enter"),
    ("\x1br", "alt-r"), ("\r", "enter"),
])
def test_command_and_shortcut_return_same_query_key_and_row(picker, keys, expected):
    child, result = picker("--key-descriptions", "alt-r:revert,alt-b:revert on branch,enter:pick",
                           "second", "--", "--print-query", "--expect=enter,alt-r,alt-b")
    assert finish(child, result, keys) == f"second\n{expected}\nsecond/path\n"


def test_completion_footer_and_override(picker):
    child, result = picker("--key-descriptions", "alt-r:revert,alt-e:edit status,tab:next",
                           "--key-commands", "alt-r:undo change", "--", "--expect", "alt-r,alt-e,tab")
    child.send("/")
    child.expect_exact("/undo-change")
    child.expect_exact("/edit-status")
    child.expect_exact("/next")
    child.send("ed")
    child.expect_exact("/edit-status")
    child.expect_exact("tab complete")
    assert "/next" not in child.before
    child.send("\x15revert\r")
    child.expect_exact("Unknown command")
    assert finish(child, result, "\x15und\t\r") == "alt-r\nfirst\n"


def test_escape_restores_caller_tab_and_filter(picker):
    child, result = picker("--key-descriptions", "tab:next", "sec", "--", "--print-query",
                           "--bind", "tab:print(next)+accept")
    child.send("/ne")
    child.expect_exact("/next")
    child.send("\x1b")
    child.expect_exact(" commands")
    assert finish(child, result, "\t") == "sec\nnext\nsecond/path\n"


def test_literal_slash(picker):
    child, result = picker("--key-descriptions", "enter:choose", "second", "--", "--print-query")
    assert finish(child, result, "//\r\r") == "second/\nsecond/path\n"


@pytest.mark.parametrize("args,defaults", [
    (("--bind", "/:print(search)+accept"), ""),
    (("--bind=ctrl-n:down,/:print(search)+accept",), ""),
    ((), "--bind '/:print(search)+accept'"),
])
def test_existing_slash_binding_wins(picker, args, defaults):
    child, result = picker("--key-descriptions", "enter:choose", "--", *args, defaults=defaults)
    assert finish(child, result, "/") == "search\nfirst\n"


def test_slash_expect_wins(picker):
    child, result = picker("--key-descriptions", "enter:choose", "--", "--expect=enter,/")
    assert finish(child, result, "/") == "/\nfirst\n"


def test_command_opens_existing_question_and_preserves_row(picker, tmp_path):
    key = tmp_path / "key"
    key.write_text('#!/bin/bash\nprintf "%s\\n%s\\n" "$1" "$FZF_WITH_HEADER_ANSWER" > "$TMPDIR/answer"\n')
    key.chmod(0o755)
    child, _ = picker("--command", "printf 'NAME\\nfirst\\nsecond/path\\n'", "--key-command", str(key),
                      "--key-descriptions", "alt-e:edit status,tab:next", "--silent-keys", "alt-e",
                      "--ask", "alt-e:Value for {1}?", "sec", "--", "--expect", "tab")

    child.send("/edi\t\r")
    child.expect_exact("Value for second/path?")
    child.send("a/b\r")
    child.expect_exact(" commands")
    assert (tmp_path / "answer").read_text() == "alt-e\nsecond/path\na/b\n"


def test_inline_slash_binding_wins(picker, tmp_path):
    key = tmp_path / "key"
    key.write_text('#!/bin/bash\nprintf "%s\\n" "$1" > "$TMPDIR/selected"\necho handled >&2\n')
    key.chmod(0o755)
    child, _ = picker("--key-command", str(key), "--key-descriptions", "enter:choose",
                      "--silent-keys", "ctrl-a,/")
    child.send("/")
    child.expect_exact("handled")
    assert (tmp_path / "selected").read_text() == "/\nfirst\n"


def test_bind_uses_restored_query_and_cursor(picker):
    child, result = picker("--key-descriptions", "alt-r:revert", "--", "--print-query",
                           "--bind", "alt-r:print(reverted)+accept")
    child.send("\x1b[A")
    assert finish(child, result, "/revert\r") == "\nreverted\nsecond/path\n"


def test_command_for_tab_and_hidden_override(picker):
    child, result = picker("--key-descriptions", "enter:choose", "--key-commands", "tab:next",
                           "--", "--bind", "tab:print(next)+accept")
    assert finish(child, result, "/ne\t\r") == "next\nfirst\n"
