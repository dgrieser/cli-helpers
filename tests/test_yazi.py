from pathlib import Path
import subprocess

import pytest
import tomlkit


LIB = Path(__file__).resolve().parents[1] / "lib/cli-helpers"
YAZI = LIB / "yazi"

# Previously shipped th.git assignments. Yazi now loads [git] as a read-only section.
OLD_GIT = '''th.git = th.git or {}
th.git.unknown_sign = "  "
th.git.modified_sign = "✎ "
th.git.ignored_sign = "* "
th.git.untracked_sign = "? "
th.git.deleted_sign = "✘ "
th.git.updated_sign = "☑ "
th.git.clean_sign = "  "
th.git.added_sign = "✔ "

th.git.unknown = ui.Style():fg("darkgray")
th.git.ignored = ui.Style():fg("darkgray")
th.git.untracked = ui.Style():fg("red"):bold()
th.git.modified = ui.Style():fg("lightyellow"):bold()
th.git.added = ui.Style():fg("green"):bold()
th.git.deleted = ui.Style():fg("red"):bold()
th.git.updated = ui.Style():fg("yellow")
th.git.clean = ui.Style():fg("darkgray")
'''


def test_upgrade_yazi(tmp_path):
    init = tmp_path / "init.lua"
    init.write_text('require("local"):setup()\n\n' + OLD_GIT)
    config = tmp_path / "yazi.toml"
    config.write_text('[preview]\nimage = true\nmax_width = 800\n')
    theme = tmp_path / "theme.toml"
    theme.write_text('[mgr]\nborder_symbol = "|"\n')
    merge = [LIB / "config-merge", YAZI, tmp_path]

    subprocess.run([*merge, "--dry-run"], check=True)
    assert OLD_GIT in init.read_text() and "image = true" in config.read_text()
    subprocess.run(merge, check=True)

    assert "th.git" not in init.read_text()
    assert 'require("local"):setup()' in init.read_text()
    assert 'require("git"):setup' in init.read_text()
    assert tomlkit.parse(config.read_text())["preview"] == {"max_width": 800}
    styles = tomlkit.parse(theme.read_text())
    assert styles["mgr"]["border_symbol"] == "|"
    assert styles["git"]["staged_sign"] == styles["git"]["unstaged_sign"] == "✎ "
    assert styles["git"]["staged"] == styles["git"]["unstaged"] == {"fg": "lightyellow", "bold": True}
    assert "is up to date" in subprocess.run(merge, check=True, capture_output=True, text=True).stderr


def test_upgrade_custom_git_styles(tmp_path):
    init = tmp_path / "init.lua"
    init.write_text(OLD_GIT.replace("✎ ", "M ").replace("lightyellow", "blue")
                    + 'th.git.staged_sign = "S "\n')
    theme = tmp_path / "theme.toml"
    theme.write_text('[git]\nuntracked_sign = "U "\n')
    merge = [LIB / "config-merge", YAZI, tmp_path]
    subprocess.run(merge, check=True)
    assert "th.git" not in init.read_text()
    assert "is up to date" in subprocess.run(merge, check=True, capture_output=True, text=True).stderr
    git = tomlkit.parse(theme.read_text())["git"]
    assert git["untracked_sign"] == "U "
    assert git["staged_sign"] == "S "
    assert git["unstaged_sign"] == "M "
    assert git["staged"] == git["unstaged"] == {"fg": "blue", "bold": True}
    assert "modified" not in git and "modified_sign" not in git


@pytest.mark.parametrize("assignment", [
    'th.git.untracked_sign = local_sign()',
    'th["git"].untracked_sign = "U "',
    "th[ 'git' ].untracked_sign = 'U '",
])
def test_keep_dynamic_git_styles_in_lua(tmp_path, assignment):
    init = tmp_path / "init.lua"
    custom = f"th.git = th.git or {{}}\n{assignment}\n"
    init.write_text(custom)
    subprocess.run([LIB / "config-merge", YAZI, tmp_path], check=True)
    assert custom in init.read_text()
    assert not (tmp_path / "theme.toml").exists()
