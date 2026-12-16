import os
import tempfile
import unittest
from unittest import mock

from kasa_watch import agent as agent_mod
from kasa_watch.agent import Agent, short, span, summary
from kasa_watch.config import Config, scan_hosts
from kasa_watch.devices import Firmware, Reading, Update, _identity, newest, norm_mac, version_key
from kasa_watch.state import State

T0 = 1_800_000_000.0
MIN = 60


def dev(n: int, alias: str = "", host: str = "", **kw) -> Reading:
    return Reading(mac=f"AA:BB:CC:DD:EE:{n:02X}", host=host or f"192.168.20.{n}", model=kw.pop("model", "HS200"),
                   alias=alias if alias is not None else "", **kw)


class FakeNet:
    def __init__(self, readings):
        self.hosts = ["192.168.20.1", "192.168.20.2"]
        self.set(readings)
        self.scans = 0
        self.probes = 0
        self.fw = {}  # mac -> Firmware
        self.fw_asked = []

    def firmware(self, hosts):
        self.fw_asked.append(sorted(hosts))
        return [f for f in self.fw.values() if f.host in hosts]

    def set(self, readings):
        self.readings = {r.mac: r for r in readings}

    def scan(self):
        self.scans += 1
        return list(self.readings.values())

    def probe(self, hosts):
        self.probes += 1
        return [r for r in self.readings.values() if r.host in hosts]


class FakeOutbox:
    def __init__(self):
        self.sent = []
        self.ok = True

    def send(self, msg):
        if self.ok:
            self.sent.append(msg)
        return self.ok

    def titles(self):
        return [m.title for m in self.sent]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(hosts=["192.168.20.1"], notify_urls=["json://x"], state_dir=self.tmp.name)
        self.outbox = FakeOutbox()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, readings, started=T0 - 3600):
        self.net = FakeNet(readings)
        self.agent = Agent(self.cfg, State(self.cfg.state_path), self.outbox, self.net, started=started)
        return self.agent


class Watching(Base):
    def test_first_scan_lists_the_devices_once(self):
        a = self.make([dev(1, "Porch"), dev(2, "Lamp", model="KP115", power_w=8.3)])
        a.check(T0)
        self.assertEqual(self.outbox.titles(), ["👀 Watching 2 Kasa devices"])
        self.assertEqual(self.net.scans, 1)
        a.check(T0 + MIN)
        self.assertEqual(len(self.outbox.sent), 1)
        self.assertEqual(self.net.probes, 1)  # known devices are asked directly, not scanned for

    def test_nothing_found_is_a_problem_until_something_is(self):
        a = self.make([])
        a.check(T0)
        self.assertEqual(self.outbox.titles(), ["❌ No Kasa devices found"])
        a.check(T0 + MIN)
        self.assertEqual(len(self.outbox.sent), 1)
        self.net.set([dev(1, "Porch")])
        a.check(T0 + 2 * MIN)
        self.assertEqual(self.outbox.titles()[1:], ["✅ Resolved: No Kasa devices found", "👀 Watching 1 Kasa devices"])

    def test_state_survives_a_restart(self):
        a = self.make([dev(1, "Porch")])
        a.check(T0)
        b = Agent(self.cfg, State(self.cfg.state_path), self.outbox, self.net, started=T0)
        b.check(T0 + MIN)
        self.assertEqual(len(self.outbox.sent), 1)  # no second "watching"


