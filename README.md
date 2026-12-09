# kasa-agent

Watches TP-Link [Kasa](https://www.kasasmart.com) smart plugs, switches and dimmers on your network and sends a
notification when one goes offline, and again when it's back:

> 🔌 Offline: Porch Lights
> HS200, last answered 2:05 PM (6 min ago) at 192.168.20.31

> ✅ Back online: Porch Lights
> Offline for about 42 min

- **Read-only:** it only asks devices how they are. There's no code in it that can switch anything.
- **Local:** it talks to the devices on your network with [python-kasa](https://github.com/python-kasa/python-kasa),
  not through TP-Link's cloud.
- **Not noisy:** a device must be silent for `OFFLINE_MINUTES` (5) before it's reported, and each outage is
  reported once. When most devices go silent together, that's one message about reaching them (the network,
  a firewall, a power cut), not one per device.
- **Follows devices around:** devices are known by MAC address. When one stops answering, the agent scans the
  network in case DHCP gave it a new address.
- **Firmware updates:** once a day it asks each device whether TP-Link offers newer firmware, and says so once
  per new version, grouped by model. It never installs anything: that's for the Kasa app. Once you've installed
  one, it says so within a minute, with the version change and release notes.
- **Agent bus (optional):** `kasa_devices` for an MCP client such as an assistant: every device, online or not,
  on or off, and power use for devices that measure it.

Notifications go to any [Apprise](https://github.com/caronc/apprise) URL or a Discord webhook.

## How it finds the devices

Set `KASA_SUBNETS` to the network the devices are on (for example `192.168.20.0/24`). The agent asks every
address there with the same discovery packet the Kasa app uses, sent straight to each address rather than as
a broadcast, so it works when the devices are on another VLAN than the agent. The whole network is scanned at
start, every `SCAN_MINUTES` (60), and when a device goes quiet (at most every 10 minutes). In between, each
known device is asked directly every `CHECK_SECONDS` (60).

The first scan sends one message listing every device found, so you can see what's watched. Devices found
later get a "New Kasa device" message. A device offline for `FORGET_DAYS` (14) stops being watched, with a
message; it's watched again if it comes back.

### Firewall

The agent's host must be able to reach the devices (UDP 9999, 20002 and 20004; TCP 9999 and 80), **and the
replies must get back**. With an IoT network that's blocked from reaching the LAN, make sure that block only
applies to new connections, or replies to the agent are dropped too and every device looks offline. On
UniFi's zone-based firewall that means setting the block policy's connection state to *New* and *Invalid*
only.

### The TP-Link login (required)

Set `KASA_USERNAME` and `KASA_PASSWORD` to your TP-Link ID: the email and password you sign in to the Kasa app
with. Both are required, and both are case-sensitive. The agent doesn't sign in to TP-Link's cloud with them:
newer devices check the login themselves before they answer on the local network.

- **Older devices** (most HS, KP, EP and KS models) give their name, status and firmware to anyone on the network.
- **Newer devices and firmware** (KLAP) only answer to the Kasa app's login. With a wrong login they're still
  watched for going offline, named by model and the end of their MAC, and you get a "TP-Link rejected the Kasa
  login" message.
- **The newest devices** (TPAP encryption, such as some KS205 dimmers) can't be read at all unless
  *Third-Party Compatibility* is turned on for them in the Kasa app. They're still watched for going offline.

A message says once which devices can't be read. Devices with the same name (three "Ceiling Light"s) get their
model and MAC end added, so you can tell them apart.

## Firmware updates

Every `FIRMWARE_HOURS` (24), starting right after the first scan, each device that's online and readable is asked
whether newer firmware is available. The device asks TP-Link's cloud itself, so this works only for devices that
are connected to it (set up in the Kasa app, with internet access). One message lists every device with an update
not mentioned before:

> ⬆️ Firmware updates for 8 Kasa devices
> **HS200: 1.0.11 → 1.1.2**
> *Released 2026-08-26. Enhanced device security and stability*
> • Porch Lights
> • Walkway Lights

When a device's installed version goes up (you installed it from the Kasa app), a message follows within a
minute, at the next check:

> ✅ Firmware updated: Porch Lights
> **HS200: 1.0.11 → 1.1.2**
> *Released 2026-08-26. Enhanced device security and stability*
> Installed from the Kasa app. 7 Kasa devices still have an update waiting.

The release notes are the ones TP-Link gave with the offer; a version installed before the agent saw an offer for
it says there are none. A device that reboots for longer than `OFFLINE_MINUTES` while updating gets this message
instead of "Back online".

A device is mentioned again only for a still newer version. Devices the login doesn't open or that can't be read
(see above) are checked once that's sorted out. `kasa_devices` shows each device's firmware and any update.

## Deployment

Every push to `main` runs the tests. The deploy job then sends the build context and a rendered
`agent.env` to the Docker host, where the root-owned `agent-deploy` builds the image and replaces the
container, and rolls back if the new one doesn't stay up. Saved state is in the `kasa-agent-data` volume.

To see what it finds without sending anything:

```bash
pip install -r requirements.txt
KASA_SUBNETS=192.168.20.0/24 NOTIFY_URLS=json://localhost KASA_USERNAME=you@example.com KASA_PASSWORD='...' \
  python -m kasa_agent check
```

To run it locally, copy `.env.example` to `.env`, fill it in, add `STATE_DIR=./data`, then
`set -a; . ./.env; set +a; python -m kasa_agent`. `touch ./data/run-now` checks at once.

### Self-hosted runners and public repositories

GitHub advises against attaching self-hosted runners to public repositories, because a pull request
from a fork could run code on your hardware. This workflow runs tests on GitHub-hosted runners and
never runs the deploy job for pull requests, but to be safe deploy from a **private** copy, or require
approval for fork pull request workflows.

## Secrets and variables

This repository contains **no secrets**. Set these under **Settings → Secrets and variables → Actions**.

### Secrets

| Name | Required | Expected value |
|---|---|---|
| `NOTIFY_URLS` | **yes** | Apprise URLs or Discord webhook URLs, comma separated. |
| `KASA_USERNAME` | **yes** | Your TP-Link ID: the email you sign in to the Kasa app with. See [The TP-Link login](#the-tp-link-login-required). |
| `KASA_PASSWORD` | **yes** | That account's password. |
| `AGENT_BUS_TOKEN` | no | A long random token (`openssl rand -base64 32`). Turns on the agent bus. |
| `APPROVAL_NOTIFY_URLS` | no | Where the bus sends approval codes. The agent has no actions yet, so it's unused. |
| `ALERT_TOKEN` | no | Token for the alert relay in `ALERT_RELAY_URL`. |

### Variables

| Name | Required | Expected value |
|---|---|---|
| `AGENT_HOST` | **yes** | Address of the Docker host. |
| `KASA_SUBNETS` | **yes** | The devices' network(s), comma separated: private IPv4, 4096 addresses at most in all. |
| `KASA_HOSTS` | no | Extra device addresses outside `KASA_SUBNETS`. |
| `PRIORITY` | no | `high` (default) or `low`. Picks the deploying runner and sets the container label `homelab.priority`. |
| `CHECK_SECONDS` | no | How often each known device is asked (default 60, 30 to 900). |
| `OFFLINE_MINUTES` | no | Silence before a device is reported offline (default 5, 2 to 1440). |
| `SCAN_MINUTES` | no | How often the whole network is scanned (default 60, 10 to 1440). |
| `FORGET_DAYS` | no | Offline this long and it stops being watched (default 14). |
| `FIRMWARE_HOURS` | no | How often devices are asked about firmware updates (default 24, 0 turns it off, up to 720). |
| `TIMEZONE` | no | Times in messages (default `America/New_York`). |
| `BUS_HOST_PORT` | no | Host port for the agent bus. Empty publishes nothing. |
| `AGENT_BUS_PORT` | no | The bus port inside the container (default 8765). |
| `ALERT_RELAY_URL` | no | An alert relay that posts Discord alerts on the agent's behalf, tried in order if several are listed. If none takes an alert, the agent posts it itself. |

## Agent bus

With `AGENT_BUS_TOKEN` set, `http://<host>:<BUS_HOST_PORT>/mcp` serves these tools, all read-only:

| Tool | Returns |
|---|---|
| `kasa_devices` | Every device: name, model, IP, MAC, online or how long silent, on/off, watts where measured, firmware and any update |
| `agent_status` | Revision, uptime and open problems (offline devices included) |
| `agent_run_check` | Checks every device now |

## Troubleshooting

- **"No Kasa devices found" or "Can't reach the Kasa devices":** run `python -m kasa_agent check` in the
  container (`docker exec kasa-agent python -m kasa_agent check`). If nothing answers, see [Firewall](#firewall).
- **"TP-Link rejected the Kasa login":** check `KASA_USERNAME` and `KASA_PASSWORD`; both are case-sensitive.
- **A device shows by model and MAC instead of its name:** the TP-Link login was rejected, or it needs Third-Party
  Compatibility, as above.
