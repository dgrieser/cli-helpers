import os
from pathlib import Path
import runpy
import sysconfig
import tempfile
import unittest
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1] / "lib/cli-helpers/eog/nautilus_sort.py"


class EogSortTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # EOG normally loads its private typelib before starting the plugin.
        lib = Path("/usr/lib") / sysconfig.get_config_var("MULTIARCH") / "eog"
        if not (lib / "girepository-1.0/Eog-3.0.typelib").exists():
            raise unittest.SkipTest("Eye of GNOME is not installed")
        import gi
        gi.Repository.get_default().prepend_search_path(str(lib / "girepository-1.0"))
        gi.Repository.get_default().prepend_library_path(str(lib))
        gi.require_version("Eog", "3.0")
        gi.require_version("Gtk", "3.0")
        cls.plugin = runpy.run_path(str(PLUGIN), run_name="nautilus_sort")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.gio = self.plugin["Gio"]
        self.gtk = self.plugin["Gtk"]
        self.eog = self.plugin["Eog"]

    def test_downloads_default_and_explicit_overrides(self):
        info = self.gio.FileInfo()
        folder = Mock()
        folder.query_info.return_value = info
        folder.get_path.return_value = str(self.folder)
        order = self.plugin["folder_order"]
        with patch.object(self.plugin["GLib"], "get_user_special_dir", return_value=str(self.folder)):
            self.assertEqual(order(folder), ("date_modified", True))
            info.set_attribute_string(self.plugin["SORT_BY"], "date_created_full")
            info.set_attribute_string(self.plugin["REVERSED"], "false")
            self.assertEqual(order(folder), ("date_created", False))

    def test_gallery_order_and_selection(self):
        # Same image column and selection semantics as EOG, without a display.
        store = self.gtk.ListStore(int, bool, self.eog.Image)
        for name, mtime, size in (("1.png", 100, 3), ("2.png", 200, 1), ("10.png", 200, 2)):
            path = self.folder / name
            path.write_bytes(b"x" * size)
            os.utime(path, (mtime, mtime))
            image = self.eog.Image.new_file(self.gio.File.new_for_path(str(path)), name)
            store.append([0, False, image])
        selected = self.gtk.TreeRowReference.new(store, self.gtk.TreePath.new_from_string("0"))
        plugin = Mock()
        plugin.window.get_thumb_view.return_value.get_model.return_value = store
        apply = self.plugin["NautilusSort"].apply_order
        for column, reverse, expected in (
            ("date_modified", True, ["10.png", "2.png", "1.png"]),
            ("name", False, ["1.png", "2.png", "10.png"]),
            ("size", False, ["2.png", "10.png", "1.png"]),
        ):
            with self.subTest(column=column):
                with patch.dict(apply.__globals__, folder_order=lambda folder: (column, reverse)):
                    apply(plugin)
                self.assertEqual([row[2].get_caption() for row in store], expected)
                self.assertEqual(store[selected.get_path()][2].get_caption(), "1.png")
