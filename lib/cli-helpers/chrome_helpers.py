"""Shared helpers for the tools that work with Google Chrome.

- user_data_dir() is Chrome's data folder with its profiles, chrome_running()
  tells whether a Chrome uses it (browser-audio-record, claude-artifact-export,
  perplexity-invoices, chrome-profile, chrome-web-apps)
- chrome_profile() finds a profile of your Chrome, copy_profile() copies it
  (logins and cookies, no caches or open tabs), so the dedicated Chrome is
  logged in where you are without touching your running Chrome
- chrome_session() starts Chrome on such a copy with --remote-debugging-pipe
  and yields a DevTools connection to it; it closes Chrome when done
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import deque
import socket

import cli_log

# Caches and open tabs are left out of the profile copy.
SKIPPED = {
    "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "GrShaderCache", "ShaderCache", "CacheStorage", "ScriptCache", "Shared Dictionary",
    "Sessions", "Current Session", "Current Tabs", "Last Session", "Last Tabs",
    "LOCK", "SingletonCookie", "SingletonLock", "SingletonSocket",
}


def find_chrome():
    """The Google Chrome executable, or None."""
    return shutil.which("google-chrome") or shutil.which("google-chrome-stable")


def user_data_dir(browser="google-chrome"):
    """Chrome's data folder: $CHROME_CONFIG_HOME, else $XDG_CONFIG_HOME, else ~/.config, then the browser's name."""
    config = os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / browser


def chrome_running(data_dir):
    """Whether a Chrome on this host uses data_dir: it links SingletonLock to <hostname>-<pid>."""
    try:
        target = os.readlink(os.path.join(data_dir, "SingletonLock"))
    except OSError:
        return False
    host, _, pid = target.rpartition("-")
    if host != socket.gethostname() or not pid.isdigit():
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def chrome_profile(name):
    """Return the Chrome user data directory and the profile directory to copy."""
    root = user_data_dir()
    try:
        profiles = json.loads((root / "Local State").read_text())["profile"]
    except (OSError, ValueError, KeyError):
        raise RuntimeError(f"No Chrome profile found in {root}.") from None
    if name is None:
        name = profiles.get("last_used") or "Default"
    else:
        names = {info.get("name"): directory
                 for directory, info in profiles.get("info_cache", {}).items()}
        name = names.get(name, name)
    if Path(name).name != name or name in ("", ".", ".."):
        raise RuntimeError(f"Chrome profile must be a name or a directory in {root}: {name}")
    if not (root / name / "Preferences").is_file():
        raise RuntimeError(f"Chrome profile not found: {name}")
    return root, name


def copy_profile(root, name, destination, app_name="chrome"):
    """Copy a Chrome profile so the dedicated Chrome reuses its logins.

    Chrome refuses remote debugging on its default user data directory and
    allows one browser per directory, so the dedicated Chrome works on a copy.
    """
    snapshots = []

    def copy(source, target):
        try:
            if snapshot(source, target):
                snapshots.append(Path(target))
            else:
                shutil.copy2(source, target)
        except FileNotFoundError:
            pass  # Chrome removed the file while we copied it.

    shutil.copy2(root / "Local State", destination / "Local State")
    try:
        shutil.copytree(root / name, destination / name, symlinks=True,
                        ignore=lambda _directory, names: SKIPPED.intersection(names),
                        copy_function=copy)
    except shutil.Error as error:
        cli_log.warn(f"{app_name}: some profile files were not copied: {error}")
    # A copied journal would roll back or replay changes the snapshot already holds.
    for database in snapshots:
        for suffix in ("-journal", "-wal", "-shm"):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
    # A profile copied from a running Chrome looks crashed: skip the restore prompt.
    preferences = destination / name / "Preferences"
    try:
        settings = json.loads(preferences.read_text())
        settings.setdefault("profile", {}).update(exit_type="Normal", exited_cleanly=True)
        preferences.write_text(json.dumps(settings))
    except (OSError, ValueError, AttributeError):
        pass


def snapshot(source, target):
    """Copy a SQLite database consistently; False if it is not one or is locked.

    Chrome keeps most of its databases locked: those are copied file by file,
    together with their journals.
    """
    with open(source, "rb") as file:
        if file.read(16) != b"SQLite format 3\0":
            return False
    try:
        database = sqlite3.connect(f"{Path(source).as_uri()}?mode=ro", uri=True,
                                   timeout=0.1, isolation_level=None)
    except sqlite3.Error:
        return False
    try:
        # Hold a read lock first, so the backup cannot wait on Chrome's writes.
        database.execute("BEGIN")
        database.execute("SELECT count(*) FROM sqlite_master").fetchone()
        with sqlite3.connect(target) as copy:
            database.backup(copy)
        copy.close()
        shutil.copystat(source, target)
        return True
    except sqlite3.Error:
        Path(target).unlink(missing_ok=True)
        return False
    finally:
        database.close()


class DevTools:
    """Chrome uses NUL-delimited JSON on the two debugging pipes."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.buffer = bytearray()
        self.events = deque()
        self.sequence = 0
        self.session = None

    def send(self, method, params=None, session=None):
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        self.writer.write(json.dumps(message).encode() + b"\0")
        self.writer.flush()
        return self.sequence

    def receive(self, timeout):
        deadline = time.monotonic() + timeout
        while (end := self.buffer.find(0)) == -1:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([self.reader], [], [], remaining)[0]:
                return None
            chunk = os.read(self.reader.fileno(), 65536)
            if not chunk:
                raise EOFError("Chrome closed its debugging pipe.")
            self.buffer.extend(chunk)
        message = json.loads(self.buffer[:end])
        del self.buffer[:end + 1]
        return message

    def call(self, method, params=None, session=None):
        """Send a command and wait for its answer; events meanwhile go to self.events."""
        request = self.send(method, params, session)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            message = self.receive(deadline - time.monotonic())
            if message is None:
                break
            if message.get("id") == request:
                if "error" in message:
                    raise RuntimeError(f'{method}: {message["error"]["message"]}')
                return message["result"]
            if "method" in message:
                self.events.append(message)
        raise RuntimeError(f"Chrome did not respond to {method}.")

    def attach_page(self):
        """Attach to the first tab; its session id is kept in self.session."""
        targets = self.call("Target.getTargets")["targetInfos"]
        page = next((target for target in targets if target["type"] == "page"), None)
        if page is None:
            raise RuntimeError("Chrome did not open a tab.")
        self.session = self.call("Target.attachToTarget", {
            "targetId": page["targetId"], "flatten": True,
        })["sessionId"]
        return self.session


