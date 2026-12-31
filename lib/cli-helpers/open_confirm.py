"""Preview a path or URL and confirm which application will open it."""

import os
from pathlib import Path
import subprocess
import sys

from gi.repository import Gio, GLib

import cli_log


def init_display(name):
    import gi
    gi.require_version("Adw", "1")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Adw, Gdk

    GLib.set_application_name(name)
    Adw.init()
    display = Gdk.Display.get_default()
    if display is None:
        cli_log.fail(f"{name} needs a graphical desktop")
    return display


def resolve(text):
    """Return the visible target, launch URI and the app that will receive it."""
    target = text.strip()
    if not target or not target.isprintable():
        raise ValueError("Enter a single file path or URL.")

    scheme = GLib.uri_parse_scheme(target)
    if scheme:
        uri = GLib.Uri.parse(target, GLib.UriFlags.ENCODED)
        if any(c.isspace() for c in target) or (uri.get_scheme() in ("http", "https") and not uri.get_host()):
            raise ValueError("Enter a valid URL.")
        if uri.get_scheme() != "file":
            # Only look up the scheme. Querying the remote file could contact
            # the server before the user has agreed to open it.
            app = Gio.AppInfo.get_default_for_uri_scheme(uri.get_scheme())
            if app is None:
                raise ValueError(f"No default app for {scheme} links.")
            return target, target, app
        if uri.get_host() and uri.get_host().lower() != "localhost":
            raise ValueError("Only local file URLs are supported.")
        target = Gio.File.new_for_uri(target).get_path()

    if not target or not target.isprintable():
        raise ValueError("Invalid local file path.")
    file = Gio.File.new_for_path(os.path.expanduser(target))
    if not file.query_exists(None):
        raise ValueError("The path does not exist.")
    path = Path(file.get_path())
    home = Path.home()
    shown = Path("~") / path.relative_to(home) if path.is_relative_to(home) else path
    return str(shown), file.get_uri(), file.query_default_handler(None)


def app_name(app, uri):
    name = app.get_display_name()
    if app.get_id() == "browser-router.desktop":
        router = Path(sys.argv[0]).resolve().with_name("browser-router")
        route = subprocess.run([router, "--preview"], input=uri, text=True, capture_output=True)
        if route.returncode:
            raise ValueError("Browser Router could not find a browser.")
        name = f"{route.stdout.strip()} via {name}"
    return name


def fit_dialog(alert):
    surface = alert.get_native().get_surface()
    width = alert.create_pango_layout(alert.get_body()).get_pixel_size()[0] + 64

    def fit(_surface, monitor):
        alert.set_size_request(min(width, int(monitor.get_geometry().width * 0.7)), -1)

    # Wayland may report the monitor only after mapping the dialog.
    surface.connect("enter-monitor", fit)
    monitor = alert.get_display().get_monitor_at_surface(surface)
    if monitor:
        fit(surface, monitor)


def dialog(heading, body, confirm=False, image=None):
    from gi.repository import Adw, Gtk

    alert = Adw.AlertDialog.new(heading, body)
    if image is not None:
        preview = Gtk.Image.new_from_paintable(image)
        preview.set_pixel_size(180)
        alert.set_extra_child(preview)
    elif confirm:
        alert.connect("map", fit_dialog)
    alert.add_response("cancel", "_Cancel" if confirm else "_Close")
    alert.set_close_response("cancel")
    if confirm:
        alert.add_response("open", "_Open")
        alert.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
    alert.set_default_response("open" if confirm else "cancel")

    loop = GLib.MainLoop()
    accepted = False

    def respond(_alert, response):
        nonlocal accepted
        accepted = response == "open"
        loop.quit()

    alert.connect("response", respond)
    alert.present(None)
    loop.run()
    return accepted


def open_target(display, text):
    """Launch the exact URI and app shown in the confirmation dialog."""
    target, uri, app = resolve(text)
    if dialog(f"Open with {app_name(app, uri)}?", target, confirm=True):
        app.launch_uris([uri], display.get_app_launch_context())
