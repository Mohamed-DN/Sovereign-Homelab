# Live Build Log: 2026-06-21

**Previous:** [Live Proxmox Validation](LIVE_PROXMOX_VALIDATION.md)

**Next:** [Live Build Log: 2026-06-22](LIVE_BUILD_LOG_2026-06-22.md)

This file records the live changes made during the first production foundation build-out. It is intentionally factual: what changed, what was validated, what remains manual, and what must not be considered production-ready yet.

## Scope

Live targets:

| Target | Role |
|---|---|
| `192.0.2.5` | Proxmox Z840 host and Tailscale exit node |
| `192.0.2.11` | LXC 801 `core-network` |
| `192.0.2.12` | LXC 802 `platform-services` |
| `192.0.2.7` | VM 814 `pbs` |

No real passwords, API tokens, DuckDNS tokens, or `.env` secrets are stored in this repository. Bootstrap secrets created during the live work are stored only on the server under root-only files in `/root/sovereign-secrets`.

## Completed Live Work

### LXC 802 Platform Services

Created and validated LXC 802:

| Field | Value |
|---|---|
| Name | `platform-services` |
| IP | `192.0.2.12/24` |
| Gateway | `192.0.2.254` |
| DNS | `192.0.2.11` |
| CPU | 4 vCPU |
| RAM | 8 GB |
| Disk | 100 GB |
| Features | unprivileged LXC, nesting, keyctl |

Installed Docker and Docker Compose, uploaded the `identity` and `observability` stack templates, and started:

| Service | Port | Alias | Status |
|---|---:|---|---|
| Authentik | 9000 | `auth.internal` | containers healthy, initial setup pending |
| Homepage | 3002 | `dash.internal` | healthy |
| Uptime Kuma | 3001 | `status.internal` | healthy, monitors configured |
| Beszel Hub | 8090 | `monitor.internal` | reachable, agent pending |
| Dozzle | 8088 | `logs.internal` | reachable |

The `beszel-agent` service is under the `manual-agent` Compose profile because it requires a generated agent key from the Beszel UI.

### Internal NPM Aliases

Created internal aliases through NPM static proxy configs on LXC 801:

| Alias | Upstream | Validation |
|---|---|---|
| `adguard.internal` | `http://192.0.2.11:3000` | HTTP 200/302 |
| `npm.internal` | `http://192.0.2.11:81` | HTTP 200 |
| `headscale.internal` | `http://192.0.2.11:8081` | HTTP 200/302 |
| `proxmox.internal` | `https://192.0.2.5:8006` | HTTP 200 through NPM |
| `pbs.internal` | `https://192.0.2.7:8007` | HTTP 200 through NPM |
| `auth.internal` | `http://192.0.2.12:9000` | HTTP 200 on initial setup flow |
| `dash.internal` | `http://192.0.2.12:3002` | HTTP 200 |
| `status.internal` | `http://192.0.2.12:3001` | HTTP 200/302 |
| `monitor.internal` | `http://192.0.2.12:8090` | HTTP 200 |
| `logs.internal` | `http://192.0.2.12:8088` | HTTP 200 |

Current model: HTTP client-side aliases over LAN/VPN, with HTTPS upstreams where the upstream appliance requires HTTPS. Replace this with an internal CA later if browser-trusted private TLS is required.

### Uptime Kuma

Initialized Uptime Kuma with SQLite and created an admin bootstrap account. The credential is stored only on LXC 802 under `/root/sovereign-secrets`.

Configured these monitors; all were green at the end of the run:

