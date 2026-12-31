"""Install optional cli-kit archives without network access or a Go compiler."""
import hashlib
import io
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import tarfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
LIB = Path("lib/cli-helpers")
FILES = ("cli-notice", "cli-notice.LICENSE", "lib-notice", "cli_notice.py", ".cli-notice-release")
LATEST = "https://api.github.com/repos/mittwald/cli-kit/releases/latest"


def stage_archive(directory, version="1.2.3"):
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "armv7"}.get(machine, machine)
    path = directory / f"cli-notice-{version}-{platform.system().lower()}-{arch}.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for name, data in {
            "cli-notice": f"#!/bin/sh\necho cli-notice {version}\n".encode(),
            "lib-notice": b"notice_available() { return 0; }\nnotice_error() { echo \"error $1\" >&2; }\n",
            "cli_notice.py": b"import sys\ndef available(): return True\ndef info(s): print('info', s, file=sys.stderr)\n",
            "LICENSE": b"license",
            "README.md": b"unused",
        }.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (directory / "checksums.txt").write_text(f"{digest}  {path.name}\n")
    return path


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["install-notice"])
    monkeypatch.delenv("NOTICE_OFFLINE", raising=False)
    monkeypatch.delenv("NOTICE_VERSION", raising=False)
    monkeypatch.delenv("NOTICE_ARCHIVE", raising=False)
    shutil.copy(ROOT / "Makefile", tmp_path)
    shutil.copy(ROOT / "vim-fzf", tmp_path)
    shutil.copytree(ROOT / "bash_completion", tmp_path / "bash_completion")
    shutil.copytree(ROOT / LIB, tmp_path / LIB, ignore=shutil.ignore_patterns(*FILES, "__pycache__"))
    return tmp_path


@pytest.fixture
def gnome_calls(checkout, monkeypatch):
    # Never let an installer regression touch the developer's running desktop.
    commands = checkout / "commands"
    commands.mkdir()
    stub = commands / "gnome-extensions"
    stub.write_text('#!/bin/sh\necho "$@" >> "$GNOME_CALLS"\n')
    stub.chmod(0o755)
    calls = checkout / "gnome-calls"
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GNOME_CALLS", str(calls))
    monkeypatch.setenv("ENABLE_GNOME_EXTENSION", "1")
    return calls


def test_bad_checksum_preserves_existing_files(checkout):
    archive = stage_archive(checkout)
    archive.write_bytes(b"corrupt")
    (checkout / LIB / "cli-notice").write_bytes(b"installed")
    result = subprocess.run(["make", "notice", f"NOTICE_ARCHIVE={archive}"], cwd=checkout, capture_output=True)
    assert result.returncode and b"SHA-256" in result.stderr
    assert (checkout / LIB / "cli-notice").read_bytes() == b"installed"
    assert not (checkout / LIB / "lib-notice").exists()


@pytest.mark.parametrize("version", ["0.18.0", "0.19.0", "0.20.0", "0.21.0"])
def test_default_download_uses_pinned_checksum(checkout, monkeypatch, version):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    archive = stage_archive(checkout)
    name = archive.name.replace("1.2.3", version)
    url = f"https://github.com/mittwald/cli-kit/releases/download/v{version}/{name}"
    installer = checkout / LIB / "install-notice"
    manifest = installer.with_name(f"cli-notice-v{version}.sha256")
    assert name in manifest.read_text()

    def download(request, timeout):
        if request == LATEST:
            return io.BytesIO(b'{"tag_name":"v' + version.encode() + b'"}')
        assert request == url
        return io.BytesIO(archive.read_bytes())

    monkeypatch.setattr("urllib.request.urlopen", download)
    with pytest.raises(SystemExit, match="SHA-256"):
        runpy.run_path(str(installer), run_name="__main__")
    assert not (checkout / LIB / "cli-notice").exists()
    manifest.write_text((checkout / "checksums.txt").read_text().replace(archive.name, name))
    runpy.run_path(str(installer), run_name="__main__")
    assert os.access(checkout / LIB / "cli-notice", os.X_OK)


