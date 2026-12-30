"""Check what interactive prompts write before and after a terminal resize."""
import os
from pathlib import Path
import runpy
import sys

import pytest

pexpect = pytest.importorskip("pexpect")
ROOT = Path(__file__).resolve().parents[1]


def test_confirmation_can_abort_on_escape_without_changing_the_default():
    script = """
import runpy, sys
confirm = runpy.run_path(sys.argv[1])['confirm']
print('first', confirm('Reset?', esc_aborts=True))
print('second', confirm('Continue?'))
"""
    with pexpect.spawn(sys.executable, ["-c", script, str(ROOT / "prompt")], env=dict(os.environ, NO_COLOR="1"),
                       encoding="utf-8", timeout=3) as child:
        child.expect_exact("Reset? [y/N]")
        child.send("y\x1b")
        child.expect_exact("first None")
        child.expect_exact("Continue? [y/N]")
        child.send("\x1b")
        child.expect_exact("Continue? [y/N]")
        child.send("\r")
        child.expect_exact("second False")
        child.expect(pexpect.EOF)


def test_progress_clips_by_terminal_cells_inside_colour():
    clip = runpy.run_path(str(ROOT / "prompt"))["progress_line"]
    colour, reset = "\033[38;5;245m", "\033[0m"
    text = colour + "a\u0301界xy" + reset
    assert clip(text, 5) == text
    assert clip(text, 4) == colour + "a\u0301界…" + reset
    assert clip(text, 3) == colour + "a\u0301…" + reset
    assert clip(text, 1) == colour + "…" + reset


@pytest.mark.parametrize("color", [True, False])
def test_select_anchors_each_frame_before_waiting_for_input(color):
    env = dict(os.environ, TERM="xterm-256color")
    env.pop("NO_COLOR", None)
    if not color:
        env["NO_COLOR"] = "1"
    args = ["-p", "Next:", "copy=Copy response", "recheck=Check again", "Repeat", "Prompt", "Quit"]
    with pexpect.spawn(str(ROOT / "prompt-select"), args, env=env, encoding="utf-8",
                       timeout=3, dimensions=(20, 168)) as child:
        # Return from the hint to the heading before a resize can reflow either
        # the highlight or the hint. The next clear must start right there.
        child.expect_exact("\033[6A\r")
        assert "Copy response" + ("\033[0m" if color else "\r\n") in child.before
        child.setwinsize(20, 35)
        child.send("\033[B")
        child.expect_exact("\033[6A\r")
        assert child.before.startswith("\r\033[J")
        assert "❯ 2  Check again" in child.before
        child.send("\r")
        child.expect(pexpect.EOF)
        assert child.before.startswith("\r\033[J")
        assert child.before.endswith("recheck")


def test_number_for_rejects_invalid_counts_and_edits_prefill():
    args = ["--number-for", "auto", "Rounds", "15", "auto=Auto", "quit=Quit"]
    with pexpect.spawn(str(ROOT / "prompt-select"), args, env=dict(os.environ, NO_COLOR="1"),
                       encoding="utf-8", timeout=3) as child:
        child.expect_exact("Choose:")
        child.send("\r")
        child.expect_exact("Rounds: 15\r\033[10C")
        child.send("\033[H\033[3~")
        child.expect_exact("Rounds: 5\r\033[8C")
        child.send("0\r")
        child.expect_exact("\a")
        child.send("\033[F\0251234567890\r")
        child.expect_exact("\a")
        child.send("\0253\r")
        child.expect(pexpect.EOF)
        assert child.before.endswith("auto:3")


def test_full_width_completion_highlight_preserves_last_cell():
    env = dict(os.environ, TERM="xterm-256color")
    env.pop("NO_COLOR", None)
    candidate = "a" * 24
    with pexpect.spawn(str(ROOT / "prompt-complete"), ["-p", "Choose:", candidate, "second"],
                       env=env, encoding="utf-8", timeout=3, dimensions=(20, 20)) as child:
        child.expect_exact("Choose")
        child.send("\t")
        # Erase before the text. An erase after the ellipsis would remove it
        # because the cursor stays in the last column until the next character.
        child.expect_exact("\033[K❯ " + "a" * 17 + "…\033[0m")
        child.send("\r")
        child.expect(pexpect.EOF)
        assert child.before.endswith(candidate)
