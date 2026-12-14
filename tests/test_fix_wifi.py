from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock

SCRIPT = Path(__file__).resolve().parents[1] / "fix-wifi"
SLOT = "0000:c0:00.0"
PCI_LOG = f"pci {SLOT}: [8086:2725] type 00 class 0x028000 PCIe Endpoint"
FAULT = f"iwlwifi {SLOT}: FW error in SYNC CMD SCAN_REQ_UMAC"


class FixWifiTest(unittest.TestCase):
    def setUp(self):
        self.fix = runpy.run_path(str(SCRIPT))["recover"]
        self.env = self.fix.__globals__
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.pci = base / "pci"
        self.devices = self.pci / "devices"
        self.bridge = self.devices / "0000:00:02.3"
        self.bus = self.bridge / "pci_bus/0000:c0"
        self.bus.mkdir(parents=True)
        self.card = self.devices / SLOT
        self.net = base / "net"
        self.net.mkdir()
        (self.bridge / "class").write_text("0x060400")
        for attr in ("secondary_bus_number", "subordinate_bus_number"):
            (self.bridge / attr).write_text("192")
        self.args = Namespace(check=False, force=False, reset_bridge=False)
        self.actions = []
        self.status = "disconnected"
        self.log = ""
        self.history = PCI_LOG
        self.env.update(PCI=self.pci, NET=self.net, RFKILL=base / "rfkill",
                        run=self.command, root=self.root, write=self.write, journal=self.journal,
                        wait_for=lambda predicate, seconds: bool(predicate()), time=Mock(time=lambda: 500))
        self.enterContext(redirect_stdout(StringIO()))

    def attach(self):
        self.card.mkdir()
        (self.card / "vendor").write_text("0x8086")
        (self.card / "device").write_text("0x2725")
        (self.card / "class").write_text("0x028000")
        (self.card / "reset").touch()
        (self.card / "driver").mkdir()
        wlan = self.net / "wlan0"
        (wlan / "phy80211").mkdir(parents=True)
        (wlan / "type").write_text("1")
        (wlan / "device").symlink_to(self.card)

    def journal(self, *args):
        return self.history if "-k" in args else self.log

    def command(self, *args, **kwargs):
        if args[0] == str(self.env["WIFI"]):
            self.actions.append(args[1])
            return ""
        self.assertEqual(args[0], "nmcli")
        if args[-1] == "status":
            return f"wlan0:wifi:{self.status}"
        if "--rescan" in args:
            self.actions.append("scan")
            return "00:11:22:33:44:55"
        return "enabled"

    def root(self, *args):
        self.actions.append(args)
        self.log += "\nStarted wpa_supplicant.service - WPA supplicant"

    def write(self, path, value="1"):
        self.actions.append((path, value))

    def test_connected_and_check_are_read_only(self):
        self.attach()
        self.status = "connected"
        self.assertEqual(self.fix(self.args), 0)
        self.log = FAULT
        self.args.check = True
        self.assertEqual(self.fix(self.args), 1)
        self.assertEqual(self.actions, [])

    def test_firmware_errors_on_connected_link_restart_only_supplicant(self):
        self.attach()
        self.log = FAULT
        self.status = "connected"
        self.assertEqual(self.fix(self.args), 0)
        self.assertEqual(self.fix(self.args), 0)
        self.assertEqual(self.actions, [("systemctl", "restart", "wpa_supplicant.service")])

    def test_networks_visible_no_driver_reset(self):
        self.attach()
        with self.assertRaisesRegex(RuntimeError, "Networks visible"):
            self.fix(self.args)
        self.assertEqual(self.actions, ["scan"])

    def test_no_card_only_rescans_its_own_bus_by_default(self):
        with self.assertRaisesRegex(RuntimeError, "--reset-bridge"):
            self.fix(self.args)
        self.assertEqual(self.actions[1:], [(self.bus / "rescan", "1")])

    def test_missing_card_can_return_after_isolated_bus_reset(self):
        self.args.reset_bridge = True

        def write(path, value="1"):
            self.write(path, value)
            if len(self.actions) == 4:
                self.attach()
                self.status = "connected"

        self.env["write"] = write
        self.assertEqual(self.fix(self.args), 0)
        self.assertEqual(self.actions[1:], [(self.bus / "rescan", "1"),
                                            (self.bridge / "reset_subordinate", "1"),
                                            (self.bus / "rescan", "1")])

    def test_bridge_reset_rejected_with_current_or_previous_neighbor(self):
        self.args.reset_bridge = True
        neighbor = self.devices / "0000:c0:00.1"
        neighbor.mkdir()
        with self.assertRaisesRegex(RuntimeError, "dedicated"):
            self.fix(self.args)
        neighbor.rmdir()
        self.history += "\npci 0000:c0:00.1: [1234:5678] type 00 class 0x010000"
        with self.assertRaisesRegex(RuntimeError, "dedicated"):
            self.fix(self.args)
        self.assertNotIn((self.bridge / "reset_subordinate", "1"), self.actions)

    def test_unbind_is_undone_even_if_pci_reset_fails(self):
        self.attach()
        self.log = FAULT
        self.args.force = True

        def write(path, value="1"):
            self.write(path, value)
            if path.name == "unbind":
                path.parent.rmdir()
            if path.name == "reset":
                raise OSError("reset failed")

        self.env["write"] = write
        with self.assertRaisesRegex(OSError, "reset failed"):
            self.fix(self.args)
        self.assertEqual(self.actions[1:], ["-k", (self.card / "driver/unbind", SLOT),
                                            (self.card / "reset", "1"), (self.pci / "drivers_probe", SLOT)])

    def test_unknown_hardware_cannot_trigger_pci_writes(self):
        self.history = ""
        self.args.reset_bridge = True
        with self.assertRaisesRegex(RuntimeError, "No Wi-Fi"):
            self.fix(self.args)
        self.assertEqual(self.actions, [])

    def test_refuses_reused_slot_and_hardware_block(self):
        self.attach()
        (self.card / "device").write_text("0x1111")
        with self.assertRaisesRegex(RuntimeError, "another device"):
            self.fix(self.args)
        (self.card / "device").write_text("0x2725")
        switch = self.env["RFKILL"] / "rfkill0"
        switch.mkdir(parents=True)
        (switch / "type").write_text("wlan")
        (switch / "hard").write_text("1")
        with self.assertRaisesRegex(RuntimeError, "Hardware radio block"):
            self.fix(self.args)
        self.assertEqual(self.actions, [])
