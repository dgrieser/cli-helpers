from pathlib import Path
import os
import subprocess
import tempfile
import unittest

UPDATER = Path(__file__).resolve().parents[1] / "updater"

# the functions under test on top of stand-ins for both daemons and systemctl,
# which log every call that changes something
SCRIPT = r"""
APP_NAME=updater SUDO="" SUDO_USER="" dry_run="${DRY_RUN:-0}" CURRENT_USER_HOME="${HOME}"
DOCKER_MIGRATION_IMAGE=image updater_config_home=""
log() { echo "$*" >> "${HOME}/log"; }
verbose() { :; }
warning() { echo "$*" 1>&2; }
error() { echo "$*" 1>&2; }
is_interactive() { return 1; }
systemctl() {
    log "systemctl $*"
    if [ "${1}" = "mask" ]; then
        [ -z "${FAIL_MASK:-}" ] || return 1
        touch "${HOME}/masked"
    fi
}
docker_rootful_has_state() { [ ! -e "${HOME}/masked" ]; }
docker_rootful() {
    case "${1} ${2}" in
        "volume ls") printf '%s\n' ${VOLUMES} ;;
        "ps -aq") echo c1 ;;
        "inspect -f") echo "container /db image mysql mount /var/lib/mysql volume data" ;;
        "pull -q") log "rootful pull" ;;
    esac
}
docker_rootless() {
    case "$*" in
        "docker pull"*) log "rootless pull" ;;
        "docker volume rm"*) log "rootless rm ${4}" ;;
        *"context use"*) log "context use rootless" ;;
    esac
}
docker_volume_check() { :; }
docker_volume_migrate() { log "copy ${1}"; }
eval "$(sed -n -e '/^docker_rootful_migrate() {$/,/^}$/p' -e '/^docker_rootless_activate() {$/,/^}$/p' "${UPDATER}")"
"${1}"
"""


class DockerMigrationTest(unittest.TestCase):
    """Runs the migration to rootless Docker of the updater without a daemon."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        state = self.home / ".local/state/cli-helpers"
        self.record = state / "docker-rootless-migration"
        self.pending = state / "docker-rootless-migration.pending"
        self.partial = state / "docker-rootless-migration.partial"

    def run_function(self, name, path=None, **env):
        return subprocess.run(
            ["bash", "-c", SCRIPT, "bash", name],
            env={"PATH": path or os.environ["PATH"], "HOME": str(self.home),
                 "UPDATER": str(UPDATER), "VOLUMES": "data", **env},
            capture_output=True, text=True, timeout=30)

    def log(self):
        log = self.home / "log"
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return lines

    def assert_finished(self):
        record = self.record.read_text()
        self.assertIn("volume data\n", record)
        self.assertIn("container db image mysql mount /var/lib/mysql volume data\n", record)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.partial.exists())

    def test_copies_masks_and_records(self):
        result = self.run_function("docker_rootful_migrate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log(), [
            "systemctl is-active --quiet docker.service", "rootful pull", "rootless pull", "copy data",
            "systemctl disable --now docker.socket docker.service",
            "systemctl mask docker.socket docker.service"])
        self.assert_finished()
        self.assertEqual(self.run_function("docker_rootful_migrate").returncode, 0)
        self.assertEqual(self.log(), [])

    def test_finishes_the_record_when_stopped_after_masking(self):
        self.assertEqual(self.run_function("docker_rootful_migrate").returncode, 0)
        self.record.rename(self.pending)
        self.partial.write_text("data\n")
        self.log()
        self.assertEqual(self.run_function("docker_rootful_migrate", DRY_RUN="1").returncode, 0)
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.run_function("docker_rootful_migrate").returncode, 0)
        self.assertEqual(self.log(), [])
        self.assert_finished()

    def test_copies_again_when_masking_failed(self):
        self.assertEqual(self.run_function("docker_rootful_migrate", FAIL_MASK="1").returncode, 1)
        self.assertFalse(self.record.exists())
        self.assertTrue(self.pending.exists())
        self.log()
        self.assertEqual(self.run_function("docker_rootful_migrate").returncode, 0)
        log = self.log()
        self.assertLess(log.index("rootless rm data"), log.index("copy data"))
        self.assert_finished()

    def test_pulls_no_image_without_volumes(self):
        result = self.run_function("docker_rootful_migrate", VOLUMES="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("rootful pull", self.log())
        self.assertTrue(self.record.exists())

    def test_reads_the_saved_context_despite_docker_host(self):
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        # like the CLI: DOCKER_HOST makes "context show" print default
        docker.write_text('#!/bin/bash\n[ -n "${DOCKER_HOST}${DOCKER_CONTEXT}" ] && echo default || echo rootless\n')
        docker.chmod(0o755)
        result = self.run_function(
            "docker_rootless_activate", path=f"{bin_dir}:{os.environ['PATH']}",
            DOCKER_HOST="unix:///run/user/1000/docker.sock", DOCKER_CONTEXT="other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log(), [])
        self.assertEqual(
            (self.home / ".config/environment.d/50-docker-rootless.conf").read_text(),
            "DOCKER_HOST=unix://${XDG_RUNTIME_DIR}/docker.sock\n")


if __name__ == "__main__":
    unittest.main()
