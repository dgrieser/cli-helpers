from contextlib import nullcontext, redirect_stderr, redirect_stdout
import importlib.machinery
import importlib.util
import json
from io import StringIO
import os
from pathlib import Path
import sys
import socket
import threading
import tempfile
import unittest
from unittest.mock import Mock, patch

source = Path(__file__).resolve().parents[1] / "work-link"
loader = importlib.machinery.SourceFileLoader("work_link", str(source))
spec = importlib.util.spec_from_loader(loader.name, loader)
work_link = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = work_link
loader.exec_module(work_link)


def setUpModule():
    settings = patch.dict(os.environ, CLI_NOTICE_THEME="line", CLI_NOTICE_COLOR="never")
    settings.start()
    unittest.addModuleCleanup(settings.stop)
    os.environ.pop("CLI_NOTICE_NO_COLON", None)
    os.environ.pop("CLI_NOTICE_LABEL_WIDTH", None)
    if work_link.cli_log._notice:
        work_link.cli_log._notice.close()
        unittest.addModuleCleanup(work_link.cli_log._notice.close)


class ConnectionPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.budget = work_link.AuthBudget(self.state)
        self.config = work_link.Config("VPN", ("https://internal.example.com/",), ["Work", "Home"], [])
        self.network = Mock()
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", wifi="Guest")
        self.network.probe.return_value = False
        self.network.vpn_up.side_effect = self.rejected
        self.network.better_wifi.return_value = None
        self.credential = Mock(return_value="fake credential")
        self.now = 1000
        self.restart()

    def restart(self):
        self.keeper = work_link.Keeper(
            self.config, self.network, self.budget, Mock(), self.credential, lambda: self.now,
        )

    def step(self):
        with self.budget.lock():
            return self.keeper.step()

    def rejected(self, profile, uplink, password, reserve):
        reserve()
        self.assertEqual(
            self.budget.used().auth, self.network.vpn_up.call_count,
            "The attempt must be persisted before sending credentials.",
        )
        return "authentication rejected"

    def test_native_connection_is_kept_when_internal_https_works(self):
        self.network.probe.return_value = True
        self.assertTrue(self.step())
        self.network.wifi_up.assert_not_called()
        self.network.vpn_up.assert_not_called()

    def test_unknown_wifi_gets_vpn_after_failed_probe_without_switching(self):
        def connected(profile, uplink, password, reserve):
            reserve()
            self.assertEqual(self.budget.used().auth, 1)
            return "connected"

        self.network.vpn_up.side_effect = connected
        self.network.probe.side_effect = [False, True]
        self.assertTrue(self.step())
        self.network.wifi_up.assert_not_called()
        self.network.vpn_up.assert_called_once()
        self.assertEqual(self.budget.used().auth, 0)

    def test_attempt_limit_survives_service_restart_and_wifi_switch(self):
        self.assertFalse(self.step())
        self.assertFalse(self.step())  # backoff
        self.now += 30
        self.assertFalse(self.step())
        self.budget = work_link.AuthBudget(self.state)
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/2", wifi="Home")
        self.restart()
        self.now += 3600
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 2)
        self.assertEqual(self.budget.used().auth, 2)
        self.assertEqual(self.credential.call_count, 2)

    def test_ambiguous_timeout_is_also_capped(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        def timed_out(profile, uplink, password, reserve):
            reserve()
            return "activation timed out"

        self.network.vpn_up.side_effect = timed_out
        for _ in range(5):
            self.assertFalse(self.step())
            self.now += 120
        self.assertEqual(self.network.vpn_up.call_count, 2)
        self.assertIn("paused after two possible login attempts", self.keeper.notify.call_args.args[0])

    def test_pre_auth_failures_allow_five_attempts_across_restarts(self):
        def failed(profile, uplink, password, reserve):
            reserve()
            self.assertEqual(self.budget.used(), work_link.Attempts(self.network.vpn_up.call_count, 1))
            return work_link.NM.VpnConnectionStateReason.SERVICE_START_FAILED

        self.network.vpn_up.side_effect = failed
        for attempt in range(1, 6):
            self.restart()
            self.assertFalse(self.step())
            expected = "Connecting…" if attempt == 1 else f"Connecting · attempt {attempt}/5…"
            self.keeper.report.assert_any_call("VPN", expected)
            self.assertEqual(self.budget.used(), work_link.Attempts(attempt, 0))
        self.restart()
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 5)
        self.assertIn("paused after five attempts", self.keeper.report.call_args.args[1])

    def test_pre_auth_failure_preserves_legacy_login_reservation(self):
        self.budget.state.write_text("1\n")
        outcomes = iter([work_link.NM.VpnConnectionStateReason.NO_SECRETS, "activation failed"])

        def failed(profile, uplink, password, reserve):
            reserve()
            return next(outcomes)

        self.network.vpn_up.side_effect = failed
        self.assertFalse(self.step())
        self.assertEqual(self.budget.used(), work_link.Attempts(2, 1))
        self.now += 120
        self.assertFalse(self.step())
        self.assertEqual(self.budget.used(), work_link.Attempts(3, 2))
        self.restart()
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 2)

    def test_credential_failures_back_off_without_spending_attempts(self):
        self.credential.return_value = None
        self.assertFalse(self.step())
        self.assertFalse(self.step())
        self.credential.assert_called_once()
        self.now += 15
        self.assertFalse(self.step())
        self.assertEqual(self.credential.call_count, 2)
        self.assertEqual(self.budget.used().auth, 0)
        self.network.vpn_up.assert_not_called()

    def test_background_checks_twice_before_dialling(self):
        self.keeper.background = True
        self.network.probe.side_effect = [False, True]
        self.assertFalse(self.step())
        self.now += 5
        self.assertTrue(self.step())
        self.credential.assert_not_called()

    def test_wake_checks_twice_quickly_and_preserves_otp_cooldown(self):
        self.keeper.background = True
        self.keeper.retry_at = self.keeper.wifi_retry_at = self.now + 120
        self.keeper.wake("Resumed")
        self.assertFalse(self.step())
        self.network.probe.assert_called_once_with(self.config.probe_urls, vpn_active=False, quick=True)
        self.assertEqual(self.keeper.retry_at, self.now + 1)
        self.credential.assert_not_called()
        self.now += 1
        self.assertFalse(self.step())  # rejected
        self.keeper.wake("Session unlocked")
        self.assertFalse(self.step())
        self.assertEqual(self.budget.used().auth, 1)
        self.credential.assert_called_once()

    def test_resume_avoids_dialling_on_native_network_and_keeps_active_vpn_deadline(self):
        self.keeper.background = True
        self.keeper.wake("Resumed")
        self.network.probe.side_effect = [False, True, True]
        self.assertFalse(self.step())
        self.now += 1
        self.assertTrue(self.step())
        self.credential.assert_not_called()
        self.keeper.wake("Session unlocked")
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", vpn="activated")
        self.assertTrue(self.step())
        self.network.probe.assert_called_with(self.config.probe_urls, vpn_active=True, quick=False)

    def test_vpn_dns_lag_gets_early_recheck(self):
        self.keeper.background = True
        self.network.vpn_up.side_effect = None
        self.network.vpn_up.return_value = "connected"
        self.assertFalse(self.step())
        self.now += 4
        self.assertFalse(self.step())
        self.network.probe.assert_called_with(self.config.probe_urls, vpn_active=True, quick=True)
        self.assertEqual(self.keeper.retry_at, self.now + 1)

    def test_foreground_failed_https_recheck_does_not_redial_or_report_ready(self):
        self.network.vpn_up.side_effect = None
        self.network.vpn_up.return_value = "connected"
        with patch.object(work_link.time, "sleep"):
            self.assertFalse(self.step())
        self.assertEqual(self.network.probe.call_count, 3)
        self.network.vpn_up.assert_called_once()
        self.keeper.report.assert_called_with("Waiting", "VPN connected. Internal HTTPS is still unavailable.")

    def test_temporary_lookup_failure_retries_after_five_seconds_without_spending_attempts(self):
        def timeout(*_args):
            self.now += 10
            raise work_link.CredentialError("helper exceeded its 10-second deadline", temporary=True)

        self.credential.side_effect = timeout
        for attempt in range(1, 5):
            self.assertFalse(self.step())
            self.assertEqual(self.credential.call_count, attempt)
            self.keeper.report.assert_called_with(
                "Waiting", "VPN credential lookup failed after 10.0s: helper exceeded its 10-second deadline.")
            self.now += 4
            self.assertFalse(self.step())
            self.assertEqual(self.credential.call_count, attempt)
            self.now += 1
        self.network.vpn_up.assert_not_called()
        self.assertEqual(self.budget.used().auth, 0)

    def test_background_notifies_once_per_sustained_outage_with_cooldown(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.credential.return_value = None
        self.assertFalse(self.step())
        self.now += 4
        self.assertFalse(self.step())  # First credential lookup fails.
        self.now += 599
        self.assertFalse(self.step())
        self.keeper.notify.assert_not_called()
        self.now += 1
        self.assertFalse(self.step())  # Still in credential backoff.
        self.now += 120
        self.assertFalse(self.step())
        self.keeper.notify.assert_called_once()

        def outage():
            self.now += 120  # Past the credential backoff.
            self.network.probe.return_value = True
            self.assertTrue(self.step())
            self.network.probe.return_value = False
            self.assertFalse(self.step())
            self.now += 4
            self.assertFalse(self.step())
            self.now += work_link.ALERT_DELAY
            self.assertFalse(self.step())

        outage()  # Within the cooldown of the first alert.
        self.keeper.notify.assert_called_once()
        self.now += work_link.ALERT_COOLDOWN
        outage()
        self.assertEqual(self.keeper.notify.call_count, 2)

    def test_routine_vpn_waits_do_not_notify_or_age_a_service_error(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.keeper.unavailable("Service check failed")
        self.now += 599
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", vpn="activating")
        self.assertFalse(self.step())
        self.now += 1800
        self.assertFalse(self.step())
        self.keeper.unavailable("Service check failed")
        self.now += 599
        self.keeper.unavailable("Service check failed")
        self.keeper.notify.assert_not_called()
        self.now += 1
        self.keeper.unavailable("Service check failed")
        self.keeper.notify.assert_called_once_with("Service check failed")

    def test_missing_uplink_does_not_notify(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.network.snapshot.return_value = work_link.Snapshot()
        self.assertFalse(self.step())
        self.now += work_link.ALERT_DELAY * 10
        self.assertFalse(self.step())
        self.keeper.notify.assert_not_called()

    def test_stale_vpn_is_restarted_once_per_outage(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/uplink/1", wifi="Guest", vpn="activated", vpn_path="/vpn/1", vpn_rx_packets=100)
        self.assertFalse(self.step())
        self.now += work_link.STALE_VPN_DELAY - 1
        self.assertFalse(self.step())
        self.network.vpn_down.assert_not_called()
        self.now += 1
        self.assertFalse(self.step())
        self.network.vpn_down.assert_called_once_with("VPN", expected_path="/vpn/1")
        self.now += work_link.STALE_VPN_DELAY
        self.assertFalse(self.step())
        self.network.vpn_down.assert_called_once()
        self.network.vpn_up.assert_not_called()

    def test_incoming_packets_during_failed_probe_extend_grace_without_reporting_ready(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        def active(packets):
            return work_link.Snapshot(uplink="/uplink/1", vpn="activated", vpn_path="/vpn/1",
                                      vpn_rx_packets=packets)

        self.network.snapshot.return_value = active(100)
        self.assertFalse(self.step())
        self.network.probe.assert_called_once_with(self.config.probe_urls, vpn_active=True, quick=False)
        self.now += work_link.ALERT_DELAY
        self.network.snapshot.side_effect = [active(100), active(101)]
        self.assertFalse(self.step())
        self.keeper.notify.assert_called_once()
        self.network.vpn_down.assert_not_called()
        self.credential.assert_not_called()
        self.network.snapshot.side_effect = None
        self.network.snapshot.return_value = active(101)
        self.now += work_link.STALE_VPN_DELAY - 1
        self.assertFalse(self.step())
        self.network.vpn_down.assert_not_called()
        self.now += 1
        self.assertFalse(self.step())
        self.network.vpn_down.assert_called_once_with("VPN", expected_path="/vpn/1")

    def test_vpn_replaced_during_probe_is_left_alone(self):
        self.keeper.background = True
        old = work_link.Snapshot(uplink="/uplink/1", vpn="activated", vpn_path="/vpn/1")
        new = work_link.Snapshot(uplink="/uplink/1", vpn="activated", vpn_path="/vpn/2")
        self.network.snapshot.return_value = old
        self.assertFalse(self.step())
        self.now += work_link.STALE_VPN_DELAY
        self.network.snapshot.side_effect = [old, new]
        self.assertFalse(self.step())
        self.network.vpn_down.assert_not_called()

    def test_new_vpn_gets_full_grace_period_after_long_outage(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.network.snapshot.return_value = work_link.Snapshot()
        self.assertFalse(self.step())
        self.now += 600
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", wifi="Guest", vpn="activated")
        self.assertFalse(self.step())
        self.network.vpn_down.assert_not_called()
        self.now += work_link.STALE_VPN_DELAY
        self.assertFalse(self.step())
        self.network.vpn_down.assert_called_once()

    def test_preferred_wifi_in_range_is_switched_to_at_most_every_interval(self):
        self.keeper.background = True
        self.network.probe.return_value = True
        self.network.better_wifi.return_value = ("work", "wlan0", "Work")
        self.network.wifi_up.return_value = False
        self.assertTrue(self.step())
        self.network.wifi_up.assert_called_once_with("work", "wlan0")
        self.now += work_link.UPGRADE_INTERVAL - 1
        self.assertTrue(self.step())
        self.network.better_wifi.assert_called_once()
        self.now += 1
        self.network.better_wifi.return_value = None
        self.assertTrue(self.step())  # The failed profile backs off.
        self.assertEqual(self.network.better_wifi.call_args.args[1], {"work"})
        self.network.wifi_up.assert_called_once()
        self.network.better_wifi.return_value = ("work", "wlan0", "Work")
        self.now += work_link.UPGRADE_BACKOFF
        self.assertTrue(self.step())
        self.assertEqual(self.network.better_wifi.call_args.args[1], set())
        self.assertEqual(self.network.wifi_up.call_count, 2)

    def test_failed_switch_skips_that_profile_during_recovery(self):
        self.keeper.background = True
        self.network.probe.return_value = True
        self.network.better_wifi.return_value = ("work", "wlan0", "Work")
        choices = (("work", "wlan0", "Work"), ("home", "wlan0", "Home"))
        disconnected = work_link.Snapshot(choices=choices)
        connected = work_link.Snapshot(uplink="/uplink/2", wifi="Home")
        self.network.snapshot.side_effect = [connected, disconnected] + [disconnected] * 3 + [connected]
        self.network.wifi_up.side_effect = [False, True]
        self.assertFalse(self.step())  # Switch fails and leaves Wi-Fi disconnected.
        self.assertTrue(self.step())
        self.assertEqual([call.args for call in self.network.wifi_up.call_args_list],
                         [("work", "wlan0"), ("home", "wlan0")])

    def test_foreground_connect_never_switches_wifi(self):
        self.network.probe.return_value = True
        self.network.better_wifi.return_value = ("work", "wlan0", "Work")
        self.assertTrue(self.step())
        self.network.better_wifi.assert_not_called()
        self.network.wifi_up.assert_not_called()

    def test_manual_wifi_keeps_vpn_policy_until_disconnect_then_resumes_fallbacks(self):
        self.keeper.background = True
        self.network.gnome_wifi.return_value = True
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/guest", wifi="Guest", wifi_path="/guest", wifi_uuid="guest")
        self.network.better_wifi.return_value = ("home", "wlan0", "Home")
        self.network.vpn_up.side_effect = None
        self.network.vpn_up.return_value = "connected"
        self.network.probe.side_effect = [False, False, True, True, True]
        self.assertFalse(self.step())
        self.now += 4
        self.assertTrue(self.step())
        self.network.vpn_up.assert_called_once()
        self.now += work_link.UPGRADE_INTERVAL
        self.keeper.wake("Session unlocked")
        self.assertTrue(self.step())
        self.network.better_wifi.assert_not_called()
        self.network.wifi_up.assert_not_called()
        self.network.gnome_wifi.assert_called_once_with("guest")
        down = work_link.Snapshot(choices=(("home", "wlan0", "Home"),))
        home = work_link.Snapshot(uplink="/home", wifi="Home", wifi_path="/home", wifi_uuid="home")
        self.network.snapshot.side_effect = [down, down, home]
        self.assertTrue(self.step())
        self.network.wifi_up.assert_called_once_with("home", "wlan0")
        self.assertFalse(self.keeper.manual_wifi)

    def test_autoconnect_gets_upgrades_but_manual_reactivation_of_same_profile_does_not(self):
        self.keeper.background = True
        self.network.probe.return_value = True
        self.network.gnome_wifi.side_effect = [False, True]
        for path in ("/auto", "/manual"):
            self.network.snapshot.return_value = work_link.Snapshot(
                uplink=path, wifi="Guest", wifi_path=path, wifi_uuid="guest")
            self.assertTrue(self.step())
            self.now += work_link.UPGRADE_INTERVAL
        self.network.better_wifi.assert_called_once()
        self.assertTrue(self.keeper.manual_wifi)

    def test_uplink_change_keeps_one_time_code_cooldown(self):
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 1)
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/2", wifi="Home")
        self.now += 1
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 1)
        self.now += work_link.OTP_WINDOW
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 2)

    def test_vpn_lockout_notifies_immediately_and_only_once(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        self.assertFalse(self.step())  # Initial HTTPS failure confirmation.
        self.now += 4
        self.assertFalse(self.step())
        self.keeper.notify.assert_not_called()
        self.now += work_link.OTP_WINDOW - 1
        self.assertFalse(self.step())
        self.assertEqual(self.network.vpn_up.call_count, 1)  # Waits for a new one-time code.
        self.now += 1
        self.assertFalse(self.step())
        self.keeper.notify.assert_called_once()
        self.assertIn("rejected the login", self.keeper.notify.call_args.args[0])
        self.assertTrue(self.keeper.notify.call_args.kwargs["urgent"])
        self.now += 120
        self.assertFalse(self.step())
        self.keeper.notify.assert_called_once()

    def test_radio_off_and_captive_portal_do_not_notify(self):
        self.keeper.background = True
        self.keeper.notify = Mock()
        for snapshot in (work_link.Snapshot(offline_by_choice=True),
                         work_link.Snapshot(uplink="/uplink/1", wifi="Guest", portal=True)):
            self.network.snapshot.return_value = snapshot
            self.assertFalse(self.step())
            self.now += work_link.ALERT_DELAY
            self.assertFalse(self.step())
        self.keeper.notify.assert_not_called()

    def test_link_change_during_credential_lookup_does_not_spend_an_attempt(self):
        self.network.vpn_up.side_effect = None
        self.network.vpn_up.return_value = "network changed before dialling"
        self.assertFalse(self.step())
        self.assertEqual(self.budget.used().auth, 0)

    def test_pressed_radio_switch_or_portal_does_not_dial(self):
        self.network.snapshot.return_value = work_link.Snapshot()
        self.assertFalse(self.step())
        self.network.wifi_up.assert_not_called()
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", wifi="Guest", portal=True)
        self.assertFalse(self.step())
        self.credential.assert_not_called()

    def test_disconnected_wifi_tries_available_profiles_in_order(self):
        choices = (("work", "wlan0", "Work"), ("home", "wlan0", "Home"))
        disconnected = work_link.Snapshot(choices=choices)
        connected = work_link.Snapshot(uplink="/uplink/2", wifi="Home")
        self.network.snapshot.side_effect = [disconnected, disconnected, disconnected, connected]
        self.network.wifi_up.side_effect = [False, True]
        self.network.probe.return_value = True
        self.assertTrue(self.step())
        self.assertEqual([call.args for call in self.network.wifi_up.call_args_list],
                         [("work", "wlan0"), ("home", "wlan0")])

    def test_concurrent_gnome_connection_wins_before_fallback(self):
        disconnected = work_link.Snapshot(choices=(("work", "wlan0", "Work"),))
        connected = work_link.Snapshot(uplink="/uplink/2", wifi="Guest")
        self.network.snapshot.side_effect = [disconnected, connected, connected]
        self.network.probe.return_value = True
        self.assertTrue(self.step())
        self.network.wifi_up.assert_not_called()

    def test_vpn_already_starting_is_not_duplicated(self):
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1", wifi="Guest", vpn="activating")
        self.assertFalse(self.step())
        self.network.vpn_up.assert_not_called()

    def test_concurrent_cli_and_service_cannot_reserve_twice(self):
        with self.budget.lock(), self.assertRaises(BlockingIOError):
            with work_link.AuthBudget(self.state).lock():
                pass

    def test_corrupt_attempt_state_fails_closed(self):
        for state in ("unknown", "3", "6:1", "5:3", "1:2"):
            self.budget.state.write_text(state)
            with self.subTest(state=state), self.assertRaises(ValueError):
                self.step()
        self.network.vpn_up.assert_not_called()


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.network = Mock()
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/one", wifi="Home")
        self.network.probe.return_value = True
        self.network.better_wifi.return_value = None
        self.config = work_link.Config("VPN", ("https://internal.example/",), [], [])
        self.budget = work_link.AuthBudget(Path(tmp.name))
        self.keeper = work_link.Keeper(self.config, self.network, self.budget, Mock(), Mock(), background=True)
        self.service = work_link.Service(self.keeper)

    def cli(self, *argv, prompt=None):
        client_command = work_link.client_command

        def request(args, report, **options):
            client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
            client.settimeout(2)
            worker = threading.Thread(target=self.service.handle, args=(server,))
            with client, patch.object(socket.socket, "connect"), patch.object(socket, "socket", return_value=client):
                worker.start()
                result = client_command(args, report, **options)
                worker.join(2)
                self.assertFalse(worker.is_alive())
                return result

        stdout = StringIO()
        stdout.isatty = lambda: prompt is not None
        with (patch.object(sys, "argv", ["work-link", *argv]), redirect_stdout(stdout),
              patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(work_link, "load_prompt", return_value=prompt),
              patch.object(work_link, "client_command", request),
              patch.object(work_link, "AuthBudget", return_value=self.budget),
              patch.object(work_link.Config, "load", side_effect=AssertionError("unexpected standalone execution"))):
            result = work_link.main()
            return result, stdout.getvalue()

    def test_interactive_lockout_confirms_reset_through_the_running_watcher(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(2, 2))
        self.keeper.rejected = True
        self.keeper.retry_at = 100
        prompt = Mock()
        prompt.select.side_effect = ["quit"]

        def confirm(question, *, esc_aborts):
            self.assertIn("reset-auth", question)
            self.assertTrue(sys.stdout.getvalue().endswith("\n\n"))
            self.assertTrue(esc_aborts)
            self.assertIsNone(self.service.activity)
            with self.budget.lock():
                self.assertEqual(self.budget.used(), work_link.Attempts(2, 2))
            return True

        prompt.confirm.side_effect = confirm
        code, output = self.cli(prompt=prompt)
        self.assertEqual(code, 0)
        self.assertIn("paused after two possible login attempts", output)
        self.assertIn("Authentication attempts reset.", output)
        prompt.select.assert_called_once()
        self.assertIn("connect", dict(prompt.select.call_args.args[1]))
        self.assertNotIn("reset-auth", dict(prompt.select.call_args.args[1]))
        prompt.confirm.assert_called_once()
        self.assertEqual(self.budget.used(), work_link.Attempts())
        self.assertFalse(self.keeper.rejected)
        self.assertEqual(self.keeper.retry_at, 0)
        self.network.vpn_up.assert_not_called()

    def test_interactive_declining_reset_returns_to_menu_without_repeating_prompt(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(5, 1))
        prompt = Mock()
        prompt.confirm.return_value = False
        prompt.select.side_effect = ["status", "quit"]
        code, output = self.cli(prompt=prompt)
        self.assertEqual(code, 1)
        self.assertIn("paused after five attempts", output)
        prompt.confirm.assert_called_once()
        self.assertEqual(prompt.select.call_count, 2)
        for call in prompt.select.call_args_list:
            self.assertEqual(set(dict(call.args[1])), {"reset-auth", "status", "watch", "quit"})
            self.assertEqual(call.kwargs["default"], "status")
        self.assertEqual(self.budget.used(), work_link.Attempts(5, 1))
        self.network.vpn_down.assert_not_called()
        self.network.vpn_up.assert_not_called()

    def test_esc_at_reset_prompt_exits_without_reopening_menu(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(2, 2))
        prompt = Mock()
        prompt.confirm.return_value = None
        self.assertEqual(self.cli(prompt=prompt)[0], 1)
        self.assertTrue(prompt.confirm.call_args.kwargs["esc_aborts"])
        prompt.select.assert_not_called()
        self.assertEqual(self.budget.used(), work_link.Attempts(2, 2))

    def test_interactive_healthy_menu_runs_only_the_selected_action(self):
        prompt = Mock()

        def select(question, items, default):
            output = sys.stdout.getvalue()
            self.assertTrue(output.endswith("\n\n"))
            self.assertFalse(output.endswith("\n\n\n"))
            self.assertEqual(set(dict(items)), {"reconnect", "reload-driver", "status", "watch", "quit"})
            self.assertIsNone(self.service.activity)
            if prompt.select.call_count == 2:
                self.assertEqual(default, "status")
                return "quit"
            self.assertEqual(default, "quit")
            self.network.vpn_down.assert_not_called()
            return "reconnect"

        prompt.select.side_effect = select
        self.assertEqual(self.cli(prompt=prompt)[0], 0)
        self.assertEqual(prompt.select.call_count, 2)
        prompt.confirm.assert_not_called()
        self.network.vpn_down.assert_called_once_with("VPN")
        self.network.uplink_up.assert_called_once()

    def test_interactive_status_repeats_once_per_selection_and_refreshes_options(self):
        self.network.probe.side_effect = [True, False, True]
        prompt = Mock()
        prompt.select.side_effect = ["status", "status", None]
        code, output = self.cli(prompt=prompt)
        self.assertEqual(code, 0)
        self.assertEqual(output.count("Checking internal HTTPS…"), 3)
        self.assertEqual(self.network.probe.call_count, 3)
        self.assertEqual([call.kwargs["default"] for call in prompt.select.call_args_list],
                         ["quit", "status", "status"])
        self.assertEqual(["connect" in dict(call.args[1]) for call in prompt.select.call_args_list],
                         [False, True, False])
        self.network.vpn_up.assert_not_called()

    def test_interactive_failed_reconnect_can_be_followed_by_status(self):
        self.network.vpn_down.return_value = False
        prompt = Mock()
        prompt.select.side_effect = ["reconnect", "status", "quit"]
        code, output = self.cli(prompt=prompt)
        self.assertIn("VPN deactivation failed.", output)
        self.assertEqual(code, 0)
        self.assertEqual(prompt.select.call_count, 3)
        self.network.vpn_down.assert_called_once()
        self.assertEqual(self.network.probe.call_count, 2)

    def test_interactive_status_offers_reset_when_access_becomes_blocked(self):
        self.budget.write(work_link.Attempts(2, 2))
        self.network.probe.side_effect = [True, False, False]
        prompt = Mock()
        prompt.select.side_effect = ["status", "status", "quit"]
        prompt.confirm.return_value = False
        self.assertEqual(self.cli(prompt=prompt)[0], 1)
        prompt.confirm.assert_called_once()
        self.assertEqual(prompt.select.call_count, 3)
        self.assertEqual(self.budget.used(), work_link.Attempts(2, 2))

    def test_interactive_unavailable_menu_can_quit_before_dialling(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(1, 0))
        for answer in ("quit", None):
            prompt = Mock()
            prompt.select.return_value = answer
            self.assertEqual(self.cli(prompt=prompt)[0], 1)
            self.assertEqual(set(dict(prompt.select.call_args.args[1])),
                             {*work_link.COMMANDS, "connect --ask", "quit"})
            prompt.confirm.assert_not_called()
        self.network.vpn_up.assert_not_called()
        self.keeper.credential_source.assert_not_called()
        self.assertEqual(self.budget.used(), work_link.Attempts(1, 0))

    def test_interactive_failed_connection_reaching_limit_offers_reset(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(1, 1))
        prompt = Mock()
        prompt.select.side_effect = ["connect --ask", "status", "quit"]
        prompt.confirm.return_value = True

        def rejected(profile, uplink, password, reserve):
            reserve()
            return "authentication rejected"

        self.network.vpn_up.side_effect = rejected
        with patch.object(work_link, "credentials", return_value="fake credential") as credentials:
            code, output = self.cli(prompt=prompt)
        self.assertEqual(code, 1)
        self.assertIn("VPN rejected the login", output)
        self.assertIn("Authentication attempts reset.", output)
        self.assertEqual(prompt.select.call_count, 3)
        self.assertEqual(self.network.probe.call_count, 3)
        credentials.assert_called_once_with(None, True)
        prompt.confirm.assert_called_once()
        self.network.vpn_up.assert_called_once()
        self.assertEqual(self.budget.used(), work_link.Attempts())

    def test_interactive_reset_refuses_changed_attempt_counters(self):
        self.budget.write(work_link.Attempts(1, 0))
        self.keeper.rejected = True
        prompt = Mock()
        prompt.select.side_effect = ["reset-auth", "quit"]
        prompt.confirm.return_value = True
        command = self.service.command

        def handle(peer, args):
            if args.command == "reset-auth":
                # Another operation spent an attempt while the reset was queued.
                self.budget.write(work_link.Attempts(2, 1))
            return command(peer, args)

        self.service.command = handle
        code, output = self.cli(prompt=prompt)
        self.assertEqual(code, 1)
        self.assertIn("attempts changed", output)
        self.assertEqual(self.budget.used(), work_link.Attempts(2, 1))
        self.assertTrue(self.keeper.rejected)

    def test_interactive_reset_with_an_older_watcher_uses_the_shared_lock(self):
        self.network.probe.return_value = False
        self.budget.write(work_link.Attempts(2, 2))
        prompt = Mock()
        prompt.confirm.return_value = True
        prompt.select.side_effect = ["quit"]
        send = work_link.send

        def legacy_send(peer, kind, *values):
            if kind == "exit":
                return send(peer, kind, values[0])
            return send(peer, kind, *values)

        with (patch.object(work_link, "send", legacy_send),
              patch.object(self.service, "command", wraps=self.service.command) as command):
            self.assertEqual(self.cli(prompt=prompt)[0], 0)
        command.assert_called_once()
        self.assertEqual(command.call_args.args[1].command, "status")
        self.assertEqual(self.budget.used(), work_link.Attempts())

    def test_explicit_commands_and_flags_skip_the_action_menu(self):
        prompt = Mock()
        for argv in (("connect",), ("--ask",), ("--wifi", "Home"), ("status",), ("reset-auth",)):
            self.assertEqual(self.cli(*argv, prompt=prompt)[0], 0)
        prompt.select.assert_not_called()
        prompt.confirm.assert_not_called()

    def test_commands_use_watcher_state_and_preserve_exit_codes(self):
        self.assertEqual(self.cli()[0], 0)
        self.assertIn("reachable", self.cli("status")[1])
        self.assertEqual(self.cli("status", "-q"), (0, ""))
        self.network.probe.return_value = False
        self.assertEqual(self.cli("status", "-q"), (1, ""))
        self.budget.write(work_link.Attempts(2, 2))
        self.assertEqual(self.cli("reconnect")[0], 1)
        self.network.vpn_down.assert_not_called()
        self.assertEqual(self.cli("reset-auth")[0], 0)
        self.assertEqual(self.budget.used().auth, 0)
        self.assertTrue(self.keeper.background)

    def test_connect_reports_the_check_before_probing(self):
        progress = ("Running", "Checking internal HTTPS…")
        before_probe = []

        def probe(*args, **kwargs):
            before_probe.append(self.service.recent[-1])
            return True

        self.network.probe.side_effect = probe
        for argv in ((), ("connect",)):
            code, output = self.cli(*argv)
            self.assertEqual(code, 0)
            self.assertEqual(output.splitlines()[0], "Running  Checking internal HTTPS…")
        self.assertEqual(before_probe, [progress, progress])

    def test_reconnect_reports_delayed_https_success_to_caller(self):
        def connected(profile, uplink, password, reserve):
            reserve()
            return "connected"

        self.network.vpn_up.side_effect = connected
        self.network.probe.side_effect = [False, False, True]
        with patch.object(work_link.time, "sleep") as sleep:
            code, output = self.cli("reconnect")
        sleep.assert_called_once_with(1)
        self.assertEqual(code, 0)
        self.assertIn("    VPN  Connecting…", output.splitlines())
        self.assertNotIn("attempt", output)
        self.assertIn("Waiting  VPN connected.", output)
        self.assertTrue(output.endswith("  Ready  Internal HTTPS reachable through VPN.\n"))
        self.network.vpn_up.assert_called_once()
        self.network.probe.assert_called_with(self.config.probe_urls, vpn_active=True)
        self.assertEqual(self.budget.used(), work_link.Attempts())

    def test_five_attempt_limit_blocks_teardown_until_reset(self):
        self.budget.write(work_link.Attempts(5, 1))
        self.assertIn("5/5 attempts used · 1/2 possible logins", self.cli("status")[1])
        self.assertEqual(self.cli("reconnect")[0], 1)
        self.network.vpn_down.assert_not_called()
        self.assertEqual(self.cli("reset-auth")[0], 0)
        self.assertEqual(self.budget.used(), work_link.Attempts())

    def test_queued_status_sees_progress_before_its_turn(self):
        # Hold a background operation open until the client has seen each step.
        started = threading.Event()
        advance = threading.Event()
        finish = threading.Event()
        errors = []

        def step():
            self.keeper.report("VPN", "Getting credentials…")
            started.set()
            advance.wait(3)
            self.keeper.report("VPN", "Connecting…")
            finish.wait(3)

        def run():
            try:
                self.service.run(listener)
            except KeyboardInterrupt:
                pass
            except Exception as error:
                errors.append(error)

        self.keeper.step = step
        self.network.wake_reason = None
        self.network.session_events.return_value = nullcontext()
        self.network.wait.side_effect = KeyboardInterrupt
        with (socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener,
              socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client):
            listener.bind("")  # Kernel-selected private test address.
            listener.listen()
            client.settimeout(3)
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                client.connect(listener.getsockname())
                work_link.send(client, "status", None, False, False)
                self.assertEqual(work_link.receive(client), ["report", "Queued", "VPN · Getting credentials…"])
                advance.set()
                self.assertEqual(work_link.receive(client), ["report", "Queued", "VPN · Connecting…"])
                self.network.probe.assert_not_called()
                finish.set()
                self.assertEqual(work_link.receive(client), ["report", "Running", "status"])
                self.assertEqual(work_link.receive(client)[1], "Wi-Fi")
                self.assertEqual(work_link.receive(client)[1], "VPN")
                self.assertEqual(work_link.receive(client)[1], "Ready")
                self.assertEqual(work_link.receive(client), ["exit", 0, "conditional-reset"])
            finally:
                advance.set()
                finish.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.network.probe.assert_called_once()

    def test_plain_reconnect_resumes_upgrades_even_after_manual_selection(self):
        self.network.gnome_wifi.return_value = False
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/old", wifi="Guest", wifi_path="/old", wifi_uuid="guest")
        self.assertEqual(self.cli("connect", "--wifi", "Guest")[0], 0)
        self.assertTrue(self.keeper.manual_wifi)

        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/new", wifi="Guest", wifi_path="/new", wifi_uuid="guest")
        self.assertEqual(self.cli("reconnect")[0], 0)
        self.assertFalse(self.keeper.manual_wifi)
        self.network.better_wifi.assert_not_called()
        self.network.better_wifi.return_value = ("home", "wlan0", "Home")
        with self.budget.lock():
            self.assertTrue(self.keeper.step())
        self.network.wifi_up.assert_called_with("home", "wlan0")

    def test_explicit_wifi_survives_watcher_restart_only_for_the_same_activation(self):
        self.network.gnome_wifi.return_value = False
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/old", wifi="Guest", wifi_path="/old", wifi_uuid="guest")
        self.assertEqual(self.cli("connect", "--wifi", "Guest")[0], 0)
        watcher = work_link.Keeper(self.config, self.network, self.budget, Mock(), background=True)
        with self.budget.lock():
            self.assertTrue(watcher.step())
            self.assertTrue(watcher.manual_wifi)
            self.network.snapshot.return_value = work_link.Snapshot(
                uplink="/new", wifi="Guest", wifi_path="/new", wifi_uuid="guest")
            self.assertTrue(watcher.step())
            self.assertFalse(watcher.manual_wifi)
        self.network.better_wifi.assert_called_once()

    def test_reconnect_respects_a_different_manual_wifi_during_reactivation(self):
        self.network.uplink_up.return_value = False
        self.network.gnome_wifi.return_value = True
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/other", wifi="Other", wifi_path="/other", wifi_uuid="other")
        self.assertEqual(self.cli("reconnect")[0], 0)
        self.assertTrue(self.keeper.manual_wifi)
        self.network.gnome_wifi.assert_called_once_with("other")

    def test_requested_wifi_is_pinned_and_prompt_runs_only_in_client(self):
        self.network.snapshot.return_value = work_link.Snapshot(
            uplink="/new", wifi="Other", wifi_path="/new", wifi_uuid="new")
        self.network.probe.side_effect = [False, True]
        self.network.vpn_up.return_value = "connected"
        original = self.keeper.credential_source
        with patch.object(work_link, "credentials", return_value="fake credential") as prompt:
            code, output = self.cli("reconnect", "--wifi", "Other", "--ask")
        self.assertEqual(code, 0)
        self.network.choose_wifi.assert_called_once_with("Other")
        self.assertTrue(self.keeper.manual_wifi)
        prompt.assert_called_once_with(None, True)
        self.assertIs(self.keeper.credential_source, original)
        self.assertNotIn("fake credential", output + repr(self.service.recent))

    def test_reload_uses_callers_terminal_for_sudo(self):
        with patch.object(work_link, "Network") as local:
            local.return_value.reload_driver.return_value = (["wifi"], 1)
            self.assertEqual(self.cli("reload-driver")[0], 0)
            local.return_value.reload_driver.assert_called_once()
            self.network.reload_driver.assert_not_called()
            self.network.vpn_down.assert_called_once_with("VPN")

    def test_follow_and_second_watch_attach_to_progress(self):
        self.service.broadcast("Ready", "Connected")
        for command in ("watch", "status"):
            client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
            with client, server:
                client.settimeout(1)
                work_link.send(client, command, None, False, command == "status")
                self.service.handle(server)
                self.assertEqual(work_link.receive(client), ["report", "Ready", "Connected"])
                self.service.broadcast("Waiting", command)
                self.assertEqual(work_link.receive(client), ["report", "Waiting", command])
                self.service.followers.remove(server)
                self.service.recent.pop()

    def test_interrupting_local_watcher_disconnects_followers_before_return_to_menu(self):
        client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with client, server, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind("")
            listener.listen()
            client.settimeout(1)
            work_link.send(client, "status", None, False, True)
            self.service.handle(server)
            self.assertIn(server, self.service.followers)
            self.service.watch = Mock(side_effect=KeyboardInterrupt)
            with self.assertRaises(KeyboardInterrupt):
                self.service.run(listener)
            self.assertEqual(client.recv(1), b"")
            self.assertFalse(self.service.followers)

    def test_only_absent_service_falls_back(self):
        def load_config(path):
            self.assertIn("Loading HTTPS probes from the keyring…", output.getvalue())
            return self.config

        with (patch.object(sys, "argv", ["work-link", "connect"]), redirect_stdout(StringIO()) as output,
              patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError),
              patch.object(work_link.Config, "load", side_effect=load_config) as load,
              patch.object(work_link, "AuthBudget", return_value=self.budget),
              patch.object(work_link, "Network", return_value=self.network)):
            self.assertEqual(work_link.main(), 0)
            load.assert_called_once()
            self.assertIn("Checking internal HTTPS…", output.getvalue())
        with (patch.object(sys, "argv", ["work-link", "reconnect"]), redirect_stdout(StringIO()),
              patch.object(socket.socket, "connect"), patch.object(work_link, "check_peer"),
              patch.object(work_link, "send", side_effect=BrokenPipeError), patch.object(work_link.Config, "load") as load):
            self.assertEqual(work_link.main(), 1)
            load.assert_not_called()

    def test_rejects_foreign_peer_before_sending(self):
        peer = Mock()
        peer.getsockopt.return_value = work_link.struct.pack("3i", 1, work_link.os.getuid() + 1, 1)
        with self.assertRaises(PermissionError):
            work_link.check_peer(peer)


class StandaloneTest(unittest.TestCase):
    def setUp(self):
        # Never route test commands to the real user service.
        client = patch.object(work_link, "client_command", return_value=None)
        client.start()
        self.addCleanup(client.stop)


class InteractiveTest(StandaloneTest):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.budget = work_link.AuthBudget(Path(tmp.name))
        self.network = Mock()
        self.network.snapshot.return_value = work_link.Snapshot(uplink="/one")
        self.network.probe.return_value = False
        self.prompt = Mock()

    def cli(self, stdin_tty=True):
        stdout = StringIO()
        stdout.isatty = lambda: True
        with (patch.object(sys, "argv", ["work-link"]), redirect_stdout(stdout),
              patch.object(sys.stdin, "isatty", return_value=stdin_tty),
              patch.object(work_link, "AuthBudget", return_value=self.budget),
              patch.object(work_link, "Network", return_value=self.network),
              patch.object(work_link.Config, "load") as load,
              patch.object(work_link, "load_prompt", return_value=self.prompt)):
            result = work_link.main()
            load.assert_called_once()
            return result

    def test_selected_connect_rechecks_access_and_reuses_loaded_configuration(self):
        self.network.probe.side_effect = [False, True]
        self.prompt.select.side_effect = ["connect", "quit"]
        self.assertEqual(self.cli(), 0)
        options = dict(self.prompt.select.call_args.args[1])
        self.assertIn("status --follow", options)
        self.assertNotIn("connect", options)
        self.assertNotIn("reset-auth", options)
        self.assertEqual(self.prompt.select.call_count, 2)
        self.assertEqual(self.network.probe.call_count, 2)
        self.network.vpn_up.assert_not_called()

    def test_standalone_reset_does_not_dial(self):
        self.budget.write(work_link.Attempts(2, 2))
        self.prompt.confirm.return_value = True
        self.prompt.select.side_effect = ["quit"]
        self.assertEqual(self.cli(), 0)
        self.prompt.confirm.assert_called_once()
        self.assertEqual(self.budget.used(), work_link.Attempts())
        self.network.vpn_up.assert_not_called()

    def test_interrupted_monitor_returns_to_picker_and_clears_follow_flag(self):
        self.network.probe.side_effect = [False, False, True]
        self.network.wait.side_effect = KeyboardInterrupt
        self.prompt.select.side_effect = ["status --follow", "quit"]
        self.assertEqual(self.cli(), 0)
        self.network.wait.assert_called_once()
        self.assertEqual(self.prompt.select.call_count, 2)
        self.assertNotIn("connect", dict(self.prompt.select.call_args.args[1]))
        self.network.vpn_up.assert_not_called()

    def test_failed_standalone_action_returns_to_picker(self):
        self.network.probe.return_value = True
        self.network.uplink_up.side_effect = ValueError("Uplink lost after VPN deactivation.")
        self.prompt.select.side_effect = ["reconnect", "quit"]
        self.assertEqual(self.cli(), 1)
        self.assertEqual(self.prompt.select.call_count, 2)
        before, after = self.prompt.select.call_args_list
        self.assertNotIn("connect", dict(before.args[1]))
        self.assertIn("connect", dict(after.args[1]))
        self.assertIn("connect --ask", dict(after.args[1]))
        self.network.vpn_down.assert_called_once()

    def test_piped_input_skips_prompt_and_never_confirms_reset(self):
        self.budget.write(work_link.Attempts(2, 2))
        self.assertEqual(self.cli(stdin_tty=False), 1)
        self.prompt.confirm.assert_not_called()
        self.prompt.select.assert_not_called()
        self.assertEqual(self.budget.used(), work_link.Attempts(2, 2))


class ProbeConfigTest(StandaloneTest):
    settings = 'vpn_profile = "VPN"\nwifi_profiles = []\ncredential_command = []\n'

    def test_reads_urls_from_keyring_only(self):
        path = Mock()
        path.read_text.return_value = self.settings + 'probe_urls_key = "probe-urls"'
        with patch.object(work_link.subprocess, "run") as run:
            run.return_value = work_link.subprocess.CompletedProcess(
                [], 0, stdout=b"https://one.example/\nhttps://two.example/\nhttps://one.example/\n")
            config = work_link.Config.load(path)
            self.assertEqual(config.probe_urls, ("https://one.example/", "https://two.example/"))
            self.assertNotIn("one.example", repr(config))
            self.assertEqual(run.call_args.args[0], ["secret-tool", "lookup", "type", "work-link", "name", "probe-urls"])

    def test_rejects_plaintext_probes(self):
        path = Mock()
        with patch.object(work_link.subprocess, "run") as run:
            for setting in ('probe_url = "https://one.example/"',
                            'probe_urls_key = "probe-urls"\nprobe_urls = ["https://one.example/"]'):
                path.read_text.return_value = self.settings + setting
                with self.assertRaises(ValueError):
                    work_link.Config.load(path)
            run.assert_not_called()

    def test_invalid_keyring_data_fails_without_exposing_urls(self):
        for secret in (b"", b"http://private/", b"https://user:pass@private/", b"https://private/\n--insecure",
                       b'https://private/"', b"https://private/\\", b"https://private/\x00", b"\xff"):
            with patch.object(work_link.subprocess, "run") as run:
                run.return_value = work_link.subprocess.CompletedProcess([], 0, stdout=secret)
                with self.assertRaises(ValueError) as caught:
                    work_link.load_probe_urls("probe-urls")
                self.assertNotIn("private", str(caught.exception))

    def test_unavailable_keyring_stops_before_network_changes(self):
        with (patch.object(sys, "argv", ["work-link", "reconnect"]),
              patch.object(work_link.Path, "read_text", return_value=self.settings + 'probe_urls_key = "probe-urls"'),
              patch.object(work_link.subprocess, "run") as run, patch.object(work_link, "Network") as network,
              redirect_stdout(StringIO()) as output):
            run.return_value = work_link.subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"private")
            self.assertEqual(work_link.main(), 1)
            self.assertIn("keyring", output.getvalue())
            self.assertNotIn("private", output.getvalue())
            network.assert_not_called()


class NetworkAdapterTest(StandaloneTest):
    def test_logind_wakes_only_on_resume_and_graphical_session_unlock(self):
        network = work_link.Network()
        network.wait_loop = Mock()
        bus = Mock()
        display = "/org/freedesktop/login1/session/_31"
        bus.call_sync.return_value = work_link.GLib.Variant("(v)", (work_link.GLib.Variant("(so)", ("1", display)),))
        with patch.object(work_link.Gio, "bus_get_sync", return_value=bus), network.session_events():
            sleep, lock = bus.signal_subscribe.call_args_list
            self.assertEqual(lock.args[3], display)
            for subscription, signal in ((sleep, "PrepareForSleep"), (lock, "PropertiesChanged")):
                self.assertEqual(subscription.args[2], signal)
                for active in (True, False):
                    flag = work_link.GLib.Variant("b", active)
                    params = (work_link.GLib.Variant("(b)", (active,)) if subscription is sleep else
                              work_link.GLib.Variant("(sa{sv}as)", (work_link.LOGIN + ".Session",
                                                                      {"LockedHint": flag}, [])))
                    subscription.args[-1](bus, None, display, None, signal, params)
                    self.assertEqual(network.wait_loop.quit.called, not active)
                    self.assertEqual(bool(network.wake_reason), not active)
                    network.wake_reason = None
                    network.wait_loop.quit.reset_mock()
        self.assertEqual(bus.signal_unsubscribe.call_count, 2)

    def test_only_gnome_wifi_activations_are_manual(self):
        with (patch.object(work_link.subprocess, "run") as run,
              patch.object(Path, "readlink") as exe, patch.object(Path, "read_text") as stat):
            stat.return_value = "123 (GNOME Settings) " + "0 " * 19 + "1"
            for op, program, manual in (("connection-activate", "gnome-shell", True),
                                        ("connection-activate", "gnome-shell (deleted)", True),
                                        ("connection-add-activate", "gnome-control-center", True),
                                        ("connection-activate", "nmcli", False)):
                with self.subTest(program=program):
                    msg = f'audit: op="{op}" uuid="uuid" name="Home" pid=123 uid=1000 result="success"'
                    run.return_value.stdout = json.dumps({"MESSAGE": msg, "TIMESTAMP_BOOTTIME": "42.0"})
                    exe.return_value = Path("/usr/bin", program)
                    self.assertEqual(work_link.Network.gnome_wifi("uuid"), manual)
            exe.return_value = Path("/usr/bin/gnome-shell")
            stat.return_value = "123 (gnome-shell) " + "0 " * 19 + "999999999"
            self.assertFalse(work_link.Network.gnome_wifi("uuid"))  # PID reused after activation.

    def test_closed_settings_can_be_identified_by_caller_journal(self):
        msg = 'audit: op="connection-activate" uuid="uuid" name="Home" pid=123 uid=1000 result="success"'
        activation = json.dumps({"MESSAGE": msg, "__REALTIME_TIMESTAMP": "500000000"})
        settings = json.dumps({"_EXE": "/usr/bin/gnome-control-center"})
        with (patch.object(work_link.subprocess, "run") as run, patch.object(Path, "readlink", side_effect=OSError)):
            run.side_effect = [Mock(stdout=activation), Mock(stdout=settings), Mock(stdout=activation), Mock(stdout=b"")]
            self.assertTrue(work_link.Network.gnome_wifi("uuid"))
            args = run.call_args.args[0]
            self.assertIn("_PID=123", args)
            self.assertIn("_UID=1000", args)
            self.assertIn("--until=@500.000000", args)
            self.assertFalse(work_link.Network.gnome_wifi("uuid"))

    def test_autoconnect_and_unknown_callers_allow_switching(self):
        with patch.object(work_link.subprocess, "run") as run:
            for record in ("policy: auto-activating connection 'Home' (uuid)",
                           'audit: op="connection-activate" uuid="uuid" result="success"'):
                run.return_value.stdout = json.dumps({"MESSAGE": record})
                self.assertFalse(work_link.Network.gnome_wifi("uuid"))
            run.side_effect = FileNotFoundError
            self.assertFalse(work_link.Network.gnome_wifi("uuid"))

    def test_receive_counter_uses_only_the_matching_tunnel(self):
        client, vpn, wifi, other, tunnel = Mock(), Mock(), Mock(), Mock(), Mock()
        client.get_devices.return_value = [wifi, other, tunnel]
        wifi.get_device_type.return_value = work_link.NM.DeviceType.WIFI
        other.get_device_type.return_value = tunnel.get_device_type.return_value = work_link.NM.DeviceType.TUN
        tunnel.get_iface.return_value = "tun3"
        wifi.get_ip4_config.return_value = tunnel.get_ip4_config.return_value = vpn.get_ip4_config()
        with patch.object(work_link, "Path") as path:
            path.return_value.read_text.return_value = "123\n"
            self.assertEqual(work_link.Network.vpn_rx_packets(client, vpn), 123)
            path.assert_called_once_with("/sys/class/net", "tun3", "statistics/rx_packets")
            path.return_value.read_text.side_effect = FileNotFoundError
            self.assertIsNone(work_link.Network.vpn_rx_packets(client, vpn))

    def test_stale_restart_cannot_disconnect_a_replacement_with_the_same_name(self):
        network = work_link.Network()
        connection = Mock()
        connection.get_id.return_value = "VPN"
        connection.get_path.return_value = "/vpn/2"
        with patch.object(network, "client") as client, patch.object(work_link.subprocess, "run") as run:
            client.return_value.get_active_connections.return_value = [connection]
            network.vpn_down("VPN", expected_path="/vpn/1")
            run.assert_not_called()

    def test_only_active_vpn_probes_get_longer_deadlines(self):
        with (patch.object(work_link.subprocess, "Popen") as start,
              patch.object(work_link.select, "select", return_value=([], [], [])) as wait,
              patch.object(work_link.time, "monotonic", return_value=100)):
            curl = start.return_value.__enter__.return_value
            for active, connect, total in [(False, 4, 6), (True, 12, 16)]:
                self.assertFalse(work_link.Network().probe(("https://internal.example.com/",), vpn_active=active))
                args = start.call_args.args[0]
                self.assertEqual(args[args.index("--connect-timeout") + 1], str(connect))
                self.assertEqual(args[args.index("--max-time") + 1], str(total))
                wait.assert_called_with([curl.stderr], [], [], total + 1)
                curl.kill.assert_called_once_with()
                curl.kill.reset_mock()

    def test_credential_helper_diagnostics_expose_only_the_failure_category(self):
        cases = [
            ("ssh", 255, b"private-host: Permission denied (publickey).", b"", "SSH authentication failed", False),
            ("ssh", 255, b"Host key verification failed.", b"", "SSH host key verification failed", False),
            ("ssh", 255, b"Could not resolve hostname private-host", b"", "SSH hostname lookup failed", True),
            ("ssh", 255, b"connect to host private-host: Connection timed out", b"", "SSH connection failed", True),
            ("ssh", 255, b"private diagnostic", b"", "SSH exited with status 255", True),
            ("ssh", 1, b"private diagnostic", b"secret", "SSH remote command exited with status 1", True),
            ("ssh", 127, b"private path not found", b"", "SSH remote command exited with status 127", False),
            ("helper", 1, b"private diagnostic", b"secret", "helper exited with status 1", True),
            ("helper", 0, b"", b"\n", "helper returned empty output", False),
            ("helper", 0, b"", b"bad\xff", "helper returned malformed output", False),
            ("helper", 0, b"", b"secret\nsecond", "malformed credential", False),
        ]
        for name, code, stderr, stdout, reason, temporary in cases:
            config = Mock(credential_command=["/usr/bin/" + name])
            with self.subTest(reason=reason), patch.object(work_link.subprocess, "run") as run:
                run.return_value = work_link.subprocess.CompletedProcess([], code, stdout, stderr)
                with self.assertRaises(work_link.CredentialError) as caught:
                    work_link.credentials(config, False)
                self.assertEqual(str(caught.exception), reason)
                self.assertEqual(caught.exception.temporary, temporary)

    def test_helper_deadline_discards_partial_output(self):
        with patch.object(work_link.subprocess, "run", side_effect=work_link.subprocess.TimeoutExpired(
                ["ssh"], 10, output=b"secret", stderr=b"private diagnostic")):
            with self.assertRaises(work_link.CredentialError) as caught:
                work_link.credentials(Mock(credential_command=["ssh"]), False)
        self.assertEqual(str(caught.exception), "helper exceeded its 10-second deadline")
        self.assertTrue(caught.exception.temporary)

    def test_watch_wakes_at_pending_retry_deadline(self):
        keeper = Mock(retry_at=105, fast_until=0)
        keeper.network.wake_reason = None
        keeper.network.session_events.return_value = nullcontext()
        keeper.budget.lock.return_value = nullcontext()
        listener = Mock()
        with (patch.object(work_link.time, "monotonic", return_value=101),
              patch.object(work_link.select, "select", return_value=([], [], []))):
            keeper.network.wait.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                work_link.Service(keeper).watch(listener)
            keeper.network.wait.assert_called_once_with(4, listener)

    def run_main(self, *argv, used=0, uplink_up=True):
        with (patch.object(sys, "argv", ["work-link", *argv]),
              patch.object(work_link.Config, "load"),
              patch.object(work_link.AuthBudget, "lock"),
              patch.object(work_link.AuthBudget, "used", return_value=work_link.Attempts(used, used)),
              patch.object(work_link, "Keeper") as keeper,
              patch.object(work_link, "Network") as network,
              redirect_stdout(StringIO())):
            keeper.return_value.network = network.return_value
            keeper.return_value.config = work_link.Config.load.return_value
            keeper.return_value.budget = work_link.AuthBudget(Path("."))
            network.return_value.vpn_down.return_value = True
            network.return_value.uplink_up.return_value = uplink_up
            network.return_value.reload_driver.return_value = ["iwlwifi"], 1
            keeper.return_value.step.return_value = True
            return work_link.main(), network.return_value, keeper.return_value

    def test_reconnect_restarts_vpn_and_uplink_then_connects(self):
        code, network, keeper = self.run_main("reconnect")
        self.assertEqual(code, 0)
        network.vpn_down.assert_called_once()
        network.uplink_up.assert_called_once()
        network.reload_driver.assert_not_called()
        keeper.step.assert_called_once_with(ask=False)

    def test_reconnect_continues_when_uplink_reactivation_is_slow(self):
        code, network, keeper = self.run_main("reconnect", uplink_up=False)
        self.assertEqual(code, 0)
        network.wait_until.assert_called_once()
        keeper.step.assert_called_once_with(ask=False)

    def test_reconnect_with_wifi_switches_instead_of_restarting_uplink(self):
        code, network, keeper = self.run_main("reconnect", "--wifi", "Home", "--ask")
        self.assertEqual(code, 0)
        network.uplink_up.assert_not_called()
        network.choose_wifi.assert_called_once_with("Home")
        keeper.step.assert_called_once_with(ask=True)

    def test_reconnect_keeps_link_when_attempts_are_exhausted(self):
        code, network, keeper = self.run_main("reconnect", used=work_link.AUTH_LIMIT)
        self.assertEqual(code, 1)
        network.vpn_down.assert_not_called()
        network.uplink_up.assert_not_called()
        keeper.blocked.assert_called_once()
        keeper.step.assert_not_called()

    def test_reload_driver_waits_for_wifi_and_uplink_then_connects(self):
        code, network, keeper = self.run_main("reload-driver")
        self.assertEqual(code, 0)
        network.vpn_down.assert_called_once()
        network.reload_driver.assert_called_once()
        network.uplink_up.assert_not_called()
        keeper.step.assert_called_once_with(ask=False)
        ready = network.wait_until.call_args.args[0]
        network.snapshot.return_value = work_link.Snapshot(uplink="/ethernet")
        network.wifi_devices.return_value = 0
        self.assertFalse(ready(), "An Ethernet uplink must not end the wait for Wi-Fi.")
        network.wifi_devices.return_value = 1
        self.assertTrue(ready())
        network.snapshot.return_value = work_link.Snapshot()
        self.assertFalse(ready())

    def test_reload_driver_with_wifi_waits_only_for_the_device(self):
        code, network, keeper = self.run_main("reload-driver", "--wifi", "Home")
        self.assertEqual(code, 0)
        ready = network.wait_until.call_args.args[0]
        network.snapshot.return_value = work_link.Snapshot()
        network.wifi_devices.return_value = 0
        self.assertFalse(ready())
        network.wifi_devices.return_value = 1
        self.assertTrue(ready())
        network.choose_wifi.assert_called_once_with("Home")

    def reload_iwlwifi(self, *codes):
        """Run reload_driver on a fake iwlwifi with holder iwlmvm. Returns the result and the commands."""
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp, "module", "iwlwifi")
            (module / "holders" / "iwlmvm").mkdir(parents=True)
            link = Path(tmp, "net", "wlan0", "device", "driver")
            link.mkdir(parents=True)
            (link / "module").symlink_to(module)
            device = Mock()
            device.get_device_type.return_value = work_link.NM.DeviceType.WIFI
            device.get_iface.return_value = "wlan0"
            network = work_link.Network()
            real_path = work_link.Path
            with (patch.object(network, "client") as client,
                  patch.object(work_link, "Path", side_effect=lambda first, *rest: real_path(
                      tmp + "/net" if first == "/sys/class/net" else first, *rest)),
                  patch.object(work_link.subprocess, "run") as run):
                client.return_value.get_devices.return_value = [device]
                run.side_effect = [code if isinstance(code, BaseException)
                                   else work_link.subprocess.CompletedProcess([], code) for code in codes]
                try:
                    result = network.reload_driver()
                except (ValueError, KeyboardInterrupt) as error:
                    result = error
            return result, [call.args[0] for call in run.call_args_list]

    def test_reload_driver_unloads_holders_first_and_loads_them_back(self):
        result, commands = self.reload_iwlwifi(0, 0)
        self.assertEqual(result, (["iwlwifi", "iwlmvm"], 1))
        self.assertEqual(commands, [["sudo", "rmmod", "--", "iwlmvm", "iwlwifi"],
                                    ["sudo", "modprobe", "--all", "--", "iwlwifi", "iwlmvm"]])

    def test_reload_driver_loads_modules_back_after_a_partial_unload(self):
        result, commands = self.reload_iwlwifi(1, 0)
        self.assertIsInstance(result, ValueError)
        self.assertIn("Loaded them again", str(result))
        self.assertEqual(commands[1], ["sudo", "modprobe", "--all", "--", "iwlwifi", "iwlmvm"])

    def test_reload_driver_loads_modules_back_after_an_interrupted_unload(self):
        result, commands = self.reload_iwlwifi(KeyboardInterrupt(), 0)
        self.assertIsInstance(result, KeyboardInterrupt)
        self.assertEqual(commands[1], ["sudo", "modprobe", "--all", "--", "iwlwifi", "iwlmvm"])

    def test_bash_completion_offers_commands_then_their_options(self):
        self.assertIn("reload-driver", work_link.completion("work-link", "re"))
        self.assertEqual(work_link.completion("reconnect", "reconnect", ""), ["-h", "--help", "--wifi", "--ask"])
        self.assertEqual(work_link.completion("status", "status", "-"), ["-h", "--help", "-f", "--follow", "-q", "--quiet"])
        self.assertEqual(work_link.completion("--wifi", "connect", "--wifi", ""), [])
        with (patch.object(sys, "argv", ["work-link", "--bash-completion"]),
              redirect_stdout(StringIO()) as stdout):
            self.assertEqual(work_link.main(), 0)
        self.assertIn("connect", stdout.getvalue().split())

    def test_standalone_follow_checks_current_status_without_dialling(self):
        for flag in ("-f", "--follow"):
            with (self.subTest(flag=flag), patch.object(sys, "argv", ["work-link", "status", flag]),
                  patch.object(work_link.Config, "load"), patch.object(work_link, "Network") as network,
                  patch.object(work_link.AuthBudget, "used", return_value=work_link.Attempts()), redirect_stdout(StringIO())):
                network.return_value.wait.side_effect = KeyboardInterrupt
                self.assertEqual(work_link.main(), 130)
                network.return_value.probe.assert_called_once()
                network.return_value.vpn_up.assert_not_called()

    def test_quiet_status_keeps_exit_codes_and_prints_nothing(self):
        with (patch.object(sys, "argv", ["work-link", "status", "--quiet"]),
              patch.object(work_link.Config, "load"),
              patch.object(work_link, "Network") as network,
              patch.object(work_link.AuthBudget, "used", return_value=work_link.Attempts()),
              redirect_stdout(StringIO()) as stdout,
              redirect_stderr(StringIO()) as stderr):
            network.return_value.snapshot.return_value = work_link.Snapshot(uplink="/uplink/1")
            network.return_value.probe.side_effect = [True, False]
            self.assertEqual(work_link.main(), 0)
            self.assertEqual(work_link.main(), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")

    def test_one_use_agent_only_answers_one_request_for_the_target(self):
        agent = work_link.OneUseAgent("target", "fake credential")
        connection = Mock()
        request = work_link.NM.SecretAgentGetSecretsFlags.ALLOW_INTERACTION
        callback = Mock()
        connection.get_uuid.return_value = "other"
        agent.do_get_secrets(connection, "/", "vpn", [], request, callback, None)
        self.assertIsNone(callback.call_args.args[2])
        connection.get_uuid.return_value = "target"
        agent.do_get_secrets(connection, "/", "vpn", [], request, callback, None)
        secret = callback.call_args.args[2].unpack()
        self.assertEqual(secret["vpn"]["secrets"]["password"], "fake credential")
        agent.do_get_secrets(connection, "/", "vpn", [], request, callback, None)
        self.assertIsNone(callback.call_args.args[2])
        self.assertIsNotNone(callback.call_args.args[3])

    def test_missing_replacement_secret_does_not_refund_login(self):
        network = work_link.Network()
        client = Mock()
        profile = Mock()
        profile.get_id.return_value = "VPN"
        vpn = profile.get_setting_vpn.return_value
        vpn.get_service_type.return_value = work_link.OPENVPN
        vpn.get_persistent.return_value = False
        vpn.get_data_item.side_effect = {"connection-type": "password", "password-flags": "2"}.get
        client.get_connections.return_value = [profile]
        client.get_active_connections.return_value = []
        network.client = Mock(return_value=client)
        network.uplink = Mock()
        network.uplink.return_value.get_path.return_value = "/uplink"
        missing = work_link.NM.VpnConnectionStateReason.NO_SECRETS
        network.activate_vpn = Mock(return_value=missing)
        with patch.object(work_link, "OneUseAgent") as agent:
            for password, expected in (("unused", missing), (None, "activation failed")):
                agent.return_value.password = password
                self.assertEqual(network.vpn_up("VPN", "/uplink", "unused", Mock()), expected)

    def activate_with_plugin_signals(self, senders, reason=work_link.NM.VpnConnectionStateReason.UNKNOWN):
        NM = work_link.NM
        bus = Mock()
        client = Mock()
        active = Mock()

        def activate(profile, specific, uplink, cancellable, callback):
            callback(client, None)
            handler = bus.signal_subscribe.call_args.args[6]
            for sender in senders:
                handler(bus, sender, "/", work_link.VPN_PLUGIN, "StateChanged", work_link.GLib.Variant("(u)", (3,)))
            if senders:
                handler(bus, senders[0], "/", work_link.VPN_PLUGIN, "Failure",
                        work_link.GLib.Variant("(u)", (int(NM.VpnPluginFailure.LOGIN_FAILED),)))
            changed = active.connect.call_args.args[1]
            changed(active, int(NM.VpnConnectionState.FAILED), int(reason))

        client.activate_connection_async.side_effect = activate
        client.activate_connection_finish.return_value = active
        active.get_vpn_state.return_value = NM.VpnConnectionState.PREPARE
        with (patch.object(work_link.Gio, "bus_get_sync", return_value=bus),
              patch.object(work_link.GLib, "MainLoop")):
            outcome = work_link.Network.activate_vpn(client, Mock(), "/uplink/1")
        bus.signal_unsubscribe.assert_called_once()
        return outcome

    def test_plugin_login_failure_is_reported_as_rejection(self):
        self.assertEqual(self.activate_with_plugin_signals([":1.2"]), "authentication rejected")

    def test_login_failure_with_concurrent_vpn_plugin_is_ambiguous(self):
        self.assertEqual(self.activate_with_plugin_signals([":1.2", ":1.3"]), "activation failed")

    def test_only_explicit_pre_auth_failures_release_the_login_slot(self):
        reasons = work_link.NM.VpnConnectionStateReason
        for reason in (reasons.SERVICE_START_FAILED, reasons.SERVICE_START_TIMEOUT, reasons.NO_SECRETS):
            self.assertEqual(self.activate_with_plugin_signals([], reason), reason)
            self.assertEqual(self.activate_with_plugin_signals([":1.2"], reason), "authentication rejected")
            self.assertEqual(self.activate_with_plugin_signals([":1.2", ":1.3"], reason), "activation failed")
        for reason in (reasons.UNKNOWN, reasons.CONNECT_TIMEOUT, reasons.SERVICE_STOPPED):
            self.assertEqual(self.activate_with_plugin_signals([], reason), "activation failed")

    def test_probe_keeps_urls_out_of_argv_and_requires_verified_https(self):
        urls = ("https://one.example/", "https://two.example/")
        with (patch.object(work_link.subprocess, "Popen") as start,
              patch.object(work_link.select, "select", return_value=([1], [], []))):
            curl = start.return_value.__enter__.return_value
            curl.stderr.read1.side_effect = [b"60 302 10.1.1.1\n0 503 10.1.1.2\n", b""]
            self.assertFalse(work_link.Network().probe(urls))
            args = start.call_args.args[0]
            self.assertNotIn("--insecure", args)
            self.assertIn("=https", args)
            self.assertIn("--parallel", args)
            self.assertIn("--globoff", args)
            self.assertIn("%{stderr}%{exitcode} %{http_code} %{remote_ip}\\n", args)
            self.assertEqual(args[-2:], ["--config", "-"])
            for url in urls:
                self.assertNotIn(url, " ".join(args))
                self.assertIn(f'url = "{url}"\noutput = /dev/null\n'.encode(), curl.stdin.write.call_args.args[0])

    def test_public_success_and_three_timeouts_do_not_establish_access(self):
        urls = tuple(f"https://probe{i}.example/" for i in range(4))
        with (patch.object(work_link.subprocess, "Popen") as start,
              patch.object(work_link.select, "select", return_value=([1], [], []))):
            curl = start.return_value.__enter__.return_value
            for active in (False, True):
                curl.stderr.read1.side_effect = [b"0 200 8.8.8.8\n", b"28 000 \n" * 3, b""]
                self.assertFalse(work_link.Network().probe(urls, vpn_active=active))

    def test_only_internal_peer_addresses_count(self):
        for peer in ("10.0.0.1", "172.16.0.1", "192.168.10.2", "fd00::1", "::ffff:10.1.2.3"):
            self.assertTrue(work_link.internal_response(f"0 302 {peer}".encode()), peer)
        for peer in ("", "10.1", "172.32.0.1", "127.0.0.1", "169.254.1.1", "::1", "2606:4700:4700::1111"):
            self.assertFalse(work_link.internal_response(f"0 302 {peer}".encode()), peer)

    def test_first_complete_success_cancels_pending_probes(self):
        urls = ("https://one.example/", "https://two.example/", "https://slow.example/")
        with (patch.object(work_link.subprocess, "Popen") as start,
              patch.object(work_link.select, "select", return_value=([1], [], []))):
            curl = start.return_value.__enter__.return_value
            for status in (b"200", b"302", b"401"):
                curl.stderr.read1.side_effect = [b"0 200 8.8.8.8\n0 " + status[:1], status[1:] + b" 10.1.",
                                                 b"2.3\n",
                                                 AssertionError("waited for slow endpoint")]
                self.assertTrue(work_link.Network().probe(urls))
                curl.kill.assert_called_once_with()
                curl.kill.reset_mock()


if __name__ == "__main__":
    unittest.main()