def test_version_override_downloads_its_own_checksums(checkout, monkeypatch):
    archive = stage_archive(checkout)
    monkeypatch.setenv("NOTICE_VERSION", "v1.2.3")
    base = "https://github.com/mittwald/cli-kit/releases/download/v1.2.3/"
    responses = {base + archive.name: archive, base + "checksums.txt": checkout / "checksums.txt"}

    def download(request, timeout):
        return io.BytesIO(responses.pop(request).read_bytes())

    monkeypatch.setattr("urllib.request.urlopen", download)
    runpy.run_path(str(checkout / LIB / "install-notice"), run_name="__main__")
    assert not responses
    assert os.access(checkout / LIB / "cli-notice", os.X_OK)


@pytest.mark.parametrize("target", ["install", "install-links"])
@pytest.mark.parametrize("with_notices", [False, True])
def test_install_and_uninstall(checkout, target, with_notices, gnome_calls):
    dest = checkout / "stage"
    installed = dest / "usr/local/lib/cli-helpers"
    make = ["make", "-s", f"DESTDIR={dest}", "PREFIX=/usr/local", "MODULES=", "INSTALL_USER_ASSETS=0"]
    extra = ["notice", f"NOTICE_ARCHIVE={stage_archive(checkout)}"] if with_notices else ["NOTICE_OFFLINE=1"]
    subprocess.run(make + ["-j2", target] + extra, cwd=checkout, check=True, capture_output=True)
    for name in FILES:
        assert (installed / name).is_file() == with_notices
        if with_notices:
            assert (installed / name).is_symlink() == (target == "install-links")
    if with_notices:
        assert os.access(installed / "cli-notice", os.X_OK)
        assert not (installed / "README.md").exists()
        result = subprocess.run(["bash", "vim-fzf", "one", "two"], cwd=checkout, capture_output=True)
        assert result.returncode == 1 and result.stderr == b"error Unknown option: two\n"
    result = subprocess.run([installed / "chrome-profile", "--profile", checkout / "missing", checkout],
                            capture_output=True, check=True)
    assert result.stderr.startswith(b"info ") == with_notices
    assert b"start Chrome once" in result.stderr
    subprocess.run(make + ["uninstall"], cwd=checkout, check=True, capture_output=True)
    assert not gnome_calls.exists()
    for name in FILES:
        assert not os.path.lexists(installed / name)


def test_staging_skips_live_extensions_even_with_user_assets(checkout, gnome_calls):
    make = ["make", "-s", f"DESTDIR={checkout / 'stage'}", "INSTALL_USER_ASSETS=1"]
    subprocess.run(make + ["install-gnome-extension", "uninstall"], cwd=checkout, check=True, capture_output=True)
    assert not gnome_calls.exists()


def test_no_user_assets_skips_extension_install(checkout, gnome_calls):
    subprocess.run(["make", "-s", "INSTALL_USER_ASSETS=0", "install-gnome-extension"],
                   cwd=checkout, check=True, capture_output=True)
    assert not gnome_calls.exists()


def test_broken_renderer_keeps_existing_diagnostics(checkout):
    helpers = checkout / LIB
    (helpers / "cli_notice.py").write_text("""
def available(): return True
def info(message): raise BrokenPipeError()
def error(message): raise RuntimeError("handshake failed")
""")
    profile = helpers / "chrome-profile"
    result = subprocess.run([profile, "--profile", checkout / "missing", checkout],
                            capture_output=True, check=True)
    assert result.stderr == f"{checkout}/missing does not exist yet, start Chrome once\n".encode()
    result = subprocess.run(["python3", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])['fail']('test')",
                             profile], capture_output=True)
    assert result.returncode == 1 and result.stderr == b"ERROR: test\n"

    (helpers / "lib-notice").write_text("""
notice_available() { return 0; }
notice_info() { return 1; }
notice_error() { return 1; }
""")
    for command, script in {
        "print-text-error": 'echo "$1"',
        "print-text-info": 'echo "$1"',
        "fzf": "echo 'a file'",
        "vi": 'test "$1" = "a file"',
        "history_append": "cat >/dev/null",
    }.items():
        tool = checkout / command
        tool.write_text("#!/bin/sh\n" + script + "\n")
        tool.chmod(0o755)
    (checkout / "a file").touch()
    env = dict(os.environ, PATH=f"{checkout}:{os.environ['PATH']}")
    result = subprocess.run(["bash", "vim-fzf", "one", "two"], cwd=checkout, env=env, capture_output=True)
    assert result.returncode == 1 and result.stderr == b"ERROR: Unknown option: two\n"
    result = subprocess.run(["bash", "vim-fzf"], cwd=checkout, env=env, capture_output=True, check=True)
    assert result.stderr == b"Editing a file...\n"


