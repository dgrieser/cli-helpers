import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import Mock, patch

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def opener():
    pytest.importorskip("gi.repository.Gio")
    return runpy.run_path(str(ROOT / "clip-open"))["open_clipboard"].__globals__


@pytest.mark.parametrize("confirm", [False, True])
def test_confirm_exact_clipboard_and_app(opener, confirm):
    url = "https://example.test/a?x=1&next=%2Fpath"
    app = Mock()
    app.get_display_name.return_value = "My Browser"
    display = Mock()
    dialog = Mock(return_value=confirm)
    paste = subprocess.CompletedProcess([], 0, stdout=url + "\n")
    with (patch.object(opener["open_confirm"], "dialog", dialog),
          patch.dict(opener, clipboard_image=lambda: None),
          patch.object(subprocess, "run", return_value=paste) as read,
          patch.object(opener["open_confirm"].Gio.AppInfo, "get_default_for_uri_scheme", return_value=app) as lookup):
        assert opener["open_clipboard"](display) == 0
    read.assert_called_once_with(["clip-paste", "--clipboard"], capture_output=True, text=True)
    lookup.assert_called_once_with("https")
    dialog.assert_called_once_with("Open with My Browser?", url, confirm=True)
    if confirm:
        app.launch_uris.assert_called_once_with([url], display.get_app_launch_context())
    else:
        app.launch_uris.assert_not_called()


@pytest.mark.parametrize("from_stdin", [False, True])
def test_open_confirm_previews_target_without_reading_clipboard(opener, from_stdin):
    command = ROOT / "open-confirm"
    shared = opener["open_confirm"]
    url = "https://example.test/a?x=1&next=%2Fpath"
    display = Mock()
    app = Mock()
    app.get_display_name.return_value = "Browser Router"
    app.get_id.return_value = "browser-router.desktop"
    route = subprocess.CompletedProcess([], 0, stdout="Work browser\n")
    with (patch.object(sys, "argv", [str(command), "-" if from_stdin else url]),
          patch.object(sys, "stdin", io.StringIO(url + "\n" if from_stdin else "unrelated")),
          patch.object(shared, "init_display", return_value=display),
          patch.object(shared, "dialog", return_value=True) as dialog,
          patch.object(shared.Gio.AppInfo, "get_default_for_uri_scheme", return_value=app),
          patch.object(subprocess, "run", return_value=route) as preview):
        assert runpy.run_path(str(command))["main"]() == 0
    preview.assert_called_once_with([ROOT / "browser-router", "--preview"], input=url, text=True, capture_output=True)
    dialog.assert_called_once_with("Open with Work browser via Browser Router?", url, confirm=True)
    app.launch_uris.assert_called_once_with([url], display.get_app_launch_context())


def test_local_targets(opener, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    file = tmp_path / "report & notes.txt"
    file.write_text("test")
    app = Mock()
    with patch.object(opener["open_confirm"].Gio.File, "query_default_handler", return_value=app):
        for text in (str(file), "~/report & notes.txt", file.as_uri()):
            shown, uri, handler = opener["open_confirm"].resolve(text)
            assert shown == "~/report & notes.txt"
            assert opener["open_confirm"].Gio.File.new_for_uri(uri).get_path() == str(file)
            assert handler is app
        assert opener["open_confirm"].resolve("~") == ("~", tmp_path.as_uri(), app)
        assert opener["open_confirm"].resolve(str(tmp_path.parent))[0] == str(tmp_path.parent)


def test_image_path_keeps_default_viewer(opener, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "comparison.jpg"
    path.touch()
    viewer = Mock()
    with patch.object(opener["open_confirm"].Gio.File, "query_default_handler", return_value=viewer):
        assert opener["open_confirm"].resolve(str(path)) == ("~/comparison.jpg", path.as_uri(), viewer)


@pytest.mark.parametrize("confirm", [False, True])
def test_image_preview_and_gradia(opener, tmp_path, confirm):
    image = Mock()
    image.get_width.return_value = 800
    image.get_height.return_value = 600
    image.save_to_png_bytes.return_value.get_data.return_value = b"snapshot"
    gradia = "be.alexandervanhee.gradia"
    dialog = Mock(return_value=confirm)
    display = Mock()
    with (patch.object(opener["open_confirm"], "dialog", dialog),
          patch.dict(opener, clipboard_image=lambda: image),
          patch.object(opener["shutil"], "which", return_value="/usr/bin/flatpak"),
          patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
          patch.object(subprocess, "Popen") as launch,
          patch.object(opener["GLib"], "get_user_runtime_dir", return_value=str(tmp_path))):
        assert opener["open_clipboard"](display) == 0
    dialog.assert_called_once_with("Open with Gradia?", "Clipboard image · 800 × 600", confirm=True, image=image)
    if confirm:
        saved, = (tmp_path / "app" / gradia).glob("*.png")
        assert saved.read_bytes() == b"snapshot"
        assert saved.stat().st_mode & 0o077 == 0
        inside = f"/run/user/{os.getuid()}/app/{gradia}/{saved.name}"
        launch.assert_called_once_with(["flatpak", "run", gradia, inside], stdin=subprocess.DEVNULL)
    else:
        launch.assert_not_called()
        assert not list(tmp_path.iterdir())


def test_fit_dialog_on_current_monitor(opener):
    alert, monitor = Mock(), Mock()
    monitor.get_geometry.return_value.width = 1000
    alert.get_display.return_value.get_monitor_at_surface.return_value = monitor
    for text_width, expected in [(510, 574), (1200, 700)]:
        alert.create_pango_layout.return_value.get_pixel_size.return_value = (text_width, 16)
        opener["open_confirm"].fit_dialog(alert)
        alert.set_size_request.assert_called_with(expected, -1)


@pytest.mark.parametrize("text", [
    "", "   ", "https://", "https://a.test\nhttps://b.test", "file://elsewhere/tmp",
    "https://bad host/", "/missing/path/for/clip-open", "custom:unhandled",
])
def test_invalid_or_unhandled_target(opener, text):
    with patch.object(opener["open_confirm"].Gio.AppInfo, "get_default_for_uri_scheme", return_value=None):
        with pytest.raises(ValueError):
            opener["open_confirm"].resolve(text)


@pytest.mark.parametrize("url,expected", [
    ("https://example.test", "browser"),
    ("http://localhost:47823", "auth"),
    ("http://localhost:8000", "browser or auth"),
    ("https://teams.microsoft.com/l/chat/123", "Microsoft Teams (fallback: browser)"),
])
def test_browser_router_preview(tmp_path, monkeypatch, url, expected):
    # Fail the test if a preview launches an app, logs the URL or probes localhost.
    for name in ("browser", "auth", "curl", "xdg-open", "xdg-mime"):
        command = tmp_path / name
        command.write_text("#!/bin/sh\n" + ("echo teams.desktop\n" if name == "xdg-mime" else
                                            f'touch "{tmp_path}/called"\n'))
        command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BROWSER_ROUTER_")}
    env.update(CLI_HELPERS_BROWSER_ROUTER_CONF="/dev/null", BROWSER_ROUTER_LOG=str(tmp_path / "log"),
               BROWSER_ROUTER_BROWSER=str(tmp_path / "browser"), BROWSER_ROUTER_AUTH_COMMAND=str(tmp_path / "auth"))
    result = subprocess.run([ROOT / "browser-router", "--preview"], input=url, env=env,
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == expected
    assert not (tmp_path / "called").exists()
    assert not (tmp_path / "log").exists()