class Offline(Base):
    def setUp(self):
        super().setUp()
        self.a = self.make([dev(1, "Porch"), dev(2, "Lamp"), dev(3, "Hall"), dev(4, "Den")])
        self.a.check(T0)
        self.outbox.sent.clear()

    def drop(self, *ns):
        self.net.set([r for r in self.net.readings.values() if int(r.mac[-2:], 16) not in ns])

    def test_said_once_after_offline_minutes_and_once_when_back(self):
        porch = self.net.readings["AA:BB:CC:DD:EE:01"]
        self.drop(1)
        self.a.check(T0 + 3 * MIN)
        self.assertEqual(self.outbox.titles(), [])
        self.a.check(T0 + 5 * MIN)
        self.assertEqual(self.outbox.titles(), ["🔌 Offline: Porch"])
        self.assertIn("HS200, last answered", self.outbox.sent[0].markdown())
        self.a.check(T0 + 30 * MIN)
        self.assertEqual(len(self.outbox.sent), 1)
        self.net.set(list(self.net.readings.values()) + [porch])
        self.a.check(T0 + 42 * MIN)
        self.assertEqual(self.outbox.titles()[1], "✅ Back online: Porch")
        self.assertIn("about 42 min", self.outbox.sent[1].markdown())

    def test_a_short_blip_says_nothing(self):
        porch = self.net.readings["AA:BB:CC:DD:EE:01"]
        self.drop(1)
        self.a.check(T0 + 2 * MIN)
        self.net.set(list(self.net.readings.values()) + [porch])
        self.a.check(T0 + 3 * MIN)
        self.assertEqual(self.outbox.titles(), [])
        self.assertNotIn("missing_since", self.a.devices["AA:BB:CC:DD:EE:01"])

    def test_a_moved_device_is_found_by_a_scan_not_reported(self):
        moved = dev(1, "Porch", host="192.168.20.99")
        self.drop(1)
        self.net.set(list(self.net.readings.values()) + [moved])
        self.net.probe = lambda hosts: [r for r in self.net.readings.values() if r.host in hosts and r.host != "192.168.20.99"]
        self.a.check(T0 + 11 * MIN)  # past RESCAN_SECONDS since the first scan
        self.assertEqual(self.a.devices["AA:BB:CC:DD:EE:01"]["host"], "192.168.20.99")
        self.assertEqual(self.outbox.titles(), [])

    def test_rescans_are_rate_limited(self):
        self.drop(1)
        self.a.check(T0 + 11 * MIN)
        scans = self.net.scans
        self.a.check(T0 + 12 * MIN)
        self.assertEqual(self.net.scans, scans)
        self.a.check(T0 + 22 * MIN)
        self.assertEqual(self.net.scans, scans + 1)

    def test_several_at_once_share_one_message(self):
        self.drop(1, 2)
        self.a.check(T0 + 6 * MIN)
        self.assertEqual(self.outbox.titles(), ["🔌 2 Kasa devices offline"])

    def test_most_going_silent_is_one_network_alert(self):
        self.drop(1, 2, 3)
        self.a.check(T0 + 6 * MIN)
        self.assertEqual(self.outbox.titles(), ["❌ Can't reach the Kasa devices"])
        self.a.check(T0 + 7 * MIN)
        self.assertEqual(len(self.outbox.sent), 1)
        self.net.set([dev(1, "Porch"), dev(2, "Lamp"), dev(3, "Hall"), dev(4, "Den")])
        self.a.check(T0 + 20 * MIN)
        self.assertEqual(self.outbox.titles()[1:], ["✅ Resolved: Can't reach the Kasa devices"])

    def test_a_restart_waits_offline_minutes_before_alerting(self):
        self.drop(1)
        b = Agent(self.cfg, State(self.cfg.state_path), self.outbox, self.net, started=T0 + 60 * MIN)
        b.check(T0 + 61 * MIN)
        self.assertEqual(self.outbox.titles(), [])
        b.check(T0 + 66 * MIN)
        self.assertEqual(self.outbox.titles(), ["🔌 Offline: Porch"])

    def test_forgotten_after_forget_days(self):
        self.drop(1)
        self.a.check(T0 + 6 * MIN)
        self.a.check(T0 + 14 * 86400 + MIN)
        self.assertEqual(self.outbox.titles()[-1], "🗑️ Stopped watching Porch")
        self.assertNotIn("AA:BB:CC:DD:EE:01", self.a.devices)

    def test_findings_show_offline_devices(self):
        self.drop(1)
        self.a.check(T0 + 6 * MIN)
        self.assertEqual([f["key"] for f in self.a.runtime.findings], ["offline:AA:BB:CC:DD:EE:01"])

    def test_undelivered_messages_wait_for_the_next_tick(self):
        self.outbox.ok = False
        self.drop(1)
        self.a.check(T0 + 6 * MIN)
        self.assertEqual(len(self.a.state["pending"]["messages"]), 1)
        self.outbox.ok = True
        self.a.tick(T0 + 6 * MIN + 1)
        self.assertEqual(self.outbox.titles(), ["🔌 Offline: Porch"])
        self.assertEqual(self.a.state["pending"]["messages"], [])


