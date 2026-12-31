"""Manage this user's EOG links and preference without replacing other plugins."""

import argparse
from pathlib import Path
import sys

from gi.repository import Gio, GLib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cli_log  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--remove", action="store_true")
remove = parser.parse_args().remove

plugins = Path(GLib.get_user_data_dir()) / "eog/plugins"
schema = Gio.SettingsSchemaSource.get_default().lookup("org.gnome.eog.plugins", True)
if not remove:
    if not schema:
        cli_log.fail("Eye of GNOME missing. Run updater desktop-apps first.")
    plugins.mkdir(parents=True, exist_ok=True)

links = {plugins / name: Path(__file__).parent / name
         for name in ("nautilus_sort.py", "nautilus_sort.plugin")}
owned = {path for path, source in links.items()
         if path.is_symlink() and path.readlink() == source}
if remove:
    for path in owned:
        path.unlink()
    if not owned or not schema:
        sys.exit(0)
else:
    missing = links.keys() - owned
    for path in missing:
        if path.exists() or path.is_symlink():
            cli_log.fail(f"Refusing to overwrite {path}")
    for path in missing:
        path.symlink_to(links[path])

settings = Gio.Settings.new("org.gnome.eog.plugins")
active = settings.get_strv("active-plugins")
if remove:
    updated = [name for name in active if name != "nautilus_sort"]
elif "nautilus_sort" not in active:
    updated = [*active, "nautilus_sort"]
else:
    sys.exit(0)

if updated != active:
    if not settings.set_strv("active-plugins", updated):
        cli_log.fail("Could not update Eye of GNOME plugins")
    Gio.Settings.sync()
    print("Reopen Eye of GNOME for the plugin change to take effect.")
