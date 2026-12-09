"""Entry point: python -m kasa_agent [check]

Watches the Kasa devices on KASA_SUBNETS and says when one goes offline and when it's back (see agent.py).
`check` scans once and prints what it found, without sending or saving anything.
"""

from __future__ import annotations

import logging
import os
import sys

from . import health
from .agent import AVATAR, Agent
from .bus import Approvals, Runtime, serve_mcp
from .config import Config
from .devices import Network
from .notice import Outbox

log = logging.getLogger("kasa_agent")


def show(net: Network) -> None:
    """Changes nothing: every device a scan finds."""
    found = sorted(net.scan(), key=lambda r: tuple(int(p) for p in r.host.split(".")))
    print(f"{len(found)} Kasa devices on {len(net.hosts)} addresses")
    for r in found:
        state = "needs login" if r.needs_login else "can't be read" if r.unsupported else ("on" if r.is_on else "off")
        power = "" if r.power_w is None else f", {r.power_w} W"
        print(f"  {r.host:15} {r.mac}  {r.model:7} {r.alias or '-'} ({state}{power})")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    # python-kasa logs every unanswered or refused discovery packet; a scan sends hundreds.
    logging.getLogger("kasa").setLevel(logging.CRITICAL)
    cfg = Config.from_env()
    net = Network(cfg.hosts, cfg.username, cfg.password)
    if sys.argv[1:] == ["check"]:
        show(net)
        return
    from .state import State
    health.reset()
    runtime = Runtime("kasa", revision=_revision())
    agent = Agent(cfg, State(cfg.state_path), Outbox(cfg.notify_urls, avatar=AVATAR), net, runtime)
    if cfg.bus_token and cfg.bus_port:
        approvals = Approvals("kasa", cfg.approval_notify_urls, mode=cfg.approval_mode)
        serve_mcp("0.0.0.0", cfg.bus_port, cfg.bus_token, agent.tools(), "kasa-agent", approvals)
        health.endpoint("agent bus", f"http://127.0.0.1:{cfg.bus_port}/health")
    log.info("Starting: %d addresses, checked every %ds, offline after %d min, scan every %d min, login=%s, bus=%s",
             len(cfg.hosts), cfg.check_seconds, cfg.offline_minutes, cfg.scan_minutes, bool(cfg.username),
             bool(cfg.bus_token))
    agent.run()


def _revision() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "..", "REVISION"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return "dev"


if __name__ == "__main__":
    main()
