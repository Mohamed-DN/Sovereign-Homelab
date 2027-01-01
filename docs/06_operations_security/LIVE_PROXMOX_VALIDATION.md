# Live Proxmox Validation and Build-Out Audit

**Previous:** [Operations Manual](OPERATIONS_MANUAL.md)

**Next:** [Live Build Log: 2026-06-21](LIVE_BUILD_LOG_2026-06-21.md)

This runbook is the controlled live-audit path for the real Proxmox lab. Use it before changing the VPN, adding apps, importing real data, or expanding the stack.

The rule is simple: collect evidence first, change only what is necessary, validate from a real client, then update the repository if the documentation does not match reality.

## Safety Rules

- Do not write passwords, DuckDNS tokens, API keys, backup keys, or `.env` values into this repository.
- Do not paste secrets into scripts or commands that will be committed.
- Do not deploy new apps that store real data until backup and restore have been validated.
- Do not change router, DNS, NPM, Headscale, or route settings without recording the previous state.
- If direct SSH is unavailable, use command relay: run the commands manually on the host and paste sanitized output back into the working session.

## Target Values

| Item | Value |
|---|---|
| Proxmox host | `192.0.2.5` |
| Core LXC 801 | `192.0.2.11` |
| Public VPN hostname | `vpn.yourdomain.duckdns.org` |
| NPM public VPN upstream | `http://192.0.2.11:8080` |
| Private service namespace | `.internal` |

Use the real DuckDNS hostname during live validation, but keep repository examples generic unless the hostname is intentionally public documentation.

## Current Live Status

Last checked: 2026-06-24.

| Check | Status |
|---|---|
| Proxmox host access | SSH reachable from the audit workstation with a key |
| Core LXC | LXC 801 `core-network` running on `192.0.2.11` |
| Headscale config | `configtest` passes after adding the minimal policy file |
| Public VPN proxy | NPM forwards public VPN hostname to `http://192.0.2.11:8080` with WebSocket support |
| AdGuard rewrites | public VPN split rewrite and `*.internal -> 192.0.2.11` active |
| Subnet router | `core-network` serves `192.0.2.0/24` |
| Exit node | `proxmox-host` serves `0.0.0.0/0` and `::/0` |
| Platform services | LXC 802 `platform-services` deployed on `192.0.2.12` |
| App services | LXC 803 `apps-light` deployed on `192.0.2.13`; VM 811 `immich` deployed on `192.0.2.31`; VM 812 `nextcloud-aio` deployed on `192.0.2.32`; VM 813 `home-assistant-os` deployed on `192.0.2.33` |
| Operations extensions | LXC 804 `ops-extensions` deployed on `192.0.2.14` with NetAlertX, Scrutiny, and ntfy |
| Internal aliases | core, platform, LXC803 apps, Immich, Jellyfin, Open WebUI, Nextcloud, Home Assistant, NetAlertX, Scrutiny, and ntfy aliases exist in NPM |
| Uptime Kuma | 38 live monitors after adding the 2026-06-30 CA trust portal check; full audit confirms current heartbeat state |
| PBS/backup | VM 814 `pbs` deployed on `192.0.2.7`; datastore `main-local`; PVE storage `pbs-main`; scheduled backup covers `801,802,803,804,811,812,813`; LXC802, LXC803, LXC804, VM811, VM812, and VM813 restore drills completed; LXC803 and VM811 app-aware baseline drills completed |
| Live image tags | core live Compose pinned to Headscale `v0.28.0`, Headscale-UI `2026.03.17`, AdGuard Home `v0.107.77`, and NPM `2.15.1`; Scrutiny pinned to `v0.9.2-omnibus` |
| Storage model | `fastpool` initially appeared above 90% used because VM zvols were thick-reserved; sparse allocation is now enabled and thick zvol reservations were cleared, reducing reported usage to about 15% |
| Runtime DNS domain | Proxmox, LXC801, LXC802, LXC803, and LXC804 now use `search internal`; AdGuard answers as `core-network.internal` |
| Latest live audit | `scripts/sovereign-live-audit.ps1` passed on 2026-06-24 with VPN control-plane invariants, public NPM edge flags, infrastructure Tailscale DNS posture, IP forwarding, and PBS backup coverage gates |