def file_state(directory):
    stats = [(directory / name).lstat() for name in FILES]
    return [(s.st_ino, s.st_mtime_ns) for s in stats]


@pytest.mark.parametrize("target", ["install", "install-links"])
def test_automatic_install_and_upgrade(checkout, target, monkeypatch):
    # Isolate all HTTP in the Python process launched by make. Record every
    # request so a second download cannot hide behind an unchanged timestamp.
    (checkout / "sitecustomize.py").write_text("""
from pathlib import Path
import urllib.request

def fetch(url, timeout):
    with open("requests.log", "a") as log:
        print(url, file=log)
    if Path("offline").exists():
        raise OSError("network unavailable")
    if url.startswith("https://api.github.com/"):
        return open("latest.json", "rb")
    return open(Path(url).name, "rb")

urllib.request.urlopen = fetch
""")
    monkeypatch.setenv("PYTHONPATH", str(checkout))
    dest = checkout / "stage"
    installed = dest / "usr/local/lib/cli-helpers"
    staged = checkout / LIB
    log = checkout / "requests.log"

    def install(expected, success=True):
        log.write_text("")
        result = subprocess.run(["make", "-s", "-j2", target, f"DESTDIR={dest}", "PREFIX=/usr/local",
                                 "MODULES=", "INSTALL_USER_ASSETS=0"], cwd=checkout, capture_output=True)
        assert (result.returncode == 0) == success, result.stderr
        assert log.read_text().splitlines() == expected
        return result

    def release(version):
        archive = stage_archive(checkout, version)
        (checkout / "latest.json").write_text('{"tag_name":"v' + version + '"}')
        base = f"https://github.com/mittwald/cli-kit/releases/download/v{version}/"
        return [LATEST, base + "checksums.txt", base + archive.name]

    def state():
        if target == "install":
            assert not any((staged / name).exists() for name in FILES)
            return file_state(installed)
        return file_state(staged), file_state(installed)

    install(release("1.2.3"))
    assert all((installed / f).is_symlink() == (target == "install-links") for f in FILES)
    before = state()
    install([LATEST])
    assert state() == before

    urls = release("1.10.0")
    checksums = checkout / "checksums.txt"
    good = checksums.read_text()
    checksums.write_text("invalid")
    assert b"SHA-256" in install(urls, success=False).stderr
    assert state() == before
    checksums.write_text(good)
    install(urls)
    assert b"1.10.0" in (installed / "cli-notice").read_bytes()
    after = state()
    assert after != before
    install([LATEST])
    assert state() == after

    # A missing link can be repaired without downloading the package.
    if target == "install-links":
        (installed / "lib-notice").unlink()
        install([LATEST])
        assert (installed / "lib-notice").is_symlink()
    (installed / "cli_notice.py").write_bytes(b"damaged")
    install(urls)
    assert b"damaged" not in (installed / "cli_notice.py").read_bytes()

    (checkout / "offline").touch()
    before = file_state(installed)
    assert b"network unavailable" in install([LATEST]).stderr
    assert file_state(installed) == before


def test_offline_upgrade_and_mode_changes_keep_newest_release(checkout, monkeypatch):
    installer = checkout / LIB / "install-notice"
    dest = checkout / "installed"

    def run(*args, archive=None):
        monkeypatch.setattr(sys, "argv", [str(installer), *map(str, args)])
        if archive:
            monkeypatch.setenv("NOTICE_ARCHIVE", str(archive))
        else:
            monkeypatch.delenv("NOTICE_ARCHIVE", raising=False)
        runpy.run_path(str(installer), run_name="__main__")

    def stale(request, timeout):
        assert request == LATEST
        return io.BytesIO(b'{"tag_name":"v1.2.3"}')

    monkeypatch.setattr("urllib.request.urlopen", stale)
    run("--install", dest, archive=stage_archive(checkout, "1.2.3"))
    run(archive=stage_archive(checkout, "1.10.0"))
    monkeypatch.setenv("NOTICE_OFFLINE", "1")
    run("--install", dest)
    assert b"1.10.0" in (dest / "cli-notice").read_bytes()

    monkeypatch.delenv("NOTICE_OFFLINE")
    run(archive=stage_archive(checkout, "1.2.3"))
    run("--install-links", dest)
    assert (dest / "cli-notice").is_symlink()
    assert b"1.10.0" in (dest / "cli-notice").read_bytes()

    # Copy from an installation linked to a different, newer checkout.
    older = checkout / "older"
    shutil.copytree(checkout / LIB, older)
    installer = older / "install-notice"
    run(archive=stage_archive(checkout, "1.2.3"))
    run("--install", dest)
    assert not (dest / "cli-notice").is_symlink()
    assert b"1.10.0" in (dest / "cli-notice").read_bytes()
    assert b"1.2.3" in (older / "cli-notice").read_bytes()

    # An explicit version may intentionally select an older local package.
    monkeypatch.setenv("NOTICE_VERSION", "v1.2.3")
    run("--install", dest)
    assert b"1.2.3" in (dest / "cli-notice").read_bytes()


