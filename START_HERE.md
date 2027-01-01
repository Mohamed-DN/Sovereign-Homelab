# Start here

The order in which to build the home of version 2. The steps of version 1 are kept in [docs/v1](docs/v1/START_HERE.md);
the runbooks they point to are still the ones to follow for the base.

## Your values

The repository holds examples only (`192.0.2.x`, `yourdomain`). Make a copy with yours:

```bash
cp home.env.example home.env        # Git ignores it
nano home.env
python3 scripts/for-my-home.py home.env my-home
```

`my-home/` then holds `stacks/`, `scripts/`, `deploy.sh` and `maintenance.sh` with your values. Work from there.

Every address, guest number, storage and account in this repository is invented. The three lists at the end of `home.env`
say which real one each stands for; leave them empty if you start fresh.

## Order

| Step | Do | Page |
|---|---|---|
| 1 | Proxmox, storage, first machines | [Proxmox](docs/01_proxmox_foundation/) |
| 2 | Network card, restart after a power cut | [Power and network](docs/v2/POWER_AND_NETWORK.md) |
| 3 | Names, proxy, certificates | [AdGuard, proxy](docs/02_network_vpn/), [internal CA](docs/03_platform_services/) |
| 4 | Private network | [NeroNet](https://github.com/Mohamed-DN/neronet-proxy), or Headscale as in version 1 |
| 5 | People and sign-in | Authentik as in version 1. NeroID is not public yet |
| 6 | Files | [NeroFS](https://github.com/Mohamed-DN/NeroFS) |
| 7 | Backup, and one restore done for real | [Backup](docs/05_backup_dr/) |
| 8 | Apps, one at a time | [Apps](docs/04_apps/) |
| 9 | Ports that walk around the sign-in, closed | below |
| 10 | Monitoring, only the parts you need | [Monitoring](docs/v2/MONITORING.md) |

Real data goes in after step 7, not before.

## One program

```bash
cd my-home/stacks/vaultwarden
cp .env.example .env                # replace every CHANGE_ME
docker compose --env-file .env config --quiet
docker compose --env-file .env up -d
```

`./deploy.sh vaultwarden` from `my-home/` does the last two steps.

## Direct ports

A program behind the proxy usually also answers on its own port, where nobody asks who you are.
`scripts/sovereign-direct-ports.sh` leaves those ports to the proxy only.

1. Copy `scripts/direct-ports.conf.example` to `/etc/sovereign/direct-ports.conf`, with the proxy in an `allow` line.
2. Copy the script to `/usr/local/sbin/` and the unit from `scripts/systemd/`.
3. `systemctl enable --now sovereign-direct-ports`
4. Open the program by its name: it answers. Open it by address and port from a PC: it does not.

Way back: `systemctl disable --now sovereign-direct-ports`.

## From version 1

Read [Migration](docs/v2/MIGRATION.md). Nothing has to move in one day.
