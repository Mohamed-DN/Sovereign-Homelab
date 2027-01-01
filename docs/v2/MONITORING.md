# Monitoring

Optional, off until chosen. A small house needs one part, two at most.

## Parts

In `COMPOSE_PROFILES` of the stack's `.env`, separated by commas.

| Part | Program | Stack | Memory limit | Weighs on |
|---|---|---|---|---|
| `watch` | Uptime Kuma | observability | 512 MB | network, a little for each check |
| `history` | Beszel | observability | 128 MB | little |
| `history-agent` | Beszel agent | observability | 64 MB | little, on each machine measured |
| `logs` | Dozzle | observability | 128 MB | only while the page is open |
| `launchpad` | Homepage | observability | 256 MB | every widget asks its program |
| `notices` | ntfy | ops-extensions | 128 MB | almost nothing |
| `disks` | Scrutiny | ops-extensions | 512 MB | disks, when it reads them |
| `devices` | NetAlertX | ops-extensions | 512 MB | the whole network, at each scan |

Each part also has half a processor core, and keeps 10 MB of logs at most.

## Order

1. First the network card and the heat: [Power and network](POWER_AND_NETWORK.md).
2. `watch` alone, for a week.
3. `history`, if you want to see temperature and traffic.
4. The rest only for a reason. `devices` last: it scans the whole network again and again.

## Fewer checks

A check every 5 minutes is enough for a house. 41 checks every minute are 59,040 a day; every 5 minutes, 11,808.
Checks on things that depend on each other bring noise, not knowledge: watch the proxy, the names, and what holds data.

## Measured

Version of this repository, trial machine, after 40 seconds, no checks set up:

| Program | Memory |
|---|---|
| Uptime Kuma | 108 MiB |
| Beszel | 11 MiB |
| Dozzle | 10 MiB |
| ntfy | 12 MiB |

Not measured: Homepage, Scrutiny, NetAlertX, the Beszel agent, and any of them under real load. The limits leave room; correct
them with `docker stats` after a week.

## Off

```bash
docker compose --profile '*' stop
```

It stays off after a restart. The data stays.