class NewAndNames(Base):
    def test_new_device_after_the_first_scan(self):
        a = self.make([dev(1, "Porch")])
        a.check(T0)
        self.net.set([dev(1, "Porch"), dev(2, "Lamp", model="KP115")])
        a.check(T0 + 61 * MIN)  # the hourly scan
        self.assertEqual(self.outbox.titles()[-1], "➕ New Kasa device: Lamp")

    def test_same_names_get_model_and_mac_end(self):
        a = self.make([dev(1, "Ceiling Light"), dev(2, "Ceiling Light", model="KS230"), dev(3, "", model="EP10")])
        a.check(T0)
        self.assertEqual(a.name("AA:BB:CC:DD:EE:01"), "Ceiling Light (HS200 …EE:01)")
        self.assertEqual(a.name("AA:BB:CC:DD:EE:02"), "Ceiling Light (KS230 …EE:02)")
        self.assertEqual(a.name("AA:BB:CC:DD:EE:03"), "EP10 …EE:03")

    def test_a_name_read_once_is_kept_when_a_later_read_has_none(self):
        a = self.make([dev(1, "Porch")])
        a.check(T0)
        self.net.set([dev(1, "")])
        a.check(T0 + MIN)
        self.assertEqual(a.name("AA:BB:CC:DD:EE:01"), "Porch")


class Logins(Base):
    def test_login_hint_once_without_a_login(self):
        a = self.make([dev(1, "Porch"), dev(2, "", model="EP10", needs_login=True)])
        a.check(T0)
        a.check(T0 + MIN)
        self.assertEqual([t for t in self.outbox.titles() if t.startswith("🔑")],
                         ["🔑 1 Kasa devices need your TP-Link login for their names"])

    def test_a_rejected_login_is_a_problem_until_accepted(self):
        self.cfg.username, self.cfg.password = "me@example.com", "pw"
        a = self.make([dev(2, "", model="EP10", needs_login=True, login_rejected=True)])
        a.check(T0)
        self.assertIn("❌ TP-Link rejected the Kasa login", self.outbox.titles())
        self.assertFalse(any(t.startswith("🔑") for t in self.outbox.titles()))
        self.net.set([dev(2, "Kettle", model="EP10")])
        a.check(T0 + MIN)
        self.assertEqual(self.outbox.titles()[-1], "✅ Resolved: TP-Link rejected the Kasa login")

    def test_unreadable_devices_are_noted_once(self):
        a = self.make([dev(1, "Porch"), dev(5, "", model="KS205", unsupported=True)])
        a.check(T0)
        a.check(T0 + MIN)
        self.assertEqual([t for t in self.outbox.titles() if t.startswith("🔒")], ["🔒 1 Kasa device can't be read"])


