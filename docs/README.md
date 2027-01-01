# Documentation Index

Version 2 first: [Start here](../START_HERE.md), then the pages in `v2/`. Where another page differs from `v2/`, `v2/` is right.

| Page | For |
|---|---|
| [State](v2/STATUS.md) | every service: live, leaving, ready, lab, planned, off |
| [Architecture](v2/ARCHITECTURE.md) | who answers what |
| [Migration](v2/MIGRATION.md) | from version 1 to 2 |
| [Monitoring](v2/MONITORING.md) | parts, limits, order |
| [Power and network](v2/POWER_AND_NETWORK.md) | power cuts, network card, heat |
| [How version 1 was built](v2/HOW_V1_WAS_BUILT.md) | the study behind version 2 |
| [Version 1](v1/README.md) | its front page, as it was |

## Runbooks

The architecture page of version 1 is [here](00_overview/ARCHITECTURE_AND_DATA_FLOWS.md); for every day there is the [Operations Manual](06_operations_security/OPERATIONS_MANUAL.md).

| Folder | Purpose |
|---|---|
| `00_overview/` | canonical architecture and data flows, roadmap, topology, and researched future improvements |
| `01_proxmox_foundation/` | Proxmox, CT/VM creation, Z840 sizing, storage boundaries |
| `02_network_vpn/` | AdGuard, NPM, Headscale, exit node, VPN hardening |
| `03_platform_services/` | Authentik, dashboard, monitoring, logs, internal CA, CrowdSec, operations extensions |
| `04_apps/` | Vaultwarden, Immich, Syncthing, Nextcloud, Paperless, Home Assistant, Jellyfin, RSS, bookmarks, search, Git, AI |
| `05_backup_dr/` | PBS, retention, verify, restore drills, removable SSD, and offsite recovery |
| `06_operations_security/` | operations manual, admin access recovery, live Proxmox validation, live build logs, deployment workflow, security operations, troubleshooting |
| `99_reference/` | inventory, ports/DNS matrix, service visibility matrix, identity access matrix, live service coverage, local credentials template, pinned image versions, validation commands, and the open-source stack catalog |

Numbered `doc_XX_*.md` files are canonical runbooks inside their section folders. Use [START_HERE.md](../START_HERE.md) for the ordered path.

Current high-signal files:

- [Architecture and Data Flows](00_overview/ARCHITECTURE_AND_DATA_FLOWS.md)
- [Live Service Coverage](99_reference/LIVE_SERVICE_COVERAGE.md)
- [IAM / LDAP / SSO Plan](03_platform_services/IAM_LDAP_SSO_PLAN.md)
- [Sovereign Master Dashboard](03_platform_services/SOVEREIGN_MASTER_DASHBOARD.md)
- [Future Ideas](00_overview/FUTURE_IDEAS.md)
- [Immich Recovery Runbook](05_backup_dr/IMMICH_RECOVERY_RUNBOOK.md)
- [Immich External SSD Recovery](05_backup_dr/IMMICH_EXTERNAL_SSD_RECOVERY.md)
- [Immich Windows Mirror](05_backup_dr/IMMICH_WINDOWS_MIRROR.md)
- [Sovereign Console Design](03_platform_services/SOVEREIGN_CONSOLE_DESIGN.md)
- [Identity Access Matrix](99_reference/IDENTITY_ACCESS_MATRIX.md)
- [Local Credentials Template](99_reference/LOCAL_CREDENTIALS_TEMPLATE.md)
- [Admin Access Recovery](06_operations_security/ADMIN_ACCESS_RECOVERY.md)
- [Future Improvements Research](00_overview/FUTURE_IMPROVEMENTS_RESEARCH.md)
- [Live Build Log: 2026-07-03](06_operations_security/LIVE_BUILD_LOG_2026-07-03.md)
- [Live Build Log: 2026-07-08](06_operations_security/LIVE_BUILD_LOG_2026-07-08.md)
- [Live Build Log: 2026-07-09](06_operations_security/LIVE_BUILD_LOG_2026-07-09.md)
- [Live Build Log: 2026-07-13](06_operations_security/LIVE_BUILD_LOG_2026-07-13.md)
