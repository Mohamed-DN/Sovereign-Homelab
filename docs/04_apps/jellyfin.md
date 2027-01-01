# Jellyfin Deployment & Operations Runbook

## 1. Overview & Sizing
Jellyfin is a Free Software Media System that puts you in control of managing and streaming your media. There are no strings attached, no premium licenses or features, and no hidden agendas.

- **Target Node**: VM 815 (`jellyfin`) or LXC 803
- **CPU**: 4 vCPU minimum (Heavy transcoding may require more or a dedicated GPU)
- **RAM**: 8 GB minimum
- **Storage**: 
  - **OS Drive**: 32 GB for OS and Docker
  - **App Data**: 50+ GB for `/config` and `/cache` (Metadata and images take up significant space)
  - **Media Storage**: Terabytes, typically mounted via NFS/SMB or passed through as a secondary virtual disk.

## 2. VM Setup & Prerequisites

1. **Provision OS**: Install Ubuntu Server 22.04/24.04 or Debian 12.
2. **System Updates**: `sudo apt update && sudo apt upgrade -y`
3. **Install Docker**:
   ```bash
   curl -fsSL https://get.docker.com -o get-docker.sh
   sudo sh get-docker.sh
   sudo usermod -aG docker $USER
   newgrp docker
   ```
4. **Mount Media Storage**:
   If using NFS from a NAS, edit `/etc/fstab`:
   ```text
   192.0.2.25:/mnt/tank/media /mnt/media nfs defaults,timeo=900,retrans=5,_netdev 0 0
   ```
   Run `sudo mkdir -p /mnt/media && sudo mount -a`.
5. **Optional GPU Passthrough (Hardware Transcoding)**:
   - For Proxmox LXC: Map `/dev/dri` in the `.conf` file.
   - For Proxmox VM: Add a PCI Device in the VM Hardware settings (e.g., Intel IGD or Nvidia GPU).
   - Verify access: `ls -l /dev/dri`. You should see `renderD128`.
   - The repository Compose template does not map `/dev/dri` by default. Add it with a local override only after passthrough is proven.

## 3. Environment Variables Deep-Dive
Within the `/opt/sovereign-homelab/stacks/jellyfin` directory, create your `.env` file from `.env.example`.

| Variable | Description |
|----------|-------------|
| `TZ` | **Timezone** (e.g., `Europe/Rome`). Ensures accurate log timestamps and scheduled tasks (like library scans). |
| `JELLYFIN_TAG` | **Docker Image Tag**. Keep the pinned tag from [Pinned Image Versions](../99_reference/PINNED_IMAGE_VERSIONS.md) unless you are performing a tested update. |
| `JELLYFIN_PORT` | **Host Port Binding**. The port exposed on your host (default `8096`). Change only if there are host port conflicts. |
| `JELLYFIN_CONFIG_PATH` | **Configuration Path**. Persistent storage for users, database, and metadata. *Crucial for backups.* |
| `JELLYFIN_CACHE_PATH` | **Cache Path**. Temporary transcoding chunks and resized images. *Should NOT be backed up.* Can be mapped to a fast SSD or `tmpfs`. |
| `JELLYFIN_MEDIA_PATH` | **Media Directory**. The base directory containing your Movies, TV Shows, etc. Passed as `:ro` (Read-Only) to prevent accidental deletions from the UI. |

## 4. Deployment Configuration

### `docker-compose.yml`
The default Compose template is CPU-only and works without a GPU. Add the `devices` mapping in a local override only when hardware transcoding is validated.

```yaml
name: jellyfin

services:
  jellyfin:
    image: jellyfin/jellyfin:${JELLYFIN_TAG}
    container_name: jellyfin
    restart: unless-stopped
    environment:
      - TZ=${TZ}
    ports:
      - "${JELLYFIN_PORT}:8096"
    volumes:
      - ${JELLYFIN_CONFIG_PATH}:/config
      - ${JELLYFIN_CACHE_PATH}:/cache
      - ${JELLYFIN_MEDIA_PATH}:/media:ro
```

### Execution
```bash
cd /opt/sovereign-homelab/stacks/jellyfin
cp .env.example .env
nano .env # Adjust paths and timezone
docker compose up -d
docker compose logs -f
```

## 5. Configuration & Nginx Proxy Manager (NPM)