class Bus(Base):
    def test_device_list(self):
        a = self.make([dev(1, "Porch", is_on=True, rssi=-40), dev(2, "Lamp", model="KP115", power_w=8.3, is_on=True),
                       dev(3, "", model="EP10", needs_login=True)])
        a.check(T0)
        with mock.patch.object(agent_mod.time, "time", return_value=T0 + MIN):
            out = a.device_list()
        self.assertEqual((out["online"], out["total"]), (3, 3))
        lamp = next(d for d in out["devices"] if d["alias"] == "Lamp")
        self.assertEqual((lamp["on"], lamp["power_w"], lamp["model"]), (True, 8.3, "KP115"))
        self.assertIn("TP-Link login", next(d for d in out["devices"] if d["model"] == "EP10")["note"])
        self.assertIn("kasa_devices", [t.name for t in a.tools()])

    def test_run_now_file_checks_immediately(self):
        a = self.make([dev(1, "Porch")])
        a.check(T0)
        open(self.cfg.run_now_path, "w").close()
        a.tick(T0 + 1)
        self.assertEqual(self.net.probes, 1)
        self.assertFalse(os.path.exists(self.cfg.run_now_path))


OLD = "1.0.11 Build 230908 Rel.160526"
NEW = Update("1.1.2 Build 241220 Rel.165559", "2026-08-26", "Modifications and Bug Fixes:\nEnhanced device security and stability.")


