"""Environment-driven configuration."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_SCAN_HOSTS = 4096  # a /20: plenty for a home IoT network, and a scan still takes well under a minute


def _int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}") from None
    if not lo <= value <= hi:
        raise SystemExit(f"{name} must be from {lo} to {hi}, got {value}")
    return value


def _list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def scan_hosts(subnets: list[str], hosts: list[str]) -> list[str]:
    """Every address to scan: the usable addresses of each subnet, then the extra hosts. SystemExit if any is
    malformed, not private, or there are too many."""
    out: list[str] = []
    for raw in subnets:
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise SystemExit(f"KASA_SUBNETS: {raw!r} isn't a subnet like 192.168.20.0/24") from None
        if net.version != 4 or not net.is_private:
            raise SystemExit(f"KASA_SUBNETS: {raw} must be a private IPv4 subnet")
        if net.num_addresses > MAX_SCAN_HOSTS:
            raise SystemExit(f"KASA_SUBNETS: {raw} is larger than {MAX_SCAN_HOSTS} addresses")
        out += [str(h) for h in (net.hosts() if net.num_addresses > 2 else net)]
    for raw in hosts:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise SystemExit(f"KASA_HOSTS: {raw!r} isn't an IP address") from None
        if ip.version != 4 or not ip.is_private:
            raise SystemExit(f"KASA_HOSTS: {raw} must be a private IPv4 address")
        out.append(str(ip))
    out = list(dict.fromkeys(out))
    if len(out) > MAX_SCAN_HOSTS:
        raise SystemExit(f"KASA_SUBNETS and KASA_HOSTS add up to more than {MAX_SCAN_HOSTS} addresses")
    return out


@dataclass
class Config:
    hosts: list[str]  # every address a scan tries (KASA_SUBNETS + KASA_HOSTS)
    notify_urls: list[str]

    # The TP-Link (Kasa app) login. Only newer devices need it, and only for their names and on/off state:
    # without it they're still watched, by model.
    username: str = ""
    password: str = ""

    check_seconds: int = 60  # how often every known device is asked
    offline_minutes: int = 5  # silent this long: say it's offline
    scan_minutes: int = 60  # how often the whole network is scanned for new and moved devices
    forget_days: int = 14  # offline this long: stop watching it
    firmware_hours: int = 24  # how often devices are asked about firmware updates; 0 = never
    timezone: str = "America/New_York"

    # Agent bus: MCP endpoint for the assistant
    bus_token: str = ""
    bus_port: int = 8765
    approval_mode: str = "code"
    approval_notify_urls: list[str] = field(default_factory=list)

    state_dir: str = "/var/lib/kasa-agent"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def state_path(self) -> str:
        return os.path.join(self.state_dir, "state.json")

    @property
    def run_now_path(self) -> str:
        return os.path.join(self.state_dir, "run-now")

    @classmethod
    def from_env(cls) -> "Config":
        subnets, extra = _list("KASA_SUBNETS"), _list("KASA_HOSTS")
        if not subnets and not extra:
            raise SystemExit("KASA_SUBNETS is required (the network the Kasa devices are on, e.g. 192.168.20.0/24)")
        notify = _list("NOTIFY_URLS")
        if not notify:
            raise SystemExit("NOTIFY_URLS is required")
        username = os.environ.get("KASA_USERNAME", "").strip()
        password = os.environ.get("KASA_PASSWORD", "")
        if bool(username) != bool(password):
            raise SystemExit("KASA_USERNAME and KASA_PASSWORD go together: set both or neither")
        zone = os.environ.get("TIMEZONE", "").strip() or "America/New_York"
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise SystemExit(f"TIMEZONE {zone!r} isn't a known time zone") from None
        return cls(
            hosts=scan_hosts(subnets, extra),
            notify_urls=notify,
            username=username,
            password=password,
            check_seconds=_int("CHECK_SECONDS", 60, 30, 900),
            offline_minutes=_int("OFFLINE_MINUTES", 5, 2, 1440),
            scan_minutes=_int("SCAN_MINUTES", 60, 10, 1440),
            forget_days=_int("FORGET_DAYS", 14, 1, 365),
            firmware_hours=_int("FIRMWARE_HOURS", 24, 0, 720),
            timezone=zone,
            bus_token=os.environ.get("AGENT_BUS_TOKEN", "").strip(),
            bus_port=_int("AGENT_BUS_PORT", 8765, 1, 65535),
            approval_mode=os.environ.get("APPROVAL_MODE", "").strip().lower() or "code",
            approval_notify_urls=_list("APPROVAL_NOTIFY_URLS"),
            state_dir=os.environ.get("STATE_DIR", "").strip() or "/var/lib/kasa-agent",
        )
