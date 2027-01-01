# Migration

From version 1 to version 2. One program at a time; each one can stay where it is.

## Without moving anything

These work with the home of version 1 as it is.

1. `home.env` and `scripts/for-my-home.py`.
2. Restart rules and network card: [Power and network](POWER_AND_NETWORK.md).
3. Monitoring in parts. **Before the first `up`**, write what you use today in `COMPOSE_PROFILES` of
   `stacks/observability/.env` and `stacks/ops-extensions/.env`: empty starts nothing.
4. Direct ports: [Start here](../../START_HERE.md#direct-ports).
5. Newer programs, with a copy first: [versions](../99_reference/PINNED_IMAGE_VERSIONS.md).

## Authentik to NeroID

No program has moved yet.

| Turn | Programs | How |
|---|---|---|
| 1 | Uptime Kuma | door at the proxy |
| 2 | Dozzle, Scrutiny, NetAlertX, Homepage, SearXNG | door at the proxy |
| 3 | Fauxton, OmniRoute | door; the paths used by programs with keys stay open to them |
| 4 | Forgejo, Paperless, Headplane, Jellyfin, Momo | OIDC |
| 5 | Immich | OIDC, phone app included |
| 6 | Nextcloud, if it comes back | OIDC |
| 7 | Master dashboard | last: it reads groups from Authentik and makes accounts there |

For each program:

1. Copy of its data and of its proxy settings.
2. Try on a trial machine with the same version.
3. Link the existing account to NeroID **before** anybody uses the new button.
4. Move it. The old way in stays.
5. Use it for some days, from the phone too.
6. Only then take the old way away.

Way back: the old proxy settings, or the old OIDC settings. Authentik is switched off when all have moved and the owner says so.

## Headscale to NeroNet

1. Put one device into NeroNet, beside Headscale.
2. Check that it reaches what it should, and nothing else.
3. Move the others. Leave the way for emergencies on Headscale until the end.
4. Switch Headscale off when no device has used it for some weeks.

## Files to NeroFS

Copy, compare, use, and only then remove the old folder. Photos stay in Immich.