| Monitor | Type | Target | Last observed result |
|---|---|---|---|
| Headscale public VPN | HTTP | public VPN endpoint | `200 OK` |
| AdGuard resolves dash.internal | DNS | `dash.internal` via `192.0.2.11:53` | `192.0.2.11` |
| AdGuard DNS TCP | TCP | `192.0.2.11:53` | up |
| AdGuard UI | HTTP | `http://adguard.internal` | `200 OK` |
| Nginx Proxy Manager UI | HTTP | `http://npm.internal` | `200 OK` |
| Headscale UI | HTTP | `http://headscale.internal/web` | `200 OK` |
| Proxmox VE | HTTP | `http://proxmox.internal` | `200 OK` |
| Proxmox Backup Server | HTTP | `http://pbs.internal` | `200 OK` |
| Authentik initial setup | HTTP | `http://auth.internal/if/flow/initial-setup/` | `200 OK` |
| Homepage | HTTP | `http://dash.internal` | `200 OK` |
| Uptime Kuma | HTTP | `http://status.internal` | `200 OK` |
| Beszel Hub | HTTP | `http://monitor.internal` | `200 OK` |
| Dozzle | HTTP | `http://logs.internal` | `200 OK` |
| PBS API TCP | TCP | `192.0.2.7:8007` | up |
| Headscale API TCP | TCP | `192.0.2.11:8080` | up |

### Proxmox Backup Server

Created VM 814 and installed Proxmox Backup Server from the no-subscription repository:

| Field | Value |
|---|---|
| VM ID | `814` |
| Name | `pbs` |
| IP | `192.0.2.7/24` |
| CPU | 4 vCPU |
| RAM | 8 GB |
| OS disk | 64 GB |
| Datastore disk | 500 GB |
| Datastore | `main-local` |
| Proxmox storage ID | `pbs-main` |

Configured a dedicated PBS user/token for PVE storage integration. Permissions include datastore backup, read, verify, and prune for the datastore so PVE retention jobs can complete.

Completed backup and restore validation:

1. Ran a backup of LXC 802 to `pbs-main`.
2. First run proved upload worked but failed pruning because the token lacked prune rights.
3. Added `DatastorePowerUser` and `DatastoreReader`.
4. Reran backup successfully.
5. Restored LXC 802 backup to temporary CT `901`.
6. Mounted CT `901`, verified stack files under `/opt/sovereign-homelab/stacks`, then destroyed the test CT without starting it.

Created scheduled job:

| Job ID | Guests | Schedule | Storage | Retention |
|---|---|---|---|---|
| `sovereign-core-nightly` | `801,802` | `03:00` daily | `pbs-main` | storage policy `keep-daily=7,keep-weekly=4,keep-monthly=6` |

PBS currently protects against bad changes and accidental deletion. Because the datastore is on the same physical Z840, it is not full disaster recovery. Add offsite restic or a second PBS before treating the lab as protected against host loss.

## VPN State

Validated server-side:

| Check | Result |
|---|---|
| Headscale config test | passed |
| Public Headscale endpoint | HTTP 200 |
| LXC 801 subnet route | `192.0.2.0/24` approved, available, serving |
| Proxmox exit node | `0.0.0.0/0` and `::/0` approved, available, serving |
| AdGuard `.internal` rewrite | `dash.internal` and `pbs.internal` resolve to `192.0.2.11` |
| Public VPN split rewrite | public VPN hostname resolves to `192.0.2.11` from LAN/VPN DNS |

Client-side 4G validation still must be repeated from the phone after future VPN changes:

```text
Wi-Fi off
connect to Headscale
ping 192.0.2.11
resolve dash.internal using 192.0.2.11
select Proxmox exit node
confirm public IP changes
confirm AdGuard logs still show DNS queries
```

## Remaining Manual Gates

| Gate | Why it remains |
|---|---|
| Authentik initial setup | Admin/MFA must be completed deliberately in the UI before it protects services |
| Beszel agent | The hub must generate the agent token before the agent can be enabled |
| Internal CA | Private aliases are currently HTTP over LAN/VPN; use Smallstep or another internal CA later for trusted private HTTPS |
| App deployment | Vaultwarden, Immich, Nextcloud, Paperless, and other apps are not production until their own backup/restore drills pass |
| Offsite backup | PBS is local to the Z840 and does not protect against host loss |

## Rollback Notes

- LXC 802 can be restored from PBS backup `ct/802/2026-06-21T18:18:54Z`.
- NPM database was backed up before adding internal aliases.
- NPM static proxy configs can be removed from the LXC 801 NPM proxy config directory if the aliases are later recreated through the NPM UI/API.
- The temporary restore CT `901` was destroyed after validation.
