# Sovereign Homelab

**A house that keeps its own data.** Photos, files, passwords, notes and an assistant on one server at home,
reached from anywhere through a private network.

**Version 2, in development.** Version 1 put good programs of other people together. Version 2 keeps them and puts
three programs of our own underneath: NeroID, NeroNet and NeroFS. [What changed](CHANGELOG.md)

This is the manual of one home, not a product. Addresses, names and the owner's PC in it are examples.

## Today

| | |
|---|---|
| 🟢 Runs at home | NeroNet, NeroFS and NeroID; photos, passwords, notes, papers, films, Git; the assistant Momo |
| 🟡 Runs until its successor takes over | Authentik (then NeroID), Headscale (then NeroNet) |
| 🔵 Built and tried, not switched on | sign-in to the consoles with one key, a file space for each person, notices on Telegram |
| 🧪 On a trial machine | requests from people without an account, a page of one's own |
| ⚪ Only planned | several machines that stand in for each other |

NeroID, NeroNet and NeroFS are young and under development. Nobody outside the project has audited them.
Every service with its state: [docs/v2/STATUS.md](docs/v2/STATUS.md).

## Picture

```mermaid
flowchart LR
    Person["Person<br/>phone, PC"]
    subgraph Nero
      NeroID["NeroID<br/>who you are"]
      NeroNet["NeroNet<br/>what you can reach"]
      NeroFS["NeroFS<br/>your files"]
    end
    Proxy["Proxy<br/>HTTPS and names"]
    Apps["Apps<br/>photos, passwords, papers…"]
    Old["Version 1<br/>Authentik, Headscale"]
    Dash["Master dashboard<br/>the owner's control room"]

    Person --> NeroNet -->|"photos so far"| Proxy --> Apps
    Person -->|"at home"| NeroFS
    Person --> Old --> Proxy
    NeroNet -. "next" .-> NeroFS
    NeroID -. "ready" .-> NeroNet
    NeroID -. "ready" .-> NeroFS
    NeroID -. "one program at a time" .-> Proxy
    Dash --> Apps
```

Solid lines work today. Dotted lines are not switched on yet.

## Reading

| For | Page |
|---|---|
| Building something similar | [START_HERE](START_HERE.md) |
| Who answers which question | [Architecture](docs/v2/ARCHITECTURE.md) |
| How version 1 was built, and what it taught | [How version 1 was built](docs/v2/HOW_V1_WAS_BUILT.md) |
| Going from 1 to 2 | [Migration](docs/v2/MIGRATION.md) |
| Monitoring that does not weigh | [Monitoring](docs/v2/MONITORING.md) |
| Power cuts, heat, network card | [Power and network](docs/v2/POWER_AND_NETWORK.md) |
| One program | its page in [docs/04_apps](docs/04_apps/) |
| Every day | [Operational guide](OPERATIONAL_GUIDE.md) |
| Everything of version 1 | [docs/v1](docs/v1/README.md) |

## Folders

| Path | Holds |
|---|---|
| `catalog/` | the one list of services; [STATUS](docs/v2/STATUS.md) is made from it |
| `stacks/` | one Compose stack for each program |
| `scripts/` | helpers, the master dashboard, the assistant |
| `docs/v2/` | version 2 |
| `docs/00_…` to `docs/99_…` | runbooks, still valid unless `docs/v2` says otherwise |

## Rules

1. No secret, address or private name in this repository. `home.env` stays on your machine.
2. What is switched off stays off, after an update and after a power cut.
3. The old way in stays until the new one has been used for real.
4. One change at a time, tried first on a copy.
5. A program is `live` only when it runs at home. Ready is not live.

## Other repositories

[NeroNet](https://github.com/Mohamed-DN/neronet-proxy) · [NeroFS](https://github.com/Mohamed-DN/NeroFS).
NeroID is not public yet.
