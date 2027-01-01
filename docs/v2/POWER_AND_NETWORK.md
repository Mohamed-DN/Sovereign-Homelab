# Power and network

## After a power cut

Everything comes back alone, except what was switched off.

- Every service has `restart: unless-stopped`. `scripts/catalog.py check` refuses one that has not.
- `docker compose stop` counts as switched off, and stays so.
- `maintenance.sh --apply` leaves switched-off services alone.
- In Proxmox: **Start at boot** on, with an order: names and proxy, identity, then the apps.
- In the BIOS: restart when the power comes back.

A UPS is the real cure. This home has none yet.

### Tried

| Trial | Result |
|---|---|
| All containers and Docker killed at once, then started | running ones back and healthy, stopped ones still off |
| Port rules after that | still in force |
| `maintenance.sh --apply` with two services off | still off |

These are killed processes on a trial machine. A cut of the real disk was not tried here.

## Network card

Intel cards with the `e1000e` driver can hang under load. The network of the whole server then stops, while the server
runs on, and it looks as if the machines had crashed.

Look:

```bash
journalctl -k | grep -i 'Detected Hardware Unit Hang'
```

Cure used here, for a card called `nic0`:

```bash
cp scripts/systemd/nic0-offload-hardening.service /etc/systemd/system/
systemctl enable --now nic0-offload-hardening
ethtool -k nic0 | grep -E 'segmentation|generic-receive'
```

It takes work away from the card and gives it to the processor. After version 1 met the fault in June 2026 this went on, and it
is still in use.

If it still hangs, some people report that switching off power saving on the link helps (`ethtool --set-eee nic0 eee off`,
[Proxmox forum](https://forum.proxmox.com/threads/e1000e-eno1-detected-hardware-unit-hang.59928/)). Not tried here.

## Heat

Load and a hot summer come together. Before adding services:

1. Look at the temperatures under load, `sensors` and `smartctl -a` on each disk.
2. Clean the filters, leave air around the case.
3. Move heavy work (copies, scans, video) to the night, not all at the same hour.
4. Only then switch monitoring back on, one part at a time.

## What to suspect

| Seen | Look at |
|---|---|
| Server on, nothing answers on the network | card: the line above |
| Log stops in the middle, no farewell | power |
| Log speaks of temperature or throttling | heat |
| Log speaks of `Out of memory` | memory, and the limits |