Keep this table factual. Update it after every live audit instead of relying on memory.

Live caveats:

- Authentik is deployed and reachable at `https://auth.internal/if/user/`. The bare root path can redirect to a non-applicable setup flow after bootstrap; use `/if/user/` for dashboards and monitors.
- The user has confirmed that the physical phone-on-4G VPN path works. Repeat the full phone-side checklist after any future VPN, NPM, router, DNS, or Headscale policy change.
- Beszel Hub and a platform-services agent are enrolled. Beszel agent health is checked in Beszel because the live agent uses hub/WebSocket enrollment instead of a separate inbound TCP monitor.
- Since 2026-06-30, all 26 private web aliases use client-side HTTPS through NPM with the shared Smallstep certificate; HTTP redirects to HTTPS. Direct upstream ports may still use HTTP inside the LAN. Install the CA root through `trust.internal` on every personal client rather than disabling certificate validation.
- LXC 803 was recreated intentionally as `apps-light`. Its PBS restore drill restored snapshot `pbs-main:backup/ct/803/2026-06-23T01:00:42Z` to temporary CT `902`, mounted the root filesystem, verified service stack files and Docker volumes, and destroyed the temporary CT. A later app-aware baseline wrote `/root/sovereign-app-restore-drills/20260623T153506Z`, verified Vaultwarden SQLite integrity, restored Paperless and Forgejo PostgreSQL dumps into temporary databases, and captured critical volume manifests.
- VM 811 Immich is deployed with a 500 GB data disk mounted at `/mnt/immich-library`. PBS boot/service recovery passed previously. On 2026-07-08, Immich was upgraded to `v3.0.1` after app-aware protection, isolated database restore testing, and PBS snapshots before and after the change. The post-upgrade protection job recorded every file, and the isolated database restore test reported 66 public tables. This is strong local recovery, not 3-2-1: keep phone originals until encrypted separate-local and offsite restores also pass.
- VM 812 Nextcloud AIO is provisioned with a 250 GB data disk. AIO now runs on the official `ghcr.io/nextcloud-releases/all-in-one:latest` mastercontainer channel, all AIO child containers are healthy, and `https://files.internal` returns a real Nextcloud login redirect. The PBS restore drill restored VM812 to temporary VM `920`, first isolated the NIC, then used temporary IP `192.0.2.245` for registry/DNS checks. All AIO containers became healthy, `occ status` was clean, local Apache returned the Nextcloud login redirect, and VM `920` was destroyed. Do not import irreplaceable files until client certificate trust and offsite backup are handled.
- VM 813 Home Assistant OS is deployed at `192.0.2.33`. `ha.internal` works through NPM after adding the Home Assistant reverse-proxy trust block for NPM. PBS file-level restore validation confirmed the HAOS data partition and `supervisor/homeassistant` directory. A full HAOS boot/service restore drill restored VM813 to isolated temporary VM `930`, verified HA Core, Supervisor, and host health through the guest agent, and destroyed the temporary VM. A native full HA backup named `sovereign-preproduction-2026-06-23` was also created inside HAOS.
- LXC 804 operations extensions are deployed at `192.0.2.14`. NetAlertX, Scrutiny, and ntfy are reachable through NPM and have Kuma monitors. Scrutiny web/API stays in LXC 804, while the SMART collector runs on the Proxmox host through `/usr/local/bin/scrutiny-collector-metrics` and daily `scrutiny-collector.timer`.
- `fastpool` is now sparse and has healthy reported free space after clearing thick zvol reservations. Keep the live capacity gate active and still finish offsite backup before loading full Immich, Nextcloud, or Jellyfin datasets.
- During the 2026-06-22 audit, Proxmox and LXC 801 had stale `/etc/hosts` entries for the public VPN hostname. They were corrected to resolve the control-plane hostname to `192.0.2.11` locally so infrastructure nodes can reconnect to Headscale through NPM without hairpinning through the WAN.
- During the 2026-06-23 audit, the Windows sandbox could ping but not open TCP. Running commands outside the sandbox restored TCP to GitHub, Proxmox, LXC 801, and AdGuard DNS. Treat this as a Codex sandbox access-gate symptom, not a homelab service failure, unless it reproduces outside the sandbox too.