@contextmanager
def chrome_session(chrome, profile, profile_directory=None, arguments=(), env=None,
                   devtools_class=DevTools):
    """Start Chrome on the user data directory `profile` and yield its DevTools.

    Chrome's output is kept back and shown only when it closes its pipe early.
    """
    # Chrome expects its read pipe on FD 3 and its write pipe on FD 4.
    with debugging_pipes() as (reader, writer, child_read, child_write), tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            ["/bin/bash", "-c",
             'read_fd=$1 write_fd=$2; shift 2; '
             'exec 3<&"$read_fd" 4>&"$write_fd"; '
             'if (( read_fd > 4 )); then exec {read_fd}<&-; fi; '
             'if (( write_fd > 4 )); then exec {write_fd}>&-; fi; '
             'exec "$@"',
             "chrome", str(child_read.fileno()), str(child_write.fileno()), chrome,
             f"--user-data-dir={profile}", "--remote-debugging-pipe",
             *([f"--profile-directory={profile_directory}", "--disable-sync"]
               if profile_directory else []),
             *arguments,
             "--no-first-run", "--no-default-browser-check", "--new-window", "about:blank"],
            pass_fds=(child_read.fileno(), child_write.fileno()),
            env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            start_new_session=True,
        )
        child_read.close()
        child_write.close()
        devtools = devtools_class(reader, writer)
        try:
            yield devtools
        except (EOFError, BrokenPipeError):
            log.seek(0)
            sys.stderr.write(log.read().decode(errors="replace"))
            raise
        finally:
            if process.poll() is None:
                try:
                    devtools.send("Browser.close")
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    stop_process(process)


@contextmanager
def debugging_pipes():
    child_read, parent_write = os.pipe()
    parent_read, child_write = os.pipe()
    with (
        os.fdopen(parent_read, "rb", buffering=0) as reader,
        os.fdopen(parent_write, "wb") as writer,
        os.fdopen(child_read, "rb") as child_input,
        os.fdopen(child_write, "wb") as child_output,
    ):
        yield reader, writer, child_input, child_output
