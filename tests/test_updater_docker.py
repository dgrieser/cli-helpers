from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest

UPDATER = Path(__file__).resolve().parents[1] / "updater"

# the functions under test on top of stand-ins for both daemons and systemctl,
# which log every call that changes something
SCRIPT = r"""
. "${UPDATER%/*}/lib/cli-helpers/lib-log"
APP_NAME=updater SUDO="" SUDO_USER="" dry_run="${DRY_RUN:-0}" CURRENT_USER_HOME="${HOME}"
CURRENT_USER_NAME=desktop CURRENT_USER_ID="$(id -u)"
DOCKER_MIGRATION_IMAGE=image updater_config_home=""
log() { echo "$*" >> "${HOME}/log"; }
verbose() { :; }
warning() { echo "$*" 1>&2; }
error() { echo "$*" 1>&2; }
is_interactive() { return 1; }
setpriv() {
    [ "$1 $2 $3 $4 $5" = "--reuid $(id -u) --regid $(id -g) --clear-groups" ] || return 1
    shift 5
    "$@"
}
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
        "inspect -f")
            if [ "${3}" = '{{json .Mounts}}' ]; then
                printf '%s\n' "${MOUNTS:-[]}"
            elif [ "${3}" = '{{.Config.User}}' ]; then
                printf '%s\n' "${CONTAINER_USER}"
            else
                echo "container /db image mysql mount /var/lib/mysql volume data"
            fi ;;
        "volume inspect") printf '%s\n' "${VOLUME_INFO}" ;;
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
eval "$(sed -n -e '/^docker_rootful_migrate() {$/,/^}$/p' -e '/^docker_rootless_activate() {$/,/^}$/p' -e '/^docker_bind_mounts_check() {$/,/^}$/p' "${UPDATER}")"
if [ "${1}" != docker_rootful_migrate ]; then
    eval "$(sed -n -e '/^docker_rootless() {$/,/^}$/p' -e '/^docker_volume_migrate() {$/,/^}$/p' "${UPDATER}")"
fi
if [ "${1}" = docker_volume_migrate ] || [ "${1}" = software-055-docker@dev ]; then
    SUDO_USER="sudo -n -i -u desktop"
    sudo() {
        if [ "$*" = "-n -i -u desktop printenv DOCKER_CONFIG" ]; then
            echo "$HOME/custom config"
            return
        fi
        # A login shell would expand the dollars before docker sees them.
        [ "$1 $2 $3 $4" = "-n -H -u desktop" ] || return 1
        shift 4
        "$@"
    }
fi
if [ "${1}" = software-055-docker@dev ]; then
    no_config=0
    apt_add_with_repo() { :; }
    apt_upgrade() { :; }
    needs() { :; }
    docker_rootless_setup() { docker_rootless printenv DOCKER_CONFIG; }
    docker_rootful_migrate() { return 2; }
    group_leave() { :; }
    eval "$(sed -n '/^software-055-docker@dev() {$/,/^}$/p' "${UPDATER}")"
fi
"${1}" data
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

    def test_defers_for_inaccessible_bind_before_copying(self):
        mounts = json.dumps([{"Type": "bind", "Source": str(self.home / "missing path"), "RW": True}])
        result = self.run_function("docker_rootful_migrate", MOUNTS=mounts)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("bind mount", result.stderr)
        self.assertEqual(self.log(), ["systemctl is-active --quiet docker.service"])
        self.assertFalse(self.record.exists())

    def test_redirects_system_socket_binds_to_rootless_socket(self):
        for path in ("/var/run/docker.sock", "/run/docker.sock"):
            with self.subTest(path=path):
                mounts = json.dumps([{"Type": "bind", "Source": path, "RW": False}])
                result = self.run_function("docker_rootful_migrate", MOUNTS=mounts)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"/run/user/{os.getuid()}/docker.sock", result.stderr)
                self.assertEqual(self.log(), ["systemctl is-active --quiet docker.service"])

    def test_defers_for_bind_mounts_with_unverified_user_mapping(self):
        mounts = json.dumps([{"Type": "bind", "Source": str(self.home), "RW": True}])
        for user in ("1000", "0:1000", "postgres"):
            with self.subTest(user=user):
                result = self.run_function("docker_rootful_migrate", MOUNTS=mounts, CONTAINER_USER=user)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"container user {user}", result.stderr)
                self.assertEqual(self.log(), ["systemctl is-active --quiet docker.service"])
        result = self.run_function("docker_rootful_migrate", MOUNTS=mounts, CONTAINER_USER="0:0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_finished()

    @unittest.skipIf(os.geteuid() == 0, "root bypasses file permissions")
    def test_checks_bind_access_for_writable_and_read_only_mounts(self):
        def migrate(writable):
            mounts = [{"Type": "bind", "Source": "/etc/passwd", "RW": writable},
                      {"Type": "bind", "Source": str(self.home), "RW": True}]
            return self.run_function("docker_rootful_migrate", MOUNTS=json.dumps(mounts))

        self.assertEqual(migrate(True).returncode, 2)
        private = self.home / "private"
        private.touch(mode=0)
        self.assertEqual(migrate(False).returncode, 2)
        private.unlink()
        self.assertEqual(migrate(False).returncode, 0)
        self.assert_finished()

    def test_volume_labels_pass_through_sudo_literally(self):
        docker = self.home / "docker"
        docker.write_text('#!/bin/bash\nif [ "$1" = volume ]; then printf "%s\\0" "$@" > "$HOME/args"; fi\n')
        docker.chmod(0o755)
        label = "cost $5\n$HOME"
        result = self.run_function("docker_volume_migrate", path=f"{self.home}:{os.environ['PATH']}",
                                   VOLUME_INFO=json.dumps([{"Labels": {"description": label}}]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "args").read_text().split("\0"),
                         ["volume", "create", "--label", f"description={label}", "data", ""])

    def test_reads_docker_config_from_login_profile(self):
        result = self.run_function("software-055-docker@dev", DOCKER_CONFIG="/root/.docker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.home / "custom config"))

    def test_reads_the_saved_context_despite_docker_host(self):
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        # like the CLI: DOCKER_HOST makes "context show" print default
        docker.write_text('#!/bin/bash\n[ "$*" = "context show" ] || exit 1\n'
                          '[ -n "${DOCKER_HOST}${DOCKER_CONTEXT}" ] && echo default || echo rootless\n')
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