class FirmwareUpdates(Base):
    def setUp(self):
        super().setUp()
        self.a = self.make([dev(1, "Porch"), dev(2, "Walkway"), dev(3, "Lamp", model="KP115"),
                            dev(4, "", model="EP10", needs_login=True)])
        self.a.check(T0)
        self.outbox.sent.clear()

    def fw(self, n, update, current=OLD):
        r = self.net.readings[f"AA:BB:CC:DD:EE:{n:02X}"]
        self.net.fw[r.mac] = Firmware(r.mac, r.host, current, update)

    def test_updates_are_said_once_grouped_by_model_and_version(self):
        self.fw(1, NEW)
        self.fw(2, NEW)
        self.fw(3, Update("1.1.1 Build 250908 Rel.112945", "2026-02-28", "1. Improved time sync.\n2. Stability."),
                "1.0.21 Build 231129 Rel.171238")
        self.a.check_firmware(T0 + MIN)
        self.assertEqual(self.net.fw_asked, [["192.168.20.1", "192.168.20.2", "192.168.20.3"]])  # not the locked EP10
        self.assertEqual(self.outbox.titles(), ["⬆️ Firmware updates for 3 Kasa devices"])
        text = self.outbox.sent[0].markdown()
        self.assertIn("**HS200: 1.0.11 → 1.1.2**", text)
        self.assertIn("*Released 2026-08-26. Enhanced device security and stability*", text)
        self.assertIn("• Porch\n• Walkway", text)
        self.assertIn("**KP115: 1.0.21 → 1.1.1**", text)
        self.assertIn("Improved time sync; Stability", text)
        self.a.check_firmware(T0 + 25 * 3600)
        self.assertEqual(len(self.outbox.sent), 1)

    def test_a_newer_version_is_said_again_and_an_installed_one_clears(self):
        self.fw(1, NEW)
        self.a.check_firmware(T0 + MIN)
        self.assertEqual(self.outbox.titles(), ["⬆️ Firmware update for Porch"])
        self.fw(1, None, current=NEW.version)
        self.a.check_firmware(T0 + 2 * MIN)
        self.assertNotIn("update", self.a.devices["AA:BB:CC:DD:EE:01"])
        self.assertEqual(self.outbox.titles()[1], "✅ Firmware updated: Porch")  # seen by the daily check too
        self.fw(1, Update("1.1.3 Build 250101 Rel.1"), current=NEW.version)
        self.a.check_firmware(T0 + 3 * MIN)
        self.assertEqual(len(self.outbox.sent), 3)
        self.assertIn("1.1.2 → 1.1.3", self.outbox.sent[2].markdown())

    def installed_on(self, n, version, now):
        r = self.net.readings[f"AA:BB:CC:DD:EE:{n:02X}"]
        r.firmware = version
        self.a.check(now)

    def test_an_install_is_seen_within_a_check_with_its_release_notes(self):
        for n in (1, 2):
            self.net.readings[f"AA:BB:CC:DD:EE:{n:02X}"].firmware = OLD
        self.a.check(T0 + MIN)  # first sighting of the installed version: nothing to say
        self.fw(1, NEW)
        self.fw(2, NEW)
        self.a.check_firmware(T0 + MIN)
        self.outbox.sent.clear()
        self.installed_on(1, NEW.version, T0 + 2 * MIN)
        self.assertEqual(self.outbox.titles(), ["✅ Firmware updated: Porch"])
        text = self.outbox.sent[0].markdown()
        self.assertIn("**HS200: 1.0.11 → 1.1.2**", text)
        self.assertIn("*Released 2026-08-26. Enhanced device security and stability*", text)
        self.assertIn("Installed from the Kasa app. 1 Kasa device still has an update waiting.", text)
        self.assertNotIn("update", self.a.devices["AA:BB:CC:DD:EE:01"])
        self.installed_on(1, NEW.version, T0 + 3 * MIN)
        self.assertEqual(len(self.outbox.sent), 1)
        self.installed_on(2, NEW.version, T0 + 4 * MIN)
        self.assertIn("Every device that was offered an update has it now.", self.outbox.sent[1].markdown())

    def test_an_unoffered_version_says_there_are_no_notes(self):
        self.net.readings["AA:BB:CC:DD:EE:03"].firmware = "1.0.21 Build 231129 Rel.171238"
        self.a.check(T0 + MIN)
        self.installed_on(3, "1.1.1 Build 250908 Rel.112945", T0 + 2 * MIN)
        self.assertEqual(self.outbox.titles(), ["✅ Firmware updated: Lamp"])
        self.assertIn("**KP115: 1.0.21 → 1.1.1**", self.outbox.sent[0].markdown())
        self.assertIn("No release notes", self.outbox.sent[0].markdown())

    def test_the_update_replaces_back_online_after_a_long_reboot(self):
        porch = self.net.readings["AA:BB:CC:DD:EE:01"]
        porch.firmware = OLD
        self.a.check(T0 + MIN)
        del self.net.readings[porch.mac]
        self.a.check(T0 + 7 * MIN)
        self.assertEqual(self.outbox.titles(), ["🔌 Offline: Porch"])
        porch.firmware = NEW.version
        self.net.readings[porch.mac] = porch
        self.a.check(T0 + 9 * MIN)
        self.assertEqual(self.outbox.titles()[1:], ["✅ Firmware updated: Porch"])

    def test_a_downgrade_or_same_version_says_nothing(self):
        self.net.readings["AA:BB:CC:DD:EE:01"].firmware = NEW.version
        self.a.check(T0 + MIN)
        self.installed_on(1, OLD, T0 + 2 * MIN)
        self.installed_on(1, OLD, T0 + 3 * MIN)
        self.assertEqual(self.outbox.titles(), [])

    def test_checked_every_firmware_hours_after_the_first_scan(self):
        self.a.tick(T0 + 1)
        self.assertEqual(len(self.net.fw_asked), 1)
        self.a.tick(T0 + 2 * 3600)
        self.assertEqual(len(self.net.fw_asked), 1)
        self.a.tick(T0 + 25 * 3600)
        self.assertEqual(len(self.net.fw_asked), 2)
        self.cfg.firmware_hours = 0
        self.a.tick(T0 + 60 * 3600)
        self.assertEqual(len(self.net.fw_asked), 2)

    def test_offline_devices_are_not_asked(self):
        self.net.set([r for r in self.net.readings.values() if not r.mac.endswith("01")])
        self.a.check(T0 + MIN)
        self.a.check_firmware(T0 + MIN)
        self.assertNotIn("192.168.20.1", self.net.fw_asked[-1])

    def test_bus_shows_firmware(self):
        self.fw(1, NEW)
        self.a.check_firmware(T0 + MIN)
        with mock.patch.object(agent_mod.time, "time", return_value=T0 + MIN):
            porch = next(d for d in self.a.device_list()["devices"] if d["alias"] == "Porch")
        self.assertEqual((porch["firmware"], porch["firmware_update"]["version"]), ("1.0.11", "1.1.2"))


