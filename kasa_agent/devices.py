"""Talking to Kasa devices on the local network, read-only, with python-kasa.

A device is asked with the same discovery packet the Kasa app sends (UDP 9999 for older devices, 20002/20004
for newer ones), straight to its address, since broadcasts don't cross into another VLAN. An answer means it's
online. Then its status is read: older devices answer without a login; newer ones (KLAP) need the TP-Link
login, and without it give only their model and MAC.

Nothing here can switch a device. The raw discovery answer can hold the device's location, so it's never kept
or logged.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from kasa import AuthenticationError, Credentials, Discover, Module

log = logging.getLogger(__name__)

PROBE_TIMEOUT = 5  # seconds for a discovery answer, and for each status read
SCAN_PARALLEL = 128  # addresses asked at once during a scan


@dataclass
class Reading:
    mac: str  # AA:BB:CC:DD:EE:FF: what identifies a device, since DHCP can move it
    host: str
    model: str
    alias: str = ""  # the name set in the Kasa app; empty when it couldn't be read
    is_on: bool | None = None
    power_w: float | None = None  # devices with energy monitoring
    rssi: int | None = None
    needs_login: bool = False  # a newer device that wouldn't give its status without the TP-Link login
    login_rejected: bool = False  # ... and the login was given but refused
    unsupported: bool = False  # answers discovery, but python-kasa can't read it (e.g. TPAP encryption)


def norm_mac(mac: str) -> str:
    return mac.replace("-", ":").upper()


def _try(fn, default=None):
    """An attribute python-kasa can only give once the device's status is known."""
    try:
        return fn()
    except Exception:  # noqa: BLE001: KeyError, AttributeError, KasaException, ...
        return default


def _identity(raw: dict) -> tuple[str, str]:
    """(MAC, model) from a raw discovery answer; nothing else of it is kept."""
    answer = (raw or {}).get("discovery_response") or {}
    info = (answer.get("system") or {}).get("get_sysinfo") or answer.get("result") or {}
    mac = info.get("mac") or info.get("mic_mac") or ""
    model = str(info.get("model") or info.get("device_model") or "").split("(")[0]
    return (norm_mac(mac) if isinstance(mac, str) else ""), model


async def probe(host: str, credentials: Credentials | None, timeout: int = PROBE_TIMEOUT) -> Reading | None:
    """The device at host, or None if nothing Kasa answered there."""
    seen: dict = {}

    async def unsupported(_exc) -> None:  # answered, but in a way python-kasa can't read
        seen["unsupported"] = True

    try:
        dev = await Discover.discover_single(
            host, discovery_timeout=timeout, timeout=timeout, credentials=credentials,
            on_discovered_raw=lambda raw: seen.update(zip(("mac", "model"), _identity(raw))),
            on_unsupported=unsupported)
    except Exception as exc:  # noqa: BLE001: timed out, unreachable, unreadable answer
        log.debug("No Kasa device at %s: %s", host, type(exc).__name__)
        dev = None
    if dev is None:
        if seen.get("unsupported") and seen.get("mac"):
            return Reading(mac=seen["mac"], host=host, model=seen.get("model") or "Kasa device", unsupported=True)
        return None
    try:
        mac = _try(lambda: norm_mac(dev.mac), "")
        if not mac:
            return None
        reading = Reading(mac=mac, host=host, model=_try(lambda: dev.model, "") or "Kasa device")
        try:
            await asyncio.wait_for(dev.update(), timeout * 2)
        except AuthenticationError:
            reading.needs_login = True
            reading.login_rejected = credentials is not None
        except Exception as exc:  # noqa: BLE001: it answered discovery, so it's online; the status waits
            log.info("%s (%s) answered but its status couldn't be read: %s", host, reading.model, type(exc).__name__)
        reading.model = _try(lambda: dev.model, "") or reading.model
        reading.alias = (_try(lambda: dev.alias, "") or "").strip()
        if not reading.needs_login:
            reading.is_on = _try(lambda: bool(dev.is_on))
            reading.rssi = _try(lambda: dev.rssi)
            if Module.Energy in _try(lambda: dev.modules, {}):
                power = _try(lambda: dev.modules[Module.Energy].current_consumption)
                reading.power_w = None if power is None else round(float(power), 1)
        return reading
    finally:
        try:
            await dev.disconnect()
        except Exception:  # noqa: BLE001
            pass


class Network:
    """The synchronous face the agent uses: each call runs its own event loop."""

    def __init__(self, hosts: list[str], username: str = "", password: str = ""):
        self.hosts = hosts
        self.credentials = Credentials(username, password) if username and password else None

    async def _many(self, hosts: list[str]) -> list[Reading]:
        gate = asyncio.Semaphore(SCAN_PARALLEL)

        async def one(host: str) -> Reading | None:
            async with gate:
                return await probe(host, self.credentials)

        found = await asyncio.gather(*(one(h) for h in hosts))
        return [r for r in found if r is not None]

    def probe(self, hosts: list[str]) -> list[Reading]:
        """The devices that answered at these addresses."""
        return asyncio.run(self._many(list(dict.fromkeys(hosts)))) if hosts else []

    def scan(self) -> list[Reading]:
        """Every device on the configured networks."""
        return self.probe(self.hosts)
