"""What the agent does with what the devices say: who's offline, who's back, who's new.

Every CHECK_SECONDS each known device is asked at its last address. One that doesn't answer gets a scan of the
whole network (at most every RESCAN_SECONDS), since DHCP may have moved it; devices are known by MAC. Silent for
OFFLINE_MINUTES: one alert, and one more when it's back. When most devices go silent together it's one alert
about reaching them, not one per device. Read-only: nothing here switches anything.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime

from .bus import BusTool, Runtime, schema
from .config import Config
from .devices import Firmware, Reading, version_key
from .findings import Finding
from .notice import ICONS, Message, Outbox, Section
from .state import State

log = logging.getLogger("kasa_agent")

TICK = 5
LOOP_WITHIN = 600  # a scan of a large network takes about a minute
RESCAN_SECONDS = 600  # a silent device triggers a scan at most this often
AUTHOR = "Kasa agent"
AVATAR = ICONS.format("tp-link")
UNREACHABLE = "Can't reach the Kasa devices"
NONE_FOUND = "No Kasa devices found"
LOGIN_REJECTED = "TP-Link rejected the Kasa login"
MASS_MIN = 3  # this many silent at once, and at least half of them all: it's the network, not the devices


def short(version: str) -> str:
    """'1.1.2 Build 241220 Rel.165559' -> '1.1.2'."""
    return (version or "?").split(" ")[0]


def summary(notes: str, limit: int = 160) -> str:
    """Release notes in one line: without the boilerplate heading and list numbers."""
    lines = [re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", ln).strip() for ln in (notes or "").splitlines()]
    text = "; ".join(ln.rstrip(".;") for ln in lines if ln and not ln.lower().startswith("modifications and bug fixes"))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def span(seconds: float) -> str:
    minutes = max(0, round(seconds / 60))
    d, rest = divmod(minutes, 1440)
    h, m = divmod(rest, 60)
    if d:
        return f"{d} d {h} h" if h else f"{d} d"
    return f"{h} h {m} min" if h else f"{m} min"


class Agent:
    def __init__(self, cfg: Config, state: State, outbox: Outbox, net, runtime: Runtime | None = None,
                 started: float | None = None):
        self.cfg, self.state, self.outbox, self.net = cfg, state, outbox, net
        self.runtime = runtime or Runtime("kasa")
        self.started = time.time() if started is None else started  # silence is counted from here at most
        self.lock = threading.RLock()  # the loop and the bus share the state

    @property
    def devices(self) -> dict:
        return self.state["devices"]

    @property
    def run_state(self) -> dict:
        return self.state["run"]

    # --- Telling people. Messages are saved first, so a Discord outage can't lose one. ---

    def say(self, title: str, level: str, sections: list[Section]) -> None:
        self.state["pending"].setdefault("messages", []).append(
            {"title": title, "level": level,
             "sections": [{"heading": s.heading, "lines": s.lines, "note": s.note, "bullets": s.bullets} for s in sections]})
        self.state.save()

    def flush(self) -> None:
        queue = self.state["pending"].get("messages", [])
        while queue:
            m = queue[0]
            if not self.outbox.send(Message(m["title"], m["level"], [Section(**s) for s in m["sections"]], AUTHOR)):
                return
            queue.pop(0)
            self.state.save()

    def problem(self, key: str, title: str, lines: list[str]) -> None:
        """Said once, while the problem stays the same."""
        known = self.state["problems"]
        if known.get(key) != title:
            known[key] = title
            self.say(f"❌ {title}", "error", [Section("", lines, bullets=False)])

    def clear(self, key: str) -> None:
        title = self.state["problems"].pop(key, None)
        if title:
            self.say(f"✅ Resolved: {title}", "ok", [])

    def record(self) -> None:
        findings = [Finding(k, v, "error") for k, v in self.state["problems"].items()]
        findings += [Finding(f"offline:{mac}", f"{self.name(mac)} is offline", "warning")
                     for mac, d in self.devices.items() if d.get("alerted")]
        self.runtime.record(findings, None)

    # --- Words ---

    def name(self, mac: str) -> str:
        """The Kasa app name; with model and MAC end when another device has the same name, or there's no name."""
        d = self.devices[mac]
        alias, tag = (d.get("alias") or "").strip(), f"{d.get('model') or 'Kasa'} …{mac[-5:]}"
        if not alias:
            return tag
        same = sum(1 for o in self.devices.values() if (o.get("alias") or "").strip().lower() == alias.lower())
        return f"{alias} ({tag})" if same > 1 else alias

    def clock(self, ts: float, now: float) -> str:
        dt, today = datetime.fromtimestamp(ts, self.cfg.tz), datetime.fromtimestamp(now, self.cfg.tz).date()
        hm = f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"
        return hm if dt.date() == today else f"{dt:%b} {dt.day}, {hm}"

    # --- Checking ---

    def due(self, now: float) -> bool:
        return now - float(self.run_state.get("checked") or 0) >= self.cfg.check_seconds

    def check(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        run = self.run_state
        run["checked"] = now
        scan_due = not self.devices or now - float(run.get("scanned") or 0) >= self.cfg.scan_minutes * 60
        if scan_due:
            found = self.net.scan()
        else:
            found = self.net.probe([d["host"] for d in self.devices.values()])
            seen = {r.mac for r in found}
            if any(mac not in seen for mac in self.devices) and now - float(run.get("scanned") or 0) >= RESCAN_SECONDS:
                found = list({r.mac: r for r in found + self.net.scan()}.values())
                scan_due = True
        with self.lock:
            if scan_due:
                run["scanned"] = now
            self.apply(found, now)
            self.record()
            self.state.save()
        self.flush()

    def apply(self, found: list[Reading], now: float) -> None:
        run, devices = self.run_state, self.devices
        by_mac = {r.mac: r for r in found}
        if not devices and not by_mac:
            self.problem("none", NONE_FOUND, [
                f"Nothing answered on the {len(self.net.hosts)} addresses in KASA_SUBNETS and KASA_HOSTS.",
                "Check the subnet, and that the firewall lets this host reach that network and the replies back."])
            return
        self.clear("none")
        first = not run.get("baseline")
        new, back, installed = [], [], []
        for mac, r in by_mac.items():
            d = devices.get(mac)
            if d is None:
                d = devices[mac] = {"first_seen": now}
                if not first:
                    new.append(mac)
            silent = now - float(d.get("last_seen") or now)
            d.update(host=r.host, model=r.model, last_seen=now, is_on=r.is_on, power_w=r.power_w, rssi=r.rssi,
                     needs_login=r.needs_login, unsupported=r.unsupported)
            if r.alias:
                d["alias"] = r.alias
            if r.firmware and (change := self.saw_firmware(mac, r.firmware)):
                installed.append(change)
            d.pop("missing_since", None)
            if d.pop("alerted", False):
                back.append((mac, silent))
        if first:
            run["baseline"] = now
            self.say_watching(now)
        if new:
            self.say_new(new)
        if installed:
            self.say_installed(installed)
            done = {item[0] for item in installed}
            back = [(mac, silent) for mac, silent in back if mac not in done]  # the update explains the reboot
        if back:
            self.say_back(back)
        self.offline(now, [mac for mac in devices if mac not in by_mac])
        self.login_notes(found)

    def offline(self, now: float, missing: list[str]) -> None:
        devices, limit = self.devices, self.cfg.offline_minutes * 60
        for mac in missing:
            devices[mac].setdefault("missing_since", now)
        # Silence counts from the agent's own start at most, so a restart after downtime doesn't alert at once.
        overdue = [mac for mac in missing if now - max(float(devices[mac].get("last_seen") or 0), self.started) >= limit]
        if len(overdue) >= MASS_MIN and len(overdue) * 2 >= len(devices):
            self.problem("unreachable", UNREACHABLE, [
                f"{len(overdue)} of {len(devices)} haven't answered for {self.cfg.offline_minutes} minutes or more.",
                "That's usually the way there rather than the devices: the IoT network or Wi-Fi is down, a firewall "
                "rule changed, or the power went out.",
                "Devices aren't reported one by one until most of them answer again."])
            return
        self.clear("unreachable")
        forget = [mac for mac in overdue if now - float(devices[mac].get("last_seen") or now) >= self.cfg.forget_days * 86400]
        if forget:
            self.say("🗑️ Stopped watching " + (self.name(forget[0]) if len(forget) == 1 else f"{len(forget)} Kasa devices"),
                     "info", [Section("", [f"**{self.name(mac)}**: offline since "
                                           f"{self.clock(devices[mac]['last_seen'], now)}" for mac in forget],
                                      note=f"Offline for {self.cfg.forget_days} days. They're watched again "
                                           "if they come back.")])
            for mac in forget:
                del devices[mac]
        fresh = [mac for mac in overdue if mac in devices and not devices[mac].get("alerted")]
        if not fresh:
            return
        for mac in fresh:
            devices[mac]["alerted"] = True

        def last(mac: str) -> str:
            d = devices[mac]
            return f"last answered {self.clock(d['last_seen'], now)} ({span(now - d['last_seen'])} ago) at {d['host']}"

        if len(fresh) == 1:
            mac = fresh[0]
            self.say(f"🔌 Offline: {self.name(mac)}", "warning",
                     [Section("", [f"{devices[mac].get('model')}, {last(mac)}"], bullets=False)])
        else:
            self.say(f"🔌 {len(fresh)} Kasa devices offline", "warning",
                     [Section("", [f"**{self.name(mac)}**: {last(mac)}" for mac in fresh])])

    def say_back(self, back: list[tuple[str, float]]) -> None:
        if len(back) == 1:
            mac, silent = back[0]
            self.say(f"✅ Back online: {self.name(mac)}", "ok",
                     [Section("", [f"Offline for about {span(silent)}"], bullets=False)])
        else:
            self.say(f"✅ {len(back)} Kasa devices back online", "ok",
                     [Section("", [f"**{self.name(mac)}** after about {span(silent)}" for mac, silent in back])])

    def say_new(self, new: list[str]) -> None:
        lines = [f"**{self.name(mac)}**: {self.devices[mac].get('model')} at {self.devices[mac]['host']}" for mac in new]
        title = f"➕ New Kasa device: {self.name(new[0])}" if len(new) == 1 else f"➕ {len(new)} new Kasa devices"
        self.say(title, "info", [Section("", lines)])

    def say_watching(self, now: float) -> None:
        macs = sorted(self.devices, key=lambda m: self.name(m).lower())
        lines = [f"{self.name(mac)}" for mac in macs]
        self.say(f"👀 Watching {len(macs)} Kasa devices", "info", [Section("", lines, note=(
            f"You'll hear when one stops answering for {self.cfg.offline_minutes} minutes, and when it's back."))])

    def login_notes(self, found: list[Reading]) -> None:
        run = self.run_state
        locked = [r for r in found if r.needs_login]
        if locked and not self.cfg.username and not run.get("login_hint"):
            run["login_hint"] = True
            self.say(f"🔑 {len(locked)} Kasa devices need your TP-Link login for their names", "info", [Section("", [
                f"{self.name(r.mac)} at {r.host}" for r in locked],
                note="Newer devices only give their name and on/off state to the Kasa app's login. Set the secrets "
                     "KASA_USERNAME and KASA_PASSWORD to see them. They're watched for going offline meanwhile.")])
        if any(r.login_rejected for r in found):
            self.problem("login", LOGIN_REJECTED, [
                "Newer devices refused KASA_USERNAME and KASA_PASSWORD, so their names and state aren't read. Both "
                "are case-sensitive and are the Kasa app's login. They're still watched for going offline."])
        elif found:
            self.clear("login")
        noted = set(run.get("unsupported_noted") or [])
        odd = [r for r in found if r.unsupported and r.mac not in noted]
        if odd:
            run["unsupported_noted"] = sorted(noted | {r.mac for r in odd})
            self.say(f"🔒 {len(odd)} Kasa device{'s' if len(odd) > 1 else ''} can't be read", "info", [Section("", [
                f"{self.name(r.mac)} at {r.host}" for r in odd],
                note="These use TP-Link's newest encryption. Turning on Third-Party Compatibility for them in the Kasa "
                     "app lets this agent read their names and state. They're watched for going offline meanwhile.")])

    # --- Firmware ---

    def firmware_due(self, now: float) -> bool:
        hours = self.cfg.firmware_hours
        return bool(hours) and bool(self.run_state.get("baseline")) and \
            now - float(self.run_state.get("firmware_checked") or 0) >= hours * 3600

    def check_firmware(self, now: float | None = None) -> None:
        """Ask every readable online device whether TP-Link offers newer firmware; say so once per new version."""
        now = time.time() if now is None else now
        self.run_state["firmware_checked"] = now
        hosts = [d["host"] for d in self.devices.values()
                 if "missing_since" not in d and not d.get("needs_login") and not d.get("unsupported")]
        found = self.net.firmware(hosts)
        with self.lock:
            self.apply_firmware(found)
            self.state.save()
        self.flush()

    def saw_firmware(self, mac: str, version: str) -> tuple | None:
        """Record a device's installed firmware; (mac, old, new, offer) when it went up since last seen. The offer
        it settles (the version TP-Link offered, or an older one) is cleared."""
        d = self.devices[mac]
        old = d.get("firmware")
        d["firmware"] = version
        if not old or version_key(version) <= version_key(old):
            return None
        offer = d.get("update")
        if offer and version_key(version) >= version_key(offer["version"]):
            d.pop("update", None)
            d.pop("update_said", None)
        return mac, old, version, offer

    def say_installed(self, items: list[tuple]) -> None:
        groups: dict[tuple, list[tuple]] = {}
        for item in sorted(items, key=lambda i: self.name(i[0]).lower()):
            mac, old, new, _offer = item
            groups.setdefault((self.devices[mac].get("model"), short(old), short(new)), []).append(item)
        sections = []
        for (model, old, new), members in sorted(groups.items(), key=lambda g: str(g[0][0])):
            offer = next((o for _m, _old, v, o in members if o and version_key(o["version"]) == version_key(v)), None)
            if offer:
                note = ". ".join(p for p in (f"Released {offer['released']}" if offer.get("released") else "",
                                             offer.get("notes")) if p)
            else:
                note = "No release notes: TP-Link hadn't offered this version to the agent before it was installed"
            sections.append(Section(f"{model}: {old} → {new}", [self.name(m) for m, *_ in members], note=note))
        waiting = sum(1 for d in self.devices.values() if d.get("update"))
        sections.append(Section("", ["Installed from the Kasa app."
                                     + (f" {waiting} Kasa device{'s' if waiting != 1 else ''} still "
                                        f"{'have' if waiting != 1 else 'has'} an update waiting." if waiting else
                                        " Every device that was offered an update has it now.")], bullets=False))
        title = (f"✅ Firmware updated: {self.name(items[0][0])}" if len(items) == 1
                 else f"✅ Firmware updated on {len(items)} Kasa devices")
        self.say(title, "ok", sections)

    def apply_firmware(self, found: list[Firmware]) -> None:
        fresh, installed = [], []
        for f in found:
            d = self.devices.get(f.mac)
            if d is None:
                continue
            if f.current and (change := self.saw_firmware(f.mac, f.current)):
                installed.append(change)
            if f.update is None:
                d.pop("update", None)
                d.pop("update_said", None)
                continue
            d["update"] = {"version": f.update.version, "released": f.update.released, "notes": summary(f.update.notes)}
            if d.get("update_said") != f.update.version:
                d["update_said"] = f.update.version
                fresh.append(f.mac)
        if installed:
            self.say_installed(installed)
        if fresh:
            self.say_updates(fresh)

    def say_updates(self, macs: list[str]) -> None:
        groups: dict[tuple, list[str]] = {}
        for mac in sorted(macs, key=lambda m: self.name(m).lower()):
            d = self.devices[mac]
            groups.setdefault((d.get("model"), short(d.get("firmware", "")), d["update"]["version"]), []).append(mac)
        sections = []
        for (model, current, new), members in sorted(groups.items(), key=lambda g: str(g[0][0])):
            u = self.devices[members[0]]["update"]
            note = ". ".join(p for p in (f"Released {u['released']}" if u.get("released") else "", u.get("notes")) if p)
            sections.append(Section(f"{model}: {current} → {short(new)}", [self.name(m) for m in members], note=note))
        sections.append(Section("", ["Install them from the Kasa app, in each device's settings. This agent doesn't "
                                     "install anything, but says so here once each one is installed."], bullets=False))
        title = (f"⬆️ Firmware update for {self.name(macs[0])}" if len(macs) == 1
                 else f"⬆️ Firmware updates for {len(macs)} Kasa devices")
        self.say(title, "info", sections)

    # --- Running ---

    def asked_to_run(self) -> bool:
        """`touch run-now` in the state folder, or the bus's agent_run_check: check now."""
        if self.runtime.wake.is_set():
            self.runtime.wake.clear()
            return True
        try:
            os.unlink(self.cfg.run_now_path)
            return True
        except OSError:
            return False

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.flush()
        if self.asked_to_run() or self.due(now):
            self.check(now)
        if self.firmware_due(now):
            self.check_firmware(now)

    def run(self) -> None:
        from . import health
        while True:
            health.beat("loop", LOOP_WITHIN)
            try:
                self.tick()
            except Exception:  # keep the daemon alive; the next tick may succeed
                log.exception("Tick failed")
            self.runtime.wake.wait(TICK)

    # --- Bus tools ---

    def device_list(self) -> dict:
        now = time.time()
        with self.lock:
            out = []
            for mac in sorted(self.devices, key=lambda m: self.name(m).lower()):
                d = self.devices[mac]
                online = "missing_since" not in d
                item = {"name": self.name(mac), "alias": d.get("alias") or None, "model": d.get("model"),
                        "mac": mac, "ip": d.get("host"), "online": online,
                        "last_seen": datetime.fromtimestamp(d["last_seen"], self.cfg.tz).isoformat(timespec="minutes")}
                if online:
                    item.update(on=d.get("is_on"), power_w=d.get("power_w"), wifi_rssi=d.get("rssi"))
                else:
                    item.update(silent_minutes=round((now - d["last_seen"]) / 60), offline_reported=bool(d.get("alerted")))
                if d.get("firmware"):
                    item["firmware"] = short(d["firmware"])
                if d.get("update"):
                    item["firmware_update"] = {"version": short(d["update"]["version"]),
                                               "released": d["update"].get("released") or None,
                                               "notes": d["update"].get("notes") or None}
                if d.get("needs_login"):
                    item["note"] = "needs the TP-Link login (KASA_USERNAME/KASA_PASSWORD) for its name and state"
                elif d.get("unsupported"):
                    item["note"] = "needs Third-Party Compatibility on in the Kasa app for its name and state"
                out.append(item)
            return {"devices": out, "online": sum(1 for i in out if i["online"]), "total": len(out),
                    "problems": list(self.state["problems"].values())}

    def tools(self) -> list[BusTool]:
        # The agent never changes anything, so even a check is read-only.
        return self.runtime.common_tools(check_is_destructive=False) + [
            BusTool("kasa_devices", "Kasa smart plugs, switches and dimmers (TP-Link): each device's name, model, "
                    "IP, whether it's online, on/off, power in watts where the device measures it, installed firmware and "
                    "any newer one TP-Link offers (checked daily), and for offline ones how long they've been silent. From the agent's last check (every minute); agent_run_check "
                    "checks now. Read-only.", schema(), self.device_list),
        ]
