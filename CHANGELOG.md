# Changelog

## 2.0.0-dev

Not released.

### New
- NeroID, NeroNet and NeroFS are part of the design, each with its real state.
- One list of services, `catalog/services.json`. The page [STATUS](docs/v2/STATUS.md) is made from it and checked.
- Real values stay out: `home.env` and `scripts/for-my-home.py` make a private copy.
- `scripts/sovereign-direct-ports.sh` closes the ports that walk around the sign-in.
- Notices on Telegram in the alert relay, with growing pauses when mail does not go out and 40 mails a day at most.
- Checks on GitHub for every change.

### Changed
- Monitoring is optional and in parts. Nothing of it starts by itself, every part has a limit.
- `maintenance.sh --apply` updates only what is running. Before, it switched services back on.
- `deploy.sh` says so when an optional stack has no part chosen.
- Newer programs: Immich 4.0.0, Authentik 2026.5.10, Vaultwarden 1.38.0, Uptime Kuma 2.5.13, Dozzle 11.6.7,
  Nginx Proxy Manager 2.17.1, Headplane 0.8.3, FreshRSS 1.31.1, OmniRoute 3.8.56.
- Addresses and names in all files are examples now. Last numbers of addresses, guest numbers, hardware, storages and
  accounts are invented too: `ADDRESSES`, `GUESTS` and `NAMES` in `home.env` turn them into yours.

### Off by default
- Homepage and Open WebUI. The files stay.

### Leaving
- Authentik, when every program has moved to NeroID.
- Headscale and Headplane, when every device is in NeroNet.

## 1

June to November 2026, without a version number. Its commits are kept in a private archive.
How it was built: [docs/v2/HOW_V1_WAS_BUILT.md](docs/v2/HOW_V1_WAS_BUILT.md).
