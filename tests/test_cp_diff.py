"""Use scripted choices and temporary files, without launching Meld."""
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def copy_tree(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("CLI_NOTICE_COLOR", "never")
    monkeypatch.setenv("CLI_NOTICE_NO_COLON", "0")
    monkeypatch.setenv("CLI_NOTICE_LABEL_WIDTH", "0")
    for name, script in {
        "prompt-select": 'echo "$CHOICE"',
        "prompt-yes-no": "exit 0",
        "prompt-continue-yes": "exit 0",
        "meld": 'echo edited > "$4"',
    }.items():
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\n" + script + "\n")
        stub.chmod(0o755)

    def run(choice):
        monkeypatch.setenv("CHOICE", choice)
        return subprocess.run([ROOT / "cp-diff", source, target], cwd=tmp_path,
                              text=True, capture_output=True, timeout=5)

    return source / "a file", target / "a file", run


def test_link_statuses(copy_tree, tmp_path):
    source, target, run = copy_tree
    source.symlink_to(tmp_path / "new")
    target.symlink_to(tmp_path)
    assert run("s").stderr == f"Skipped: {source}\n"
    assert target.readlink() == tmp_path
    result = run("u")
    assert result.returncode == 0
    assert result.stderr == f"Updated symbolic link: {target}\n"
    assert target.readlink() == source.readlink()


@pytest.mark.parametrize("fail", [False, True])
def test_edited_file_is_saved_before_reporting_success(copy_tree, tmp_path, fail):
    source, target, run = copy_tree
    source.write_text("source\n")
    target.write_text("original\n")
    if fail:
        stub = tmp_path / "cp"
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
    result = run("e")
    if fail:
        assert result.returncode == 1
        assert "Edited and saved" not in result.stderr
        assert target.read_text() == "original\n"
        assert "Edited copy kept at" in result.stderr
    else:
        assert result.returncode == 0
        assert result.stderr == f"Edited and saved: {target}\n"
        assert target.read_text() == "edited\n"
        assert not list(tmp_path.glob("tmp.*"))
