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
import re
from dataclasses import dataclass

from kasa import AuthenticationError, Credentials, Discover, Module

log = logging.getLogger(__name__)

PROBE_TIMEOUT = 5  # seconds for a discovery answer, and for each status read
SCAN_PARALLEL = 128  # addresses asked at once during a scan
FIRMWARE_PARALLEL = 8  # firmware lookups at once: each device asks TP-Link's cloud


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
    firmware: str = ""  # installed version, e.g. "1.0.11 Build 230908 Rel.160526"; empty when unknown


@dataclass
class Update:
    version: str  # e.g. "1.1.2 Build 241220 Rel.165559"
    released: str = ""  # YYYY-MM-DD, as TP-Link gives it
    notes: str = ""


@dataclass
class Firmware:
    mac: str
    host: str
    current: str  # the installed version, e.g. "1.0.11 Build 230908 Rel.160526"
    update: Update | None = None  # a newer version TP-Link offers for this device


def version_key(version: str) -> tuple[int, ...]:
    """'1.1.2 Build 241220 Rel.165559' -> (1, 1, 2, 241220, 165559), for comparing versions."""
    return tuple(int(n) for n in re.findall(r"\d+", version or ""))


def newest(offers: list, current: str) -> Update | None:
    """The newest version in a legacy device's firmware list, if it's newer than what's installed."""
    best = max((o for o in offers if isinstance(o, dict) and o.get("fwVer")), key=lambda o: version_key(o["fwVer"]),
               default=None)
    if best is None or version_key(best["fwVer"]) <= version_key(current):
        return None
    return Update(str(best["fwVer"]), str(best.get("fwReleaseDate") or ""), str(best.get("fwReleaseLog") or ""))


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
            reading.firmware = str(_try(lambda: dev.hw_info.get("sw_ver"), "") or "")
            if Module.Energy in _try(lambda: dev.modules, {}):
                power = _try(lambda: dev.modules[Module.Energy].current_consumption)
                reading.power_w = None if power is None else round(float(power), 1)
        return reading
    finally:
        try:
            await dev.disconnect()
        except Exception:  # noqa: BLE001
            pass


async def firmware(host: str, credentials: Credentials | None, timeout: int = PROBE_TIMEOUT) -> Firmware | None:
    """The device's installed firmware and any newer one TP-Link offers (the device asks TP-Link's cloud), or None
    if it couldn't be asked. Nothing is downloaded or installed."""
    try:
        dev = await Discover.discover_single(host, discovery_timeout=timeout, timeout=timeout, credentials=credentials)
    except Exception:  # noqa: BLE001
        return None
    if dev is None:
        return None
    try:
        await asyncio.wait_for(dev.update(), timeout * 2)
        mac, current = norm_mac(dev.mac), str(_try(lambda: dev.hw_info.get("sw_ver"), "") or "")
        if Module.Firmware in dev.modules:  # newer (smart) devices
            info = await asyncio.wait_for(dev.modules[Module.Firmware].check_latest_firmware(), timeout * 4)
            if info is None:
                return None
            update = None
            if info.update_available and info.version and version_key(info.version) > version_key(current):
                update = Update(info.version, str(info.release_date or ""), info.release_notes or "")
            return Firmware(mac, host, current, update)
        answer = await asyncio.wait_for(dev.protocol.query({"cnCloud": {"get_intl_fw_list": {}}}), timeout * 4)
        offers = ((answer.get("cnCloud") or {}).get("get_intl_fw_list") or {})
        if offers.get("err_code", 0) != 0:
            return None  # e.g. not connected to TP-Link's cloud
        return Firmware(mac, host, current, newest(offers.get("fw_list") or [], current))
    except Exception as exc:  # noqa: BLE001: needs a login, timed out, cloud unreachable
        log.info("Couldn't check the firmware of %s: %s", host, type(exc).__name__)
        return None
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

    async def _firmware(self, hosts: list[str]) -> list[Firmware]:
        gate = asyncio.Semaphore(FIRMWARE_PARALLEL)

        async def one(host: str) -> Firmware | None:
            async with gate:
                return await firmware(host, self.credentials)

        found = await asyncio.gather(*(one(h) for h in hosts))
        return [f for f in found if f is not None]

    def firmware(self, hosts: list[str]) -> list[Firmware]:
        """Installed and offered firmware of the devices at these addresses (those that could be asked)."""
        return asyncio.run(self._firmware(list(dict.fromkeys(hosts)))) if hosts else []