class Helpers(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(version_key(OLD), (1, 0, 11, 230908, 160526))
        self.assertEqual(short(NEW.version), "1.1.2")
        offers = [{"fwVer": "1.1.0 Build 1 Rel.1"}, {"fwVer": NEW.version, "fwReleaseDate": "2026-08-26"}, {"x": 1}]
        self.assertEqual(newest(offers, OLD).version, NEW.version)
        self.assertIsNone(newest(offers, NEW.version))
        self.assertIsNone(newest([], OLD))

    def test_summary(self):
        self.assertEqual(summary("Modifications and Bug Fixes:\n1. A fix.\n2. Another."), "A fix; Another")
        self.assertTrue(summary("x" * 300).endswith("…"))

    def test_span(self):
        self.assertEqual(span(42 * 60), "42 min")
        self.assertEqual(span(125 * 60), "2 h 5 min")
        self.assertEqual(span(3 * 86400 + 2 * 3600), "3 d 2 h")

    def test_identity_from_raw_discovery_keeps_only_mac_and_model(self):
        legacy = {"discovery_response": {"system": {"get_sysinfo": {
            "model": "HS200(US)", "mac": "28:ee:52:45:f1:4e", "latitude_i": 1, "alias": "x"}}}}
        klap = {"discovery_response": {"result": {"device_model": "EP10(US)", "mac": "58-D8-12-85-DA-49"}}}
        self.assertEqual(_identity(legacy), ("28:EE:52:45:F1:4E", "HS200"))
        self.assertEqual(_identity(klap), ("58:D8:12:85:DA:49", "EP10"))
        self.assertEqual(_identity({}), ("", ""))
        self.assertEqual(norm_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")


class Settings(unittest.TestCase):
    def test_scan_hosts(self):
        self.assertEqual(len(scan_hosts(["192.168.20.0/23"], [])), 510)
        self.assertEqual(scan_hosts(["192.168.20.4/31"], ["192.168.20.4", "10.0.0.9"]),
                         ["192.168.20.4", "192.168.20.5", "10.0.0.9"])
        for bad in (["8.8.8.0/24"], ["10.0.0.0/8"], ["nope"]):
            with self.assertRaises(SystemExit):
                scan_hosts(bad, [])
        with self.assertRaises(SystemExit):
            scan_hosts([], ["1.1.1.1"])

    def test_from_env(self):
        env = {"KASA_SUBNETS": "192.168.20.0/24", "NOTIFY_URLS": "json://x", "KASA_USERNAME": "me@example.com",
               "KASA_PASSWORD": "pw"}
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertEqual((len(cfg.hosts), cfg.check_seconds, cfg.offline_minutes, cfg.username),
                         (254, 60, 5, "me@example.com"))
        for missing in ("KASA_SUBNETS", "NOTIFY_URLS", "KASA_USERNAME", "KASA_PASSWORD"):
            with mock.patch.dict(os.environ, {k: v for k, v in env.items() if k != missing}, clear=True):
                with self.assertRaises(SystemExit):
                    Config.from_env()


if __name__ == "__main__":
    unittest.main()


def test_notice_agent_name_env_override(monkeypatch):
    import importlib
    import kasa_watch.notice as n
    monkeypatch.setenv("AGENT_NAME", "kasa")
    assert importlib.reload(n).AGENT_NAME == "kasa"
    monkeypatch.delenv("AGENT_NAME")
    assert importlib.reload(n).AGENT_NAME == "kasa-watch"


def test_notice_sensi_icon_uses_renamed_repo():
    import kasa_watch.notice as n
    assert n.SERVICES["sensi"] == "https://cdn.jsdelivr.net/gh/diabillic/sensi@main/assets/sensi.png"