Host fixes applied during the 2026-06-23 audit:

- Proxmox logs showed repeated `e1000e nic0 Detected Hardware Unit Hang` before reboot. `tcp-segmentation-offload`, `generic-segmentation-offload`, and `generic-receive-offload` were disabled on `nic0` and persisted with `nic0-offload-hardening.service`.
- Proxmox logs showed stale `zfs-import@oldpool.service` failures. `zpool status` showed only `rpool` and `fastpool`, and `zpool import` showed no importable `oldpool` pool, so `zfs-import@oldpool.service` was disabled and reset.
- Fresh warning logs after those fixes no longer showed the NIC hang or `oldpool` import failure. OverlayFS warnings from Docker-on-ZFS/LXC remain informational unless paired with service failures.
- Proxmox and service LXC host/search-domain settings were aligned to `.internal`. LXC802 and LXC803 already used `search internal`; Proxmox, LXC801, and LXC804 were corrected from legacy non-internal domain drift.
- The 2026-06-23 log review showed no failed systemd units. The only recent error-level entry was a Proxmox authentication failure from `192.0.2.60`; treat repeated occurrences as an account/session audit item before changing authentication policy.

## Phase A: Access Gate

From the workstation running the audit:

```powershell
ipconfig /all
route print -4
arp -a
Test-NetConnection -ComputerName 192.0.2.5 -Port 22 -InformationLevel Detailed
Test-NetConnection -ComputerName 192.0.2.5 -Port 8006 -InformationLevel Detailed
Test-NetConnection -ComputerName 192.0.2.11 -Port 22 -InformationLevel Detailed
Test-NetConnection -ComputerName 192.0.2.11 -Port 443 -InformationLevel Detailed
```

Accepted states:

- SSH to Proxmox works; continue with direct audit.
- SSH is blocked but you can run commands from the Proxmox console; continue with command relay.
- Proxmox does not respond to ping or console; stop and fix LAN reachability first.

If ICMP works but TCP ports fail, check host firewall, Proxmox firewall, LXC firewall, service bind addresses, and whether the audit workstation is on the expected LAN/VPN segment.

If the router is reachable but Proxmox, LXC 801, and the service VMs are not even present in ARP, treat it as a physical or layer-2 access outage, not a Headscale issue. Run:

```powershell
ping 192.0.2.254
ping 192.0.2.11
ping 192.0.2.5
nslookup example.com 8.8.8.8
nslookup vpn.yourdomain.duckdns.org 8.8.8.8
```

Interpretation:

- If `192.0.2.254` answers but `.11` and `.5` stay `Incomplete` in ARP, use the router lease table or the Proxmox console before changing Docker, NPM, Headscale, or DNS.
- Check Z840 power state, NIC link LEDs, switch ports, Wi-Fi guest/client isolation, VLAN or SSID mismatch, and static IP conflicts.
- If Windows DNS points to `192.0.2.11` while AdGuard is unreachable, domain lookups will fail even when raw internet IP connectivity still works. Use public DNS only as a temporary workstation recovery step, then revert to AdGuard.
- A `curl` timeout to the public VPN hostname from inside the same LAN can be a NAT-loopback limitation. The authoritative public-edge test is still a phone on cellular data reaching `https://vpn.yourdomain.duckdns.org`.

## Phase B: Read-Only Proxmox Discovery

Run on the physical Proxmox host:

```bash
hostnamectl
pveversion
ip -br addr
ip route
cat /etc/resolv.conf
pvesm status
pct list
qm list
pve-firewall status
systemctl status ssh --no-pager
systemctl status tailscaled --no-pager || true
tailscale status || true
tailscale debug prefs || true
sysctl net.ipv4.ip_forward
sysctl net.ipv6.conf.all.forwarding
```

Capture:

