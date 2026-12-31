from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest

UPDATER = Path(__file__).resolve().parents[1] / "updater"

GLAB_SCRIPT = r"""
. "${UPDATER%/*}/lib/cli-helpers/lib-log"
APP_NAME=updater dry_run=0 no_config=0 CURRENT_USER_HOME="${HOME}" CURRENT_USER_ID=1000 CURRENT_USER_NAME=user
SUDO_USER="${AS_USER:-}"
# sudo -i: escapes all but letters, digits, _, - and $ for the login shell
as_user() {
    local arg command=""
    for arg in "$@"; do
        command+="$(sed 's/[^[:alnum:]_$-]/\\&/g' <<< "${arg}") "
    done
    bash -c "${command}"
}
verbose() { :; }
warning() { echo "$*" 1>&2; }
error() { echo "$*" 1>&2; }
needs() { :; }
updater_value() { echo "excluded.example"; }
eval "$(sed -n -e '/^docker_config_update() {$/,/^}$/p' -e '/^software-341-glab-docker@dev() {$/,/^}$/p' "${UPDATER}")"
software-341-glab-docker@dev
"""

# refuses the registry of another helper, like glab auth configure-docker
GLAB = r"""#!/bin/bash
[ "$*" = "auth configure-docker" ] || exit 0
config="${HOME}/.docker/config.json"
jq -e '.credHelpers["other.example"] == null' "${config}" > /dev/null || exit 1
content="$(jq '.credHelpers += {"glab.example": "glab", "excluded.example": "glab"}' "${config}")"
printf '%s\n' "${content}" > "${config}"
"""


class GlabDockerTest(unittest.TestCase):
    """Runs the setup of glab as the Docker credential helper with a stand-in for glab."""

    def run_step(self, **env):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "bin").mkdir()
            for name, content in {"glab": GLAB, "docker-credential-glab": "#!/bin/bash\n"}.items():
                (home / "bin" / name).write_text(content)
                (home / "bin" / name).chmod(0o755)
            config = home / ".docker/config.json"
            config.parent.mkdir()
            config.write_text(json.dumps({"auths": {}, "credHelpers": {"other.example": "other"}}))
            result = subprocess.run(
                ["bash", "-c", GLAB_SCRIPT],
                env={"PATH": f"{home}/bin:{os.environ['PATH']}", "HOME": temp, "UPDATER": str(UPDATER), **env},
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(config.read_text())

    def test_keeps_other_helpers_and_removes_excluded_ones(self):
        expected = {"auths": {}, "credHelpers": {"glab.example": "glab", "other.example": "other"}}
        self.assertEqual(self.run_step(), expected)
        self.assertEqual(self.run_step(AS_USER="as_user"), expected)


if __name__ == "__main__":
    unittest.main()
