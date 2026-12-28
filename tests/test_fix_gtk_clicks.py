from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock

try:
    import gi
    gi.require_version("Atspi", "2.0")
except (ImportError, ValueError):
    raise unittest.SkipTest("needs python3-gi and gir1.2-atspi-2.0") from None

SCRIPT = Path(__file__).resolve().parents[1] / "fix-gtk-clicks"


def app(name, pid, toolkit="GTK"):
    return Mock(**{"get_name.return_value": name, "get_process_id.return_value": pid,
                   "get_toolkit_name.return_value": toolkit})


class FixGtkClicksTest(unittest.TestCase):
    def setUp(self):
        self.script = runpy.run_path(str(SCRIPT))
        self.env = self.script["fix"].__globals__
        self.apps = [app("gnome-shell", 1, "clutter"), None, app("ptyxis", 2), app("nautilus", 3),
                     app("old", 4, "gtk"), app("portal", 9)]
        self.windows = [{"id": "20", "pid": 2, "wm_class": "org.gnome.Ptyxis"},
                        {"id": "21", "pid": 2, "wm_class": "org.gnome.Ptyxis"},
                        {"id": "30", "pid": 3, "wm_class": "org.gnome.Nautilus"},
                        {"id": "40", "pid": 4, "wm_class": "old"}]
        self.active = "21"
        self.actions = []
        self.env["Atspi"] = Mock(wraps=self.env["Atspi"])
        self.env["Atspi"].get_desktop = lambda _: self.apps
        self.env.update(bridge=self.bridge, call=self.call, SETTLE=0, TIMEOUT=0.05, sandbox_id=lambda _: None)

    def bridge(self, method, *args):
        if method == "ListWindows":
            return json.dumps(self.windows)
        if method == "FocusWindow":
            self.actions.append(f"focus {args[0]}")
            self.active = args[0]
            return True
        return self.active

    def call(self, _name, _path, _interface, method, _signature=None, *_args):
        self.actions.append(method)
        return ("/session",)

    def find(self, name=None):
        return self.script["find_app"](name, self.windows, self.active)[0].get_process_id()

    def test_finds_app(self):
        self.assertEqual(self.find(), 2)
        self.assertEqual(self.find("Nautilus"), 3)
        self.apps[2] = app("terminal", 2)
        self.assertEqual(self.find("ptyxis"), 2)

    def test_finds_flatpak_app_by_id(self):
        self.apps.append(app("gradia", 50))
        self.windows.append({"id": "60", "pid": 51, "wm_class": "be.alexandervanhee.gradia",
                             "sandboxed_app_id": "be.alexandervanhee.gradia"})
        self.assertRaises(RuntimeError, self.find, "gradia")
        self.env["sandbox_id"] = {50: "be.alexandervanhee.gradia"}.get
        self.assertEqual(self.find("gradia"), 50)
        self.active = "60"
        self.assertEqual(self.find(), 50)

    def test_rejects_other_apps(self):
        self.active = "40"
        for name in (None, "old", "portal", "gnome-shell"):
            with self.subTest(name), self.assertRaisesRegex(RuntimeError, "Running: nautilus, ptyxis"):
                self.find(name)
        self.apps.append(app("nautilus", 4))
        with self.assertRaisesRegex(RuntimeError, "Several"):
            self.find("nautilus")

    def test_restores_focus(self):
        for error in (None, RuntimeError("no menu")):
            self.actions, self.active = [], "21"
            self.env["replace_grab"] = Mock(side_effect=error)
            with self.subTest(error), redirect_stdout(StringIO()):
                if error:
                    self.assertRaises(RuntimeError, self.script["fix"], "nautilus")
                else:
                    self.script["fix"]("nautilus")
            self.assertEqual(self.actions, ["focus 30", "focus 21"])

    def replace_grab(self):
        self.env.update(has_state=lambda *_: True, menu_button=lambda _: "button",
                        set_open=lambda _, opened: self.actions.append("open" if opened else "close"))
        self.script["replace_grab"]([None, Mock()], "21")

    def test_menu_follows_input(self):
        self.replace_grab()
        self.assertEqual(self.actions, ["CreateSession", "Start", "close", "NotifyKeyboardKeysym",
                                        "NotifyKeyboardKeysym", "open", "close", "Stop"])

    def test_no_menu_without_focus(self):
        def lose_focus(_session):
            self.active = "30"
        self.env["tap_shift"] = lose_focus
        with self.assertRaisesRegex(RuntimeError, "lost the focus"):
            self.replace_grab()
        self.assertEqual(self.actions, ["CreateSession", "Start", "close", "Stop"])

    def test_reports_first_error(self):
        error = self.env["GLib"].Error

        def fail(_name, _path, _interface, method, *_args):
            if method == "CreateSession":
                return ("/session",)
            raise error(f"{method} failed")
        self.env["call"] = fail
        with self.assertRaisesRegex(error, "Start failed"):
            self.replace_grab()


if __name__ == "__main__":
    unittest.main()
