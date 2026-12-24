"""Check the profile lookup and copy of the shared Chrome helpers."""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "cli-helpers"))
import chrome_helpers  # noqa: E402


@pytest.fixture
def chrome_home(tmp_path, monkeypatch):
    root = tmp_path / "google-chrome"
    profile = root / "Profile 1"
    profile.mkdir(parents=True)
    (root / "Local State").write_text(json.dumps({"profile": {
        "last_used": "Profile 1", "info_cache": {"Profile 1": {"name": "Work"}}}}))
    (profile / "Preferences").write_text(json.dumps({"profile": {"exit_type": "Crashed"}}))
    monkeypatch.setenv("CHROME_CONFIG_HOME", str(tmp_path))
    return root


def test_chrome_profile_finds_the_last_used_profile_and_names(chrome_home):
    assert chrome_helpers.chrome_profile(None) == (chrome_home, "Profile 1")
    assert chrome_helpers.chrome_profile("Work") == (chrome_home, "Profile 1")
    with pytest.raises(RuntimeError):
        chrome_helpers.chrome_profile("../elsewhere")


def test_copy_profile_skips_caches_and_marks_a_clean_exit(chrome_home, tmp_path):
    profile = chrome_home / "Profile 1"
    (profile / "Cache").mkdir()
    (profile / "Cache" / "data").write_text("cached")
    with sqlite3.connect(profile / "Cookies") as database:
        database.execute("CREATE TABLE cookies (name TEXT)")
        database.execute("INSERT INTO cookies VALUES ('session')")
    database.close()
    destination = tmp_path / "copy"
    destination.mkdir()
    chrome_helpers.copy_profile(chrome_home, "Profile 1", destination)
    assert not (destination / "Profile 1" / "Cache").exists()
    with sqlite3.connect(destination / "Profile 1" / "Cookies") as database:
        assert database.execute("SELECT name FROM cookies").fetchall() == [("session",)]
    database.close()
    settings = json.loads((destination / "Profile 1" / "Preferences").read_text())
    assert settings["profile"] == {"exit_type": "Normal", "exited_cleanly": True}


def test_user_data_dir_follows_chrome_and_xdg_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("CHROME_CONFIG_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert chrome_helpers.user_data_dir() == tmp_path / "xdg" / "google-chrome"
    monkeypatch.setenv("CHROME_CONFIG_HOME", str(tmp_path / "chrome"))
    assert chrome_helpers.user_data_dir("chromium") == tmp_path / "chrome" / "chromium"


def test_chrome_running_reads_the_singleton_lock(tmp_path):
    import os
    import socket
    assert not chrome_helpers.chrome_running(tmp_path)
    lock = tmp_path / "SingletonLock"
    lock.symlink_to(f"{socket.gethostname()}-{os.getpid()}")
    assert chrome_helpers.chrome_running(tmp_path)
    lock.unlink()
    lock.symlink_to(f"other-host-{os.getpid()}")
    assert not chrome_helpers.chrome_running(tmp_path)
