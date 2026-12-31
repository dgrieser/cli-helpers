from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r"""
. "${ROOT}/lib/cli-helpers/lib-log"
APP_NAME=updater CURRENT_USER_HOME="${HOME}" CURRENT_USER_ID=1000 SUDO_USER=""
verbose() { :; }
needs() { :; }
eval "$(sed -n '/^claude_display_update() {$/,/^}$/p' "${ROOT}/updater" | sed "s|/usr/local/lib/cli-helpers|${ROOT}/lib/cli-helpers|")"
claude_display_update
"""

SETTINGS = {"env": {"OTHER": "1"}, "model": "opus"}


class ClaudeDisplayTest(unittest.TestCase):
    """Runs the display setup of Claude Code with a stand-in for systemctl."""

    def run_step(self, session, settings=SETTINGS, **env):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "bin").mkdir()
            systemctl = home / "bin/systemctl"
            systemctl.write_text(f"#!/bin/bash\ncat <<'END'\n{session}\nEND\n")
            systemctl.chmod(0o755)
            (home / "tmp").mkdir()
            config = home / ".claude/settings.json"
            config.parent.mkdir()
            config.write_text(json.dumps(settings))
            result = subprocess.run(
                ["bash", "-c", SCRIPT],
                env={"PATH": f"{home}/bin:{os.environ['PATH']}", "HOME": temp, "TMPDIR": f"{temp}/tmp",
                     "ROOT": str(ROOT), "dry_run": "0", "no_config": "0", **env},
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list((home / "tmp").iterdir()), [])
            return json.loads(config.read_text())

    def test_sets_the_display_of_the_session(self):
        expected = {"env": {"OTHER": "1", "WAYLAND_DISPLAY": "wayland-1"}, "model": "opus"}
        session = "DISPLAY=:0\nGNOME_WAYLAND_DISPLAY=no\nWAYLAND_DISPLAY=wayland-1"
        self.assertEqual(self.run_step(session), expected)
        old = {"env": {"OTHER": "1", "WAYLAND_DISPLAY": "wayland-0"}, "model": "opus"}
        self.assertEqual(self.run_step(session, old), expected)

    def test_changes_nothing_without_a_wayland_session(self):
        self.assertEqual(self.run_step("DISPLAY=:0\nXDG_SESSION_TYPE=x11"), SETTINGS)

    def test_changes_nothing_in_dry_run_or_without_config(self):
        self.assertEqual(self.run_step("WAYLAND_DISPLAY=wayland-0", dry_run="1"), SETTINGS)
        self.assertEqual(self.run_step("WAYLAND_DISPLAY=wayland-0", no_config="1"), SETTINGS)


if __name__ == "__main__":
    unittest.main()
