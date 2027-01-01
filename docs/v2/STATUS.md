# State of every service

Made from [catalog/services.json](../../catalog/services.json) by `scripts/catalog.py write`. Change the list, not this page.
What is `ready`, `lab` or `planned` does not work at home yet.

<!-- BEGIN CATALOG -->
As of 2026-12-26.

| State | Means |
|---|---|
| 🟢 live | runs at home |
| 🟡 leaving | runs at home until its successor has taken over |
| 🔵 ready | built and tried, not switched on at home |
| 🧪 lab | works on a trial machine only |
| ⚪ planned | decided or proposed, not built |
| ⚫ off | switched off at home, data kept |

## Nero

| Service | State | For | Takes over from | Stack | Note |
|---|---|---|---|---|---|
| NeroNet | 🟢 live | Private network and its console | Headscale and Tailscale |  | Under development, no outside audit |
| NeroID | 🟢 live | People, keys and who may open what | Authentik |  | Server and pages run. No program signs in through it yet |
| NeroFS | 🟢 live | File server, shared folder, old versions |  |  | Files on the phone through its SMB bridge |
| Sign-in to NeroFS and NeroNet through NeroID | 🔵 ready | One key for the consoles |  |  | Each keeps its own owner and works without NeroID |
| Door before programs without a sign-in | 🔵 ready | NeroID asks before the proxy lets anybody through | Authentik forward sign-in |  | Uptime Kuma goes first |
| File space for one person | 🔵 ready | Ask in NeroNet, get a space in NeroFS |  |  |  |
| Requests from outside | 🧪 lab | Somebody without an account asks, an owner answers |  |  |  |
| Own page with services | 🧪 lab | What I may open, and a button to ask for more | User part of the master dashboard |  | In NeroID |
| Notices on Telegram | 🔵 ready | One bot tells the owner, outgoing only | Mail from the alert relay |  | Waits for the owner to link the bot |
| Several machines | ⚪ planned | Going on when one machine is off |  |  | Only when there are more servers |

## Core

| Service | State | For | Takes over from | Stack | Note |
|---|---|---|---|---|---|
| Master dashboard | 🟢 live | Control room of the owner: machines, backups, restarts |  |  | The one at home differs in small things |
| AdGuard Home | 🟢 live | Names and filter |  | [core-network](../../stacks/core-network) | Own sign-in stays, as the way in when NeroID is off |
| Nginx Proxy Manager | 🟢 live | HTTPS and names |  | [core-network](../../stacks/core-network) | Own sign-in stays. The stack npm is the same program alone |
| Headscale and Headplane | 🟡 leaving | Private network of version 1 |  | [core-network](../../stacks/core-network) | Off when every device is in NeroNet |
| Authentik | 🟡 leaving | Sign-in of version 1 |  | [identity](../../stacks/identity) | Off when every program has moved, and the owner says so |
| Smallstep CA | 🟢 live | Certificates of .internal names |  | [internal-ca](../../stacks/internal-ca) |  |
| Trust portal | 🟢 live | Makes a new device trust them |  | [trust-portal](../../stacks/trust-portal) |  |
| CrowdSec | 🟢 live | Watches who knocks at the proxy |  | [security](../../stacks/security) |  |
| Proxmox Backup Server | ⚫ off | Copies of whole machines |  |  | Decision of the owner open |

## Apps

| Service | State | For | Takes over from | Stack | Note |
|---|---|---|---|---|---|
| Immich | 🟢 live | Photos |  | [immich](../../stacks/immich) | 4.0.0. Emergency restore: stack immich-restore |
| Vaultwarden | 🟢 live | Passwords |  | [vaultwarden](../../stacks/vaultwarden) | Keeps its master password |
| Obsidian sync | 🟢 live | Notes |  | [obsidian](../../stacks/obsidian) | Keeps its own password |
| Paperless | 🟢 live | Papers |  | [paperless](../../stacks/paperless) |  |
| Jellyfin | 🟢 live | Films and music |  | [jellyfin](../../stacks/jellyfin) | Next major version changes the database without a way back |
| Forgejo | 🟢 live | Git |  | [forgejo](../../stacks/forgejo) | Upgrade needs a plan of its own |
| Syncthing | 🟢 live | Folders between devices |  | [syncthing](../../stacks/syncthing) |  |
| SearXNG | 🟢 live | Search |  | [searxng](../../stacks/searxng) | Momo needs it |
| Nextcloud | ⚫ off | Files and calendar |  | [nextcloud](../../stacks/nextcloud) | Decision of the owner open |
| Home Assistant | ⚫ off | Things in the house |  |  | Decision of the owner open |
| FreshRSS | ⚫ off | News |  | [freshrss](../../stacks/freshrss) |  |
| Karakeep | ⚫ off | Bookmarks |  | [karakeep](../../stacks/karakeep) |  |
| RustDesk | ⚫ off | Screens from afar |  | [rustdesk](../../stacks/rustdesk) |  |

## Assistant

| Service | State | For | Takes over from | Stack | Note |
|---|---|---|---|---|---|
| Momo | 🟢 live | Assistant on Telegram and momo.internal | Hermes | [hermes-memory](../../stacks/hermes-memory) | The old Hermes stays on: the dashboard chat uses it |
| Ollama | 🟢 live | Models at home |  | [ai-ollama](../../stacks/ai-ollama) |  |
| OmniRoute | 🟢 live | Way to models outside |  | [omniroute](../../stacks/omniroute) |  |

## Monitoring

| Service | State | For | Takes over from | Stack | Note |
|---|---|---|---|---|---|
| Uptime Kuma | 🟢 live | Is it up |  | [observability](../../stacks/observability), part `watch` | Optional here |
| Beszel | 🟢 live | Load, temperature, traffic |  | [observability](../../stacks/observability), part `history` | Optional here |
| Dozzle | 🟢 live | Logs |  | [observability](../../stacks/observability), part `logs` | Optional here |
| Homepage | ⚫ off | Page of links |  | [observability](../../stacks/observability), part `launchpad` | The dashboard does the same |
| ntfy | 🟢 live | Notices from programs |  | [ops-extensions](../../stacks/ops-extensions), part `notices` | Optional here |
| Scrutiny | 🟢 live | Health of the disks |  | [ops-extensions](../../stacks/ops-extensions), part `disks` | Optional here |
| NetAlertX | 🟢 live | Devices in the home network |  | [ops-extensions](../../stacks/ops-extensions), part `devices` | Optional here |
| Wazuh | ⚪ planned | Security events |  | [wazuh](../../stacks/wazuh) | Never installed; heavy for one machine |
<!-- END CATALOG -->