@pytest.mark.parametrize("language", ["bash", "python"])
def test_plain_diagnostics_before_install(checkout, language):
    helpers = checkout / LIB
    if language == "bash":
        command = ["bash", "-euc", """
            . ./lib-log
            log_info 'Reading ' path 'file name'
            log_ok '100%'
            log_warn '-n'
            log_error 'missing'
            echo result
        """]
    else:
        command = [sys.executable, "-c", """
import cli_log
cli_log.info('Reading file name')
cli_log.ok('100%')
cli_log.warn('-n')
cli_log.error('missing')
print('result')
"""]
    result = subprocess.run(command, cwd=helpers, capture_output=True, check=True)
    assert result.stdout == b"result\n"
    assert result.stderr == b"Reading file name\nOK: 100%\nWARN: -n\nERROR: missing\n"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("no_colon", ["0", "1"])
def test_custom_labels_with_missing_or_older_bindings(checkout, legacy, no_colon):
    helpers = checkout / LIB
    if legacy:
        (helpers / "lib-notice").write_text("""
notice_available() { return 0; }
notice_info() { echo "legacy $1" >&2; }
""")
        (helpers / "cli_notice.py").write_text("""
import sys
def available(): return True
def info(message): print("legacy", message, file=sys.stderr)
""")
    env = dict(os.environ, CLI_NOTICE_NO_COLON=no_colon, CLI_NOTICE_LABEL_WIDTH="0")
    for command in [
        ["bash", "-euc", """
            . ./lib-log
            log_heading Devices
            log_label info "Device seen" "" path /dev/test
            log_text "  detail"
            log_muted scanning
            log_info next
        """],
        [sys.executable, "-c", """
import cli_log
cli_log.heading("Devices")
cli_log.info("/dev/test", label="Device seen")
cli_log.text("  detail")
cli_log.muted("scanning")
cli_log.info("next")
"""],
    ]:
        result = subprocess.run(command, cwd=helpers, env=env, capture_output=True, check=True, text=True)
        assert result.stdout == ""
        separator = " " if no_colon == "1" else ": "
        lines = ["Devices", "Device seen" + separator + "/dev/test", "  detail", "scanning", "next"]
        assert result.stderr.splitlines() == [("legacy " if legacy else "") + line for line in lines]


def test_notice_commands_load_from_another_directory(checkout, tmp_path):
    """The command's own library wins even with a symlink and a different cwd."""
    (checkout / LIB / "lib-notice").write_text("""
notice_available() { return 0; }
notice_error() { printf 'bash <%s>\\n' "$1" >&2; }
""")
    (checkout / LIB / "cli_notice.py").write_text("""
import sys
def available(): return True
def error(message): print(f"python <{message}>", file=sys.stderr)
""")
    other = tmp_path / "elsewhere"
    other.mkdir()
    for name, args, expected in [
        ("backup-single-file", ["--invalid"], b"bash <Unknown option --invalid>\nusage: backup-single-file [--days <days>] file\n"),
        ("prompt", ["--checked", "bad"], b"python <--multi and --checked can only be used in select mode.>\n"),
    ]:
        shutil.copy(ROOT / name, checkout)
        (other / name).symlink_to(checkout / name)
        result = subprocess.run([other / name, *args], cwd=other, capture_output=True)
        assert result.returncode == 1
        assert result.stdout == b""
        assert result.stderr == expected


