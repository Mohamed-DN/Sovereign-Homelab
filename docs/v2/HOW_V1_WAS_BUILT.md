# How version 1 was built

Read from the 290 commits between 14 June and 30 November 2026, the build logs and the code.

## In order

| When | What |
|---|---|
| 14 to 20 June | A guide: Headscale, proxy and AdGuard, then a Proxmox exit node and the first roadmap |
| 21 to 24 June | The real thing. One big stack becomes one stack for each program; first apps, own certificates, mail alerts, restore drills |
| 30 June to 9 July | Immich 3, its protection and a second copy on the owner's PC |
| 9 to 15 July | The master dashboard, then sign-in through Authentik for one program after the other |
| 29 to 31 July | Hermes, an assistant that reads the state of the house, then the plan to merge it into Momo |
| 1 to 8 August | Momo: engines, voice, page of its own, sandbox, scheduled jobs |
| November | One commit, context only |

## Size at the end

27 stacks, 116 pages, a dashboard of 3,846 lines and an assistant of 3,918, each in one Python file.

## Shape

- **One door.** Only the control server of the private network was public. Everything else had an `.internal` name.
- **Layers.** Names and proxy, then identity and monitoring, then apps, each on a machine of its own.
- **One stack for each program**, so that an update touches one thing.
- **One sign-in**, Authentik, by OIDC where the program could and in front of the proxy where it could not.
- **The dashboard acts**: backups, restarts and accounts, not only pictures.

## What version 2 keeps

| Idea | Why |
|---|---|
| One stack for each program | It made every later change small |
| Restores done for real | Immich was rebuilt from its backup on another machine |
| Link the account before using the new sign-in | A second, empty account beside the real one was the danger every time |
| Tools by where the model runs | A model outside the house gets the web and nothing of the home |
| Wrong turns written down | They saved time more than once |

## What version 2 changes

| In version 1 | Trouble | In version 2 |
|---|---|---|
| State written in many pages | They disagreed after a few weeks | One list, one page made from it, a check |
| Real addresses in the files | They belong to one home, and are public | Examples, and a private copy with the real values |
| All monitoring always on | Load on a machine that already struggled | Parts, off until chosen, with limits |
| Maintenance started every stack | What the owner had switched off came back | Only what is running is updated |
| Programs also answered on their own port | The sign-in could be walked around | Ports left to the proxy |
| Changes made at home only | The repository fell behind | Brought in here, without private values |
| No version, no checks on GitHub | Nobody could say which state was good | This version, and checks on every change |