- actual host IPs and gateways;
- storage pools and free space;
- VM/LXC IDs and names;
- whether `tailscaled` is installed and running;
- whether Proxmox advertises `0.0.0.0/0` as an exit node;
- whether `--accept-dns=false` is set for infrastructure nodes.

Do not resize disks, create VMs, or start migrations during this phase.

## Phase C: Read-Only LXC 801 Discovery

Run inside LXC 801:

```bash
hostnamectl
ip -br addr
ip route
cat /etc/resolv.conf
docker ps
docker compose ls || true
cd /opt/core-network
docker compose ps
docker exec headscale headscale configtest
docker exec headscale headscale users list
docker exec headscale headscale nodes list
docker exec headscale headscale nodes list-routes
docker logs --tail=100 headscale
docker logs --tail=100 npm
docker logs --tail=100 adguardhome
tailscale status || true
tailscale debug prefs || true
sysctl net.ipv4.ip_forward
sysctl net.ipv6.conf.all.forwarding
```

Sanitize output before storing it:

- remove tokens;
- remove passwords;
- remove API keys;
- remove private backup keys;
- remove real `.env` values.

Required state:

- Headscale config passes `configtest`.
- Headscale `server_url` is the public HTTPS DuckDNS hostname.
- Headscale is reachable by NPM on port `8080`.
- AdGuard exists and serves DNS on `192.0.2.11`.
- LXC 801 advertises and serves `192.0.2.0/24`.

## Phase D: 4G-First VPN Acceptance

This test must be done from a phone with Wi-Fi disabled.

Expected control-plane path:

```text
phone on 4G/5G -> DuckDNS VPN hostname -> router TCP 443 -> NPM -> Headscale:8080
```

Server-side checks:

```bash
docker exec headscale headscale nodes list
docker exec headscale headscale nodes list-routes
docker logs --tail=100 headscale
docker logs --tail=100 npm
```

Phone-side checks:

```text
Join or reconnect to the Headscale server.
Ping 192.0.2.11.
Resolve dash.internal using DNS server 192.0.2.11.
Resolve example.com using DNS server 192.0.2.11.
Open AdGuard query log and confirm the phone appears.
```

Accepted result:

- the phone joins from 4G before `.internal` DNS is available;
- the phone appears in Headscale node inventory;
- the phone reaches AdGuard through the subnet route;
- `.internal` names resolve only after VPN is connected;
- DNS queries appear in AdGuard.

LAN/VPN split DNS may return the VPN hostname as `192.0.2.11`. That is expected when AdGuard is the resolver. The authoritative public-access test is the phone joining from cellular data.

Client audit:

```bash
tailscale debug prefs
```

Any phone or laptop that must reconnect away from home should use the public HTTPS Headscale control URL, not `http://192.0.2.11:8080`. A LAN-only control URL can work at home and fail during travel.

## Phase E: Exit Node Validation

On the Proxmox host:

```bash
tailscale status
tailscale ip
tailscale debug prefs
sysctl net.ipv4.ip_forward
systemctl status tailscaled --no-pager
```

From LXC 801:

```bash
docker exec headscale headscale nodes list-routes
```

Required state:

- Proxmox advertises `0.0.0.0/0`.
- Headscale approves and serves `0.0.0.0/0`.
- Proxmox keeps `--accept-dns=false`.

Phone test:

```text
Select the Proxmox exit node.
Open an IP-check website and confirm the public IP changes to the home exit IP.
Repeat DNS checks against 192.0.2.11.
Confirm AdGuard query log still shows the phone.
```

Do not accept "internet works" as the only success condition. The exit node is valid only if DNS filtering remains active.

## Phase F: Dashboards and Monitoring

Check Homepage:

- every deployed web UI has a `.internal` card;
- reserved future services are clearly marked or not linked to dead upstreams;
- no private app uses a DuckDNS hostname.

Check Uptime Kuma:

