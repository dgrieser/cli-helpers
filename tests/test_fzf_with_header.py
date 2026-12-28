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

    def start(*args, defaults="", **env):
        result = tmp_path / "output"
        command = 'printf "NAME\\nfirst\\nsecond/path\\n" | "$@" > output'
        child = pexpect.spawn(
            "/bin/bash", ["-c", command, "bash", str(PICKER), *args],
            env=dict(ENV, TMPDIR=str(tmp_path), FZF_DEFAULT_OPTS=defaults, **env),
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


def test_stable_preview_across_reload_and_filter(picker, tmp_path):
    child, result = picker(
        "--preview-key-command", "echo {1}", "--",
        "--preview", "echo {1} >> starts; echo streaming-{1}; sleep 30",
        "--preview-window", "right,50%,follow",
        "--bind", r"ctrl-r:reload-sync(printf 'NAME\nfirst  changed\nsecond/path  changed\n')",
    )
    child.expect_exact("streaming-first")
    child.send("\x12")
    child.expect_exact("changed")
    child.send("sec")
    child.expect_exact("streaming-second/path")
    child.send("zzz")
    child.expect_exact("0/2")
    child.send("\x15")
    child.expect_exact("streaming-first")
    assert finish(child, result, "\r").startswith("first")
    assert (tmp_path / "starts").read_text().splitlines() == ["first", "second/path", "first"]


def test_custom_preview_toggle_leaves_ctrl_p_to_caller(picker):
    child, result = picker(
        "--preview-toggle-key", "alt-p", "--",
        "--preview", "echo viewing-{1}", "--preview-window", "right,50%,hidden",
        "--bind", "ctrl-p:print(plugins)+accept",
    )
    child.send("\x1bp")
    child.expect_exact("viewing-first")
    assert finish(child, result, "\x10") == "plugins\nfirst\n"


def test_keyed_preview_hidden_until_requested(picker, tmp_path):
    child, result = picker(
        "--preview-key-command", "echo {1}", "--",
        "--preview", "echo {1} >> starts; echo viewing-{1}",
        "--preview-window", "right,50%,hidden",
    )
    child.send("sec")
    child.expect_exact("1/2")
    child.send("\x10")
    child.expect_exact("viewing-second/path")
    child.send("\x10\x15")
    child.expect_exact("2/2")
    child.send("\x10")
    child.expect_exact("viewing-first")
    finish(child, result, "\r")
    assert (tmp_path / "starts").read_text().splitlines() == ["second/path", "first"]


def test_size_of_an_outer_picker_is_not_inherited(picker, tmp_path):
    child, result = picker(
        "--command", "echo \"[$FZF_PREVIEW_COLUMNS]\" > size; printf 'NAME\\nfirst\\n'",
        "--preview-key-command", "case {1} in first) echo \"$FZF_PREVIEW_COLUMNS\" ;; esac", "--",
        "--preview", "echo {1} >> starts; echo viewing-{1}", "--preview-window", "right,50%,hidden",
        FZF_PREVIEW_COLUMNS="93",
    )
    child.send("\x10")
    child.expect_exact("viewing-first")
    finish(child, result, "\r")
    # fzf names no width for the preview while it is hidden
    assert (tmp_path / "size").read_text() == "[]\n"
    assert (tmp_path / "starts").read_text() == "first\n"


def test_follow_stays_scrolled_on_new_data_and_reload(picker, tmp_path):
    stream = tmp_path / "stream"
    stream.write_text(
        "#!/bin/bash\necho started >> starts\n"
        "for n in {1..100}; do echo row-$n; done\n"
        "while [ ! -e more ]; do sleep 0.05; done\n"
        "echo newest-line\ntouch sent\nsleep 30\n"
    )
    stream.chmod(0o755)
    child, result = picker(
        "--preview-key-command", "echo {1}", "--",
        "--preview", str(stream), "--preview-window", "right,50%,follow",
        "--bind", r"ctrl-r:reload-sync(printf 'NAME\nfirst  reloaded\n')",
        "--bind", "ctrl-b:preview-bottom",
    )
    child.expect_exact("row-100")
    child.send("\x1b[5~")
    child.expect_exact("row-50")
    (tmp_path / "more").touch()
    child.send("\x12")
    child.expect_exact("reloaded")
    assert "newest-line" not in child.before
    with pytest.raises(pexpect.TIMEOUT):
        child.expect_exact("newest-line", timeout=0.4)
    assert (tmp_path / "sent").exists()
    child.send("\x02")
    child.expect_exact("newest-line")
    assert (tmp_path / "starts").read_text() == "started\n"
    finish(child, result, "\r")