1. Navigate to `http://[Target_IP]:8096` and complete the initial setup wizard.
2. In the Jellyfin UI, go to **Dashboard > Playback** and enable **Hardware Acceleration** (e.g., Video Acceleration API (VAAPI) or Intel QuickSync).
3. Log into NPM (`http://[NPM_IP]:81`) and create a Proxy Host:
   - **Domain Names**: `media.internal`
   - **Scheme**: `http`
   - **Forward IP**: `[Target_IP]`
   - **Forward Port**: `8096`
   - **Websockets Support**: enabled; Jellyfin uses it for playback progress sync and client communication.
   - **Block Common Exploits**: enabled.
   - **SSL**: Select your certificate, enable Force SSL, HTTP/2, and HSTS.

## 6. Dashboard & Monitoring

### Homepage.dev
Add Jellyfin to your `services.yaml` to show active streams and server status:
```yaml
- Jellyfin:
    href: https://media.internal
    icon: jellyfin.png
    widget:
      type: jellyfin
      url: http://[Target_IP]:8096
      key: YOUR_API_KEY # Generate in Jellyfin Dashboard > API Keys
```

### Uptime Kuma
- Add a new **HTTP(s)** monitor.
- **URL**: `https://media.internal/health` (or the main URL) through the trusted Smallstep/NPM edge.
- **Accepted Status Codes**: 200-299.

## 7. Disaster Recovery & Backup Procedures

### Backup Strategy
- **DO BACKUP**: The folder defined in `JELLYFIN_CONFIG_PATH`. This contains your SQL database, user watch histories, and custom metadata.
- **DO NOT BACKUP**: The folder defined in `JELLYFIN_CACHE_PATH`. It is volatile and wastes backup space.
- **Media**: Follow your standard NAS/Storage 3-2-1 backup strategy for the actual video files.

**Sample Cron Backup Script (`/opt/sovereign-homelab/scripts/backup_jellyfin.sh`)**:
```bash
#!/bin/bash
source /opt/sovereign-homelab/stacks/jellyfin/.env
tar -czvf /backups/jellyfin_config_$(date +%F).tar.gz -C ${JELLYFIN_CONFIG_PATH} .
```

### Restore Drill (A-Z)
1. Provision a fresh VM or LXC and install Docker.
2. Re-create the folder structure: `mkdir -p /opt/sovereign-homelab/stacks/jellyfin/data/config`
3. Extract the backup: `tar -xzvf /backups/jellyfin_config_YYYY-MM-DD.tar.gz -C /opt/sovereign-homelab/stacks/jellyfin/data/config`
4. Copy over your `docker-compose.yml` and `.env` files.
5. Remount your `/mnt/media` drive.
6. Run `docker compose up -d`. Jellyfin will start with all users, passwords, and watch progress intact.

## 8. SSO identity binding — the username-reuse hazard

**A reused username let a normal user inherit the owner's admin account.**
Recorded here because the same trap applies to any app whose SSO plugin binds
on a *name* rather than a stable identifier.

### What happened

The owner's Authentik account was bootstrapped as `firstadmin` and renamed to
`homeowner` on 2026-07-12. Jellyfin's SSO plugin had already recorded, in
`plugins/configurations/SSO-Auth.xml`:

```xml
<CanonicalLinks>
  <item>
    <key><string>firstadmin</string></key>       <!-- OIDC username -->
    <value><guid>4ca306ec-…</guid></value> <!-- the owner's Jellyfin account -->
  </item>
</CanonicalLinks>
```

The rename freed the name `firstadmin`, which was later given to a **different
person**. On her first Jellyfin login the plugin matched that stale link and
signed her straight into the owner's account — which was the only account on
the server, and an administrator. She did not get her own profile; she got his.

### Why the other SSO apps were not affected

Audited 2026-07-29, all six OIDC integrations:

| App | Binds identity on | Verdict |
|---|---|---|
| Jellyfin | **OIDC username** (`CanonicalLinks`) | **vulnerable — this bug** |
| Immich | `sub` (Authentik's stable UUID) | safe |
| Headplane | `sub` | safe |
| Paperless | email | safe (the two accounts have different emails) |
| Forgejo | `sub`, links by email | safe (no external link rows yet) |
| Nextcloud | — | clean (zero OIDC logins so far) |

The three forward-auth apps (Dashboard, Uptime Kuma, Obsidian/Fauxton) hold no
local accounts at all: the identity arrives in a header and groups are resolved
live from Authentik on every request, so there is nothing to go stale.

**Rule for future integrations: bind on `sub`, never on username.** `sub` is a
UUID Authentik never reuses; usernames and emails can both be freed and handed
to someone else. Where an app only offers name binding (as Jellyfin does),
treat any username change as requiring a matching cleanup in that app.

### How it was fixed

Removing the single stale link was not provably sufficient — a scripted login
probe could not complete far enough to prove the `firstadmin` case — and Jellyfin
held nothing worth keeping (the media directory was empty), so the certain fix
was a rebuild with an empty user database:

1. Config directory moved aside, not deleted:
   `data/jellyfin/config.bak-rebuild-<UTC stamp>/`.
2. Fresh instance, first-run wizard completed via `/Startup/*`.
3. **Only** the SSO plugin binaries and its OIDC client id/secret restored from
   the backup, by a textual edit that empties the `<CanonicalLinks>` block and
   leaves everything else byte-for-byte — so the secret never transits a log.
   (A first attempt round-tripped the XML through Python's ElementTree and
   silently dropped the whole `<OidConfigs>` subtree, leaving the plugin with
   `System.ArgumentException: Provider does not exist`. Do not reserialise this
   file; edit it textually.)
4. A break-glass local admin `jellyfin-admin` created — the same pattern as
   Forgejo's `homelab-admin` — so a broken Authentik cannot lock the household
   out. Its password is in `stacks/jellyfin/.env`
   (`JELLYFIN_LOCAL_ADMIN_PASSWORD`, root-only, never committed).

### The login page needs an SSO button — it is not automatic

The plugin serves `/sso/OID/start/<provider>` but adds **nothing** to the login
screen, so a rebuilt instance shows only the username/password form and the
household has no way in short of memorising a URL. This was missed on the first
rebuild and only surfaced when the owner reached the login page.

Jellyfin's supported hook is the branding **login disclaimer**, which renders
raw HTML beneath the form. Set once via the API (authenticate as the break-glass
admin, then `POST /System/Configuration/branding`):

```html
<form action="/sso/OID/start/authentik" method="get">
  <button type="submit" class="raised block emby-button button-submit">
    Accedi con SSO (Authentik)
  </button>
</form>
```

Verify it actually reaches the browser rather than just being stored — the web
client reads it from the **public** endpoint:

```bash
curl -sk https://media.internal/Branding/Configuration | grep -o 'sso/OID/start/authentik'
```

The username/password form stays visible on purpose: it is the break-glass path
for `jellyfin-admin` when Authentik is unavailable.

After the rebuild **no personal account exists at all**: every user, the owner
included, is created by the plugin on their first SSO login. The owner returns
as an administrator automatically — Authentik's `profile` scope emits
`groups`, the plugin's `RoleClaim` is `groups`, and its `AdminRoles` contains
`authentik Admins`, of which he is a member. A user holding only
`access-jellyfin` gets an ordinary, non-admin profile.

## 9. Troubleshooting

| Issue | Resolution |
|-------|------------|
| **Endless Buffering / Transcoding Fails** | Check `/dev/dri` permissions inside the container. Ensure the Jellyfin user has access to the `render` group. Temporarily disable Hardware Transcoding in Playback settings to confirm if the GPU is the culprit. |
| **Media Files Not Showing** | Check permissions of `JELLYFIN_MEDIA_PATH`. The Jellyfin container runs as root by default unless specified otherwise. Ensure the host path is readable by Docker. Verify the NFS mount is active on the host. |
| **Clients Unsyncing / Not Pausing** | Verify that **WebSockets** are enabled in Nginx Proxy Manager. Jellyfin requires WebSockets for real-time client-server communication. |
| **Out of Space Errors** | Check your Cache directory size. If `/cache` is on a small root partition, transcoding large 4K files can fill it up. Move the cache to a larger disk. |

## 10. Rollback

If a Jellyfin update breaks playback or metadata:

1. Stop the stack.
2. Restore the previous `JELLYFIN_CONFIG_PATH` backup and `.env`.
3. Keep `JELLYFIN_MEDIA_PATH` mounted read-only and unchanged.
4. Start the previous image tag.
5. Verify login, library scan, one direct-play stream, and one transcode stream.

## 11. Official Sources

- Jellyfin container documentation: <https://jellyfin.org/docs/general/installation/container/>

---

**Previous:** [Home Assistant OS](home_assistant.md)

**Next:** [FreshRSS](freshrss.md)