- `Headscale public VPN`: HTTPS monitor for the public VPN endpoint;
- `AdGuard resolves dash.internal`: DNS monitor using `192.0.2.11`;
- `AdGuard DNS TCP`: TCP `192.0.2.11:53`;
- `Nginx Proxy Manager UI`, `Headscale UI`, `Proxmox VE`, `Proxmox Backup Server`;
- `Authentik`, `Homepage`, `Uptime Kuma`, `Beszel Hub`, `Dozzle`;
- `NetAlertX`, `Scrutiny`, `ntfy`;
- `PBS API TCP`, `Headscale API TCP`;
- deployed app monitors for Vaultwarden, Syncthing UI, Paperless, FreshRSS, Karakeep, SearXNG, Forgejo, and Immich;
- protocol monitors for Forgejo SSH, Syncthing sync TCP, and RustDesk TCP endpoints;
- optional operations extension monitors only after deployment.

Check Beszel and Dozzle:

- expected hosts/containers are visible;
- no critical container is restarting;
- logs do not show repeated authentication, DNS, or proxy errors.

## Phase G: Full Build-Out Inventory

Compare the real Proxmox inventory with the target design:

| Target | Expected role |
|---|---|
| LXC 801 `core-network` | AdGuard, Headscale, Headscale-UI, subnet router |
| LXC 802 `platform-services` | Authentik, Homepage, Uptime Kuma, Beszel, Dozzle |
| LXC 803 `apps-light` | Vaultwarden, Syncthing, Paperless, FreshRSS, Karakeep, SearXNG, Forgejo |
| LXC 804 `ops-extensions` | NetAlertX, Scrutiny, ntfy |
| VM 811 `immich` | Immich and photo library |
| VM 812 `nextcloud-aio` | Nextcloud AIO |
| VM 813 `home-assistant-os` | Home Assistant OS |
| VM 814 `pbs` | Proxmox Backup Server |
| VM 815 `jellyfin` | Jellyfin |
| VM 816 `wazuh` | optional Wazuh |

For each missing item, decide one of:

- deploy now;
- reserve alias, NPM rule, Homepage card, and Kuma monitor for later;
- postpone and remove from active dashboards until deployed.

Do not import critical personal data until the backup and restore gate passes.

Current live deviations:

- Jellyfin currently runs on LXC 803 at `192.0.2.13:8096` instead of VM 815. This is acceptable for the first media phase because GPU passthrough is not enabled and storage pressure is high.
- Open WebUI and Ollama currently run on LXC 803 at `192.0.2.13:3004` and `192.0.2.13:11434`. GPU acceleration is intentionally disabled until passthrough is validated.
- CrowdSec currently runs on LXC 801 because it needs direct access to the live NPM log directory. If NPM is later migrated to LXC 802, move CrowdSec or update the log mount accordingly.

## Phase H: Backup and Restore Gate

Run on Proxmox/PBS as applicable:

```bash
pvesm status
cat /etc/pve/storage.cfg
vzdump --version
proxmox-backup-manager version || true
proxmox-backup-manager datastore list || true
proxmox-backup-manager verify-job list || true
proxmox-backup-manager prune-job list || true
```

Required before production data:

- PBS or another documented backup target exists.
- VM/LXC backup jobs exist.
- Retention is documented.
- Verify jobs run.
- A restore drill is documented.
- Critical app backup paths are known:
  - Vaultwarden data;
  - Immich database and upload/library;
  - Nextcloud data and database;
  - Paperless media/export;
  - Authentik database/media.

Current restore drill evidence:

