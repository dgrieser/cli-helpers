from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib/cli-helpers"
STYLE = "comment-style.md"
STYLED_SKILLS = sorted(str(p.parent.relative_to(LIB)) for p in LIB.glob("*/skills/*/SKILL.md")
                       if f"]({STYLE})" in p.read_text())


def test_agent_instructions_match_template(tmp_path):
    template = "agent-instructions.md.in"
    source = (LIB / template).read_text()
    (tmp_path / template).write_text(source)
    (tmp_path / f"{STYLE}.in").write_text((LIB / f"{STYLE}.in").read_text())
    for skill in STYLED_SKILLS:
        (tmp_path / skill).mkdir(parents=True)
    subprocess.run(["make", "agent-instructions", f"SHAREDDIR={tmp_path}"], cwd=ROOT, check=True)

    for path, agent in [("claude/CLAUDE.md", "Claude Code"), ("codex/AGENTS.md", "Codex")]:
        rendered = (tmp_path / path).read_text()
        assert rendered == source.replace("@AGENT@", agent)
        assert rendered == (LIB / path).read_text(), "Run make agent-instructions"

    assert {"claude/skills/address-review", "codex/skills/reply-comments"} < set(STYLED_SKILLS)
    copies = sorted(str(p.parent.relative_to(tmp_path)) for p in tmp_path.glob(f"*/skills/*/{STYLE}"))
    assert copies == STYLED_SKILLS, "Match COMMENT_STYLE_SKILLS in the Makefile"
    for skill in STYLED_SKILLS:
        style = (LIB / skill / STYLE).read_text()
        assert style == (LIB / f"{STYLE}.in").read_text(), "Run make agent-instructions"


@pytest.mark.parametrize("target", ["install", "install-links", "install-pth"])
def test_install_regenerates_agent_instructions(tmp_path, target):
    shutil.copy(ROOT / "Makefile", tmp_path)
    shutil.copytree(ROOT / "bash_completion", tmp_path / "bash_completion")
    lib = tmp_path / "lib/cli-helpers"
    shutil.copytree(LIB, lib)
    (lib / "agent-instructions.md.in").write_text("Updated for @AGENT@\n")
    (lib / "claude/CLAUDE.md").write_text("stale")
    (lib / "codex/AGENTS.md").unlink()
    (lib / f"{STYLE}.in").write_text("Updated style\n")

    dest = tmp_path / "stage"
    subprocess.run(["make", "-j2", target, f"DESTDIR={dest}", "PREFIX=/usr/local",
                    "INSTALL_USER_ASSETS=0", "MODULES=", "NOTICE_OFFLINE=1"], cwd=tmp_path, check=True)

    for path, agent in [("claude/CLAUDE.md", "Claude Code"), ("codex/AGENTS.md", "Codex")]:
        expected = f"Updated for {agent}\n"
        assert (lib / path).read_text() == expected
        if target != "install-pth":
            installed = dest / "usr/local/lib/cli-helpers" / path
            assert installed.read_text() == expected
            assert installed.is_symlink() == (target == "install-links")

    for skill in STYLED_SKILLS:
        assert (lib / skill / STYLE).read_text() == "Updated style\n"
        if target != "install-pth":
            assert (dest / "usr/local/lib/cli-helpers" / skill / STYLE).read_text() == "Updated style\n"
