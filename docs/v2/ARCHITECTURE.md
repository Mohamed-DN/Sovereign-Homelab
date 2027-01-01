# Architecture

## Who answers what

| Question | Answered by | Until then |
|---|---|---|
| Who are you? | NeroID | Authentik |
| What may you open? | NeroNet for devices and networks, NeroID for programs | Headscale, Authentik |
| Where are your files? | NeroFS | the same |
| Is the house well? | Master dashboard, for the owner only | the same |

Each of the three works alone. NeroNet and NeroFS keep an owner of their own, so the house stays open to its owner
when NeroID is off.

## Pages

| Page | For | State |
|---|---|---|
| Own page in NeroID | everybody: my programs, a button to ask for more | lab |
| Devices and spaces in NeroNet | everybody | live |
| Consoles of NeroID, NeroNet, NeroFS | administrators of each | live |
| Master dashboard | the owner: machines, backups, restarts | live |

People get one page, in NeroID. The user part of the master dashboard goes away once that page is live. No second one is built here.

## Request from outside

Lab only.

```mermaid
sequenceDiagram
    actor Guest
    participant NeroID
    actor Owner
    participant NeroNet
    participant NeroFS
    Guest->>NeroID: asks for access
    NeroID->>Owner: notice
    Owner->>NeroID: approves
    NeroID->>Guest: invitation, shown on the page
    Guest->>NeroNet: joins with a device
    Guest->>NeroID: asks for a service
    NeroID->>NeroFS: space, when it is a file space
```

## Ways in

- From outside: the private network. Consoles that must be public go behind a name of their own, only after a security review.
- At home: by name, through the proxy. The programs' own ports answer only to the proxy.
- When NeroID is off: Proxmox, the proxy and AdGuard keep their own sign-in, on purpose.

Some programs keep a password of their own because one key does not fit: Vaultwarden, Obsidian sync, ntfy, Jellyfin's
apps on TVs, and the Files app on phones.

## One machine today

Version 2 is built for one server. Several servers are planned and nothing of it is built. What keeps the way open:

- programs hold no state outside their volumes;
- names, never addresses, between programs;
- who decides (NeroID, NeroNet's control) stays apart from what carries the data;
- one stack for each program, so that one can move alone.
