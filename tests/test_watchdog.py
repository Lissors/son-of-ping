import importlib.util
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from watchdog import (  # noqa: E402
    EXPIRE_AFTER_S,
    PRESENT_AFTER_S,
    REBOOT_AFTER_S,
    REBOOT_COOLDOWN_S,
    watchdog_actions,
)


def load_phone_status():
    os.environ["SONOFPING_DEVICES"] = str(ROOT / "devices.example.json")
    os.environ["SONOFPING_HTML"] = str(ROOT / "tests" / "_out.html")
    os.environ["SONOFPING_JSON"] = str(ROOT / "tests" / "_out.json")
    os.environ["SONOFPING_HIST"] = str(ROOT / "tests" / "_hist.json")
    os.environ["SONOFPING_SEEN"] = str(ROOT / "tests" / "_seen.json")
    spec = importlib.util.spec_from_file_location("phone_status_under_test", ROOT / "phone-status.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WatchdogTests(unittest.TestCase):
    def test_timeouts_leave_room_for_one_reboot(self):
        self.assertLess(REBOOT_AFTER_S, PRESENT_AFTER_S)
        self.assertGreaterEqual(PRESENT_AFTER_S - REBOOT_AFTER_S, 120)
        self.assertEqual(EXPIRE_AFTER_S, 180)
        self.assertEqual(REBOOT_COOLDOWN_S, 1800)

    def test_healthy_sop_does_nothing(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=True,
                unavailable_for_s=9999,
                ping_ok=True,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=None,
            ),
            [],
        )

    def test_short_blip_does_nothing(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=REBOOT_AFTER_S - 1,
                ping_ok=True,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=None,
            ),
            [],
        )

    def test_ping_and_broker_request_one_reboot_before_presence(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=REBOOT_AFTER_S,
                ping_ok=True,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=None,
            ),
            ["reboot"],
        )

    def test_no_reboot_when_ping_is_dead(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=False,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=None,
            ),
            ["present"],
        )

    def test_no_reboot_when_broker_is_down(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=True,
                broker_ok=False,
                reise=False,
                seconds_since_reboot=None,
            ),
            ["present"],
        )

    def test_reise_blocks_presence_but_not_reboot(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=True,
                broker_ok=True,
                reise=True,
                seconds_since_reboot=None,
            ),
            ["reboot"],
        )

    def test_reise_and_dead_ping_do_nothing(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=False,
                broker_ok=True,
                reise=True,
                seconds_since_reboot=None,
            ),
            [],
        )

    def test_cooldown_blocks_a_second_reboot(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=True,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=REBOOT_COOLDOWN_S - 1,
            ),
            ["present"],
        )

    def test_cooldown_elapsed_allows_reboot_again(self):
        self.assertEqual(
            watchdog_actions(
                sop_available=False,
                unavailable_for_s=PRESENT_AFTER_S,
                ping_ok=True,
                broker_ok=True,
                reise=False,
                seconds_since_reboot=REBOOT_COOLDOWN_S,
            ),
            ["reboot", "present"],
        )


class MqttWatchdogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phone = load_phone_status()

    def test_expire_matches_watchdog(self):
        self.assertEqual(self.phone.MQTT_EXPIRE_AFTER, EXPIRE_AFTER_S)

    def test_discovery_expires_and_uses_offline(self):
        payload = self.phone.discovery_payload("Ira", "ira", {"identifiers": ["son_of_ping"]})
        self.assertEqual(payload["expire_after"], 180)
        self.assertEqual(payload["availability_topic"], "sonofping/presence/status")
        self.assertEqual(payload["payload_not_available"], "offline")
        self.assertEqual(payload["payload_on"], "da")
        self.assertEqual(payload["payload_off"], "weg")

    def test_will_is_retained_offline(self):
        calls = []

        class Client:
            def will_set(self, topic, payload, qos, retain):
                calls.append((topic, payload, qos, retain))

        self.phone.attach_mqtt_will(Client())
        self.assertEqual(calls, [("sonofping/presence/status", "offline", 1, True)])


class ShutoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("phone_shutoff_under_test", ROOT / "phone-shutoff.py")
        cls.shut = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.shut)

    def test_reboot_and_shutoff_need_confirmation(self):
        self.assertIsNone(self.shut.command_for("/reboot", ""))
        self.assertIsNone(self.shut.command_for("/shutoff", "confirm=nein"))
        self.assertEqual(self.shut.command_for("/reboot", "confirm=ja"), ["shutdown", "-r", "now"])
        self.assertEqual(self.shut.command_for("/shutoff", "confirm=ja"), ["shutdown", "-h", "now"])
        self.assertIsNone(self.shut.command_for("/other", "confirm=ja"))


class PresenceFailsafeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phone = load_phone_status()
        cls.now = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))
        cls.hold = timedelta(minutes=3)
        cls.failsafe = timedelta(minutes=15)

    def decide(self, **kwargs):
        defaults = dict(
            mac_ok=False,
            seen=None,
            now=self.now,
            blind=False,
            was_home=False,
            hold=self.hold,
            failsafe=self.failsafe,
        )
        defaults.update(kwargs)
        return self.phone.decide_presence(**defaults)

    def test_windows_match_config(self):
        self.assertEqual(self.phone.HOLD, timedelta(minutes=3))
        self.assertEqual(self.phone.FAILSAFE, timedelta(minutes=10))
        self.assertGreater(self.phone.FAILSAFE, self.phone.HOLD)

    def test_fresh_mac_is_home(self):
        self.assertEqual(self.decide(mac_ok=True), (True, "arp"))

    def test_short_hold_stays_home(self):
        seen = self.now - timedelta(minutes=2)
        self.assertEqual(self.decide(seen=seen, was_home=True), (True, "hold"))

    def test_failsafe_stays_home_after_hold(self):
        seen = self.now - timedelta(minutes=10)
        self.assertEqual(self.decide(seen=seen, was_home=True), (True, "failsafe"))

    def test_old_sighting_is_away(self):
        seen = self.now - timedelta(minutes=16)
        self.assertEqual(self.decide(seen=seen, was_home=True), (False, "weg"))

    def test_never_seen_is_away(self):
        self.assertEqual(self.decide(), (False, "weg"))

    def test_blind_iface_keeps_home(self):
        seen = self.now - timedelta(hours=2)
        self.assertEqual(self.decide(seen=seen, blind=True, was_home=True), (True, "blind"))

    def test_blind_iface_does_not_invent_home(self):
        self.assertEqual(self.decide(blind=True, was_home=False), (False, "weg"))

    def test_confirmed_arp_is_stored(self):
        self.phone.last_match.clear()
        self.phone.last_home.clear()
        row = {"ip": "192.168.1.101", "mac_ok": True}
        basis = self.phone.present(row, self.now, blind=False)
        self.assertEqual(basis, "arp")
        self.assertTrue(row["here"])
        self.assertEqual(self.phone.last_match["192.168.1.101"], self.now)

    def test_seen_file_survives_reload(self):
        seen_path = Path(self.phone.SEEN)
        if seen_path.exists():
            seen_path.unlink()
        self.phone.last_match.clear()
        self.phone.last_home.clear()
        self.phone.last_match["192.168.1.101"] = self.now
        self.phone.last_home["192.168.1.101"] = True
        self.phone.save_seen()
        self.phone.last_match.clear()
        self.phone.last_home.clear()
        self.phone.load_seen()
        self.assertEqual(self.phone.last_match["192.168.1.101"], self.now)
        self.assertTrue(self.phone.last_home["192.168.1.101"])
        raw = json.loads(seen_path.read_text(encoding="utf-8"))
        self.assertIn("192.168.1.101", raw["seen"])
        seen_path.unlink()


class WlanMeshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phone = load_phone_status()

    def test_connected_wlan_link_counts(self):
        topo = {
            "nodes": [
                {
                    "device_mac_address": "00:08:22:84:13:FD",
                    "node_interfaces": [
                        {"mac_address": "00:08:22:84:13:FD", "node_links": [{"state": "CONNECTED", "type": "WLAN"}]}
                    ],
                },
                {
                    "device_mac_address": "3C:19:5E:99:49:9C",
                    "node_interfaces": [{"mac_address": "3C:19:5E:99:49:9C", "node_links": []}],
                },
            ]
        }
        found = self.phone.connected_wlan_macs(topo)
        self.assertIn("00:08:22:84:13:fd", found)
        self.assertNotIn("3c:19:5e:99:49:9c", found)

    def test_fritz_hit_turns_arp_on_without_a_reply(self):
        row = {
            "ip": "192.168.2.99",
            "expect": "00:08:22:84:13:fd",
            "mac": None,
            "mac_ok": False,
            "ping_ok": False,
        }
        self.phone.apply_wlan([row], {"00:08:22:84:13:fd"})
        self.assertTrue(row["mac_ok"])
        self.assertEqual(row["mac"], "00:08:22:84:13:fd")
        self.assertTrue(row["wlan"])
        self.assertFalse(row["ping_ok"])
        self.assertEqual(row["via"], "wlan")

    def test_mac_call_is_a_short_salvo(self):
        self.assertGreaterEqual(self.phone.SALVO_SHOTS, 4)
        self.assertGreaterEqual(self.phone.SALVO_GAP_S, 1)
        self.assertLessEqual(self.phone.SALVO_GAP_S, 3)
        self.assertGreaterEqual(self.phone.SALVO_TAIL_S, 3)
        self.assertEqual(self.phone.SALVO_RETRY_PAUSE_S, 3)
        self.assertLess(self.phone.SALVO_RETRY_SHOTS, self.phone.SALVO_SHOTS)

    def test_known_mac_reply_is_the_whole_arp_result(self):
        original = self.phone.unicast_arp

        def unicast(ip, mac):
            self.assertEqual((ip, mac), ("192.168.2.99", "00:08:22:84:13:fd"))
            return mac

        self.phone.unicast_arp = unicast
        try:
            found = self.phone.arp("192.168.2.99", "00:08:22:84:13:fd")
        finally:
            self.phone.unicast_arp = original
        self.assertEqual(found, "00:08:22:84:13:fd")

    def test_a_miss_on_the_known_mac_stays_a_miss(self):
        original = self.phone.unicast_arp
        self.phone.unicast_arp = lambda ip, mac: None
        try:
            found = self.phone.arp("192.168.2.99", "00:08:22:84:13:fd")
        finally:
            self.phone.unicast_arp = original
        self.assertIsNone(found)

    def test_a_different_mac_does_not_count(self):
        original = self.phone.unicast_arp
        self.phone.unicast_arp = lambda ip, mac: "aa:bb:cc:dd:ee:ff"
        try:
            found = self.phone.arp("192.168.2.99", "00:08:22:84:13:fd")
        finally:
            self.phone.unicast_arp = original
        self.assertIsNone(found)

    def test_failed_fritz_query_does_not_invent_arp(self):
        row = {"ip": "192.168.2.99", "expect": "00:08:22:84:13:fd", "mac": None, "mac_ok": False}
        self.phone.apply_wlan([row], None)
        self.assertFalse(row["mac_ok"])
        self.assertFalse(row["wlan"])


if __name__ == "__main__":
    unittest.main()