| Date | Source backup | Target | Result |
|---|---|---|---|
| 2026-06-21 | `pbs-main:backup/ct/802/2026-06-21T18:18:54Z` | temporary CT `901` | restored, mounted, stack files verified, test CT destroyed |
| 2026-06-22 | `pbs-main:backup/ct/804/2026-06-22T09:54:58Z` | temporary CT `903` | restored, mounted, ops-extension stack files verified, test CT destroyed |
| 2026-06-23 | `pbs-main:backup/ct/803/2026-06-23T01:00:42Z` | temporary CT `902` | restored, mounted, app stack files and Docker volumes verified, test CT destroyed |
| 2026-06-23 | `pbs-main:backup/vm/811/2026-06-23T01:03:10Z` | `proxmox-file-restore` | file-level validation confirmed OS disk, Immich upload tree, generated media directories, backups directory, and PostgreSQL data |
| 2026-06-23 | `pbs-main:backup/vm/811/2026-06-23T01:03:10Z` | temporary VM `910` | full Immich boot/service restore passed: data disk mounted, all Immich containers healthy, API returned `{"res":"pong"}`, and VM `910` was destroyed |
| 2026-06-23 | LXC803 app-aware baseline | production LXC `803` | Vaultwarden SQLite integrity `ok`; Paperless temporary PostgreSQL restore found 72 public tables; Forgejo temporary PostgreSQL restore found 121 public tables; critical Docker volume manifests and `SHA256SUMS` written under `/root/sovereign-app-restore-drills/20260623T153506Z` |
| 2026-06-23 | VM811 Immich app-aware baseline | production VM `811` | Immich PostgreSQL dump restored into a temporary database with 61 public tables; manifests captured `/mnt/immich-library` with 32852 files and `/opt/sovereign-homelab` with 3 files; `SHA256SUMS` written under `/root/sovereign-app-restore-drills/20260623T153701Z` |
| 2026-06-23 | `pbs-main:backup/vm/812/2026-06-23T01:34:56Z` | `proxmox-file-restore` | file-level validation confirmed OS stack path and Nextcloud data directory |
| 2026-06-23 | `pbs-main:backup/vm/812/2026-06-23T01:34:56Z` | temporary VM `920` | restored to `local-zfs`, booted first with NIC isolated, then with temporary IP `192.0.2.245`; all AIO containers healthy, `occ status` clean, Apache returned login redirect, then VM `920` destroyed |
| 2026-06-23 | `pbs-main:backup/vm/813/2026-06-23T01:38:27Z` | `proxmox-file-restore` | file-level validation confirmed HAOS data partition and supervisor/Home Assistant directories |
| 2026-06-23 | `pbs-main:backup/vm/813/2026-06-23T01:38:27Z` | temporary VM `930` | restored to `local-zfs`, NIC isolated with `link_down=1`, booted, HA Core/Supervisor/host health verified through QEMU guest agent, then destroyed |
| 2026-06-23 | HAOS native backup | production VM `813` | created full local backup `sovereign-preproduction-2026-06-23` with slug `2b41594a`, database included |

Current scheduled backup:

| Job | Guests | Schedule | Storage | Notes |
|---|---|---|---|---|
| `sovereign-core-nightly` | `801,802,803,804,811,812,813` | `03:00` daily | `pbs-main` | excludes PBS itself; LXC802/LXC803/LXC804/VM811/VM812/VM813 have restore drills |

VM 812, VM 813, and LXC 804 are now included after their services became reachable. VM 811, VM 812, and VM 813 have full boot/service restore drills. Immich and LXC803 critical apps also have app-aware baseline evidence. Offsite protection and representative production-data restore rehearsals are still required before a full personal photo library, irreplaceable files, documents, passwords, or repositories are imported.

Manual post-hardening backups on 2026-06-22:

| Guest | Backup |
|---|---|
| LXC 801 `core-network` | `pbs-main:backup/ct/801/2026-06-22T18:10:26Z` |
| LXC 802 `platform-services` | `pbs-main:backup/ct/802/2026-06-22T18:10:52Z` |
| LXC 804 `ops-extensions` | `pbs-main:backup/ct/804/2026-06-22T18:11:50Z` |

If PBS is missing or the restore drill is stale, create/fix PBS before treating Immich, Vaultwarden, Nextcloud, or Paperless as production.

## Phase I: Repository Update

Update documentation only when live reality differs from the runbooks.

Before committing:

```bash
git status --short --branch
git diff --check
```

Also run the validation set in [Validation Commands](../99_reference/VALIDATION_COMMANDS.md).

Commit rules:

- English documentation only.
- No secrets.
- No real `.env` files.
- No private app DuckDNS hostnames.
- Public VPN hostname remains the only public default service.

After commit:

```bash
git pull --ff-only origin main
git push origin main
```

Verify the pushed commit on GitHub.
