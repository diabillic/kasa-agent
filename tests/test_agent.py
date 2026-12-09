import os
import tempfile
import unittest
from unittest import mock

from kasa_agent import agent as agent_mod
from kasa_agent.agent import Agent, span
from kasa_agent.config import Config, scan_hosts
from kasa_agent.devices import Reading, _identity, norm_mac
from kasa_agent.state import State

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


class Helpers(unittest.TestCase):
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
        env = {"KASA_SUBNETS": "192.168.20.0/24", "NOTIFY_URLS": "json://x"}
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertEqual((len(cfg.hosts), cfg.check_seconds, cfg.offline_minutes, cfg.username), (254, 60, 5, ""))
        for missing in ("KASA_SUBNETS", "NOTIFY_URLS"):
            with mock.patch.dict(os.environ, {k: v for k, v in env.items() if k != missing}, clear=True):
                with self.assertRaises(SystemExit):
                    Config.from_env()
        with mock.patch.dict(os.environ, {**env, "KASA_USERNAME": "me"}, clear=True):
            with self.assertRaises(SystemExit):
                Config.from_env()


if __name__ == "__main__":
    unittest.main()