@pytest.mark.parametrize("language", ["bash", "python"])
@pytest.mark.parametrize("theme,no_colon", [("line", "0"), ("line", "1"), ("bar", "0")])
def test_notice_stream_matches_cli_and_starts_once(checkout, language, theme, no_colon):
    renderer = ROOT / LIB / "cli-notice"
    if not renderer.is_file():
        pytest.skip("make notice to exercise the real renderer")
    helpers = checkout / LIB
    for name in ("lib-notice", "cli_notice.py"):
        shutil.copy(ROOT / LIB / name, helpers)
    wrapper = helpers / "cli-notice"
    wrapper.write_text('#!/bin/sh\necho "$@" >> starts\nexec "$RENDERER" "$@"\n')
    wrapper.chmod(0o755)
    env = dict(os.environ, RENDERER=str(renderer), CLI_NOTICE_THEME=theme, CLI_NOTICE_SCHEME="pastel",
               CLI_NOTICE_COLOR="always", CLI_NOTICE_DEBUG="1", CLI_NOTICE_NO_COLON=no_colon)
    env.pop("NO_COLOR", None)
    if language == "bash":
        command = ["bash", "-euc", """
            . ./lib-log
            log_info 'Reading'
            log_trace 'step'
            log_warn 'password=abc123'
            log_ok '100%'
            log_error 'missing'
        """]
    else:
        command = [sys.executable, "-c", """
import cli_log
cli_log.info("Reading")
cli_log.debug("step")
cli_log.warn("password=abc123")
cli_log.ok("100%")
cli_log.error("missing")
"""]
    messages = [("info", "Reading"), ("debug", "step"), ("warn", "password=abc123"),
                ("ok", "100%"), ("error", "missing")]
    calls = [[level, "--", message] for level, message in messages]
    usage = subprocess.run([renderer, "--help"], capture_output=True, check=True).stdout
    if b"--label" in usage:
        if language == "bash":
            command[-1] += '\nlog_label warn "Job queued" "retry at 09:30"\nlog_info next'
        else:
            command[-1] += '\ncli_log.warn("retry at 09:30", label="Job queued")\ncli_log.info("next")'
        calls.extend([["warn", "--label", "Job queued", "--", "retry at 09:30"], ["info", "next"]])
    if b"--label-width" in usage:
        env.update(CLI_NOTICE_LABEL_WIDTH="12", CLI_NOTICE_LABEL_ROLES="Job queued=primary", CLI_NOTICE_BOLD_LABELS="1")
        if language == "bash":
            command[-1] += '\nlog_heading Files\nlog_text "  /tmp/report"\nlog_muted "Progress 50%"'
        else:
            command[-1] += '\ncli_log.heading("Files")\ncli_log.text("  /tmp/report")\ncli_log.muted("Progress 50%")'
        calls.extend([["heading", "Files"], ["text", "  /tmp/report"], ["muted", "Progress 50%"]])
    result = subprocess.run(command, cwd=helpers, capture_output=True, env=env, timeout=10, check=True)
    assert result.stdout == b""
    assert (helpers / "starts").read_text().splitlines() == ["--stream"]
    expected = b"".join(
        subprocess.run([renderer, *args], capture_output=True, check=True, env=env).stderr
        for args in calls
    )
    assert b"\033[" in expected and b"abc123" not in expected
    assert result.stderr == expected


def test_process_list_passes_pids_to_ps_and_only_displays_the_table():
    script = r"""
. lib/cli-helpers/lib-log
eval "$(sed -n '/^print_processes() {$/,/^}$/p' disk-mount)"
tput() { echo 120; }
ps() { printf '%s\n' "$*"; }
print_processes 123 456
"""
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, check=True)
    assert result.stdout == b""
    assert result.stderr == b"  -o pid,user,args -p 123,456\n"


def test_archive_listing_is_data_and_binary_selection_is_on_stdout():
    script = r"""
. lib/cli-helpers/lib-log
eval "$(sed -nE '/^function (retrieve_binary_from_archive|list_files|find_readme|choose_binary_from_files)\(\) \{$/,/^}$/p' install-git-release)"
archive_ls() { echo bin/tool; }
filter_excluded_artifacts() { printf '%s\n' "$1"; }
retrieve_binary_from_archive tools.tar tar
"""
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, check=True, text=True)
    assert result.stdout == "bin/tool\n"
    assert result.stderr.splitlines()[-2:] == [" │", " └─ bin/tool"]
