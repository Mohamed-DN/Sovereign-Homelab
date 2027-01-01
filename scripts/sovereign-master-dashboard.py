#!/usr/bin/env python3
"""Sovereign Master Dashboard.

One unified operations dashboard, served from the Proxmox host, which is the only
place that can natively orchestrate everything:

  - live health (Uptime Kuma per-monitor), Immich status, the Windows mirror
    state, PBS snapshots, host CPU/RAM history, storage usage, per-guest load;
  - FORCE a Windows mirror backup (VM 811) and FORCE a PBS backup;
  - START/STOP the optional apps through the allowlist-only control agent;
  - a full launchpad of .internal service links with live status dots.

The UI is a self-contained page (no external assets): dark/light theme toggle,
animated stat tiles, SVG sparklines with crosshair tooltips, animated donuts,
responsive grid, reduced-motion support. Chart palette validated with the
dataviz six-checks (dark surface #0d1218 and light #fcfcfb both PASS).

Read-only status is open on the LAN/VPN. Control actions are allowlisted, ask
for an actor + reason, and are written to an audit log. The Docker socket is
never exposed to a browser; app control always goes through the agent.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BIND = os.environ.get("DASH_BIND", "0.0.0.0")
PORT = int(os.environ.get("DASH_PORT", "8095"))
AGENT_URL = os.environ.get("DASH_AGENT_URL", "http://192.0.2.13:8097")
AGENT_TOKEN_FILE = os.environ.get("DASH_AGENT_TOKEN_FILE", "/root/sovereign-secrets/app-control-agent-token")
AUTHENTIK_API = os.environ.get("DASH_AUTHENTIK_API", "http://192.0.2.12:9000/api/v3")
AUTHENTIK_TOKEN_FILE = os.environ.get("DASH_AUTHENTIK_TOKEN_FILE", "/root/sovereign-secrets/dashboard/authentik-iam-token")
# The only proxy allowed to assert an authenticated identity via the
# X-authentik-username header (NPM on LXC 801, which enforces the Authentik
# forward-auth login before anything reaches this port).
TRUSTED_PROXIES = set(os.environ.get("DASH_TRUSTED_PROXIES", "192.0.2.11").split(","))
ADMIN_GROUPS = {"dashboard-admins", "authentik Admins"}
AUDIT_LOG = Path(os.environ.get("DASH_AUDIT_LOG", "/root/sovereign-secrets/master-dashboard-audit.jsonl"))
# Deprovisioning: when an access grant is revoked, the account auto-created on
# that service is scheduled for deletion after a grace period (re-granting
# within the window cancels it). File is root-only JSONL, one pending row each.
DEPROV_LOG = Path(os.environ.get("DASH_DEPROV_LOG", "/root/sovereign-secrets/dashboard/deprovision-pending.jsonl"))
DEPROV_GRACE_DAYS = int(os.environ.get("DASH_DEPROV_GRACE_DAYS", "7"))
PBS_STORAGE = os.environ.get("DASH_PBS_STORAGE", "pbs-main")
PBS_BACKUP_ALLOW = {"801", "802", "803", "804", "811", "812", "813"}
CACHE_TTL = int(os.environ.get("DASH_CACHE_TTL", "15"))
SAMPLE_EVERY = 10          # seconds between host samples
HISTORY = 120              # ring buffer length (120 x 10s = 20 min)
MAX_BODY = 64 * 1024

# La chat veloce della bolla parla con l'assistente di casa. Oggi risponde
# ancora `sovereign-hermes` sulla 8093: quando Momo esporra' una sua rotta di
# chat si cambia QUESTA riga e basta, che e' il motivo per cui e' una costante
# e non un indirizzo sparso nel codice.
# Passaggio del testimone: docs/00_overview/PIANO_TESTIMONE_HERMES_MOMO.md
MOMO_CHAT_URL = os.environ.get("DASH_MOMO_CHAT_URL", "http://192.0.2.13:8093/api/chat")
# Generoso di proposito: una domanda che accende lo sciame o legge il vault
# puo' metterci parecchio, e un timeout corto trasformerebbe una risposta
# lenta in un errore che manda a cercare un guasto che non c'e'.
MOMO_CHAT_TIMEOUT = float(os.environ.get("DASH_MOMO_CHAT_TIMEOUT", "180"))
LONG_SAMPLE_EVERY = 60     # seconds between long-term (persisted) samples
LONG_HISTORY_DAYS = 30
LONG_HISTORY_MAX = LONG_HISTORY_DAYS * 24 * 60
METRICS_LOG = Path(os.environ.get("DASH_METRICS_LOG", "/root/sovereign-secrets/dashboard/metrics-long.jsonl"))

_cache: dict[str, Any] = {"ts": 0, "data": None}
_lock = threading.Lock()
_cpu_hist: deque[float] = deque(maxlen=HISTORY)
_mem_hist: deque[float] = deque(maxlen=HISTORY)
_prev_cpu: tuple[int, int] | None = None

# Long-term (persisted, 1-sample-per-minute, up to 30 days) history so the
# charts survive a dashboard restart and can show real multi-day trends.
_long_ts: deque[float] = deque(maxlen=LONG_HISTORY_MAX)
_long_cpu: deque[float] = deque(maxlen=LONG_HISTORY_MAX)
_long_mem: deque[float] = deque(maxlen=LONG_HISTORY_MAX)
_long_writes = 0


def load_long_history() -> None:
    try:
        lines = METRICS_LOG.read_text(encoding="utf-8").splitlines()[-LONG_HISTORY_MAX:]
    except OSError:
        return
    for line in lines:
        try:
            d = json.loads(line)
            _long_ts.append(d["ts"])
            _long_cpu.append(d["cpu"])
            _long_mem.append(d["mem"])
        except (json.JSONDecodeError, KeyError, TypeError):
            continue


def append_long_sample(cpu: float, mem: float) -> None:
    global _long_writes
    ts = time.time()
    _long_ts.append(ts)
    _long_cpu.append(cpu)
    _long_mem.append(mem)
    try:
        METRICS_LOG.parent.mkdir(parents=True, exist_ok=True)
        _long_writes += 1
        # Rewrite trimmed every ~8h instead of appending forever unbounded.
        if _long_writes % 500 == 0:
            METRICS_LOG.write_text(
                "\n".join(json.dumps({"ts": round(t), "cpu": c, "mem": m})
                          for t, c, m in zip(_long_ts, _long_cpu, _long_mem)) + "\n",
                encoding="utf-8")
        else:
            with METRICS_LOG.open("a", encoding="utf-8") as h:
                h.write(json.dumps({"ts": round(ts), "cpu": cpu, "mem": mem}) + "\n")
        METRICS_LOG.chmod(0o600)
    except OSError:
        pass


def metrics_range(range_key: str) -> dict[str, Any]:
    spans = {"20m": 20 * 60, "2h": 2 * 3600, "2d": 2 * 86400, "7d": 7 * 86400}
    if range_key == "20m":
        return {"points": [{"ts": time.time() - (len(_cpu_hist) - 1 - i) * SAMPLE_EVERY, "cpu": c, "mem": m}
                            for i, (c, m) in enumerate(zip(_cpu_hist, _mem_hist))]}
    cutoff = time.time() - spans.get(range_key, spans["2h"])
    points = [{"ts": t, "cpu": c, "mem": m} for t, c, m in zip(_long_ts, _long_cpu, _long_mem) if t >= cutoff]
    return {"points": points}

# Launchpad links (mirrors the Homepage layout; .internal only, no public names).
# "slug" ties each service to its Authentik Application: grants are memberships
# in the matching `access-<slug>` group, and per-user visibility filters on it.
# Remote desktop of the owner, shown only where the service names its address.
REMOTE_DESKTOP_URL = os.environ.get("REMOTE_DESKTOP_URL", "")

LINKS: list[dict[str, Any]] = [
    {"group": "Network", "items": [
        {"name": "AdGuard Home", "slug": "adguard", "icon": "\U0001F6E1️", "href": "https://adguard.internal", "desc": "DNS filtering and .internal rewrites", "kw": "adguard"},
        {"name": "Headplane", "slug": "headplane", "icon": "\U0001F310", "href": "https://headplane.internal/admin", "desc": "Console VPN: dispositivi, utenti, chiavi, ACL (SSO)", "kw": "headscale"},
        {"name": "Nginx Proxy Manager", "slug": "npm", "icon": "\U0001F500", "href": "https://npm.internal", "desc": "Reverse proxy, aliases, certificates", "kw": "proxy"},
    ]},
    {"group": "Admin", "items": [
        {"name": "Proxmox VE", "slug": "proxmox", "icon": "\U0001F5A5️", "href": "https://proxmox.internal", "desc": "VMs, LXCs, storage", "kw": "proxmox ve"},
        {"name": "PBS", "slug": "pbs", "icon": "\U0001F4BE", "href": "https://pbs.internal", "desc": "Proxmox Backup Server: datastore, verify, restore", "kw": "backup server"},
    ]},
    {"group": "Identity", "items": [
        {"name": "Authentik", "slug": "authentik", "icon": "\U0001FAAA", "href": "https://auth.internal", "desc": "SSO, MFA, proxy providers", "kw": "authentik"},
        {"name": "Trust Portal", "slug": "trust-portal", "icon": "\U0001F4DC", "href": "https://trust.internal", "desc": "Install the internal CA", "kw": "trust"},
    ]},
    {"group": "Monitoring", "items": [
        {"name": "Uptime Kuma", "slug": "uptime-kuma", "icon": "\U0001F4C8", "href": "https://status.internal", "desc": "Health checks and alerting", "kw": "kuma"},
        {"name": "Beszel", "slug": "beszel", "icon": "\U0001F4CA", "href": "https://monitor.internal", "desc": "Host and container metrics", "kw": "beszel"},
        {"name": "Dozzle", "slug": "dozzle", "icon": "\U0001F9FE", "href": "https://logs.internal", "desc": "Live Docker logs", "kw": "dozzle"},
        {"name": "NetAlertX", "slug": "netalertx", "icon": "\U0001F4E1", "href": "https://netalert.internal", "desc": "LAN device inventory", "kw": "netalert"},
        {"name": "Scrutiny", "slug": "scrutiny", "icon": "\U0001F4BD", "href": "https://disks.internal", "desc": "SMART disk health", "kw": "scrutiny"},
        {"name": "ntfy", "slug": "ntfy", "icon": "\U0001F514", "href": "https://alerts.internal", "desc": "Push notifications", "kw": "ntfy"},
    ]},
    {"group": "Critical Data", "items": [
        {"name": "Vaultwarden", "slug": "vaultwarden", "icon": "\U0001F510", "href": "https://pwd.internal", "desc": "Password vault", "kw": "vaultwarden"},
        {"name": "Immich", "slug": "immich", "icon": "\U0001F4F7", "href": "https://foto.internal", "desc": "Photos - protected by PBS + dumps + mirror", "kw": "immich"},
        {"name": "Nextcloud", "slug": "nextcloud", "icon": "☁️", "href": "https://files.internal", "desc": "Personal cloud", "kw": "nextcloud"},
        {"name": "Syncthing", "slug": "syncthing", "icon": "\U0001F501", "href": "https://sync.internal", "desc": "Peer-to-peer sync", "kw": "syncthing"},
        {"name": "Paperless-ngx", "slug": "paperless", "icon": "\U0001F4C4", "href": "https://paper.internal", "desc": "OCR document archive", "kw": "paperless"},
        {"name": "Obsidian Sync", "slug": "obsidian", "icon": "\U0001F5C2️", "href": "https://fauxton.internal/_utils/", "desc": "CouchDB per Self-hosted LiveSync (admin Fauxton via SSO; sync su obsidian.internal)", "kw": "obsidian sync"},
    ]},
    {"group": "Apps", "items": [
        {"name": "Home Assistant", "slug": "home-assistant", "icon": "\U0001F3E1", "href": "https://ha.internal", "desc": "Home automation", "kw": "home assistant"},
        {"name": "Jellyfin", "slug": "jellyfin", "icon": "\U0001F3AC", "href": "https://media.internal", "desc": "Media server", "kw": "jellyfin"},
        {"name": "FreshRSS", "slug": "freshrss", "icon": "\U0001F4F0", "href": "https://rss.internal", "desc": "RSS reader", "kw": "freshrss"},
        {"name": "Karakeep", "slug": "karakeep", "icon": "\U0001F516", "href": "https://bookmarks.internal", "desc": "Bookmarks and archive", "kw": "karakeep"},
        {"name": "SearXNG", "slug": "searxng", "icon": "\U0001F50E", "href": "https://search.internal", "desc": "Private metasearch", "kw": "searxng"},
        {"name": "Forgejo", "slug": "forgejo", "icon": "\U0001F33F", "href": "https://git.internal", "desc": "Git repositories", "kw": "forgejo"},
        # Open WebUI removed 2026-07-31: decommissioned (unguarded direct
        # access to Ollama, open self-signup with no admin ever claimed,
        # no memory/privacy filter/Guardrail -- Hermes and Momo cover the
        # same ground with those guards attached).
        {"name": "Momo", "slug": "momo", "icon": "⚡", "href": "https://momo.internal", "desc": "Assistente della casa: conosce lo stato dei servizi e i tuoi appunti Obsidian, parla italiano, inglese e arabo, e risponde anche su Telegram", "kw": "momo hermes assistente"},
        # RustDesk non ha una pagina web: e' un servizio a porte, non un sito.
        # Sta comunque qui perche' il 2026-08-03 il proprietario ha dovuto
        # CHIEDERE se esisteva -- e un servizio che c'e' da mesi, e' pure
        # sorvegliato da due monitor, ma che nessuno sa di avere, in pratica
        # non ce l'hai. L'href punta alla guida (il tasto "i"), non a una
        # pagina che non esiste: un link che apre il vuoto e' peggio di
        # nessun link.
        {"name": "RustDesk", "slug": "rustdesk", "icon": "🖥", "href": "", "desc": "Schermo remoto: dal Mac, dal telefono o da fuori casa in VPN, comandi il PC Windows. Premi «i» per come si configura", "kw": "rustdesk remoto desktop schermo mac pc"},
    ]},
]
if REMOTE_DESKTOP_URL:
    LINKS[0]["items"].append({"name": "Apache Guacamole", "slug": "npm", "icon": "\U0001F5A5", "href": REMOTE_DESKTOP_URL,
                              "desc": "Desktop remoto", "kw": "guacamole"})


def agent_token() -> str:
    try:
        return Path(AGENT_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def authentik_token() -> str:
    try:
        return Path(AUTHENTIK_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ak_api(path: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[bool, Any]:
    """Minimal client for the Authentik REST API using the scoped svc-dashboard-iam
    token (view/add users, view/change groups, view apps, manage policy bindings
    only — never a superuser token). Never exposed to the browser."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{AUTHENTIK_API}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {authentik_token()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return True, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return False, json.loads(e.read())
        except Exception:
            return False, str(e)
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


def guest_out(raw: str) -> str:
    try:
        return json.loads(raw).get("out-data", "")
    except (json.JSONDecodeError, TypeError):
        return ""


# ---------------------------------------------------------------- host sampler

def _sample_cpu() -> float | None:
    global _prev_cpu
    try:
        parts = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        nums = [int(x) for x in parts]
        idle, total = nums[3] + nums[4], sum(nums)
        if _prev_cpu is None:
            _prev_cpu = (idle, total)
            return None
        didle, dtotal = idle - _prev_cpu[0], total - _prev_cpu[1]
        _prev_cpu = (idle, total)
        if dtotal <= 0:
            return None
        return round(100.0 * (1 - didle / dtotal), 1)
    except (OSError, ValueError, IndexError):
        return None


def _sample_mem() -> float | None:
    try:
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text().splitlines()[:5]:
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
        total, avail = info["MemTotal"], info.get("MemAvailable", info.get("MemFree", 0))
        return round(100.0 * (1 - avail / total), 1)
    except (OSError, ValueError, KeyError):
        return None


def sampler_loop() -> None:
    ticks_per_long = LONG_SAMPLE_EVERY // SAMPLE_EVERY
    tick = 0
    while True:
        c = _sample_cpu()
        m = _sample_mem()
        if c is not None:
            _cpu_hist.append(c)
        if m is not None:
            _mem_hist.append(m)
        tick += 1
        if tick % ticks_per_long == 0 and c is not None and m is not None:
            append_long_sample(c, m)
        time.sleep(SAMPLE_EVERY)


# ---------------------------------------------------------------- data sources

def kuma_health() -> dict[str, Any]:
    code = (
        "import json,sqlite3\n"
        "p='/var/lib/docker/volumes/sovereign-observability_uptime_kuma_data/_data/kuma.db'\n"
        "c=sqlite3.connect(p);c.row_factory=sqlite3.Row\n"
        "rows=[]\n"
        "for m in c.execute('select id,name from monitor where active=1'):\n"
        "  h=c.execute('select status from heartbeat where monitor_id=? order by id desc limit 1',(m['id'],)).fetchone()\n"
        "  rows.append({'name':m['name'],'up':bool(h and h['status']!=0)})\n"
        "print(json.dumps({'active':len(rows),'down':sum(1 for r in rows if not r['up']),'monitors':rows}))\n"
    )
    status, out = run(["pct", "exec", "802", "--", "python3", "-c", code], timeout=25)
    try:
        return json.loads(out)
    except (json.JSONDecodeError, TypeError):
        return {"active": None, "down": None, "monitors": [], "error": True}


def guests() -> list[dict[str, Any]]:
    status, out = run(["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"], timeout=25)
    try:
        rows = json.loads(out)
        return [{
            "vmid": r.get("vmid"), "name": r.get("name", ""), "type": r.get("type"),
            "status": r.get("status"), "cpu": round(100 * float(r.get("cpu") or 0), 1),
            "mem_pct": round(100 * (r.get("mem") or 0) / (r.get("maxmem") or 1), 1),
            "uptime": r.get("uptime") or 0,
            "node": r.get("node", ""), "maxcpu": r.get("maxcpu"),
            "mem": r.get("mem"), "maxmem": r.get("maxmem"),
            "disk": r.get("disk"), "maxdisk": r.get("maxdisk"),
        } for r in sorted(rows, key=lambda x: x.get("vmid", 0))]
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


def storages() -> list[dict[str, Any]]:
    status, out = run(["pvesh", "get", "/nodes/pve/storage", "--output-format", "json"], timeout=25)
    try:
        rows = json.loads(out)
        result = []
        for r in rows:
            total = r.get("total") or 0
            if not r.get("active") or total <= 0:
                continue
            result.append({"name": r.get("storage"), "used_pct": round(100 * (r.get("used") or 0) / total, 1),
                           "used": r.get("used") or 0, "total": total})
        return sorted(result, key=lambda x: -x["total"])[:4]
    except (json.JSONDecodeError, TypeError):
        return []


def immich_and_mirror() -> dict[str, Any]:
    script = r'''
import json,glob,os,time
out={}
try:
    import subprocess
    r=subprocess.run(["bash","-lc","curl -fsS --max-time 6 http://127.0.0.1:2283/api/server/ping"],capture_output=True,text=True,timeout=12)
    out["immich_ping"]= '"res":"pong"' in r.stdout
except Exception:
    out["immich_ping"]=False
root="/root/sovereign-secrets/immich-protection"
dumps=sorted(glob.glob(root+"/daily/immich-db-*.sql.gz"),key=os.path.getmtime)
out["protection_dump_age_h"]=round((time.time()-os.path.getmtime(dumps[-1]))/3600,1) if dumps else None
sums=sorted(glob.glob(root+"/daily/summary-*.json"),key=os.path.getmtime)
if sums:
    s=json.load(open(sums[-1])); out["photos_bytes"]=s.get("total_bytes"); out["files"]=s.get("file_count")
st="/root/sovereign-secrets/immich-windows/state/last-mirror.json"
if os.path.exists(st):
    d=json.load(open(st)); c=d.get("created_utc")
    age=None
    if c:
        try:
            from datetime import datetime,timezone
            w=datetime.strptime(c,"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age=round((datetime.now(timezone.utc)-w).total_seconds()/3600,1)
        except Exception: pass
    out["mirror"]={"configured":True,"age_h":age,"snapshot":d.get("snapshot_id"),"check":d.get("check_result")}
else:
    out["mirror"]={"configured":False}
try:
    for line in open("/opt/sovereign-homelab/stacks/immich/.env"):
        if line.startswith("IMMICH_VERSION="):
            out["version"]=line.split("=",1)[1].strip(); break
except Exception: pass
print(json.dumps(out))
'''
    status, raw = run(["qm", "guest", "exec", "811", "--", "python3", "-c", script], timeout=40)
    try:
        data = json.loads(guest_out(raw) or "{}")
    except (json.JSONDecodeError, TypeError):
        return {"immich_ping": False, "mirror": {"configured": False}, "error": True}
    try:
        data["update"] = immich_update_public(data.get("version"))
    except Exception:  # noqa: BLE001
        pass
    return data


def pbs_latest() -> dict[str, str]:
    status, out = run(["pvesm", "list", PBS_STORAGE, "--content", "backup"], timeout=45)
    latest: dict[str, tuple[datetime, str]] = {}
    for m in re.finditer(r"(?:ct|vm)/(\d+)/(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", out):
        vmid, stamp = m.groups()
        v = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if vmid not in latest or v > latest[vmid][0]:
            latest[vmid] = (v, stamp)
    return {k: v[1] for k, v in latest.items()}


def scrutiny_disks() -> list[dict[str, Any]]:
    """Read disk temperature + health from Scrutiny (no auth, read-only)."""
    try:
        req = urllib.request.Request("http://192.0.2.14:8085/api/summary")
        with urllib.request.urlopen(req, timeout=12) as r:
            summ = json.load(r).get("data", {}).get("summary", {})
        out = []
        for wwn, d in summ.items():
            dev = d.get("device", {})
            smart = d.get("smart", {})
            out.append({
                "name": dev.get("device_name") or wwn[-8:],
                "model": (dev.get("model_name") or "")[:22],
                "temp": smart.get("temp"),
                "status": "passed" if dev.get("device_status", 0) == 0 else "failed",
            })
        return sorted(out, key=lambda x: str(x["name"]))
    except Exception:
        return []


def app_status() -> list[dict[str, Any]]:
    try:
        req = urllib.request.Request(f"{AGENT_URL}/status", headers={"Authorization": f"Bearer {agent_token()}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r).get("apps", [])
    except Exception:
        return []


def overview(force: bool = False) -> dict[str, Any]:
    # Serve-from-cache-first: a background warmer keeps the cache fresh, so the
    # request path returns instantly (no 10s cold start on first page load).
    with _lock:
        if not force and _cache["data"]:
            data = dict(_cache["data"])
            data["cpu_hist"] = list(_cpu_hist)
            data["mem_hist"] = list(_mem_hist)
            data["jobs"] = jobs_public()
            return data
    data = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "guests": guests(),
        "kuma": kuma_health(),
        "immich": immich_and_mirror(),
        "pbs": pbs_latest(),
        "apps": app_status(),
        "storages": storages(),
        "disks": scrutiny_disks(),
        "audit": audit_tail(),
        "links": LINKS,
        "sample_every": SAMPLE_EVERY,
        "retention": RETENTION,
        "guest_power": GUEST_POWER_ALLOW,
    }
    with _lock:
        _cache["data"] = data
        _cache["ts"] = time.time()
    data = dict(data)
    data["cpu_hist"] = list(_cpu_hist)
    data["mem_hist"] = list(_mem_hist)
    data["jobs"] = jobs_public()
    return data


def _norm(s: str) -> str:
    """Lowercase and drop everything outside [a-z0-9] — the Python twin of the
    page's norm(), so a tile matches its Kuma monitor whether the names use
    spaces, hyphens or neither."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def overview_for(w: dict[str, Any]) -> dict[str, Any]:
    """Shape the overview payload by role: admins get everything; normal users
    get only their granted services plus an overall up/down summary — no host
    internals, no backup state, no audit, no jobs."""
    data = overview()
    data["me"] = {"username": w["username"], "is_admin": w["is_admin"],
                  "apps": sorted(w["apps"]) if w["apps"] is not None else None,
                  "via": w["via"]}
    if w["is_admin"]:
        return data
    slugs = w["apps"] or set()
    links = []
    for g in data["links"]:
        items = [it for it in g["items"] if it.get("slug") in slugs]
        if items:
            links.append({"group": g["group"], "items": items})
    # Same normalisation the page JS uses (norm/kwHit): Kuma's monitor names
    # follow no single convention ("Obsidian Sync" but "app-home-assistant"),
    # so a raw substring test silently dropped a user's monitor -- and with it
    # their up/down count -- whenever kw and the monitor name disagreed on
    # hyphen vs space.
    kws = {_norm(it["kw"]) for g in links for it in g["items"]}
    mons = [m for m in data["kuma"].get("monitors", [])
            if any(k in _norm(m["name"]) for k in kws)]
    return {"generated": data["generated"], "me": data["me"], "links": links,
            "kuma": {"active": len(mons), "down": sum(1 for m in mons if not m["up"]),
                     "monitors": mons},
            "sample_every": data["sample_every"],
            "guests": [], "storages": [], "disks": [], "audit": [], "apps": [],
            "guest_power": {}, "pbs": {}, "immich": {"immich_ping": True, "mirror": {}},
            "cpu_hist": [], "mem_hist": [], "jobs": {}, "retention": ""}


# ------------------------------------------------------------ IAM console
# Thin read/write layer over Authentik's own API (the real IAM/LDAP backend).
# svc-dashboard-iam only has: view/add user, view/change group, view app,
# add/view/change policybinding — never superuser, never a password reset on
# an existing account, never delete.

BREAK_GLASS_USERS = {"akadmin", "homeowner", "svc-ldap", "svc-dashboard-iam"}
HIDDEN_USER_PREFIXES = ("ak-outpost-",)

# Cached authorization snapshot from Authentik (users, groups, app bindings).
# Serves both the RBAC checks on every request and the IAM console. On fetch
# failure the last good snapshot is served (Authentik being down also blocks
# NPM's forward-auth, so no new SSO request can arrive without it anyway).
_authz_cache: dict[str, Any] = {"ts": 0.0, "snap": None}
_authz_lock = threading.Lock()


def _authz_fetch() -> dict[str, Any] | None:
    # NOTE: deliberately no /core/applications/ list call — Authentik policy-
    # filters that list per requesting user, so the scoped service account
    # would see nothing once every app is bound to its access group. The app
    # catalog is LINKS (the dashboard owns it) and a grant is simply
    # membership in the matching `access-<slug>` group.
    ok_u, users = ak_api("/core/users/?page_size=200&ordering=username")
    ok_g, groups = ak_api("/core/groups/?page_size=200&ordering=name&include_users=true")
    if not (ok_u and ok_g):
        return None
    ulist, glist = users.get("results", []), groups.get("results", [])
    user_by_pk = {u["pk"]: u["username"] for u in ulist}
    group_members = {g["name"]: {user_by_pk[pk] for pk in (g.get("users") or []) if pk in user_by_pk}
                     for g in glist}
    group_pk_by_name = {g["name"]: g["pk"] for g in glist}
    user_groups = {u["username"]: {g["name"] for g in (u.get("groups_obj") or [])} for u in ulist}
    users_info = {u["username"]: {"pk": u["pk"], "name": u.get("name", ""), "email": u.get("email", ""),
                                   "is_active": u.get("is_active", True), "type": u.get("type", "")}
                  for u in ulist}
    catalog = [{"name": it["name"], "slug": it["slug"], "url": it["href"]}
               for g in LINKS for it in g["items"]]
    return {"users": users_info, "user_groups": user_groups,
            "group_members": group_members, "group_pks": group_pk_by_name,
            "apps": catalog}


def authz_snapshot(force: bool = False) -> dict[str, Any] | None:
    now = time.time()
    with _authz_lock:
        if not force and _authz_cache["snap"] is not None and now - _authz_cache["ts"] < 60:
            return _authz_cache["snap"]
    snap = _authz_fetch()
    with _authz_lock:
        if snap is not None:
            _authz_cache["ts"], _authz_cache["snap"] = now, snap
        return _authz_cache["snap"]


def authz_invalidate() -> None:
    with _authz_lock:
        _authz_cache["ts"] = 0.0


def user_app_slugs(username: str, snap: dict[str, Any]) -> set[str]:
    ug = snap["user_groups"].get(username, set())
    return {g[len("access-"):] for g in ug if g.startswith("access-")}


def who(handler: Any) -> dict[str, Any] | None:
    """Resolve the authenticated identity of a request, or None.

    Identity is only ever accepted from (a) localhost — break-glass admin so
    the host root can always reach the API even with Authentik down — or
    (b) the trusted NPM proxy, which performs the Authentik forward-auth login
    before any request reaches this port and asserts X-authentik-username.
    Roles/grants come from the Authentik snapshot, never from client headers.
    """
    ip = handler.client_address[0]
    if ip in {"127.0.0.1", "::1"}:
        return {"username": "root-console", "is_admin": True, "apps": None, "via": "console"}
    if ip in TRUSTED_PROXIES:
        u = (handler.headers.get("X-authentik-username") or "").strip()[:150]
        if u:
            snap = authz_snapshot()
            if snap is None:
                return {"username": u, "is_admin": False, "apps": set(), "via": "sso"}
            if ADMIN_GROUPS & snap["user_groups"].get(u, set()):
                return {"username": u, "is_admin": True, "apps": None, "via": "sso"}
            return {"username": u, "is_admin": False, "apps": user_app_slugs(u, snap), "via": "sso"}
    return None


# ===== VPN self-service onboarding (Headscale) =====
# Admin-only: mint a single-use pre-auth key so someone OUTSIDE the LAN can join
# the tailnet. login_server is the PUBLIC URL (a remote colleague cannot reach
# headscale.internal). 'person' = durable household device under user 'casa'
# (group:owners ACL: full home access). 'guest' = ephemeral device under user
# 'ospite' (group:guests ACL: ONLY DNS + the NPM web edge, every app there is
# still SSO-gated — never the raw LAN, never the exit node). Only casa/ospite
# devices are listed/revocable here — infra nodes (router, exit) untouchable.
HEADSCALE_LXC = "801"
HEADSCALE_USER_ID = "1"        # 'casa'  (household)
HEADSCALE_GUEST_USER_ID = "2"  # 'ospite' (guests, restricted ACL)
HEADSCALE_PERSONAL_USERS = {"casa", "ospite"}
HEADSCALE_LOGIN_SERVER = "https://vpn.example.com"


def _hs(args: list[str], timeout: int = 30) -> tuple[int, str]:
    return run(["pct", "exec", HEADSCALE_LXC, "--", "docker", "exec", "headscale",
                "headscale", *args], timeout=timeout)


def _hs_nodes() -> list[dict[str, Any]]:
    s, out = _hs(["nodes", "list", "--output", "json"], timeout=25)
    try:
        return json.loads(out) if s == 0 else []
    except (json.JSONDecodeError, TypeError):
        return []


def vpn_public() -> dict[str, Any]:
    """Personal VPN devices for the admin IAM view. Never raises."""
    try:
        nodes = _hs_nodes()
    except Exception:  # noqa: BLE001
        return {"ok": False, "devices": [], "login_server": HEADSCALE_LOGIN_SERVER}
    devices = [{"id": n.get("id"), "name": n.get("given_name") or n.get("name"),
                "online": bool(n.get("online")), "ephemeral": bool(n.get("ephemeral")),
                "guest": (n.get("user") or {}).get("name") == "ospite"}
               for n in nodes if (n.get("user") or {}).get("name") in HEADSCALE_PERSONAL_USERS]
    return {"ok": True, "devices": devices, "login_server": HEADSCALE_LOGIN_SERVER}


def do_vpn_invite(actor: str, name: str, kind: str) -> tuple[bool, Any]:
    label = re.sub(r"[^\w \-]", "", name or "").strip()[:40] or "dispositivo"
    ephemeral = (kind == "guest")
    # guests land under the 'ospite' user -> group:guests ACL (web edge + DNS
    # only); household devices under 'casa' -> group:owners (full home access)
    user_id = HEADSCALE_GUEST_USER_ID if ephemeral else HEADSCALE_USER_ID
    args = ["preauthkeys", "create", "--user", user_id, "--expiration", "24h"]
    if ephemeral:
        args.append("--ephemeral")
    args += ["--output", "json"]
    s, out = _hs(args, timeout=30)
    try:
        key = (json.loads(out) or {}).get("key")
    except (json.JSONDecodeError, TypeError):
        key = None
    if not key:
        return False, f"creazione chiave VPN fallita: {out[-150:]}"
    cmd = f"tailscale up --login-server {HEADSCALE_LOGIN_SERVER} --authkey {key}"
    # audited once by the generic POST dispatcher (it picks up p["name"] as target)
    return True, {"vpn": True, "label": label, "kind": kind, "ephemeral": ephemeral,
                  "login_server": HEADSCALE_LOGIN_SERVER, "authkey": key, "command": cmd,
                  "expires": "24 ore"}


def do_vpn_revoke(actor: str, node_id: str) -> tuple[bool, str]:
    try:
        nid = int(node_id)
    except (ValueError, TypeError):
        return False, "id dispositivo non valido"
    match = next((n for n in _hs_nodes() if n.get("id") == nid), None)
    if not match:
        return False, "dispositivo non trovato"
    if (match.get("user") or {}).get("name") not in HEADSCALE_PERSONAL_USERS:
        return False, "solo i dispositivi personali possono essere rimossi da qui"
    s, out = _hs(["nodes", "delete", "-i", str(nid), "--force"], timeout=30)
    ok = s == 0
    # audited once by the generic POST dispatcher (it picks up p["node_id"] as target)
    return ok, ("dispositivo rimosso dalla VPN" if ok else f"rimozione fallita: {out[-150:]}")


def iam_data() -> dict[str, Any]:
    snap = authz_snapshot(force=True)
    if snap is None:
        return {"error": True, "users": [], "groups": [], "apps": []}
    users = []
    for uname in sorted(snap["users"]):
        if uname.startswith(HIDDEN_USER_PREFIXES):
            continue
        info = snap["users"][uname]
        groups = sorted(snap["user_groups"].get(uname, set()))
        users.append({"username": uname, "name": info["name"], "email": info["email"],
                      "is_active": info["is_active"], "groups": groups,
                      "is_admin": bool(ADMIN_GROUPS & set(groups)),
                      "apps": sorted(user_app_slugs(uname, snap)),
                      "protected": uname in BREAK_GLASS_USERS})
    apps = [{"name": a["name"], "slug": a["slug"],
             "users": sorted(snap["group_members"].get(f"access-{a['slug']}", set()))}
            for a in snap["apps"] if a["slug"] != "sovereign-dashboard"]
    return {"users": users, "groups": sorted(snap["group_members"]), "apps": apps,
            "deprov": deprov_pending_public(), "vpn": vpn_public()}


def iam_self(username: str) -> dict[str, Any]:
    snap = authz_snapshot()
    if snap is None:
        return {"self": True, "error": True, "username": username, "apps": [], "all_apps": []}
    info = snap["users"].get(username, {})
    return {"self": True, "username": username, "name": info.get("name", ""),
            "email": info.get("email", ""),
            "groups": sorted(snap["user_groups"].get(username, set())),
            "apps": sorted(user_app_slugs(username, snap)),
            "all_apps": [{"name": a["name"], "slug": a["slug"]}
                          for a in snap["apps"] if a["slug"] != "sovereign-dashboard"]}


def _find_user_pk(username: str) -> int | None:
    ok, res = ak_api(f"/core/users/?username={urllib.parse.quote(username)}")
    if ok and res.get("results"):
        return res["results"][0]["pk"]
    return None


def do_iam_create_user(username: str, name: str, email: str, password: str,
                        actor: str, reason: str) -> tuple[bool, str]:
    username = re.sub(r"[^a-zA-Z0-9._-]", "", username)[:64]
    if not username or not password or len(password) < 8:
        return False, "username e password (min 8 caratteri) sono obbligatori"
    ok, res = ak_api("/core/users/", "POST", {
        "username": username, "name": name or username, "email": email,
        "is_active": True, "path": "users",
    })
    if not ok:
        return False, str(res.get("username") or res.get("email") or res)
    pk = res["pk"]
    ok2, res2 = ak_api(f"/core/users/{pk}/set_password/", "POST", {"password": password})
    if not ok2:
        return False, f"utenza creata ma password non impostata: {res2}"
    print(f"[iam] utenza '{username}' creata da {actor}: {reason}")
    # The password is deliberately NOT in this email: it travels through an
    # external mail provider, so it is handed over in person instead.
    notify_user(username, "🎉 Il tuo account Sovereign è pronto", (
        f"È stato creato il tuo account personale sul Sovereign Homelab.\n\n"
        f"Nome utente: {username}\n"
        f"La password te la comunica {actor} di persona: per sicurezza non viaggia mai via email.\n\n"
        f"Entra da: https://dash.internal\n"
        f"Lo stesso nome utente e la stessa password valgono su tutti i servizi a cui ti verrà dato accesso.\n"
        f"Puoi cambiare la password quando vuoi dalla dashboard, sezione IAM."
    ), "#059669", email=email)
    return True, f"utenza '{username}' creata; stessa password valida su LDAP e ovunque sia collegato"


def do_iam_grant_access(username: str, app_slug: str, actor: str, reason: str) -> tuple[bool, str]:
    ok_u, u = ak_api(f"/core/users/?username={username}")
    if not ok_u or not u.get("results"):
        return False, "utente non trovato"
    user_pk = u["results"][0]["pk"]
    ok_a, a = ak_api(f"/core/applications/{app_slug}/")
    if not ok_a:
        return False, "app non trovata"
    group_name = f"access-{app_slug}"
    ok_g, g = ak_api(f"/core/groups/?name={group_name}")
    if ok_g and g.get("results"):
        group_pk = g["results"][0]["pk"]
    else:
        ok_gc, gc = ak_api("/core/groups/", "POST", {"name": group_name})
        if not ok_gc:
            return False, f"impossibile creare il gruppo di accesso: {gc}"
        group_pk = gc["pk"]
        ok_b, bindings = ak_api("/policies/bindings/?page_size=200")
        already = any(b.get("target") == a["pk"] and b.get("group") == group_pk
                      for b in (bindings.get("results", []) if ok_b else []))
        if not already:
            ak_api("/policies/bindings/", "POST",
                   {"target": a["pk"], "group": group_pk, "enabled": True, "order": 0})
    ok_add, _ = ak_api(f"/core/groups/{group_pk}/add_user/", "POST", {"pk": user_pk})
    if not ok_add:
        return False, "impossibile aggiungere l'utente al gruppo di accesso"
    authz_invalidate()
    deprov_cancel(username, app_slug)  # re-granted within grace -> keep the account
    print(f"[iam] {actor} ha concesso a '{username}' accesso a '{app_slug}': {reason}")
    app_name, app_url = _app_meta(app_slug)
    notify_user(username, f"✅ Ora hai accesso a {app_name}", (
        f"Ti è stato dato accesso a {app_name}.\n\n"
        + (f"Indirizzo: {app_url}\n" if app_url else "")
        + "Entra con il tuo nome utente e la tua password di sempre: il servizio ti riconosce da solo.\n"
          "Se è la prima volta, il tuo account sul servizio viene creato al primo accesso."
    ), "#059669")
    return True, f"'{username}' ora ha accesso a '{a.get('name', app_slug)}' (stessa password LDAP)"


def do_iam_revoke_access(username: str, app_slug: str, actor: str) -> tuple[bool, str]:
    if username in BREAK_GLASS_USERS:
        return False, f"'{username}' è protetto: il suo accesso non si revoca da qui"
    snap = authz_snapshot(force=True)
    if snap is None:
        return False, "Authentik non raggiungibile"
    group_name = f"access-{app_slug}"
    group_pk = snap["group_pks"].get(group_name)
    user_pk = snap["users"].get(username, {}).get("pk")
    if group_pk is None or user_pk is None:
        return False, "utente o gruppo di accesso non trovato"
    ok, res = ak_api(f"/core/groups/{group_pk}/remove_user/", "POST", {"pk": user_pk})
    if not ok:
        return False, f"revoca fallita: {res}"
    authz_invalidate()
    deprov_schedule(username, app_slug, actor, "accesso revocato")
    app_name, _ = _app_meta(app_slug)
    notify_user(username, f"🚫 Accesso a {app_name} rimosso", (
        f"Il tuo accesso a {app_name} è stato rimosso.\n\n"
        f"Il tuo account personale e gli altri servizi restano attivi.\n"
        f"Se pensi sia un errore, puoi chiedere di nuovo l'accesso dalla dashboard "
        f"(https://dash.internal), sezione IAM → Chiedi accesso."
    ), "#dc2626")
    return True, (f"accesso a '{app_slug}' revocato per '{username}'; "
                  f"l'account sul servizio verrà rimosso fra {DEPROV_GRACE_DAYS} giorni "
                  f"(riassegna l'accesso per annullare)")


def do_iam_delete_user(username: str, actor: str) -> tuple[bool, str]:
    if username in BREAK_GLASS_USERS or username.startswith(HIDDEN_USER_PREFIXES):
        return False, "account protetto: non eliminabile dalla dashboard"
    snap = authz_snapshot(force=True)
    slugs = sorted(user_app_slugs(username, snap)) if snap else []
    pk = _find_user_pk(username)
    if pk is None:
        return False, "utente non trovato"
    # Grab the address while the identity still exists; after the DELETE there
    # is nothing left in Authentik to look it up from.
    email, _ = _user_email(username)
    ok, res = ak_api(f"/core/users/{pk}/", "DELETE")
    if not ok:
        return False, f"eliminazione fallita: {res}"
    authz_invalidate()
    notify_user(username, "Il tuo account è stato chiuso", (
        f"Il tuo account sul Sovereign Homelab è stato eliminato da {actor}.\n\n"
        f"Da adesso non potrai più accedere ai servizi. Gli account che avevi sui "
        f"singoli servizi verranno rimossi entro {DEPROV_GRACE_DAYS} giorni.\n\n"
        f"Se si tratta di un errore, contatta subito l'amministratore."
    ), "#dc2626", email=email)
    # Deleting the identity also schedules cleanup of every service account it
    # had, after the grace window (so files aren't yanked instantly).
    for slug in slugs:
        deprov_schedule(username, slug, actor, "utenza eliminata")
    extra = f" · {len(slugs)} account su servizi pianificati per la rimozione fra {DEPROV_GRACE_DAYS}g" if slugs else ""
    return True, f"utenza '{username}' eliminata definitivamente{extra}"


# ------------------------------------------------------------ deprovisioning
# On revoke/delete, the service account auto-created via OIDC is scheduled for
# removal after DEPROV_GRACE_DAYS. Break-glass users are never scheduled. A
# background worker performs the deletion once the grace window passes; a fresh
# grant before then cancels the pending entry.

def _deprov_read() -> list[dict[str, Any]]:
    try:
        return [json.loads(x) for x in DEPROV_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        return []


def _deprov_write(rows: list[dict[str, Any]]) -> None:
    DEPROV_LOG.parent.mkdir(parents=True, exist_ok=True)
    DEPROV_LOG.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    try:
        DEPROV_LOG.chmod(0o600)
    except OSError:
        pass


def deprov_schedule(username: str, slug: str, actor: str, reason: str) -> None:
    if username in BREAK_GLASS_USERS:
        return
    with _lock:
        rows = [r for r in _deprov_read() if not (r["user"] == username and r["slug"] == slug)]
        rows.append({"user": username, "slug": slug, "due": time.time() + DEPROV_GRACE_DAYS * 86400,
                     "actor": actor, "reason": reason})
        _deprov_write(rows)


def deprov_cancel(username: str, slug: str) -> None:
    with _lock:
        rows = _deprov_read()
        keep = [r for r in rows if not (r["user"] == username and r["slug"] == slug)]
        if len(keep) != len(rows):
            _deprov_write(keep)


def deprov_pending_public() -> list[dict[str, Any]]:
    now = time.time()
    return [{"user": r["user"], "slug": r["slug"],
             "days_left": max(0, round((r["due"] - now) / 86400, 1))}
            for r in _deprov_read()]


def _deprov_nextcloud(uid: str) -> tuple[bool, str]:
    # Nextcloud uid == preferred_username for OIDC users; never the admin uid.
    if uid == "admin":
        return False, "salvato: 'admin' è l'account locale, non si elimina"
    status, out = run(["qm", "guest", "exec", "812", "--", "bash", "-lc",
                       f"docker exec -u www-data nextcloud-aio-nextcloud php occ user:delete {uid}"], timeout=60)
    o = guest_out(out)
    return ("deleted" in o.lower() or "the specified user was deleted" in o.lower()), o[:160]


def _deprov_forgejo(uid: str) -> tuple[bool, str]:
    status, out = run(["pct", "exec", "803", "--", "docker", "exec", "-u", "1000", "forgejo",
                       "forgejo", "admin", "user", "delete", "--username", uid, "--purge"], timeout=60)
    return (status == 0), (out or "")[:160]


# For the sacred Immich (and any service without a safe CLI delete) we NEVER
# script a deletion — we email the admin to remove the account by hand.
DEPROV_HANDLERS = {"nextcloud": _deprov_nextcloud, "forgejo": _deprov_forgejo}


def deprov_run_due() -> None:
    """Process pending deprovisions whose grace window has elapsed. Re-checks
    that access is still revoked before deleting (a re-grant cancels it)."""
    now = time.time()
    rows = _deprov_read()
    due = [r for r in rows if r["due"] <= now]
    if not due:
        return
    snap = authz_snapshot(force=True)
    remaining = [r for r in rows if r["due"] > now]
    for r in due:
        user, slug = r["user"], r["slug"]
        # Still revoked? If the user was re-granted (or deleted entirely and
        # re-created with access), skip the deletion.
        if snap and slug in user_app_slugs(user, snap):
            continue
        handler = DEPROV_HANDLERS.get(slug)
        if handler is None:
            notify_email(f"🧹 Deprovision manuale: {user} su {slug}",
                          f"L'accesso di '{user}' a '{slug}' è stato revocato oltre {DEPROV_GRACE_DAYS}g fa.\n"
                          f"Questo servizio non ha una cancellazione automatica sicura: rimuovi l'account "
                          f"manualmente se presente. (Immich e simili non vengono mai toccati da script.)", "#d97706")
            ok, detail = True, "manuale (email inviata)"
        else:
            ok, detail = handler(user)
        audit({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "actor": "deprovision",
               "op": "deprovision", "target": f"{user}@{slug}", "reason": r.get("reason", ""),
               "result": "ok" if ok else "error", "detail": detail if not ok else ""})
        if ok:
            notify_email(f"🧹 Account rimosso: {user} su {slug}",
                          f"'{user}' non aveva più accesso a '{slug}' da oltre {DEPROV_GRACE_DAYS}g; "
                          f"l'account è stato rimosso.\n{detail}", "#059669")
        else:
            # keep it for a retry next cycle
            remaining.append(r)
            notify_email(f"⚠️ Deprovision fallito: {user} su {slug}",
                          f"Riproverò al prossimo ciclo.\nDettaglio: {detail}", "#dc2626")
    with _lock:
        _deprov_write(remaining)


def deprovision_worker() -> None:
    while True:
        time.sleep(6 * 3600)
        try:
            deprov_run_due()
        except Exception as exc:  # noqa: BLE001
            print(f"deprovision worker error: {exc}")


def do_iam_set_active(username: str, active: bool, actor: str) -> tuple[bool, str]:
    if username in BREAK_GLASS_USERS or username.startswith(HIDDEN_USER_PREFIXES):
        return False, "account protetto: non modificabile dalla dashboard"
    pk = _find_user_pk(username)
    if pk is None:
        return False, "utente non trovato"
    # Read the address before the change, so a user being disabled is still
    # reachable in the snapshot when the notice goes out.
    email, _ = _user_email(username)
    ok, res = ak_api(f"/core/users/{pk}/", "PATCH", {"is_active": bool(active)})
    if not ok:
        return False, f"modifica fallita: {res}"
    authz_invalidate()
    if active:
        notify_user(username, "✅ Il tuo account è stato riattivato", (
            "Il tuo account sul Sovereign Homelab è di nuovo attivo.\n\n"
            "Puoi rientrare da https://dash.internal con le credenziali di sempre."
        ), "#059669", email=email)
    else:
        notify_user(username, "⏸️ Il tuo account è stato sospeso", (
            "Il tuo account sul Sovereign Homelab è stato temporaneamente sospeso: "
            "per ora non potrai accedere ai servizi.\n\n"
            "I tuoi dati restano al loro posto. Per chiarimenti rivolgiti all'amministratore."
        ), "#d97706", email=email)
    return True, f"utenza '{username}' {'riattivata' if active else 'disattivata'}"


def do_iam_reset_password(username: str, password: str, actor: str) -> tuple[bool, str]:
    if username in BREAK_GLASS_USERS or username.startswith(HIDDEN_USER_PREFIXES):
        return False, "account protetto: reset non permesso da qui"
    if len(password) < 8:
        return False, "password troppo corta (min 8 caratteri)"
    pk = _find_user_pk(username)
    if pk is None:
        return False, "utente non trovato"
    ok, res = ak_api(f"/core/users/{pk}/set_password/", "POST", {"password": password})
    if not ok:
        return False, f"reset fallito: {res}"
    # As with account creation, the new password is handed over in person.
    notify_user(username, "🔑 La tua password è stata reimpostata", (
        f"Un amministratore ({actor}) ha reimpostato la password del tuo account.\n\n"
        f"La nuova password ti viene comunicata di persona: per sicurezza non viaggia mai via email.\n"
        f"Vale subito su tutti i servizi collegati.\n\n"
        f"Se non hai richiesto tu questo cambio, avvisa subito l'amministratore."
    ), "#d97706")
    return True, f"password di '{username}' aggiornata (vale subito anche su LDAP)"


def do_iam_set_admin(username: str, admin: bool, actor: str) -> tuple[bool, str]:
    if username in BREAK_GLASS_USERS or username.startswith(HIDDEN_USER_PREFIXES):
        return False, "account protetto: il suo ruolo non si tocca da qui"
    snap = authz_snapshot(force=True)
    if snap is None:
        return False, "Authentik non raggiungibile"
    group_pk = snap["group_pks"].get("dashboard-admins")
    user_pk = snap["users"].get(username, {}).get("pk")
    if group_pk is None or user_pk is None:
        return False, "utente o gruppo dashboard-admins non trovato"
    verb = "add_user" if admin else "remove_user"
    ok, res = ak_api(f"/core/groups/{group_pk}/{verb}/", "POST", {"pk": user_pk})
    if not ok:
        return False, f"modifica ruolo fallita: {res}"
    authz_invalidate()
    if admin:
        notify_user(username, "🛡️ Sei ora amministratore", (
            "Il tuo account è stato promosso ad amministratore della dashboard.\n\n"
            "Da https://dash.internal vedrai lo stato completo dell'infrastruttura e "
            "potrai gestire utenti e accessi. Usa questo potere con attenzione."
        ), "#7c3aed")
    else:
        notify_user(username, "Ruolo amministratore rimosso", (
            "Il tuo account non è più amministratore della dashboard.\n\n"
            "Continui ad accedere normalmente ai servizi che ti sono stati assegnati."
        ), "#6b7a8d")
    return True, f"'{username}' ora {'È' if admin else 'NON è più'} amministratore della dashboard"


def do_iam_change_my_password(username: str, password: str) -> tuple[bool, str]:
    if len(password) < 8:
        return False, "password troppo corta (min 8 caratteri)"
    pk = _find_user_pk(username)
    if pk is None:
        return False, "utente non trovato"
    ok, res = ak_api(f"/core/users/{pk}/set_password/", "POST", {"password": password})
    if not ok:
        return False, f"cambio password fallito: {res}"
    # Self-service change: the notice is what makes a stolen session visible.
    notify_user(username, "🔑 La tua password è stata cambiata", (
        "La password del tuo account Sovereign Homelab è appena stata cambiata.\n\n"
        "Se sei stato tu, non devi fare nulla.\n"
        "Se NON sei stato tu, avvisa subito l'amministratore: qualcuno potrebbe "
        "aver avuto accesso al tuo account."
    ), "#d97706")
    return True, "password aggiornata: vale subito per la dashboard e per tutti i servizi collegati"


def do_iam_request_access(username: str, app_slug: str, message: str) -> tuple[bool, str]:
    app = app_slug.strip()[:60] or "(nessuna app specifica)"
    msg = message.strip()[:800] or "(nessun messaggio)"
    notify_email(f"🔑 Richiesta accesso da {username}",
                  f"Utente: {username}\nApp richiesta: {app}\nMessaggio:\n{msg}\n\n"
                  f"Per concedere: dashboard → IAM → Concedi accesso.", "#7c3aed")
    return True, "richiesta inviata all'amministratore via email"


# ---------------------------------------------------------------- actions

RELAY_URL = os.environ.get("DASH_RELAY_URL", "http://192.0.2.12:8099/report")
RELAY_TOKEN_FILE = os.environ.get("DASH_RELAY_TOKEN_FILE", "/root/sovereign-secrets/alert-relay-token")
ESTATE_TOKEN_FILE = os.environ.get("DASH_ESTATE_TOKEN_FILE",
                                   "/root/sovereign-secrets/dashboard/estate-read-token")
RETENTION = "keep-daily=7, keep-weekly=4, keep-monthly=6 (auto-prune dopo ogni backup riuscito)"

# Background job registry: at most one job per key ("mirror", "pbs-<vmid>").
_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()


def relay_token() -> str:
    try:
        return Path(RELAY_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def estate_token() -> str:
    """Shared secret that lets Hermes read the estate snapshot. Read-only."""
    try:
        return Path(ESTATE_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def notify_email(subject: str, text: str, color: str = "#059669") -> None:
    """Best-effort outcome email through the alert relay. Never raises."""
    token = relay_token()
    if not token:
        print("relay token missing; outcome email skipped")
        return
    html_body = (
        f'<div style="font-family:Segoe UI,Arial,sans-serif;background:#06080b;color:#e5e7eb;padding:22px">'
        f'<div style="max-width:560px;margin:auto;background:#0d1218;border:1px solid #1f2937;'
        f'border-left:4px solid {color};border-radius:10px;overflow:hidden">'
        f'<div style="background:{color};padding:16px 22px;color:#fff;font-size:18px;font-weight:800">{subject}</div>'
        f'<div style="padding:16px 22px;font-size:14px;line-height:1.7;white-space:pre-line">{text}</div>'
        f'<div style="padding:12px 22px;background:#06080b;color:#6b7a8d;font-size:12px;border-top:1px solid #1f2937">'
        f'Sovereign Homelab &middot; master dashboard</div></div></div>'
    )
    payload = json.dumps({"subject": subject, "text": subject + "\n\n" + text, "html": html_body}).encode()
    req = urllib.request.Request(RELAY_URL, data=payload, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as exc:  # noqa: BLE001
        print(f"outcome email failed: {exc}")


def _app_meta(slug: str) -> tuple[str, str]:
    """Human name and launch URL for an app slug, falling back to the slug."""
    for item in LINKS:
        if item.get("slug") == slug:
            return item.get("name", slug), item.get("href", "")
    return slug, ""


def _user_email(username: str) -> tuple[str, str]:
    """(email, display name) for a user, from the cached Authentik snapshot."""
    snap = authz_snapshot()
    info = (snap or {}).get("users", {}).get(username, {})
    return info.get("email", ""), info.get("name", "") or username


def notify_user(username: str, subject: str, body: str, color: str = "#059669",
                email: str = "") -> None:
    """Tell a person about a change to their own account. Never raises.

    Distinct from notify_email(), which reports to the estate owner. Silently
    does nothing when the user has no address on file — an account without an
    email is normal here and must not break the IAM operation that triggered it.
    `email` overrides the lookup, for the moment a user is created and the
    cached snapshot does not know them yet.
    """
    looked_up, display = _user_email(username)
    email = email or looked_up
    if not email:
        print(f"[iam] nessuna email per '{username}': notifica saltata")
        return
    token = relay_token()
    if not token:
        print("relay token missing; user notification skipped")
        return
    greeting = f"Ciao {display},"
    text = f"{greeting}\n\n{body}\n\n— Sovereign Homelab"
    html_body = (
        f'<div style="font-family:Segoe UI,Arial,sans-serif;background:#06080b;color:#e5e7eb;padding:22px">'
        f'<div style="max-width:560px;margin:auto;background:#0d1218;border:1px solid #1f2937;'
        f'border-left:4px solid {color};border-radius:10px;overflow:hidden">'
        f'<div style="background:{color};padding:16px 22px;color:#fff;font-size:18px;font-weight:800">'
        f'{html.escape(subject)}</div>'
        f'<div style="padding:16px 22px;font-size:14px;line-height:1.7;white-space:pre-line">'
        f'{html.escape(greeting)}\n\n{html.escape(body)}</div>'
        f'<div style="padding:12px 22px;background:#06080b;color:#6b7a8d;font-size:12px;border-top:1px solid #1f2937">'
        f'Sovereign Homelab &middot; messaggio automatico, non rispondere</div></div></div>'
    )
    url = RELAY_URL.rsplit("/", 1)[0] + "/notify"
    payload = json.dumps({"to": email, "subject": subject, "text": text, "html": html_body}).encode()
    req = urllib.request.Request(url, data=payload, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {token}"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
        print(f"[iam] notifica inviata a '{username}'")
    except Exception as exc:  # noqa: BLE001 - a failed email must not fail the action
        print(f"user notification failed for '{username}': {exc}")


def suppress_monitor(match: str, minutes: int) -> None:
    """Pause/resume a Kuma alert around a deliberate VM stop/start (best-effort)."""
    token = relay_token()
    if not token or not RELAY_URL:
        return
    url = RELAY_URL.rsplit("/", 1)[0] + "/suppress"
    data = json.dumps({"match": match, "minutes": minutes}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:  # noqa: BLE001
        print(f"suppression call failed: {exc}")


def job_start(key: str, label: str) -> bool:
    with _jobs_lock:
        job = _jobs.get(key)
        if job and job.get("state") == "running":
            return False
        _jobs[key] = {"state": "running", "label": label, "started": time.time()}
        return True


def job_end(key: str, ok: bool, detail: str) -> None:
    with _jobs_lock:
        job = _jobs.get(key, {})
        job.update({"state": "ok" if ok else "error", "detail": detail[:300],
                    "ended": time.time(), "duration_s": int(time.time() - job.get("started", time.time()))})
        _jobs[key] = job
    with _lock:
        _cache["ts"] = 0


def jobs_public() -> dict[str, Any]:
    with _jobs_lock:
        return {k: {kk: vv for kk, vv in v.items() if kk != "detail" or v.get("state") == "error"}
                for k, v in _jobs.items()}


def _fmt_dur(seconds: int) -> str:
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else (f"{minutes}m {sec}s" if minutes else f"{sec}s")


def _pbs_worker(vmid: str, actor: str, reason: str) -> None:
    key = f"pbs-{vmid}"
    started = time.time()
    status, out = run(["vzdump", vmid, "--storage", PBS_STORAGE, "--mode", "snapshot", "--node", "pve"],
                      timeout=6 * 3600)
    ok = status == 0 and "finished successfully" in out.lower()
    dur = _fmt_dur(int(time.time() - started))
    tail = out.strip().splitlines()[-1] if out.strip() else ""
    job_end(key, ok, tail)
    if ok:
        notify_email(f"✅ Backup PBS VM{vmid} completato",
                     f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\n"
                     f"Retention: {RETENTION}\nI vecchi snapshot oltre la policy sono stati eliminati automaticamente.",
                     "#059669")
    else:
        notify_email(f"❌ Backup PBS VM{vmid} FALLITO",
                     f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\nUltima riga: {tail}\n"
                     f"Controlla /var/log e la dashboard PBS.", "#dc2626")


def _mirror_worker(actor: str, reason: str) -> None:
    key = "mirror"
    started = time.time()
    status, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                       "systemctl start --no-block sovereign-immich-windows-restic.service && echo started"], timeout=30)
    if "started" not in guest_out(raw):
        job_end(key, False, guest_out(raw)[:200] or "start failed")
        notify_email("❌ Mirror Windows: avvio fallito",
                     f"Attore: {actor}\nMotivo: {reason}\nDettaglio: {guest_out(raw)[:200]}", "#dc2626")
        return
    # Poll until the unit finishes (the run exits cleanly if the PC is offline).
    deadline = time.time() + 6 * 3600
    state = "activating"
    while time.time() < deadline:
        time.sleep(30)
        s, raw = run(["qm", "guest", "exec", "811", "--", "systemctl", "is-active",
                      "sovereign-immich-windows-restic"], timeout=25)
        state = guest_out(raw).strip() or "unknown"
        if state not in {"activating", "active", "reloading"}:
            break
    dur = _fmt_dur(int(time.time() - started))
    s, raw = run(["qm", "guest", "exec", "811", "--", "cat",
                  "/root/sovereign-secrets/immich-windows/state/last-mirror.json"], timeout=25)
    snap, check = "-", "-"
    fresh = False
    try:
        st = json.loads(guest_out(raw) or "{}")
        snap, check = st.get("snapshot_id", "-"), st.get("check_result", "-")
        created = st.get("created_utc", "")
        when = datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        fresh = (datetime.now(timezone.utc) - when).total_seconds() < 2 * 3600 + (time.time() - started)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    ok = state == "inactive" and fresh and check == "passed"
    job_end(key, ok, f"state={state} snapshot={snap} check={check}")
    if ok:
        notify_email("✅ Mirror Windows completato",
                     f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\nSnapshot: {snap}\nCheck: {check}\n"
                     f"Retention restic: last 3, daily 7, weekly 8, monthly 12 (i vecchi vengono eliminati automaticamente).",
                     "#059669")
    elif state == "inactive" and not fresh:
        notify_email("ℹ️ Mirror Windows: nessun nuovo snapshot",
                     f"Il run è terminato senza un nuovo snapshot (PC Windows spento o non raggiungibile).\n"
                     f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}", "#d97706")
    else:
        notify_email("❌ Mirror Windows FALLITO",
                     f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\nStato: {state}\nSnapshot: {snap} Check: {check}",
                     "#dc2626")


def audit_tail(limit: int = 8) -> list[dict[str, Any]]:
    """Last actions from the dashboard + agent audit logs (no secrets)."""
    rows: list[dict[str, Any]] = []
    try:
        for line in AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-limit:]:
            try:
                e = json.loads(line)
                rows.append({k: e.get(k, "") for k in ("ts", "actor", "op", "target", "reason", "result")})
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    return rows[::-1]


def _weekly_report_worker(actor: str) -> None:
    status, out = run(["/usr/local/sbin/sovereign-weekly-report.py", "--send"], timeout=600)
    job_end("weekly-report", status == 0, out.strip().splitlines()[-1][:200] if out.strip() else "")


def do_weekly_report(actor: str) -> tuple[bool, str]:
    if not job_start("weekly-report", "Weekly report"):
        return False, "un report è già in generazione"
    threading.Thread(target=_weekly_report_worker, args=(actor,), daemon=True).start()
    return True, "report in generazione; arriverà via email"


def audit(entry: dict[str, Any]) -> None:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT_LOG.open("a", encoding="utf-8") as h:
        h.write(json.dumps(entry, sort_keys=True) + "\n")
    try:
        AUDIT_LOG.chmod(0o600)
    except OSError:
        pass


def do_app(service: str, action: str, actor: str, reason: str) -> tuple[bool, str]:
    body = json.dumps({"service": service, "action": action, "actor": actor, "reason": reason}).encode()
    req = urllib.request.Request(f"{AGENT_URL}/control", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {agent_token()}"})
    try:
        with urllib.request.urlopen(req, timeout=200) as r:
            d = json.load(r)
            return bool(d.get("ok")), d.get("detail", "")
    except urllib.error.HTTPError as e:
        try:
            return False, json.loads(e.read()).get("error", str(e))
        except Exception:
            return False, str(e)
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def do_mirror_backup(actor: str, reason: str) -> tuple[bool, str]:
    if not job_start("mirror", "Mirror Windows"):
        return False, "un mirror è già in corso"
    threading.Thread(target=_mirror_worker, args=(actor, reason), daemon=True).start()
    return True, "avviato; riceverai una email con l'esito"


# Dedicated, narrowly-scoped SSH key on VM811: the Windows PC's authorized_keys
# forces this key to run ONLY Rebuild-ImmichFromBackup.ps1 (no shell). Separate
# from the SFTP-only mirror key so neither can be used to do the other's job.
REBUILD_SSH_KEY = "/root/sovereign-secrets/immich-windows/rebuild_id_ed25519"
REBUILD_KNOWN_HOSTS = "/root/sovereign-secrets/immich-windows/known_hosts"
REBUILD_LOG = "/root/sovereign-secrets/immich-windows/rebuild-run.log"
REBUILD_HOST = "homeowner@192.0.2.60"

# All Windows Immich actions touch the SAME Podman stack on the PC, so only one
# may run at a time. Every do_*_windows claims through this shared guard (not the
# per-key job_start) so e.g. a Stop can't fire while a Rebuild is mid-flight.
WINDOWS_JOB_KEYS = ("rebuild-windows", "raise-windows", "teardown-windows",
                    "start-windows", "stop-windows")


def _windows_claim(key: str, label: str) -> bool:
    """Claim exclusive Windows access. Refuses if ANY Windows job is running."""
    with _jobs_lock:
        for k in WINDOWS_JOB_KEYS:
            j = _jobs.get(k)
            if j and j.get("state") == "running":
                return False
        _jobs[key] = {"state": "running", "label": label, "started": time.time()}
        return True


def _fresh_windows_backup() -> tuple[bool, str]:
    """Run a fresh VM811->Windows mirror backup and wait for it. Returns (ok, state)."""
    status, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                       "systemctl start --no-block sovereign-immich-windows-restic.service && echo started"], timeout=30)
    if "started" not in guest_out(raw):
        return False, "avvio backup fallito: " + guest_out(raw)[:200]
    deadline = time.time() + 3 * 3600
    state = "activating"
    while time.time() < deadline:
        time.sleep(20)
        s, raw = run(["qm", "guest", "exec", "811", "--", "systemctl", "is-active",
                      "sovereign-immich-windows-restic"], timeout=25)
        state = guest_out(raw).strip() or "unknown"
        if state not in {"activating", "active", "reloading"}:
            break
    return (state == "inactive"), state


def _ssh_trigger_windows(action: str, max_minutes: int) -> tuple[bool, str]:
    """Trigger an allowlisted Immich action on the Windows PC via VM811's
    forced-command SSH key (the key runs Sovereign-ImmichAction.ps1, which
    only accepts 'rebuild'|'teardown'), then poll until the session ends."""
    run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
         f"rm -f {REBUILD_LOG}; nohup ssh -o StrictHostKeyChecking=yes "
         f"-o UserKnownHostsFile={REBUILD_KNOWN_HOSTS} -o IdentitiesOnly=yes "
         f"-i {REBUILD_SSH_KEY} {REBUILD_HOST} {action} > {REBUILD_LOG} 2>&1 &"], timeout=15)
    deadline = time.time() + max_minutes * 60
    running = True
    while time.time() < deadline:
        time.sleep(12)
        s, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                      "pgrep -f '[r]ebuild_id_ed25519' >/dev/null && echo RUNNING || echo DONE"], timeout=20)
        running = guest_out(raw).strip() != "DONE"
        if not running:
            break
    s, raw = run(["qm", "guest", "exec", "811", "--", "tail", "-n", "8", REBUILD_LOG], timeout=20)
    return (not running), guest_out(raw).strip()


def _rebuild_windows_worker(actor: str, reason: str, fresh: bool) -> None:
    key = "rebuild-windows" if fresh else "raise-windows"
    label = "Backup + Rialza" if fresh else "Rialza dal backup su Windows"
    started = time.time()
    if fresh:
        ok_b, state = _fresh_windows_backup()
        if not ok_b:
            job_end(key, False, f"backup non terminato: {state}")
            notify_email(f"❌ {label} (Windows): backup non terminato",
                          f"Attore: {actor}\nMotivo: {reason}\nStato: {state}", "#dc2626")
            return
    ran, tail = _ssh_trigger_windows("rebuild", 40)
    dur = _fmt_dur(int(time.time() - started))
    ok = ran and ("RIALZATO" in tail or "pong" in tail.lower())
    job_end(key, ok, tail[-200:] if tail else ("timeout" if not ran else "nessun output"))
    if ok:
        notify_email(f"✅ {label} Immich (Windows) completato",
                      f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\n\n"
                      f"{'Backup fresco eseguito, poi ' if fresh else ''}Immich rialzato su questo PC "
                      f"dal backup (Podman).\nUltimo output:\n{tail}", "#059669")
    else:
        notify_email(f"❌ {label} Immich (Windows) FALLITO",
                      f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\n"
                      f"Terminato: {ran}\nUltimo output:\n{tail}", "#dc2626")


def _teardown_windows_worker(actor: str, reason: str) -> None:
    started = time.time()
    ran, tail = _ssh_trigger_windows("teardown", 10)
    dur = _fmt_dur(int(time.time() - started))
    ok = ran and "RIMOSSO" in tail
    job_end("teardown-windows", ok, tail[-200:] if tail else ("timeout" if not ran else "nessun output"))
    notify_email(("✅ " if ok else "❌ ") + "Servizio Immich Windows " + ("rimosso" if ok else "NON rimosso"),
                  f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\n\n"
                  f"I backup NON sono stati toccati.\nUltimo output:\n{tail}",
                  "#059669" if ok else "#dc2626")


def _startstop_windows_worker(actor: str, reason: str, action: str) -> None:
    """action = 'start' | 'stop'. Quick Podman container control on the PC."""
    key = f"{action}-windows"
    started = time.time()
    ran, tail = _ssh_trigger_windows(action, 6)
    dur = _fmt_dur(int(time.time() - started))
    marker = "IMMICH AVVIATO" if action == "start" else "IMMICH FERMATO"
    ok = ran and marker in tail
    job_end(key, ok, tail[-200:] if tail else ("timeout" if not ran else "nessun output"))
    verb = "avviato" if action == "start" else "fermato"
    notify_email(("✅ " if ok else "❌ ") + f"Immich Windows {verb if ok else 'NON ' + verb}",
                  f"Attore: {actor}\nMotivo: {reason}\nDurata: {dur}\n\n"
                  f"Azione: {action} (solo container Podman sul PC; il server e i backup non sono toccati).\n"
                  f"Ultimo output:\n{tail}", "#059669" if ok else "#dc2626")


def do_rebuild_windows(actor: str, reason: str) -> tuple[bool, str]:
    if not _windows_claim("rebuild-windows", "Backup + Rialza Immich (Windows)"):
        return False, "un'operazione Windows è già in corso"
    threading.Thread(target=_rebuild_windows_worker, args=(actor, reason, True), daemon=True).start()
    return True, "avviato: prima il backup, poi il rialzo da Podman; riceverai una email con l'esito"


def do_raise_windows(actor: str, reason: str) -> tuple[bool, str]:
    if not _windows_claim("raise-windows", "Rialza dal backup su Windows"):
        return False, "un'operazione Windows è già in corso"
    threading.Thread(target=_rebuild_windows_worker, args=(actor, reason, False), daemon=True).start()
    return True, "avviato: rialzo dall'ultimo backup già presente su Windows; email all'esito"


def do_teardown_windows(actor: str, reason: str) -> tuple[bool, str]:
    if not _windows_claim("teardown-windows", "Cancella servizio Immich Windows"):
        return False, "un'operazione Windows è già in corso"
    threading.Thread(target=_teardown_windows_worker, args=(actor, reason), daemon=True).start()
    return True, "avviato: rimozione del servizio Windows (i backup non vengono toccati); email all'esito"


def do_start_windows(actor: str, reason: str) -> tuple[bool, str]:
    if not _windows_claim("start-windows", "Avvia Immich (Windows)"):
        return False, "un'operazione Windows è già in corso"
    threading.Thread(target=_startstop_windows_worker, args=(actor, reason, "start"), daemon=True).start()
    return True, "avviato: accensione dei container Immich già presenti su Windows; email all'esito"


def do_stop_windows(actor: str, reason: str) -> tuple[bool, str]:
    if not _windows_claim("stop-windows", "Ferma Immich (Windows)"):
        return False, "un'operazione Windows è già in corso"
    threading.Thread(target=_startstop_windows_worker, args=(actor, reason, "stop"), daemon=True).start()
    return True, "avviato: spegnimento dei container Immich su Windows (i backup non vengono toccati); email all'esito"


# ===== Immich version auto-update (snapshot-first, 1-day rollback) =====
# The dashboard runs on the Proxmox host as root, so it drives qm snapshot/
# rollback and qm guest exec on VM811 directly. It NEVER touches the photo
# library, the restic mirror or the PBS backups — only the container images and
# a throwaway VM snapshot used purely as the rollback point.
IMMICH_STACK_DIR = "/opt/sovereign-homelab/stacks/immich"           # on VM811
IMMICH_UPDATE_STATE = Path("/root/sovereign-secrets/dashboard/immich-update.json")  # on pve
IMMICH_ROLLBACK_HOURS = 24
_immich_latest = {"tag": None, "ts": 0.0}
_immich_latest_lock = threading.Lock()


def _ver_tuple(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", tag or "")[:3])


def _immich_latest_version(force: bool = False) -> str | None:
    """Latest Immich release tag from GitHub, cached ~6h. Stale/None on failure."""
    with _immich_latest_lock:
        if not force and _immich_latest["tag"] and time.time() - _immich_latest["ts"] < 6 * 3600:
            return _immich_latest["tag"]
    tag = None
    try:
        s, out = run(["curl", "-fsS", "--max-time", "8",
                      "https://api.github.com/repos/immich-app/immich/releases/latest"], timeout=12)
        tag = (json.loads(out) or {}).get("tag_name")
    except Exception:  # noqa: BLE001
        tag = None
    with _immich_latest_lock:
        if tag:
            _immich_latest.update(tag=tag, ts=time.time())
        return _immich_latest["tag"]


def _immich_state_read() -> dict[str, Any]:
    try:
        return json.loads(IMMICH_UPDATE_STATE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _immich_state_write(d: dict[str, Any]) -> None:
    IMMICH_UPDATE_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = IMMICH_UPDATE_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    tmp.replace(IMMICH_UPDATE_STATE)


def immich_update_public(current: str | None) -> dict[str, Any]:
    latest = _immich_latest_version()
    st = _immich_state_read()
    with _jobs_lock:
        busy = any(_jobs.get(k, {}).get("state") == "running"
                   for k in ("immich-update", "immich-rollback"))
    return {"current": current, "latest": latest,
            "available": bool(current and latest and _ver_tuple(latest) > _ver_tuple(current)),
            "busy": busy, "snapshot": st.get("snapshot"),
            "rollback_until": st.get("rollback_until"), "prev_version": st.get("prev_version")}


def _immich_current_version() -> str:
    s, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                  f"grep ^IMMICH_VERSION {IMMICH_STACK_DIR}/.env | cut -d= -f2"], timeout=30)
    return guest_out(raw).strip()


def _immich_assets() -> int | None:
    s, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                  "docker exec immich-database psql -U postgres -d immich -t -A -c "
                  "'select count(*) from asset;'"], timeout=45)
    try:
        return int(guest_out(raw).strip())
    except (ValueError, TypeError):
        return None


def _immich_ping() -> bool:
    s, raw = run(["qm", "guest", "exec", "811", "--", "bash", "-lc",
                  "curl -fsS --max-time 6 http://127.0.0.1:2283/api/server/ping"], timeout=15)
    return '"res":"pong"' in guest_out(raw)


def _immich_wait_pong(max_s: int = 360) -> bool:
    deadline = time.time() + max_s
    while time.time() < deadline:
        if _immich_ping():
            return True
        time.sleep(6)
    return False


def _immich_rollback_to_snapshot(snap: str) -> bool:
    """Restore VM811 to the snapshot (covers even DB migrations). We are
    discarding the current state on purpose, so a hard stop is fine."""
    run(["qm", "stop", "811", "--timeout", "90"], timeout=150)
    s, out = run(["qm", "rollback", "811", snap], timeout=20 * 60)
    run(["qm", "start", "811"], timeout=180)  # bring it back regardless of rollback rc
    return s == 0 and _immich_wait_pong(480)


def _immich_set_version_and_up(target: str) -> tuple[int, str]:
    cmd = (f"cd {IMMICH_STACK_DIR} && cp .env .env.bak-$(date +%s) && "
           f"sed -i 's/^IMMICH_VERSION=.*/IMMICH_VERSION={target}/' .env && "
           f"docker compose pull -q && docker compose up -d 2>&1 | tail -15")
    s, raw = run(["qm", "guest", "exec", "811", "--timeout", "1200", "--", "bash", "-lc", cmd],
                 timeout=1300)
    return s, guest_out(raw)[-400:]


def _immich_update_worker(actor: str, reason: str, target: str) -> None:
    cur = _immich_current_version() or "?"
    assets_before = _immich_assets()
    snap = f"preimmich_auto_{int(time.time())}"
    ss, sout = run(["qm", "snapshot", "811", snap, "--description",
                    f"Auto pre-update {cur}->{target} by {actor}"], timeout=180)
    if ss != 0:
        job_end("immich-update", False, f"snapshot fallito: {sout[-150:]}")
        notify_email("❌ Aggiornamento Immich: snapshot fallito",
                     f"Attore: {actor}\nMotivo: {reason}\nNon ho toccato nulla.\n{sout[-300:]}", "#dc2626")
        return
    rc, tail = _immich_set_version_and_up(target)
    pong = _immich_wait_pong(420)
    assets_after = _immich_assets()
    ok = (rc == 0 and pong and assets_before is not None
          and assets_after is not None and assets_after >= assets_before)
    if ok:
        st = _immich_state_read()
        st.update(snapshot=snap, prev_version=cur, updated_to=target,
                  rollback_until=int(time.time()) + IMMICH_ROLLBACK_HOURS * 3600)
        _immich_state_write(st)
        job_end("immich-update", True, f"{cur} → {target} · asset {assets_after}")
        notify_email(f"✅ Immich aggiornato {cur} → {target}",
                     f"Attore: {actor}\nMotivo: {reason}\n"
                     f"Asset: {assets_before} → {assets_after} (invariati)\n"
                     f"Snapshot di rollback '{snap}' tenuto {IMMICH_ROLLBACK_HOURS}h "
                     f"(pulsante 'Torna indietro').", "#059669")
    else:
        detail = f"rc={rc} pong={pong} assets {assets_before}->{assets_after}"
        rb = _immich_rollback_to_snapshot(snap)
        run(["qm", "delsnapshot", "811", snap], timeout=180) if rb else None
        job_end("immich-update", False, f"fallito ({detail}); rollback {'OK' if rb else 'FALLITO'}")
        notify_email("❌ Aggiornamento Immich FALLITO — rollback " + ("eseguito" if rb else "FALLITO!"),
                     f"Attore: {actor}\nMotivo: {reason}\nVerifica: {detail}\n"
                     f"Ripristino snapshot '{snap}': {'ok' if rb else 'FALLITO, intervieni a mano'}\n"
                     f"Output:\n{tail}", "#dc2626")


def _immich_rollback_worker(actor: str, reason: str) -> None:
    st = _immich_state_read()
    snap = st.get("snapshot")
    prev = st.get("prev_version")
    if not snap:
        job_end("immich-rollback", False, "nessuno snapshot di rollback disponibile")
        return
    ok = _immich_rollback_to_snapshot(snap)
    if ok:
        run(["qm", "delsnapshot", "811", snap], timeout=180)
        st.update(snapshot=None, rollback_until=None)
        _immich_state_write(st)
        job_end("immich-rollback", True, f"ripristinato a {prev}")
        notify_email(f"↩ Immich: rollback eseguito → {prev}",
                     f"Attore: {actor}\nMotivo: {reason}\nRipristinato lo snapshot '{snap}'. "
                     f"Immich risponde di nuovo.", "#059669")
    else:
        job_end("immich-rollback", False, f"rollback di '{snap}' fallito")
        notify_email("❌ Immich: rollback FALLITO",
                     f"Attore: {actor}\nMotivo: {reason}\nLo snapshot '{snap}' esiste ancora — "
                     f"intervieni a mano: qm rollback 811 {snap}", "#dc2626")


def do_immich_check_update(actor: str, reason: str) -> tuple[bool, str]:
    """Manual, synchronous recheck against GitHub (bypasses the ~6h cache)."""
    latest = _immich_latest_version(force=True)
    if not latest:
        return False, "GitHub non raggiungibile adesso, riprova tra poco"
    cur = _immich_current_version()
    # audited once by the generic POST dispatcher
    if cur and _ver_tuple(latest) > _ver_tuple(cur):
        return True, f"🆕 nuova versione disponibile: {latest} (attuale {cur})"
    return True, f"✅ sei già aggiornato ({cur or latest})"


def do_immich_update(actor: str, reason: str) -> tuple[bool, str]:
    latest = _immich_latest_version()
    if not latest:
        return False, "non riesco a leggere l'ultima versione da GitHub adesso"
    cur = _immich_current_version()
    if cur and _ver_tuple(latest) <= _ver_tuple(cur):
        return False, f"Immich è già aggiornato ({cur})"
    if not job_start("immich-update", f"Aggiornamento Immich → {latest}"):
        return False, "un aggiornamento è già in corso"
    threading.Thread(target=_immich_update_worker, args=(actor, reason, latest), daemon=True).start()
    return True, f"avviato: snapshot di sicurezza + aggiornamento a {latest}; email all'esito"


def do_immich_rollback(actor: str, reason: str) -> tuple[bool, str]:
    if not _immich_state_read().get("snapshot"):
        return False, "nessuno snapshot di rollback disponibile"
    if not job_start("immich-rollback", "Rollback Immich"):
        return False, "un'operazione è già in corso"
    threading.Thread(target=_immich_rollback_worker, args=(actor, reason), daemon=True).start()
    return True, "avviato: ripristino della versione precedente da snapshot; email all'esito"


def immich_prune_worker() -> None:
    """Delete the pre-update snapshot once its 1-day rollback window has passed."""
    while True:
        time.sleep(3600)
        try:
            st = _immich_state_read()
            snap, until = st.get("snapshot"), st.get("rollback_until")
            if snap and until and time.time() > until:
                run(["qm", "delsnapshot", "811", snap], timeout=180)
                st.update(snapshot=None, rollback_until=None)
                _immich_state_write(st)
        except Exception as exc:  # noqa: BLE001
            print(f"immich prune worker error: {exc}")


# Whole-VM power control, owner-approved for these guests only. Immich (811) and
# infrastructure guests are deliberately absent and can never be powered off here.
GUEST_POWER_ALLOW = {"812": "Nextcloud", "813": "Home Assistant", "814": "PBS"}


def do_guest_power(vmid: str, action: str, actor: str, reason: str) -> tuple[bool, str]:
    if vmid not in GUEST_POWER_ALLOW:
        return False, f"guest not allowed: {vmid}"
    if action not in {"start", "stop"}:
        return False, "action must be start or stop"
    name = GUEST_POWER_ALLOW[vmid]

    def set_kuma_active(active: int):
        # We must use python3 since sqlite3 CLI might not be installed in LXC 802
        if vmid == "814":
            cond = 'name LIKE "%pbs%" OR name LIKE "%proxmox backup%"'
        elif vmid == "813":
            cond = 'name LIKE "%home assistant%" OR name LIKE "%home-assistant%" OR name = "ha" OR name LIKE "ha.%"'
        elif vmid == "812":
            cond = 'name LIKE "%nextcloud%"'
        else:
            cond = f'name LIKE "%{name.lower()}%"'

        code = f"import sqlite3\nc=sqlite3.connect('/var/lib/docker/volumes/sovereign-observability_uptime_kuma_data/_data/kuma.db')\nc.execute('UPDATE monitor SET active={active} WHERE {cond}')\nc.commit()"
        run(["pct", "exec", "802", "--", "python3", "-c", code])
        run(["pct", "exec", "802", "--", "docker", "restart", "uptime-kuma"])

    if action == "stop":
        suppress_monitor(name, 1440)
        run(["qm", "set", vmid, "--onboot", "0"])

        # Pause Kuma physically
        set_kuma_active(0)

        if vmid == "814":
            run(["pvesh", "set", "/cluster/backup/sovereign-core-nightly", "--enabled", "0"])
        status, out = run(["qm", "shutdown", vmid, "--timeout", "180"], timeout=200)
    else:
        run(["qm", "set", vmid, "--onboot", "1"])

        # Resume Kuma physically
        set_kuma_active(1)

        if vmid == "814":
            run(["pvesh", "set", "/cluster/backup/sovereign-core-nightly", "--enabled", "1"])
        status, out = run(["qm", "start", vmid], timeout=90)
        suppress_monitor(name, 0)
    ok = status == 0
    verb = "spento" if action == "stop" else "avviato"
    notify_email(
        f"{'⏹️' if action == 'stop' else '▶️'} {name} (VM{vmid}) {verb}" if ok else f"❌ {name} (VM{vmid}) {action} fallito",
        f"Attore: {actor}\nMotivo: {reason}\nDettaglio: {out[:200] or 'ok'}",
        "#059669" if ok else "#dc2626")
    with _lock:
        _cache["ts"] = 0
    return ok, out[:200]


def do_pbs_backup(vmid: str, actor: str, reason: str) -> tuple[bool, str]:
    if vmid not in PBS_BACKUP_ALLOW:
        return False, f"vmid not allowed: {vmid}"
    if not job_start(f"pbs-{vmid}", f"PBS VM{vmid}"):
        return False, f"un backup PBS di {vmid} è già in corso"
    threading.Thread(target=_pbs_worker, args=(vmid, actor, reason), daemon=True).start()
    return True, "avviato; riceverai una email con l'esito"


# ---------------------------------------------------------------- UI

PAGE = r"""<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sovereign Dashboard</title><link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12' shape-rendering='crispEdges'%3E%3Crect width='12' height='12' fill='%230d1218'/%3E%3Crect x='5' y='1' width='2' height='1' fill='%23f0d264'/%3E%3Crect x='1' y='2' width='10' height='8' fill='%23c6cad0'/%3E%3Crect x='1' y='2' width='10' height='1' fill='%23eef1f5'/%3E%3Crect x='2' y='4' width='8' height='3' fill='%23131a20'/%3E%3Crect x='3' y='5' width='3' height='1' fill='%23f0d264'/%3E%3Crect x='4' y='8' width='4' height='1' fill='%237d838a'/%3E%3C/svg%3E"><style>
:root, :root[data-theme="dark"]{
 --bg:#06080b;--plane:#0a0e13;--surface:#0d1218;--raised:#121922;--glass:rgba(13,18,24,.72);
 --line:rgba(148,163,184,.16);--line-strong:rgba(148,163,184,.32);
 --ink:#f4f7fb;--ink2:#c3c9d4;--muted:#8b98a9;--grid:#232a33;
 --accent:#43b4c4;--s1:#3987e5;--s2:#199e70;
 --good:#0ca30c;--warn:#fab219;--crit:#d03b3b;
 --led-good:#2dd4a7;--led-warn:#fbbf24;--led-bad:#fb7185;
 --glow:rgba(67,180,196,.35);--shadow:0 14px 34px rgba(0,0,0,.38);
}
:root[data-theme="light"]{
 --bg:#e7e4db;--plane:#e2ded4;--surface:#eeebe3;--raised:#f4f1ea;--glass:rgba(238,235,227,.82);
 --line:rgba(50,45,35,.12);--line-strong:rgba(50,45,35,.22);
 --ink:#2b2822;--ink2:#514c42;--muted:#7a746a;--grid:#d5d1c6;
 --accent:#0e7490;--s1:#2a78d6;--s2:#1baf7a;
 --good:#15803d;--warn:#b45309;--crit:#c2410c;
 --led-good:#059669;--led-warn:#b45309;--led-bad:#dc2626;
 --glow:rgba(14,116,144,.14);--shadow:0 12px 28px rgba(50,45,35,.10);
}
*{box-sizing:border-box}html{background:var(--bg)}
body{margin:0;min-height:100vh;color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);
background-image:radial-gradient(1200px 500px at 80% -10%, var(--glow), transparent 60%),linear-gradient(color-mix(in srgb,var(--accent) 4%,transparent) 1px,transparent 1px),linear-gradient(90deg,color-mix(in srgb,var(--accent) 4%,transparent) 1px,transparent 1px);
background-size:auto,34px 34px,34px 34px;background-attachment:fixed;transition:background-color .3s ease,color .3s ease}
header{position:sticky;top:0;z-index:40;display:grid;grid-template-columns:1fr auto 1fr;gap:10px;align-items:center;padding:12px 20px;
border-bottom:1px solid var(--line-strong);background:var(--glass);backdrop-filter:blur(18px)}
.hslot{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.hleft{justify-self:start}
.hright{justify-self:end;justify-content:flex-end}
.brand{justify-self:center;display:flex;align-items:center;gap:11px;text-align:left}
.brand .crest{flex:0 0 auto;filter:drop-shadow(0 0 7px rgba(67,180,196,.55))}
@media(prefers-reduced-motion:no-preference){.brand .crest{animation:crestpulse 3.4s ease-in-out infinite}
 @keyframes crestpulse{0%,100%{filter:drop-shadow(0 0 6px rgba(67,180,196,.45))}50%{filter:drop-shadow(0 0 12px rgba(207,95,162,.6))}}}
/* retro/pixel wordmark: chromatic-aberration glitch shadow (cyan+magenta) */
.brand h1{margin:0;font-family:'Courier New',ui-monospace,Consolas,monospace;font-weight:800;font-size:1.22rem;
 letter-spacing:.2em;line-height:1;white-space:nowrap;color:#eafcff;
 text-shadow:2px 0 0 #cf5fa2,-2px 0 0 #43b4c4,0 0 14px rgba(67,180,196,.45)}
.brand .sub{color:var(--muted);font-size:.66rem;margin-top:4px;letter-spacing:.24em;text-transform:uppercase;font-family:ui-monospace,monospace}
/* light mode: the near-white wordmark + cyan glow disappear on the paper bg,
   so swap to a dark readable ink with deeper neon ghosts (retro effect kept) */
:root[data-theme="light"] .brand h1{color:#241a3a;text-shadow:1.4px 0 0 #d61f9a,-1.4px 0 0 #0e8aa8,0 1px 0 rgba(0,0,0,.10)}
:root[data-theme="light"] #clock{color:#0e6d86;text-shadow:none}
.uic{width:16px;height:16px;flex:0 0 auto;border-radius:50%;
 background:radial-gradient(circle at 50% 38%,currentColor 0 34%,transparent 35%),
 radial-gradient(circle at 50% 118%,currentColor 0 46%,transparent 47%);color:var(--accent)}
@media(max-width:820px){header{grid-template-columns:1fr;justify-items:center;gap:8px}
 .hleft{display:none}.hright{justify-self:center;justify-content:center}.brand{justify-self:center}}
.pill{display:inline-flex;align-items:center;gap:8px;padding:6px 13px;border-radius:999px;font-weight:700;font-size:.78rem;border:1px solid var(--line-strong);background:var(--surface)}
#clock{font-family:ui-monospace,'Cascadia Code',Consolas,'Courier New',monospace;font-size:.82rem;letter-spacing:.06em;
 color:#43b4c4;font-variant-numeric:tabular-nums;text-shadow:0 0 8px rgba(67,180,196,.4);padding:4px 10px;border-radius:8px;
 border:1px solid color-mix(in srgb,#43b4c4 28%,transparent);background:color-mix(in srgb,#43b4c4 7%,transparent)}
.iconbtn{width:38px;height:38px;border-radius:10px;border:1px solid var(--line-strong);background:var(--surface);color:var(--ink);font-size:1.05rem;cursor:pointer;display:grid;place-items:center;transition:transform .15s ease}
.iconbtn:hover{transform:translateY(-1px);border-color:var(--accent)}
.iconbtn:focus-visible,.btn:focus-visible,.tab:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
nav.tabs{position:sticky;top:64px;z-index:30;display:flex;justify-content:center;gap:8px;padding:10px 20px;overflow-x:auto;background:var(--glass);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.tab{padding:9px 18px;border-radius:9px;font-weight:700;font-size:.85rem;color:var(--muted);border:1px solid transparent;background:transparent;cursor:pointer;white-space:nowrap;transition:all .18s ease}
.tab:hover{color:var(--ink);background:color-mix(in srgb,var(--accent) 9%,transparent)}
.tab.on{color:var(--ink);background:var(--surface);border-color:var(--line-strong);box-shadow:inset 0 -2px 0 var(--accent)}
.wrap{max-width:min(2280px,96vw);margin:0 auto;padding:20px clamp(16px,3vw,52px)}
@media(min-width:1900px){.tiles{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}.charts{grid-template-columns:repeat(3,1fr)}}
@media(min-width:2600px){.grid{grid-template-columns:repeat(auto-fill,minmax(290px,1fr))}}
section.page{display:none;animation:fadein .35s ease}
section.page.on{display:block}
@keyframes fadein{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
h2{display:flex;align-items:center;gap:10px;min-height:34px;margin:24px 0 12px;padding:0 12px;border:1px solid var(--line);border-left:3px solid var(--sec,var(--accent));border-radius:6px;background:var(--surface);font-size:.78rem;font-weight:800;text-transform:uppercase;letter-spacing:.06em}
h2:first-child{margin-top:2px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(158px,1fr));gap:12px}
.tile{position:relative;overflow:hidden;padding:15px 16px;border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:var(--shadow)}
.tile::before{content:"";position:absolute;inset:0 0 auto 0;height:3px;background:var(--tc,var(--accent));opacity:.85}
.tile .k{color:var(--muted);font-size:.68rem;text-transform:uppercase;letter-spacing:.07em}
.tile .v{font-size:1.65rem;font-weight:800;margin-top:6px;font-variant-numeric:tabular-nums}
.tile .f{color:var(--muted);font-size:.72rem;margin-top:4px}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin-top:14px}
.chart{position:relative;padding:16px;border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:var(--shadow)}
.chart .t{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px}
.chart .t .n{font-weight:700;font-size:.86rem}
.chart .t .now{font-weight:800;font-size:1.15rem;font-variant-numeric:tabular-nums}
.chart .t .u{color:var(--muted);font-size:.72rem;margin-left:5px}
.chart svg{width:100%;height:96px;display:block}
.chart .axis{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:5px;font-size:.66rem;color:var(--muted);font-variant-numeric:tabular-nums}
.chart .axis .pk{color:var(--crit);font-weight:800;white-space:nowrap}
.topcons{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:760px){.topcons{grid-template-columns:1fr}}
.tc-col{border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:var(--shadow);padding:12px 14px}
.tc-h{font-size:.74rem;font-weight:800;margin-bottom:8px;letter-spacing:.02em}
.tc-row{display:grid;grid-template-columns:18px minmax(84px,1.1fr) 2fr auto;align-items:center;gap:9px;padding:5px 0}
.tc-rank{width:18px;height:18px;border-radius:6px;background:var(--raised);border:1px solid var(--line-strong);color:var(--muted);font-size:.62rem;font-weight:800;display:grid;place-items:center}
.tc-name{font-size:.8rem;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tc-bar{height:7px;border-radius:5px;background:var(--raised);overflow:hidden}
.tc-bar i{display:block;height:100%;border-radius:5px;transition:width .5s cubic-bezier(.22,1,.36,1)}
.tc-val{font-size:.76rem;font-weight:800;font-variant-numeric:tabular-nums;min-width:44px;text-align:right}
.rng{display:flex;gap:5px;margin-bottom:8px}
.rngbtn{padding:3px 9px;border-radius:7px;font-size:.68rem;font-weight:800;cursor:pointer;
 border:1px solid var(--line-strong);background:transparent;color:var(--muted);transition:all .15s ease}
.rngbtn:hover{color:var(--ink);border-color:var(--sec,var(--accent))}
.rngbtn.on{color:#fff;background:var(--sec,var(--accent));border-color:var(--sec,var(--accent))}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--accent);border-radius:7px;padding:5px 9px;font-size:.74rem;font-weight:700;font-variant-numeric:tabular-nums;opacity:0;transform:translate(-50%,0);white-space:nowrap;box-shadow:var(--shadow);z-index:6;max-width:calc(100% - 12px)}
.tip.up{transform:translate(-50%,-100%)}
.tip.down{transform:translate(-50%,0)}
.donuts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:14px}
.donut{display:flex;align-items:center;gap:12px;padding:13px 15px;border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:var(--shadow)}
.donut svg{width:62px;height:62px;flex:0 0 auto}
.donut .ring{fill:none;stroke:var(--grid);stroke-width:8}
.donut .arc{fill:none;stroke-width:8;stroke-linecap:round;transform:rotate(-90deg);transform-origin:center;transition:stroke-dashoffset 1s cubic-bezier(.22,1,.36,1)}
.donut .dl{font-weight:800;font-size:.95rem;font-variant-numeric:tabular-nums}
.donut .ds{color:var(--muted);font-size:.72rem;margin-top:2px}
.guests{display:grid;grid-template-columns:repeat(auto-fill,minmax(215px,1fr));gap:10px;margin-top:14px}
.guest{padding:12px 14px;border:1px solid var(--line);border-radius:12px;background:var(--surface)}
.guest .gt{display:flex;justify-content:space-between;align-items:center;font-size:.83rem;font-weight:700}
.guest .gid{color:var(--muted);font-weight:500;font-size:.72rem}
.bar{height:6px;border-radius:4px;background:var(--grid);margin-top:7px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:4px;background:var(--s1);width:0;transition:width .9s cubic-bezier(.22,1,.36,1)}
.bar.m i{background:var(--s2)}
.bl{display:flex;justify-content:space-between;color:var(--muted);font-size:.66rem;margin-top:3px;font-variant-numeric:tabular-nums}
.led{width:9px;height:9px;border-radius:50%;flex:0 0 auto}
.up .led,.led.up{background:var(--led-good);box-shadow:0 0 9px var(--led-good)}
.pa .led,.led.pa{background:#a855f7;box-shadow:0 0 9px #a855f7}
.dn .led,.led.dn{background:var(--led-bad);box-shadow:0 0 9px var(--led-bad)}
.wa .led,.led.wa{background:var(--led-warn);box-shadow:0 0 9px var(--led-warn)}
.led.nn{background:var(--muted);opacity:.4}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.card{position:relative;padding:15px;border:1px solid var(--line);border-left:3px solid var(--sec,var(--accent));border-radius:13px;background:var(--surface);box-shadow:var(--shadow);transition:transform .18s ease,border-color .18s ease}
.card:hover{transform:translateY(-3px);border-color:color-mix(in srgb,var(--sec,var(--accent)) 55%,var(--line))}
.card .top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.card .name{font-size:1rem;font-weight:800}
.state{display:inline-flex;align-items:center;gap:7px;font-size:.78rem;color:var(--muted)}
.rows{margin-top:8px;font-size:.78rem;color:var(--muted);line-height:1.65}
.btn{margin-top:12px;width:100%;padding:9px;border-radius:8px;font-weight:800;font-size:.82rem;cursor:pointer;border:1px solid var(--line-strong);color:var(--ink);background:var(--raised);transition:all .15s ease}
.btn:hover{border-color:var(--accent)}.btn:disabled{opacity:.5;cursor:wait}
.btn.stop{border-color:color-mix(in srgb,var(--led-bad) 55%,transparent);color:var(--led-bad)}
.btn.start{border-color:color-mix(in srgb,var(--led-good) 55%,transparent);color:var(--led-good)}
.btn.act{border-color:color-mix(in srgb,var(--s1) 55%,transparent);color:var(--s1)}
a.link{display:flex;gap:12px;align-items:center;padding:13px 15px;border:1px solid var(--line);border-radius:12px;background:var(--surface);color:var(--ink);text-decoration:none;box-shadow:var(--shadow);transition:transform .16s ease,border-color .16s ease}
a.link:hover{transform:translateY(-3px);border-color:var(--accent)}
a.link .ic{font-size:1.45rem;width:40px;height:40px;display:grid;place-items:center;border-radius:10px;background:color-mix(in srgb,var(--accent) 9%,transparent);border:1px solid color-mix(in srgb,var(--accent) 22%,transparent)}
a.link .ln{font-weight:700;font-size:.88rem;display:flex;align-items:center;gap:7px}
a.link .ld{color:var(--muted);font-size:.72rem;margin-top:2px}
.note{color:var(--muted);font-size:.77rem;margin:6px 0 14px}
/* Assistant: a faceless animated orb that speaks tips (toggle-able) */
#asst{position:fixed;right:20px;bottom:20px;z-index:55;display:flex;align-items:flex-end;gap:12px;flex-direction:row-reverse}
/* Il fondo dell'orb era una palla d'ORO. Con il marchio nuovo -- che e'
   ottone su tratto -- ottone su oro non si legge: due gialli vicini a bassa
   distanza di luminosita'. Quindi il fondo diventa scuro e l'oro resta dove
   serve, cioe' sull'anello e nell'alone. Il marchio ci guadagna il contrasto
   che il disegno originale aveva col nero su carta chiara, ribaltato. */
#orb{width:58px;height:58px;border-radius:50%;cursor:pointer;flex:0 0 auto;position:relative;border:none;
 background:radial-gradient(circle at 34% 26%, #2b2418, #1a1610 45%, #0e0c09 100%);
 box-shadow:0 0 0 1.5px #a8873f,0 10px 30px rgba(0,0,0,.5),0 0 26px rgba(201,162,39,.38);
 transition:box-shadow .25s}
#orb:hover{box-shadow:0 0 0 1.5px #f0d264,0 10px 30px rgba(0,0,0,.5),0 0 34px rgba(240,210,100,.55)}
#orb::before,#orb::after{content:"";position:absolute;inset:0;border-radius:50%;border:2px solid #d7c07a;opacity:.45}
#orb .wv{position:absolute;left:50%;top:50%;width:22px;height:22px;transform:translate(-50%,-50%);display:flex;gap:2.5px;align-items:center}
#orb .wv i{width:3px;background:#04222e;border-radius:3px;opacity:.85}
/* Il marchio dentro l'orb. Qui il CSS ARRIVA a ogni pezzo, perche' il
   disegno viene CLONATO nel documento invece di essere incluso con <use> --
   vedi clonaMarchioNellOrb(). Queste regole vincono sugli attributi di
   presentazione del simbolo: e' la normale precedenza del CSS, ed e'
   esattamente il motivo per cui i colori stanno li' come attributi. */
#orb .bot{position:absolute;left:50%;top:50%;width:46px;height:46px;transform:translate(-50%,-50%);
 filter:drop-shadow(0 1px 2px rgba(0,0,0,.55));transition:transform .28s cubic-bezier(.22,1,.36,1)}
#orb:hover .bot,#orb:focus-visible .bot{transform:translate(-50%,-50%) scale(1.07)}
/* Al passaggio del dito l'ottone si scalda e l'obiettivo si accende. */
#orb .bot .piastre,#orb .bot .quadrante,#orb .bot .lente,#orb .bot .iride{transition:stroke .22s}
#orb:hover .bot .piastre{stroke:#f4dc93}
#orb:hover .bot .lente{stroke:#f0d264}
#orb:hover .bot .iride{stroke:#7fe3f0}
/* Alla pressione l'obiettivo SCATTA come un otturatore, e tutto il marchio
   rincula di un soffio. transform-box:fill-box e' obbligatorio: senza,
   la scala prende origine dall'angolo del viewBox e il diaframma schizza
   via invece di chiudersi su se stesso. */
#orb .bot .iride,#orb .bot .pupilla-luce{transform-box:fill-box;transform-origin:center;
 transition:transform .16s cubic-bezier(.34,1.56,.64,1)}
#orb:active .bot{transform:translate(-50%,-50%) scale(.94)}
#orb:active .bot .iride{transform:scale(.34)}
#orb:active .bot .pupilla-luce{transform:scale(1.6)}
/* IL MOVIMENTO STA QUI, non dentro l'SVG. Le animazioni SMIL inserite con
   innerHTML non entrano nella linea del tempo del documento e restano ferme
   al primo fotogramma; il CSS invece arriva, perche' la copia clonata vive
   nel documento vero. Un solo sistema di animazione, e
   prefers-reduced-motion torna a essere una media query normale.
   transform-box:view-box e' la riga che regge tutto: senza, ogni rotazione
   prenderebbe origine dal centro del riquadro del singolo pezzo, e una
   lancetta girerebbe attorno a se' stessa invece che attorno al perno. */
#orb .bot .lancetta-ore,#orb .bot .lancetta-min{transform-box:view-box;transform-origin:34px 62px}
#orb .bot .iride{transform-box:view-box;transform-origin:66px 62px}
#orb .bot .ruota-a{transform-box:view-box;transform-origin:30.5px 58.5px}
#orb .bot .ruota-b{transform-box:view-box;transform-origin:37.6px 66.4px}
#orb .bot .ruota-c{transform-box:view-box;transform-origin:31px 67.5px}
#orb .bot .stella{transform-box:view-box;transform-origin:42px 26px}
@media(prefers-reduced-motion:no-preference){
 #orb .bot .lancetta-min{animation:momoGira 60s linear infinite}
 #orb .bot .lancetta-ore{animation:momoGira 720s linear infinite}
 /* Le tre ruote dietro il quadrante girano ALTERNATE e a velocita' diverse:
    due ruote che ingranano girano in verso opposto, e una ruota piu' piccola
    gira piu' in fretta. L'occhio se ne accorge anche senza saper dire
    perche', ed e' quello che distingue un meccanismo da tre cerchi che
    ruotano insieme. */
 #orb .bot .ruota-a{animation:momoGira 22s linear infinite}
 #orb .bot .ruota-b{animation:momoGira 16s linear infinite reverse}
 #orb .bot .ruota-c{animation:momoGira 12s linear infinite}
 #orb .bot .iride{animation:momoIride 6s ease-in-out infinite}
 #orb .bot .stella{animation:momoStella 4.2s ease-in-out infinite}
 /* La bocca batte con la luce invece che con la forma: il tracciato ora e'
    piatto e allungarlo lo storcerebbe. Due colpi e una pausa, che e' il
    ritmo vero di un battito -- uno solo sembra un tremolio. */
 #orb .bot .bocca{animation:momoBattito 2.2s ease-in-out infinite}
 @keyframes momoGira{to{transform:rotate(360deg)}}
 @keyframes momoIride{0%,72%,100%{transform:scale(1)}82%{transform:scale(.86)}}
 @keyframes momoStella{0%,100%{opacity:.7;transform:scale(.92)}50%{opacity:1;transform:scale(1.12)}}
 @keyframes momoBattito{0%,52%,100%{stroke-width:3;opacity:.9}
  58%{stroke-width:4.2;opacity:1}64%{stroke-width:3;opacity:.9}
  71%{stroke-width:3.8;opacity:1}78%{stroke-width:3;opacity:.9}}
}
.momoico{vertical-align:-3px;flex:0 0 auto}
#bubble{max-width:min(340px,70vw);background:var(--raised);border:1px solid var(--line-strong);border-radius:14px 14px 4px 14px;
 padding:12px 14px;font-size:.83rem;line-height:1.5;box-shadow:var(--shadow);opacity:0;transform:translateY(10px) scale(.96);
 transform-origin:bottom right;transition:all .28s cubic-bezier(.22,1,.36,1);pointer-events:none}
#bubble.show{opacity:1;transform:none;pointer-events:auto}
#bubble b{color:var(--accent)}
#bubble .x{float:right;margin-left:10px;color:var(--muted);cursor:pointer;font-weight:800}
#bubble .hint{display:block;margin-top:8px;color:var(--muted);font-size:.72rem}
/* Momo: oro e argento, per distinguerlo dalle risposte gia' pronte qui sopra */
#qa .momo-btn{display:flex;align-items:center;gap:7px;width:100%;justify-content:center;
 margin-top:8px;border-color:#8a6d1f;color:#f4de8a;
 background:linear-gradient(180deg,rgba(201,162,39,.20),rgba(815,815,158,.12));font-weight:700}
#qa .momo-btn:hover{border-color:#c9a227;background:linear-gradient(180deg,rgba(201,162,39,.34),rgba(180,182,190,.18))}
/* La finestra che fluttua: chat veloce con Momo senza lasciare la dashboard.
   Sta in basso a destra sopra l'orb, si ridimensiona da sola sui telefoni, e
   non copre mai piu' di meta' schermo in altezza. */
.momowin{position:fixed;right:18px;bottom:96px;/* sopra la bolla */width:min(390px,calc(100vw - 36px));
  max-height:min(56vh,520px);display:none;flex-direction:column;z-index:60;
  background:var(--card);border:1px solid var(--line-strong);border-radius:12px;
  box-shadow:0 18px 48px rgba(0,0,0,.55);overflow:hidden}
.momowin.show{display:flex}
.mw-top{display:flex;align-items:center;gap:7px;padding:9px 11px;
  background:linear-gradient(180deg,rgba(201,162,39,.22),rgba(180,182,190,.10));
  border-bottom:1px solid var(--line)}
.mw-top b{font-size:13px}
.mw-sub{flex:1;font-size:11px;color:var(--muted)}
.mw-full{background:transparent;border:1px solid var(--line-strong);color:var(--fg);
  border-radius:6px;padding:3px 7px;font-size:11px;cursor:pointer}
.mw-full:hover{border-color:#c9a227}
.mw-x{background:transparent;border:0;color:var(--muted);font-size:17px;cursor:pointer;padding:0 2px}
.mw-body{flex:1;overflow-y:auto;padding:10px 11px;display:flex;flex-direction:column;gap:7px;
  font-size:13px;line-height:1.5;min-height:70px}
.mw-msg{padding:7px 10px;border-radius:9px;max-width:88%;white-space:pre-wrap;word-break:break-word}
.mw-msg.io{align-self:flex-end;background:rgba(34,211,238,.16);border:1px solid rgba(34,211,238,.30)}
.mw-msg.momo{align-self:flex-start;background:var(--bg);border:1px solid var(--line)}
.mw-msg.pending{color:var(--muted);font-style:italic}
.mw-msg.err{border-color:#dc2626;color:#fca5a5}
.mw-ask{display:flex;gap:6px;padding:9px 11px;border-top:1px solid var(--line)}
.mw-ask input{flex:1;min-width:0;background:var(--bg);border:1px solid var(--line-strong);
  color:var(--fg);border-radius:7px;padding:7px 9px;font-size:13px}
.mw-ask input:focus{outline:1px solid #c9a227;outline-offset:-1px}
.mw-ask button{display:flex;align-items:center;justify-content:center;padding:6px 10px;
  background:transparent;border:1px solid var(--line-strong);border-radius:7px;cursor:pointer}
.mw-ask button:hover{border-color:#c9a227}
@media(max-width:560px){.momowin{right:10px;left:10px;bottom:88px;width:auto;max-height:62vh}}

#qa .momo-ask{display:flex;gap:6px;margin-top:6px}
#qa .momo-ask .momo-btn{flex:1;width:auto;font-size:12px;padding:7px 6px}
#qa .momo-ask input{flex:1;min-width:0;background:var(--bg);border:1px solid var(--line-strong);
 border-radius:8px;color:var(--fg);padding:6px 9px;font:inherit;font-size:.78rem}
#qa .momo-ask input:focus{outline:1px solid #c9a227;outline-offset:-1px}
#qa .momo-go{display:flex;align-items:center;justify-content:center;padding:6px 9px;
 border-color:#8a6d1f;background:rgba(201,162,39,.16)}
#asst.off #bubble{display:none}#asst.off #orb{opacity:.55;filter:grayscale(.5)}
@media(prefers-reduced-motion:no-preference){
 #orb::before{animation:ring 2.8s ease-out infinite}#orb::after{animation:ring 2.8s ease-out .9s infinite}
 @keyframes ring{0%{transform:scale(1);opacity:.5}100%{transform:scale(1.7);opacity:0}}
 #orb .wv i{animation:eq 1.1s ease-in-out infinite}
 #orb .wv i:nth-child(2){animation-delay:.15s}#orb .wv i:nth-child(3){animation-delay:.3s}#orb .wv i:nth-child(4){animation-delay:.45s}
 @keyframes eq{0%,100%{height:6px}50%{height:20px}}
 /* Momo sbatte le palpebre. Non e' qui ma in SMIL dentro il <symbol>, per la
    ragione detta sopra: il CSS del documento non entra in uno shadow tree.
    Chi ha chiesto meno movimento se lo vede togliere da JS -- cercare
    "prefers-reduced-motion" piu' in basso. */
}
@media(prefers-reduced-motion:reduce){#orb .wv i{height:12px}}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%) translateY(20px);padding:12px 18px;border-radius:10px;background:var(--raised);border:1px solid var(--line-strong);font-size:.85rem;opacity:0;transition:all .25s ease;pointer-events:none;max-width:92vw;box-shadow:var(--shadow);z-index:60}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
@media(prefers-reduced-motion:no-preference){
 .up .led,.led.up{animation:pulse 2.6s ease-in-out infinite}
 @keyframes pulse{0%,100%{opacity:.65}50%{opacity:1}}
 .spark path.line{stroke-dasharray:1200;stroke-dashoffset:1200;animation:draw 1.2s ease forwards}
 @keyframes draw{to{stroke-dashoffset:0}}
}
@media(prefers-reduced-motion:reduce){*{animation-duration:.01ms!important;transition-duration:.01ms!important}}
@media(max-width:720px){.wrap{padding:12px}nav.tabs{top:58px;padding:8px 12px}.tile .v{font-size:1.35rem}header{padding:11px 14px}}

/* ============ v5 LAUNCHER ============ */
:root{--hA:var(--accent);--hB:#9184c6;--hC:#2dd4a7}
/* App-drawer launcher tiles */
.lgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(118px,1fr));gap:12px}
.ltile{position:relative;display:flex;flex-direction:column;align-items:center;gap:9px;padding:18px 8px 13px;
 border:1px solid var(--line);border-radius:16px;background:var(--surface);cursor:pointer;text-decoration:none;color:var(--ink);
 transition:transform .16s ease,border-color .16s ease,box-shadow .16s ease}
.ltile:hover{transform:translateY(-4px) scale(1.03);box-shadow:0 14px 30px rgba(0,0,0,.28);
 border-color:transparent;background:linear-gradient(var(--raised),var(--raised)) padding-box,linear-gradient(120deg,var(--hA),var(--hB),var(--hC)) border-box}
.ltile .lic{width:46px;height:46px;border-radius:12px;display:grid;place-items:center;font-size:1.7rem;overflow:hidden;
 background:color-mix(in srgb,var(--accent) 7%,transparent)}
.ltile .lic img{width:38px;height:38px;object-fit:contain}
.ltile .lname{font-size:.76rem;font-weight:700;text-align:center;line-height:1.2;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.ltile .led{position:absolute;top:9px;right:9px}
.ltile .inf{position:absolute;top:6px;left:6px;width:20px;height:20px;border-radius:50%;border:none;cursor:pointer;
 font:700 .7rem system-ui;color:var(--muted);background:color-mix(in srgb,var(--muted) 14%,transparent);opacity:0;transition:opacity .15s ease}
.ltile:hover .inf{opacity:1}
.ltile .inf:hover{color:var(--ink);background:color-mix(in srgb,var(--accent) 25%,transparent)}
.lsec{margin:20px 0 10px;display:flex;align-items:center;gap:10px;color:var(--muted);font-size:.72rem;font-weight:800;text-transform:uppercase;letter-spacing:.1em}
.lsec::after{content:"";flex:1;height:1px;background:var(--line)}
/* ===== bento services (v6) ===== */
#linkgroups{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:14px;align-items:start}
.bento{position:relative;overflow:hidden;border-radius:22px;padding:18px 18px 16px;border:1px solid var(--line);
 background:linear-gradient(165deg,color-mix(in srgb,var(--bc,#888) 9%,var(--surface)),var(--surface) 55%);box-shadow:var(--shadow)}
.bento::before{content:"";position:absolute;top:-46%;right:-18%;width:65%;height:95%;border-radius:50%;
 background:var(--bc,#888);filter:blur(70px);opacity:.16;pointer-events:none}
.bento h3{display:flex;align-items:center;gap:9px;margin:0 0 13px;font-size:.74rem;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--ink2)}
.bento h3 .cnt{margin-left:auto;font-size:.68rem;font-weight:800;padding:3px 10px;border-radius:999px;
 background:color-mix(in srgb,var(--bc,#888) 18%,transparent);color:var(--bc,#888)}
.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(88px,1fr));gap:9px;position:relative}
.bapp{position:relative;display:flex;flex-direction:column;align-items:center;gap:7px;padding:13px 4px 10px;border-radius:15px;
 background:color-mix(in srgb,var(--ink) 4.5%,transparent);border:1px solid transparent;text-decoration:none;color:var(--ink);
 cursor:pointer;transition:transform .15s ease,border-color .15s ease,background .15s ease}
.bapp:hover{transform:translateY(-3px);border-color:color-mix(in srgb,var(--bc,#888) 65%,transparent);background:color-mix(in srgb,var(--bc,#888) 10%,transparent)}
.bapp .lic{width:40px;height:40px;border-radius:11px;display:grid;place-items:center;font-size:1.45rem;overflow:hidden;background:transparent}
.bapp .lic img{width:34px;height:34px;object-fit:contain}
.bapp .bn{font-size:.67rem;font-weight:700;text-align:center;line-height:1.15;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.bapp .led{position:absolute;top:8px;right:8px;width:7px;height:7px}
.bapp .inf{position:absolute;top:5px;left:5px;width:18px;height:18px;border-radius:50%;border:none;cursor:pointer;
 font:700 .66rem system-ui;color:var(--muted);background:color-mix(in srgb,var(--muted) 14%,transparent);opacity:0;transition:opacity .15s ease}
.bapp:hover .inf{opacity:1}
/* full-width hero banner at the top: pixel-cyberpunk-cute, same language as #quick */
.bento.hero{grid-column:1/-1;border:none;color:var(--ink);cursor:pointer;
 display:grid;grid-template-columns:auto 1fr auto;gap:26px;align-items:center;padding:22px 26px;
 border-radius:0;image-rendering:pixelated;
 clip-path:polygon(14px 0,calc(100% - 14px) 0,100% 14px,100% calc(100% - 14px),calc(100% - 14px) 100%,14px 100%,0 calc(100% - 14px),0 14px);
 background:linear-gradient(165deg,color-mix(in srgb,#43b4c4 8%,var(--surface)),color-mix(in srgb,#cf5fa2 5%,var(--surface))) padding-box,
   linear-gradient(115deg,#cf5fa2,#43b4c4 45%,#9184c6 100%) border-box;
 border:3px solid transparent}
.bento.hero::before{content:none}
.bento.hero::after{content:"";position:absolute;inset:-8px;z-index:-1;clip-path:inherit;
 background:linear-gradient(115deg,#cf5fa2,#43b4c4 45%,#9184c6 100%);filter:blur(26px);opacity:.28}
.bento.hero .hleft{min-width:150px}
.bento.hero h3{color:var(--muted);margin:0 0 4px}
.bento.hero .hnum{font-size:3rem;font-weight:800;line-height:1;font-variant-numeric:tabular-nums;
 background:linear-gradient(120deg,#43b4c4,#9184c6 60%,#cf5fa2);-webkit-background-clip:text;background-clip:text;color:transparent}
.bento.hero .hsub{color:var(--muted);font-size:.8rem;margin-top:2px}
.bento.hero .hbar{height:8px;border-radius:0;background:color-mix(in srgb,var(--ink) 10%,transparent);overflow:hidden;margin:12px 0 0;max-width:260px}
.bento.hero .hbar i{display:block;height:100%;background:linear-gradient(90deg,#43b4c4,#9184c6,#cf5fa2);box-shadow:0 0 10px #43b4c4;
 transition:width .9s cubic-bezier(.22,1,.36,1)}
.bento.hero .hstats{text-align:right;font-size:.8rem;color:var(--muted);line-height:1.8;white-space:nowrap}
.bento.hero .hstats b{color:var(--ink);font-size:1.05rem}
/* alert state: something is down -> the whole hero shifts to a red/amber warning glow */
.bento.hero.alert{background:linear-gradient(165deg,color-mix(in srgb,#ef4444 12%,var(--surface)),color-mix(in srgb,#f59e0b 6%,var(--surface))) padding-box,
   linear-gradient(115deg,#ef4444,#fb7185 50%,#f59e0b 100%) border-box}
.bento.hero.alert::after{background:linear-gradient(115deg,#ef4444,#fb7185 50%,#f59e0b 100%)}
.bento.hero.alert .hnum{background:linear-gradient(120deg,#fb7185,#ef4444 60%,#f59e0b);-webkit-background-clip:text;background-clip:text;color:transparent}
.bento.hero.alert .hbar i{background:linear-gradient(90deg,#f59e0b,#ef4444);box-shadow:0 0 10px #ef4444}
/* middle column: merges the status summary with the quick-launch app shelf */
.hmid{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;gap:10px}
.halert{color:#fb7185;font-size:.76rem;font-weight:800;text-align:center;letter-spacing:.02em}
#quick{display:flex;gap:10px;overflow-x:auto;padding:2px;justify-content:center;flex-wrap:wrap;max-width:100%}
#quick .ltile{
 min-width:72px;padding:10px 6px 8px;border:2px solid transparent;border-radius:0;image-rendering:pixelated;
 clip-path:polygon(7px 0,calc(100% - 7px) 0,100% 7px,100% calc(100% - 7px),calc(100% - 7px) 100%,7px 100%,0 calc(100% - 7px),0 7px);
 background:linear-gradient(var(--surface),var(--surface)) padding-box,
   linear-gradient(135deg,#cf5fa2,#43b4c4 50%,#9184c6 100%) border-box;
 box-shadow:0 0 0 1px rgba(0,0,0,.28),0 8px 18px rgba(0,0,0,.32);
 transition:transform .22s cubic-bezier(.22,1.4,.36,1),box-shadow .22s ease}
#quick .ltile::after{content:"";position:absolute;inset:-3px;z-index:-1;
 clip-path:inherit;background:linear-gradient(135deg,#cf5fa2,#43b4c4 50%,#9184c6 100%);filter:blur(9px);opacity:.3}
#quick .ltile:nth-child(odd):hover{transform:translateY(-5px) scale(1.08) rotate(-2deg)}
#quick .ltile:nth-child(even):hover{transform:translateY(-5px) scale(1.08) rotate(2deg)}
#quick .ltile:hover{box-shadow:0 0 0 1px rgba(0,0,0,.28),0 0 22px rgba(67,180,196,.6),0 14px 26px rgba(0,0,0,.4)}
#quick .lic{width:30px;height:30px;font-size:1.1rem;border-radius:0;
 clip-path:polygon(5px 0,calc(100% - 5px) 0,100% 5px,100% calc(100% - 5px),calc(100% - 5px) 100%,5px 100%,0 calc(100% - 5px),0 5px)}
#quick .lic img{width:23px;height:23px}
#quick .ltile .led{top:8px;right:8px;border-radius:0;width:7px;height:7px}
#quick .ltile .lname{font-weight:800;letter-spacing:.02em;font-size:.66rem}
@media(max-width:900px){.bento.hero{grid-template-columns:1fr;gap:16px;text-align:center}.bento.hero .hstats{text-align:center}.bento.hero .hbar{margin-inline:auto}}
/* modal */
#mask{position:fixed;inset:0;z-index:80;background:rgba(0,0,0,.55);backdrop-filter:blur(3px);display:none}
#mask.show{display:block}
#modal{position:fixed;z-index:81;top:50%;left:50%;transform:translate(-50%,-48%) scale(.97);opacity:0;pointer-events:none;
 width:min(480px,92vw);max-height:80vh;overflow:auto;background:var(--raised);border:1px solid var(--line-strong);border-radius:16px;
 box-shadow:0 30px 70px rgba(0,0,0,.5);transition:all .22s cubic-bezier(.22,1,.36,1)}
#modal.show{opacity:1;transform:translate(-50%,-50%) scale(1);pointer-events:auto}
#modal .mh{display:flex;align-items:center;gap:12px;padding:16px 18px;border-bottom:1px solid var(--line)}
#modal .mh .lic{width:44px;height:44px;border-radius:12px;display:grid;place-items:center;font-size:1.6rem;background:color-mix(in srgb,var(--accent) 8%,transparent)}
#modal .mh .lic img{width:34px;height:34px;object-fit:contain}
#modal .mh b{font-size:1.05rem}
#modal .mh .x{margin-left:auto;width:30px;height:30px;border-radius:8px;border:none;cursor:pointer;color:var(--muted);background:transparent;font-size:1.1rem}
#modal .mh .x:hover{background:color-mix(in srgb,var(--muted) 15%,transparent);color:var(--ink)}
#modal .mb{padding:14px 18px 18px;font-size:.86rem;line-height:1.65}
#modal .mb .mrow{display:flex;justify-content:space-between;gap:10px;padding:6px 0;border-bottom:1px dashed var(--line)}
#modal .mb .mrow span:first-child{color:var(--muted)}
#modal .mb .btn{margin-top:14px}
/* guide operative (GUIDES) -- lette col telefono in mano, quindi passi grandi e leggibili */
#modal .mb .gsec{margin:18px 0 8px;font-size:.68rem;font-weight:800;letter-spacing:.09em;
 text-transform:uppercase;color:var(--accent)}
#modal .mb .glist{margin:0;padding-left:18px}
#modal .mb .glist li{margin:0 0 8px}
#modal .mb .gkv{display:flex;flex-wrap:wrap;gap:4px 8px;margin:6px 0;padding:6px 9px;border-radius:8px;
 background:color-mix(in srgb,var(--muted) 8%,transparent)}
#modal .mb .gkv>span:first-child{flex:0 0 84px;color:var(--muted);font-size:.76rem;text-transform:uppercase;
 letter-spacing:.05em;font-weight:700}
#modal .mb code{padding:1px 5px;border-radius:5px;font-size:.78rem;word-break:break-word;
 background:color-mix(in srgb,var(--accent) 13%,transparent);color:var(--ink)}
/* bento-ize every individual card/tile across all tabs (parity with Servizi) */
#audit{
 border-radius:22px;border:1px solid var(--line);padding:16px;
 background:linear-gradient(165deg,color-mix(in srgb,var(--sec,var(--accent)) 7%,var(--surface)),var(--surface) 60%);
 box-shadow:var(--shadow)}
section.page>h2{border:none;background:transparent;padding:0 4px;min-height:28px;box-shadow:none}
.card,.tile,.donut,.guest,.chart{
 position:relative;overflow:hidden;border-radius:20px;
 background:linear-gradient(165deg,color-mix(in srgb,var(--sec,var(--tc,var(--bc,var(--accent)))) 11%,var(--surface)),var(--surface) 58%)}
.card::after,.tile::after,.donut::after,.guest::after,.chart::after{
 content:"";position:absolute;top:-55%;right:-20%;width:62%;height:100%;border-radius:50%;
 background:var(--sec,var(--tc,var(--bc,var(--accent))));filter:blur(60px);opacity:.16;pointer-events:none;z-index:0}
.card>*,.tile>*,.donut>*,.guest>*,.chart>*{position:relative;z-index:1}
.tile::before{z-index:1}
/* search bar (Servizi + Apps) */
.svcbar{grid-column:1/-1;margin:0 0 4px}
.svcbar input{width:100%;max-width:420px;padding:10px 15px;border-radius:12px;border:1px solid var(--line-strong);
 background:var(--surface);color:var(--ink);font-size:.85rem;outline:none;transition:border-color .15s ease}
.svcbar input:focus{border-color:var(--accent)}
.svcbar input::placeholder{color:var(--muted)}
#hero{margin:2px 0 20px}
.bento.hero .herocol{position:absolute;top:10px;right:12px;z-index:3;width:26px;height:26px;border-radius:7px;border:1px solid var(--line-strong);background:var(--surface);color:var(--muted);cursor:pointer;font-size:.72rem;line-height:1;display:grid;place-items:center;transition:all .15s ease}
.bento.hero .herocol:hover{color:var(--ink);border-color:var(--accent)}
.bento.hero.collapsed .hmid{display:none}
/* monogram icon fallback (instead of emoji) */
.mono{width:100%;height:100%;display:grid;place-items:center;border-radius:inherit;color:#fff;font-weight:800;font-size:.95rem;letter-spacing:.02em}
/* role gating: normal users see only their personal home on Overview */
body.role-user #p-overview>h2,body.role-user #p-overview .tiles,body.role-user #p-overview .charts,
body.role-user #p-overview .donuts,body.role-user #p-overview #disks,body.role-user #p-overview .guests,
body.role-user #p-overview #topcons,
body.role-user .bento.hero .hstats{display:none}
#userhome{display:none}
body.role-user #userhome{display:block}
/* personal user home: welcome + big pixel-neon app tiles */
.uwelcome{text-align:center;margin:6px 0 26px}
.uwelcome .uhi{font-family:ui-monospace,'Cascadia Code',Consolas,monospace;font-weight:800;font-size:1.7rem;letter-spacing:.04em;
 background:linear-gradient(120deg,#cf5fa2,#43b4c4 52%,#9184c6);-webkit-background-clip:text;background-clip:text;color:transparent}
.uwelcome .usub{color:var(--muted);font-size:.9rem;margin-top:6px}
.uhsec{display:flex;align-items:center;gap:10px;margin:6px 2px 14px;color:var(--muted);font-size:.72rem;
 font-weight:800;text-transform:uppercase;letter-spacing:.12em}
.uhsec::before{content:"";width:8px;height:8px;background:#43b4c4;box-shadow:0 0 8px #43b4c4;flex:0 0 auto;animation:pxblink 1.4s steps(2) infinite}
.uhsec::after{content:"";flex:1;height:1px;background:var(--line)}
@keyframes pxblink{50%{opacity:.25}}
.ugrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:18px}
.utile{position:relative;display:flex;flex-direction:column;align-items:center;gap:12px;padding:26px 12px 18px;
 border:2px solid transparent;border-radius:0;text-decoration:none;color:var(--ink);image-rendering:pixelated;
 clip-path:polygon(11px 0,calc(100% - 11px) 0,100% 11px,100% calc(100% - 11px),calc(100% - 11px) 100%,11px 100%,0 calc(100% - 11px),0 11px);
 background:linear-gradient(165deg,color-mix(in srgb,#43b4c4 7%,var(--surface)),var(--surface) 60%) padding-box,
   linear-gradient(135deg,#cf5fa2,#43b4c4 50%,#9184c6 100%) border-box;
 box-shadow:0 0 0 1px rgba(0,0,0,.28),0 10px 24px rgba(0,0,0,.34);transition:transform .22s cubic-bezier(.22,1.4,.36,1),box-shadow .22s ease}
.utile::after{content:"";position:absolute;inset:-4px;z-index:-1;clip-path:inherit;
 background:linear-gradient(135deg,#cf5fa2,#43b4c4 50%,#9184c6 100%);filter:blur(13px);opacity:.28}
.utile:nth-child(odd):hover{transform:translateY(-7px) scale(1.05) rotate(-1.5deg)}
.utile:nth-child(even):hover{transform:translateY(-7px) scale(1.05) rotate(1.5deg)}
.utile:hover{box-shadow:0 0 0 1px rgba(0,0,0,.28),0 0 26px rgba(67,180,196,.6),0 16px 30px rgba(0,0,0,.42)}
.utile .uic{width:58px;height:58px;display:grid;place-items:center;font-size:2rem;overflow:hidden;border-radius:0;
 clip-path:polygon(8px 0,calc(100% - 8px) 0,100% 8px,100% calc(100% - 8px),calc(100% - 8px) 100%,8px 100%,0 calc(100% - 8px),0 8px)}
.utile .uic img{width:46px;height:46px;object-fit:contain}
.utile .un{font-weight:800;font-size:.9rem;text-align:center;line-height:1.15}
.utile .uled{position:absolute;top:11px;right:11px;width:8px;height:8px;border-radius:0}
.uempty{text-align:center;color:var(--muted);padding:40px 20px;font-size:.95rem;line-height:1.7}
.uacts{display:flex;gap:12px;flex-wrap:wrap;justify-content:center;margin-top:26px}
.uacts .btn{width:auto;padding:11px 20px}
/* small icon buttons on IAM rows */
.ibt{width:26px;height:26px;border-radius:7px;border:1px solid var(--line-strong);background:var(--surface);
 color:var(--ink);cursor:pointer;font-size:.8rem;display:inline-grid;place-items:center;transition:all .15s ease}
.ibt:hover{border-color:var(--accent);transform:translateY(-1px)}
.ibt.danger:hover{border-color:var(--led-bad);color:var(--led-bad)}
/* audit list */
#audit{grid-column:1/-1}
#audit .arow{display:flex;gap:10px;align-items:center;padding:8px 6px;border-bottom:1px dashed var(--line);font-size:.8rem}
#audit .arow:last-child{border-bottom:none}
#audit .abadge{padding:3px 9px;border-radius:999px;font-size:.68rem;font-weight:800}
/* footer */
/* ===== v8: symmetry + motion ===== */
.tiles{grid-template-columns:repeat(6,1fr)}
@media(max-width:1500px){.tiles{grid-template-columns:repeat(3,1fr)}}
@media(max-width:760px){.tiles{grid-template-columns:repeat(2,1fr)}}
.charts{grid-template-columns:1fr 1fr}
@media(max-width:760px){.charts{grid-template-columns:1fr}}
.disks .tile,#disks{}
#disks{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
/* equal-height cards, action pinned to bottom -> symmetric rows */
.grid{align-items:stretch}
.grid>.card{display:flex;flex-direction:column}
.grid>.card>.btn:last-child,.grid>.card .rows+*:last-child{margin-top:auto}
.guests,.donuts{align-items:stretch}
.guest{display:flex;flex-direction:column;justify-content:center}
/* refined hover on everything interactive */
.tile,.donut,.guest,.chart{transition:transform .18s cubic-bezier(.22,1,.36,1),box-shadow .18s ease}
.tile:hover,.donut:hover,.chart:hover{transform:translateY(-3px)}
/* smooth entrance for panels + cards (calm, not flashy) */
@media(prefers-reduced-motion:no-preference){
 section.page.on .bento,section.page.on #tiles,section.page.on .charts,
 section.page.on .donuts,section.page.on #disks,section.page.on .guests,
 section.page.on #dcards,section.page.on #pbscards,section.page.on #acards,
 section.page.on #vmcards,section.page.on #audit,section.page.on #quick{
  animation:rise .45s cubic-bezier(.22,1,.36,1) both}
 @keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
 .bento .bapp,.lgrid .ltile,#quick .ltile{animation:pop .4s cubic-bezier(.22,1,.36,1) both}
 @keyframes pop{from{opacity:0;transform:scale(.94)}to{opacity:1;transform:none}}
}
/* section headers: animated accent underline */
section.page>h2{position:relative}
section.page>h2::after{content:"";position:absolute;left:0;bottom:-3px;height:2px;width:38px;border-radius:2px;
 background:linear-gradient(90deg,var(--sec,var(--accent)),transparent);opacity:.9}
footer{margin:34px 0 14px;text-align:center;color:var(--muted);font-size:.78rem;line-height:1.9}
footer a{color:var(--accent);text-decoration:none;font-weight:700}
footer a:hover{text-decoration:underline}
/* assistant Q&A chips */
#qa{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
#qa button{font:600 .74rem system-ui;padding:6px 10px;border-radius:8px;cursor:pointer;color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,transparent);border:1px solid color-mix(in srgb,var(--accent) 35%,transparent)}
#qa button:hover{background:color-mix(in srgb,var(--accent) 20%,transparent)}
/* ===== Enterprise IAM ===== */
.iam-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));gap:12px;margin:6px 0 18px}
.iam-stat{position:relative;overflow:hidden;padding:14px 16px;border:1px solid var(--line);border-radius:13px;background:var(--surface);box-shadow:var(--shadow)}
.iam-stat::before{content:"";position:absolute;inset:0 auto 0 0;width:3px;background:var(--sc,var(--accent))}
.iam-stat .n{font-size:1.7rem;font-weight:800;font-variant-numeric:tabular-nums;line-height:1;color:var(--ink)}
.iam-stat .l{color:var(--muted);font-size:.66rem;text-transform:uppercase;letter-spacing:.07em;margin-top:7px}
.iam-panel{border:1px solid var(--line);border-radius:15px;background:var(--surface);box-shadow:var(--shadow);margin-bottom:18px;overflow:hidden}
.iam-phead{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:13px 18px;border-bottom:1px solid var(--line);background:color-mix(in srgb,var(--accent) 4%,transparent)}
.iam-ptitle{font-weight:800;font-size:.9rem;display:flex;align-items:center;gap:9px}
.iam-count{color:var(--muted);font-weight:700;font-size:.72rem;padding:2px 9px;border-radius:999px;border:1px solid var(--line-strong);background:var(--raised)}
.iam-ptools{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.iam-search{padding:8px 12px;border-radius:9px;border:1px solid var(--line-strong);background:var(--raised);color:var(--ink);font-size:.82rem;min-width:170px}
.iam-search:focus{outline:none;border-color:var(--accent)}
.iam-thead,.iam-urow{display:grid;grid-template-columns:minmax(170px,1.6fr) 116px 104px minmax(150px,1.4fr) auto;gap:12px;align-items:center}
.iam-thead{padding:9px 18px;border-bottom:1px solid var(--line);color:var(--muted);font-size:.62rem;text-transform:uppercase;letter-spacing:.08em;font-weight:800}
.iam-urow{padding:11px 18px;border-bottom:1px dashed var(--line);transition:background .12s ease}
.iam-urow:last-child{border-bottom:none}
.iam-urow:hover{background:color-mix(in srgb,var(--accent) 5%,transparent)}
.iam-id{display:flex;align-items:center;gap:11px;min-width:0}
.iam-av{width:34px;height:34px;flex:0 0 auto;border-radius:9px;display:grid;place-items:center;font-weight:800;font-size:.86rem;color:#fff;box-shadow:inset 0 0 0 1px rgba(255,255,255,.16)}
.iam-nm{min-width:0}
.iam-nm b{display:block;font-size:.85rem;line-height:1.25}
.iam-nm span{display:block;color:var(--muted);font-size:.7rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.iam-badge{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:999px;font-size:.65rem;font-weight:800;white-space:nowrap}
.iam-badge.ok{background:color-mix(in srgb,var(--led-good) 15%,transparent);color:var(--led-good)}
.iam-badge.off{background:color-mix(in srgb,var(--led-bad) 15%,transparent);color:var(--led-bad)}
.iam-badge.adm{background:color-mix(in srgb,#f5c451 20%,transparent);color:#b7791f}
.iam-badge.usr{background:color-mix(in srgb,var(--muted) 15%,transparent);color:var(--muted)}
:root[data-theme="dark"] .iam-badge.adm{color:#f5c451}
.iam-apps-mini{display:flex;flex-wrap:wrap;gap:5px}
.iam-acts{display:flex;gap:5px;justify-self:end}
@media(max-width:820px){.iam-thead{display:none}
 .iam-urow{grid-template-columns:1fr;row-gap:9px}.iam-acts{justify-self:start}}
.iam-appgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(258px,1fr));gap:12px;padding:16px 18px}
.iam-appc{border:1px solid var(--line);border-radius:12px;background:var(--raised);padding:13px 14px;display:flex;flex-direction:column;gap:9px}
.iam-appc .ah{display:flex;align-items:center;justify-content:space-between;gap:8px}
.iam-appc .an{font-weight:800;font-size:.83rem}
.iam-appc .sso{font-size:.58rem;font-weight:800;text-transform:uppercase;letter-spacing:.05em;padding:2px 7px;border-radius:6px;background:color-mix(in srgb,var(--led-good) 16%,transparent);color:var(--led-good)}
.iam-appc .cnt{color:var(--muted);font-size:.7rem}
.iam-appc .mem{display:flex;flex-wrap:wrap;gap:5px;min-height:20px}
</style></head><body>
<header>
 <div class="hslot hleft"><span id="clock"></span></div>
 <div class="brand">
  <svg class="crest" viewBox="0 0 48 52" width="34" height="37" aria-hidden="true">
   <defs><linearGradient id="crn" x1="0" y1="0" x2="1" y2="1">
     <stop offset="0%" stop-color="#cf5fa2"/><stop offset="50%" stop-color="#43b4c4"/><stop offset="100%" stop-color="#9184c6"/>
   </linearGradient></defs>
   <!-- hexagonal shield: faint fill + crisp frame -->
   <path d="M24 13 L41 21 V35 L24 48 L7 35 V21 Z" fill="url(#crn)" opacity=".13"/>
   <path d="M24 13 L41 21 V35 L24 48 L7 35 V21 Z" fill="none" stroke="url(#crn)" stroke-width="2.3" stroke-linejoin="round"/>
   <!-- sovereign crown resting on the crest, single gem -->
   <path d="M13 14 L17 7 L24 12 L31 7 L35 14 Z" fill="url(#crn)"/>
   <rect x="22.3" y="3.4" width="3.4" height="3.4" fill="#43b4c4"/>
   <!-- the sovereign mesh: a core node linked to three satellites -->
   <path d="M24 31 L16.5 26 M24 31 L31.5 27 M24 31 L24 41.5" fill="none" stroke="url(#crn)" stroke-width="1.3" opacity=".85"/>
   <circle cx="16.5" cy="26" r="1.9" fill="url(#crn)"/>
   <circle cx="31.5" cy="27" r="1.9" fill="url(#crn)"/>
   <circle cx="24" cy="41.5" r="1.9" fill="url(#crn)"/>
   <circle cx="24" cy="31" r="3.4" fill="url(#crn)"/>
  </svg>
  <div class="btxt"><h1>SOVEREIGN&nbsp;DASHBOARD</h1><div class="sub">Proxmox &middot; VPN/LAN only</div></div>
 </div>
 <div class="hslot hright">
  <span class="pill" id="statuspill"><span class="led nn"></span><span id="statustxt">loading&hellip;</span></span>
  <span class="pill" id="userpill" style="display:none"><span class="uic" aria-hidden="true"></span><b id="username"></b></span>
  <button class="iconbtn" id="logoutbtn" title="Esci" aria-label="Logout" style="display:none">&#9099;</button>
  <button class="iconbtn" id="themebtn" title="Tema chiaro/scuro" aria-label="Toggle theme">&#127769;</button>
 </div>
</header>
<nav class="tabs" role="tablist">
 <button class="tab on" data-p="overview">Overview</button>
 <button class="tab" data-p="services">Servizi</button>
 <button class="tab" data-p="data">Dati &amp; Backup</button>
 <button class="tab" data-p="apps">Apps</button>
 <button class="tab" data-p="iam">IAM</button>
</nav>
<div class="wrap">
<div id="hero"></div>

<section class="page on" id="p-overview" style="--sec:var(--accent)">
 <div id="userhome"></div>
 <h2>Stato del sistema</h2>
 <div class="tiles" id="tiles"></div>
 <div class="charts">
  <div class="chart" id="c-cpu" style="--sec:var(--s1)"><div class="t"><span class="n">CPU host</span><span><span class="now" id="cpu-now">-</span><span class="u">%</span></span></div>
   <div class="rng"><button class="rngbtn on" data-r="20m" onclick="setChartRange('cpu','20m')">20m</button><button class="rngbtn" data-r="2h" onclick="setChartRange('cpu','2h')">2h</button><button class="rngbtn" data-r="2d" onclick="setChartRange('cpu','2d')">2g</button><button class="rngbtn" data-r="7d" onclick="setChartRange('cpu','7d')">7g</button></div>
   <svg class="spark" viewBox="0 0 600 96" preserveAspectRatio="none"></svg><div class="tip"></div><div class="axis"></div></div>
  <div class="chart" id="c-mem" style="--sec:var(--s2)"><div class="t"><span class="n">RAM host</span><span><span class="now" id="mem-now">-</span><span class="u">%</span></span></div>
   <div class="rng"><button class="rngbtn on" data-r="20m" onclick="setChartRange('mem','20m')">20m</button><button class="rngbtn" data-r="2h" onclick="setChartRange('mem','2h')">2h</button><button class="rngbtn" data-r="2d" onclick="setChartRange('mem','2d')">2g</button><button class="rngbtn" data-r="7d" onclick="setChartRange('mem','7d')">7g</button></div>
   <svg class="spark" viewBox="0 0 600 96" preserveAspectRatio="none"></svg><div class="tip"></div><div class="axis"></div></div>
 </div>
 <h2 style="--sec:#fb7185">Top consumatori · adesso</h2>
 <div id="topcons" class="topcons"></div>
 <h2 style="--sec:var(--s1)">Storage</h2>
 <div class="donuts" id="donuts"></div>
 <h2 style="--sec:#fbbf24">Temperatura dischi (SMART)</h2>
 <div class="tiles" id="disks"></div>
 <h2 style="--sec:var(--s2)">Guest (VM &amp; LXC)</h2>
 <div class="guests" id="guests"></div>
</section>

<section class="page" id="p-services" style="--sec:var(--accent)">
 <div id="linkgroups"></div>
</section>

<section class="page" id="p-data" style="--sec:var(--led-warn)">
 <h2 style="--sec:var(--led-warn)">Dati critici &amp; backup</h2>
 <p class="note">Immich non &egrave; mai arrestabile da qui. Forzare un backup &egrave; sempre sicuro.</p>
 <div class="grid" id="dcards"></div>
 <h2 style="--sec:var(--led-good)">Snapshot PBS</h2>
 <div class="grid" id="pbscards"></div>
 <h2 style="--sec:var(--s1)">Operazioni &amp; audit</h2>
 <div class="grid" style="grid-template-columns:1fr">
  <div id="audit"></div>
 </div>
</section>

<section class="page" id="p-apps" style="--sec:#9184c6">
 <h2 style="--sec:#9184c6">Apps &mdash; start / stop</h2>
 <p class="note">Ogni azione chiede nome + motivo, va nell'audit log e invia una email. Le app con 💾 contengono dati e vengono fermate in modo pulito. <b>Immich, Vaultwarden, NPM, AdGuard, Headscale, Authentik</b> non sono mai arrestabili da qui.</p>
 <div class="svcbar"><input id="app-search" type="search" placeholder="🔎 Cerca un'app…" autocomplete="off"></div>
 <div class="grid" id="acards"></div>
 <h2 style="--sec:#60a5fa">Guest interi (VM)</h2>
 <p class="note">Spegnimento/accensione pulito (ACPI) delle VM approvate. Immich (VM811) e l'infrastruttura non sono qui.</p>
 <div class="grid" id="vmcards"></div>
</section>

<section class="page" id="p-iam" style="--sec:#2dd4a7">
 <h2 style="--sec:#2dd4a7">Identity &amp; Access Management</h2>
 <p class="note" id="iam-note">Directory unica LDAP/SSO &mdash; una sola password su tutti i servizi collegati.</p>
 <div class="iam-stats" id="iam-stats"></div>
 <div class="iam-panel" id="iam-users-panel">
  <div class="iam-phead">
   <span class="iam-ptitle" id="iam-admin-head">👥 Directory utenze <span class="iam-count" id="iam-ucount">·</span></span>
   <div class="iam-ptools" id="iam-tools">
    <input id="iam-search" class="iam-search" placeholder="🔎 Cerca nome, utente o email…" oninput="iamFilter()" autocomplete="off">
    <button class="btn act" style="width:auto;margin:0;padding:8px 14px" onclick="iamCreateUser()">➕ Nuova utenza</button>
   </div>
  </div>
  <div id="iam-users">caricamento…</div>
 </div>
 <div class="iam-panel" id="iam-apps-panel">
  <div class="iam-phead"><span class="iam-ptitle">🔐 Applicazioni &amp; accessi <span class="iam-count" id="iam-acount">·</span></span></div>
  <div class="iam-appgrid" id="iam-apps"></div>
 </div>
 <div class="iam-panel" id="iam-vpn-panel">
  <div class="iam-phead">
   <span class="iam-ptitle">🌐 Accesso VPN &mdash; chi è fuori casa <span class="iam-count" id="iam-vpncount">·</span></span>
   <div class="iam-ptools">
    <a class="btn" style="width:auto;margin:0;padding:8px 14px;text-decoration:none;display:inline-block" href="https://headplane.internal/admin" target="_blank" rel="noopener">🌐 Console Headplane ↗</a>
    <button class="btn act" style="width:auto;margin:0;padding:8px 14px" onclick="vpnAdd()">➕ Aggiungi dispositivo</button>
   </div>
  </div>
  <div id="iam-vpn" style="padding:10px 16px">caricamento…</div>
 </div>
</section>

<footer>
 <b>Sovereign Homelab</b> · gestito da NPM + AdGuard + Headscale · nessun tracciamento<br>
 <a href="https://github.com/Mohamed-DN/Sovereign-Homelab" target="_blank" rel="noopener">Repository GitHub</a>
 &nbsp;·&nbsp; <a href="https://trust.internal" target="_blank" rel="noopener">Il browser non si fida? Installa la CA (trust.internal)</a>
</footer>
</div>
<div id="mask"></div>
<div id="modal" role="dialog" aria-modal="true">
 <div class="mh"><span class="lic" id="m-ic"></span><b id="m-t"></b><button class="x" id="m-x">&times;</button></div>
 <div class="mb" id="m-b"></div>
</div>
<!-- IL MARCHIO DI MOMO: mago meccanico, in oro.

     TRE CORREZIONI di questa versione, tutte chieste da Mohamed guardandolo.

     1. L'OCCHIO DESTRO DEVE SEMBRARE UNA MACCHINA FOTOGRAFICA, non un
        occhio. Prima era un disco luminoso tondo: quello legge come una
        pupilla, e infatti sembrava un occhio. Cio' che fa "obiettivo" sono
        tre cose precise, e nessuna e' il bagliore:
          * la GHIERA ZIGRINATA (i trattini attorno alla canna): si ottiene
            con stroke-dasharray su un cerchio, non con venti trattini
            disegnati a mano;
          * il DIAFRAMMA A LAMELLE: un'apertura ESAGONALE, non tonda, con i
            sei tagli delle lamelle che partono dai vertici. Un'apertura
            tonda torna a essere una pupilla;
          * il RIFLESSO OBLIQUO sul vetro, che dice "c'e' una lente".
        Il puntino rosso in alto e' la spia di registrazione: costa due
        righe e chiude il significato.

     2. DIETRO L'OROLOGIO SI VEDONO I SUOI INGRANAGGI. E' un quadrante
        SCHELETRATO: il quadrante non e' un disco pieno ma un ANELLO (un
        cerchio spesso senza riempimento), e dal buco al centro si vedono le
        ruote dentate disegnate PRIMA di lui. L'ordine e' la tecnica: in SVG
        vince chi e' disegnato per ultimo, quindi "dietro" si ottiene
        disegnando prima.

     3. IL CAPPELLO. I precedenti erano un cono tozzo su una tesa a
        mandorla. Ora il cono e' SLANCIATO e la punta FLETTE di lato -- e'
        la flessione a dire "mago", non l'altezza -- e la tesa ha le punte
        laterali che RISALGONO invece di essere un'ellisse piatta. Sotto la
        punta si vede il bordo posteriore della tesa: e' quella riga a dare
        profondita', senza la quale un cappello di fronte sembra un
        cartonato.

     PROPORZIONI: testa raggio 32 in (50;60), occhi 14,5 (il 45% della
     testa), tesa larga 84. Regola: il cappello puo' essere alto quanto
     vuole, ma non piu' largo della testa piu' un quarto, se no la faccia
     diventa il sottotitolo del cappello.

     L'ORO NON E' UN COLORE, e' un gradiente piu' un bordo piu' scuro.

     PERCHE' NON C'E' NESSUNA ANIMAZIONE SMIL. La copia che vive nell'orb
     viene clonata con innerHTML, e SMIL inserito cosi' non entra nella
     linea del tempo del documento: resta fermo al primo fotogramma. Tutto
     il movimento sta nel CSS, che nella copia clonata arriva.

     DUE VERSIONI: #momo-marchio da ~36px in su, #momo-mini per 18-24px.
     Le parti che ruotano hanno il perno in coordinate del viewBox
     (transform-box: view-box). -->
<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false"><defs>
 <linearGradient id="momoOro" x1="0" y1="0" x2=".35" y2="1">
  <stop offset="0" stop-color="#fdf3cd"/><stop offset=".3" stop-color="#eccb63"/>
  <stop offset=".64" stop-color="#c9a227"/><stop offset="1" stop-color="#7d6119"/>
 </linearGradient>
 <linearGradient id="momoOroTesa" x1="0" y1="0" x2="0" y2="1">
  <stop offset="0" stop-color="#f7e6a6"/><stop offset=".45" stop-color="#d9b445"/>
  <stop offset="1" stop-color="#8a6b1c"/>
 </linearGradient>
 <linearGradient id="momoQuadrante" x1="0" y1="0" x2="0" y2="1">
  <stop offset="0" stop-color="#fdf6df"/><stop offset="1" stop-color="#e0c88e"/>
 </linearGradient>
 <linearGradient id="momoCanna" x1="0" y1="0" x2=".4" y2="1">
  <stop offset="0" stop-color="#6c757e"/><stop offset=".5" stop-color="#39414a"/>
  <stop offset="1" stop-color="#1c2228"/>
 </linearGradient>
 <radialGradient id="momoVetro" cx=".36" cy=".32" r=".8">
  <stop offset="0" stop-color="#cdf8ff"/><stop offset=".45" stop-color="#33bfdc"/>
  <stop offset="1" stop-color="#083f55"/>
 </radialGradient>
 <symbol id="momo-marchio" viewBox="0 0 100 100">
  <!-- La testa e' un ARCO, non un cerchio: con una tesa ondulata il cerchio
       chiuso spuntava fuori nei due spicchi che ne' il cono ne' la tesa
       coprono. Un arco che parte da sotto la tesa non ha quel problema. -->
  <path class="testa" d="M21 50C13 74 28 95 50 95s37-21 29-45" fill="none"
   stroke="url(#momoOro)" stroke-width="2.6" stroke-linecap="round"/>

  <!-- OCCHIO SINISTRO: orologio scheletrato. Prima la cavita' scura, poi le
       ruote dentate, poi il quadrante come ANELLO: il buco al centro lascia
       vedere il meccanismo che sta sotto. -->
  <circle cx="34" cy="62" r="14.5" fill="url(#momoOro)"/>
  <circle cx="34" cy="62" r="12.6" fill="#231d12"/>
  <g class="ruota-a" fill="none" stroke="url(#momoOro)" stroke-width="1.1">
   <circle cx="30.5" cy="58.5" r="4.2"/>
   <path d="M30.5 53.5v1.6M30.5 63.5v-1.6M25.5 58.5h1.6M35.5 58.5h-1.6M27 55l1.1 1.1M34 62l-1.1-1.1M34 55l-1.1 1.1M27 62l1.1-1.1"/>
  </g>
  <g class="ruota-b" fill="none" stroke="url(#momoOro)" stroke-width="1">
   <circle cx="37.6" cy="66.4" r="3.2"/>
   <path d="M37.6 62.5v1.3M37.6 70.3v-1.3M33.7 66.4h1.3M41.5 66.4h-1.3M34.8 63.6l.9.9M40.4 69.2l-.9-.9M40.4 63.6l-.9.9M34.8 69.2l.9-.9"/>
  </g>
  <g class="ruota-c" fill="none" stroke="url(#momoOro)" stroke-width=".9" opacity=".8">
   <circle cx="31" cy="67.5" r="2.4"/>
   <path d="M31 64.5v1M31 70.5v-1M28 67.5h1M34 67.5h-1"/>
  </g>
  <circle class="quadrante" cx="34" cy="62" r="10.2" fill="none" stroke="url(#momoQuadrante)" stroke-width="4.6"/>
  <g fill="#3b3524">
   <rect x="33.1" y="51.9" width="1.8" height="2.8" rx=".6"/>
   <rect x="33.1" y="69.3" width="1.8" height="2.8" rx=".6"/>
   <rect x="23.9" y="61.1" width="2.8" height="1.8" rx=".6"/>
   <rect x="41.3" y="61.1" width="2.8" height="1.8" rx=".6"/>
  </g>
  <path class="lancetta-ore" d="M34 62 34 55" stroke="#1d3f63" stroke-width="2.1" stroke-linecap="round" fill="none"/>
  <path class="lancetta-min" d="M34 62 34 52.4" stroke="#1d3f63" stroke-width="1.5" stroke-linecap="round" fill="none"/>
  <circle class="perno" cx="34" cy="62" r="1.6" fill="#1d3f63"/>

  <!-- OCCHIO DESTRO: obiettivo. Ghiera zigrinata, canna, diaframma a lamelle
       ESAGONALE, riflesso obliquo, spia di registrazione. -->
  <circle cx="66" cy="62" r="14.5" fill="url(#momoOro)"/>
  <circle cx="66" cy="62" r="12.8" fill="url(#momoCanna)"/>
  <circle class="zigrino" cx="66" cy="62" r="11.4" fill="none" stroke="#98a1aa" stroke-width="2.4"
   stroke-dasharray="1.5 2.6" opacity=".9"/>
  <circle cx="66" cy="62" r="9.4" fill="#12171c" stroke="#5c646d" stroke-width="1.3"/>
  <g class="iride">
   <path d="M71.5 62 68.75 66.76 63.25 66.76 60.5 62 63.25 57.24 68.75 57.24Z" fill="url(#momoVetro)"/>
   <g fill="none" stroke="#8e979f" stroke-width=".9" stroke-linecap="round">
    <path d="M71.5 62 73.1 66.1M68.75 66.76 66 70.2M63.25 66.76 58.9 66.1"/>
    <path d="M60.5 62 58.9 57.9M63.25 57.24 66 53.8M68.75 57.24 73.1 57.9"/>
   </g>
   <path d="M62.8 58.9 66.4 62.5" stroke="#eafdff" stroke-width="1.8" stroke-linecap="round" opacity=".75" fill="none"/>
  </g>
  <circle class="spia" cx="73.4" cy="53.4" r="1.5" fill="#ff5b5b"/>

  <path class="bocca" fill="none" stroke="#35e8e0" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"
   d="M30 81H41L45.5 87h9L59 81h11"/>

  <g class="cappello">
   <!-- Sul modello del cappello da strega passato da Mohamed il 2026-08-03:
        CORPO SCURO col filo d'oro, non oro pieno. E' il contorno a disegnare
        la forma, ed e' per questo che regge una sagoma complicata come
        questa dove una campitura piena diventava una macchia.
        LA PUNTA SI AFFLOSCIA a destra e piega verso il basso: e' quel
        cedimento a dire "strega". Un cono dritto, per quanto alto, resta un
        cono.
        LA TESA E' ONDULATA, non un'ellisse: le due punte laterali stanno
        piu' in basso e il bordo risale al centro. L'ellisse piatta delle
        versioni precedenti e' cio' che faceva sembrare tutto un fungo.
        LA FASCIA e' dello stesso cyan della bocca: due accenti dello stesso
        colore legano il marchio, tre colori lo slegano. -->
   <path class="cappello-cono" fill="#1c1610" stroke="url(#momoOro)" stroke-width="2" stroke-linejoin="round"
    d="M33 43C34 29 39 16 46 8c4.5-5.5 12-7.5 16.5-4s3.5 9-2 11c-5.5 2-8.5 2-10 6.5-2.5 7 4 15.5 16.5 21.5Z"/>
   <path class="cappello-tesa" fill="#1c1610" stroke="url(#momoOro)" stroke-width="2" stroke-linejoin="round"
    d="M11 46C15 37 25 35 34.5 37c7.5 1.5 24 1.5 31.5 0 9.5-2 19 0 23 9-6 9.5-21 12.5-39 12.5S17 55.5 11 46Z"/>
   <path class="cappello-fascia" fill="none" stroke="url(#momoOro)" stroke-width="5.2" stroke-linecap="round"
    d="M34 41C42 45 58 45 66 40.5"/>
  </g>
  <path class="stella" fill="#fdf3cd"
   d="M42 20.5 43.7 24.3 47.5 26 43.7 27.7 42 31.5 40.3 27.7 36.5 26 40.3 24.3Z"/>
 </symbol>
 <symbol id="momo-mini" viewBox="0 0 100 100">
  <circle cx="50" cy="62" r="31" fill="none" stroke="url(#momoOro)" stroke-width="5"/>
  <circle cx="34" cy="62" r="13" fill="url(#momoQuadrante)" stroke="url(#momoOro)" stroke-width="4"/>
  <circle cx="66" cy="62" r="13" fill="url(#momoCanna)" stroke="url(#momoOro)" stroke-width="4"/>
  <path d="M70.5 62 63.5 66 63.5 58Z" fill="url(#momoVetro)"/>
  <path d="M34 62 34 53" stroke="#1d3f63" stroke-width="3.6" stroke-linecap="round" fill="none"/>
  <path fill="none" stroke="#35e8e0" stroke-width="5.4" stroke-linecap="round" stroke-linejoin="round"
   d="M31 81H41L45.5 87h9L59 81h10"/>
  <path fill="url(#momoOro)" stroke="#8a6b1c" stroke-width="2.2" stroke-linejoin="round"
   d="M36 34C37 24 40 14 45.5 8c2-2.5 5.5-3.5 7.5-2s1 4.5-.5 7c-3 5-3.5 12-1.5 17 1.3 2.5 3 3.5 11 4Z"/>
  <path fill="url(#momoOroTesa)" stroke="#8a6b1c" stroke-width="2.2" stroke-linejoin="round"
   d="M12 42C15 32 29.5 29 50 29s35 3 38 13c-3 9-17.5 13-38 13S15 51 12 42Z"/>
 </symbol>
</defs></svg>
<div id="asst">
 <button id="orb" title="Chiedi a Momo" aria-label="Chiedi a Momo"><svg class="bot" aria-hidden="true"><use href="#momo-marchio"/></svg></button>
 <div id="bubble"><span class="x" id="asstx">&times;</span><span id="asstmsg">Sono Momo.</span><div id="qa"></div><span class="hint">Le risposte arrivano da Momo &middot; la &times; nasconde l'assistente</span></div>
</div>
<div id="toast"></div>
<script>
const $=id=>document.getElementById(id),toast=$('toast');
let D=null,first=true;
/* Curated brand icons (homarr-labs/dashboard-icons via jsdelivr) used only when
   a service's own favicon.ico fails to load. No image-generation tool is
   available in this environment, so this is the closest practical substitute
   for "nice retro icons where they're missing" -- one small cached SVG fetch
   per uncovered service, same pattern many self-hosted dashboards use. */
const ICON_CDN_BASE='https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons@main/svg/';
const ICON_CDN_FILES={adguard:'adguard-home',headplane:'headscale',npm:'nginx-proxy-manager',proxmox:'proxmox',
 pbs:'proxmox-backup-server',authentik:'authentik','uptime-kuma':'uptime-kuma',beszel:'beszel',dozzle:'dozzle',
 netalertx:'netalertx',scrutiny:'scrutiny',ntfy:'ntfy',vaultwarden:'vaultwarden',immich:'immich',
 nextcloud:'nextcloud',syncthing:'syncthing',paperless:'paperless-ngx','home-assistant':'home-assistant',
 jellyfin:'jellyfin',freshrss:'freshrss',karakeep:'karakeep',searxng:'searxng',forgejo:'forgejo',
 obsidian:'obsidian'};
const ICON_CDN=Object.fromEntries(Object.entries(ICON_CDN_FILES).map(([slug,f])=>[slug,ICON_CDN_BASE+f+'.svg']));
/* Paperless-ngx's real brand mark (own favicon + the CDN icon) is a very dark
   forest green (#17541f) that all but disappears on the dashboard's dark
   tiles. Same leaf glyph, recoloured to a lighter, legible green, inlined so
   it never depends on an external fetch. */
const ICON_OVERRIDE={paperless:"data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHhtbDpzcGFjZT0icHJlc2VydmUiIHZpZXdCb3g9IjQzLjM4IDAuMTQgNDI1LjMyIDUxMi4wMiI+PHBhdGggZD0iTTEzNi44IDQ1OS42Yy0yLjMtMTAuOC02LjktMzIuNS03LjQtMzIuNS05Ni41LTU3LjctODUuMS0xNTcuNi01My4xLTIxNC43IDYuOSA3MS45IDEzNC4yIDEyMS42IDYwIDIwOS42LS42IDEuMSAzLjQgMTQuOCA2LjkgMjcuNCAxNC44LTI1LjEgMzcuMS01NS40IDM2LTU4LjItOTEuNC0yMjIuNyAxOTQuMS0yMzkuOCAyNTMuNS0zNzggMjYuOCAxMzMuNi0xMy43IDM0MC4zLTI0My4zIDM5Mi45LTEuMS42LTQxLjcgNzEuOS00My40IDcyLjUgMC0xLjEtMTcuMS0uNi0xNC44LTYuMyAxLjEtMy42IDMuMy04LjEgNS42LTEyLjdtNTYuNi05OC44Yy0zNi04NS4xIDY5LjctMTc4LjcgMTIyLjItMjAyLjFDMjA4LjIgMjU0LjYgMTg5LjkgMzI2IDE5My40IDM2MC44TTEzNCA0MDUuOWMyOS4xLTMzLjctNS4xLTkxLjQtMjUuNy0xMTAuMiAzNC44IDYwIDMyLjUgOTQuOCAyNS43IDExMC4yIiBzdHlsZT0iZmlsbDojN2VjYjhmIiB0cmFuc2Zvcm09InRyYW5zbGF0ZSgtMTUuMzA2IC0xNC4zNzkpc2NhbGUoMS4xMDAxNykiLz48L3N2Zz4=",
 /* the Obsidian tile points at fauxton.internal (SSO-gated) so the usual
    "try the app's own /favicon.ico first" probe would hit the Authentik
    login redirect instead of a clean 404 -- skip straight to the CDN
    brand icon. */
 obsidian:ICON_CDN_BASE+'obsidian.svg'};
/* La tessera di Momo mostrava il logo di NOUS RESEARCH, segnalato da Mohamed
   il 2026-08-03. Non era un residuo dimenticato: la tessera prova per prima
   `href + /favicon.ico`, e momo.internal e' servito da hermes-agent, che
   risponde col PROPRIO favicon. Rinominare le nostre cose non poteva bastare
   -- quell'icona non e' nostra, arriva dal loro pannello.
   L'icona si RICAVA dal <symbol> gia' nella pagina invece di incollarne una
   seconda copia in base64: una copia sarebbe un secondo volto di Momo da
   tenere allineato a mano, e prima o poi i due divergono. */
function momoDataURI(){
 const sim=document.getElementById('momo-marchio');
 if(!sim||!sim.parentNode)return'';
 /* Si porta via tutto il <defs> che contiene il simbolo, non solo il simbolo:
    e' li' dentro che stanno le definizioni a cui il disegno si appoggia.
    Via anche le animazioni -- SMIL gira anche dentro un <img>, e una tessera
    in una griglia di venti che tiene ingranaggi in movimento e' rumore, non
    vita. Servono ENTRAMBI i tag: <animateTransform> per ingranaggio, lancette,
    diaframma e ago; <animate> per il tracciato dell'ECG e l'alone della
    pupilla. Dimenticandone uno la tessera resterebbe mezza animata. */
 const dentro=new XMLSerializer().serializeToString(sim.parentNode)
   .replace(/<animateTransform[\s\S]*?\/>/gi,'')
   .replace(/<animate[\s\S]*?\/>/gi,'')
   /* la scia del battito e' un trattino corto che ha senso solo mentre
      scorre: ferma sarebbe un frammento in mezzo al sorriso */
   .replace(/<path class="ecg-scia"[\s\S]*?<\/path>/gi,'');
 const s='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
   +dentro+'<use href="#momo-marchio"/></svg>';
 try{return 'data:image/svg+xml;base64,'+btoa(unescape(encodeURIComponent(s)));}
 catch(e){return'';}
}
/* Si assegna qui e non piu' avanti: questo script e' in linea e il <symbol>
   sta SOPRA di esso nel documento, quindi a questo punto e' gia' nel DOM.
   Se un giorno non lo fosse, momoDataURI() torna '' e la tessera ricade sul
   favicon di prima invece di mostrare un'immagine rotta. */
const _momoIco=momoDataURI();
if(_momoIco)ICON_OVERRIDE.momo=_momoIco;
/* ---------- guide operative, per slug ----------
   Istruzioni che servono col telefono in mano: stanno qui, non solo sul repo.
   Mai mettere password qui dentro: si dice DOVE prenderle. */
const GUIDES={rustdesk:`
<p style="margin:0 0 12px;color:var(--ink2)">Il server gira in casa: nessun account, nessun servizio esterno,
niente esce dalla rete. Dal Mac, dal telefono o da fuori casa (prima la VPN) comandi il PC Windows.</p>

<div class="gsec">1 · Su ogni dispositivo, una volta sola</div>
<ol class="glist">
<li>Installa RustDesk (<code>brew install --cask rustdesk</code> sul Mac, oppure da rustdesk.com).</li>
<li><b>Impostazioni → Rete → ID/Relay server</b>.</li>
<li><b>ID server</b> e <b>Relay server</b>: <code>rustdesk.internal</code>
    (oppure <code>192.0.2.13</code>, che funziona anche senza il DNS di casa).</li>
<li><b>Key</b>: la chiave pubblica del server. Se non ce l'hai a portata:
    <code>pct exec 803 -- docker exec rustdesk-hbbs cat /root/id_ed25519.pub</code></li>
<li>Salva. Quando è registrato compare un <b>ID di 9-10 cifre</b>.</li>
</ol>

<div class="gsec">2 · Collegarsi</div>
<ol class="glist">
<li>Sul PC Windows lascia RustDesk avviato e segnati il suo ID.</li>
<li>Dal Mac scrivi quell'ID e premi <b>Connetti</b>.</li>
</ol>

<div class="gsec">Da sapere</div>
<ul class="glist">
<li><b>Serve essere in casa o in VPN.</b> Le porte non sono esposte su internet, per scelta:
    da fuori ci si arriva dopo essersi collegati al tailnet, come per ogni altro servizio.</li>
<li>Il nome <code>rustdesk.internal</code> ha una voce DNS <b>sua</b>, che punta a
    <code>192.0.2.13</code> e non al proxy: RustDesk non parla HTTP, e fino al
    2026-08-03 il nome portava al proxy — nessun client riusciva a registrarsi.</li>
<li>Due monitor sorvegliano le porte 21115 e 21117: se cadono, lo vedi nella tab Servizi.</li>
</ul>
`,
obsidian:`
<p style="margin:0 0 12px;color:var(--ink2)">Le note si sincronizzano da sole fra tutti i dispositivi.
Il primo lo configuri a mano una volta; gli altri si collegano scansionando un QR code.</p>

<div class="gsec">1 · Primo dispositivo (una volta sola)</div>
<ol class="glist">
<li>In Obsidian: <b>Impostazioni → Plugin della community → Sfoglia</b>, cerca
    <b>Self-hosted LiveSync</b>, installa e attiva.</li>
<li>Apri le impostazioni del plugin e premi <b>Setup wizard</b>.</li>
<li>Remote type: <b>CouchDB</b>.</li>
<li>Compila:
  <div class="gkv"><span>Server URI</span><code>https://obsidian.internal</code></div>
  <div class="gkv"><span>Username</span><code>obsidian_client</code></div>
  <div class="gkv"><span>Password</span><div style="flex:1;min-width:0"><code>OBSIDIAN_CLIENT_PASSWORD</code>
      <div style="margin-top:3px;color:var(--muted);font-size:.75rem">nel file
      <code>/opt/sovereign-homelab/stacks/obsidian/.env</code> su LXC&nbsp;803</div></div></div>
  <div class="gkv"><span>Database</span><code>obsidiandb</code> — esattamente questo</div>
</li>
<li>Fai il test della connessione.</li>
<li><b>Attiva la crittografia end-to-end</b> e scegli una passphrase.</li>
<li>Alla fine il plugin mostra un <b>Setup URI / QR code</b>: tienilo a portata
    per il prossimo dispositivo (o salvalo in Vaultwarden).</li>
</ol>

<div class="gsec">2 · Ogni altro dispositivo (un minuto)</div>
<ol class="glist">
<li>Installa Obsidian + il plugin Self-hosted LiveSync.</li>
<li>Scegli <b>“Use the copied setup URI”</b> e scansiona il QR (o incolla l'URI).</li>
<li>Inserisci la passphrase del Setup URI.</li>
<li>Scegli <b>“Set it up as secondary device”</b>.</li>
<li>Inserisci la passphrase della crittografia E2E.</li>
<li>Aspetta la prima sincronizzazione. Fatto.</li>
</ol>

<div class="gsec">Da sapere</div>
<ul class="glist">
<li><b>Tre segreti diversi</b>, non confonderli: la <i>password CouchDB</i> (accesso al
    server), la <i>passphrase E2E</i> (cifra le note prima che partano dal dispositivo —
    <b>non è recuperabile</b> e deve essere identica ovunque: salvala in Vaultwarden), e la
    <i>passphrase del Setup URI</i> (protegge solo il QR code).</li>
<li>Usa <code>obsidian.internal</code> (sync). <code>fauxton.internal</code> è
    l'amministrazione dietro SSO: un client di sync lì viene rifiutato.</li>
<li><b>Fuori casa</b>: collega prima la VPN Headscale, poi <code>obsidian.internal</code>
    funziona come da casa.</li>
<li>Non esiste una versione web di Obsidian: è un'app nativa (desktop/mobile).
    Fauxton non serve a leggere le note — con la E2E attiva lì vedi solo testo cifrato.</li>
<li>Per un <b>secondo vault</b> serve creare prima il suo database da admin
    (un utente non-admin non può): procedura in <code>docs/04_apps/obsidian.md</code> §9.</li>
</ul>`};
function openGuide(slug,title){openModal('📱',title,GUIDES[slug]);}
/* ---------- theme ---------- */
const root=document.documentElement,tbtn=$('themebtn');
function setTheme(t){root.dataset.theme=t;tbtn.innerHTML=t==='dark'?'&#127769;':'&#9728;&#65039;';localStorage.setItem('sov-theme',t);}
setTheme(localStorage.getItem('sov-theme')||'dark');
tbtn.onclick=()=>{setTheme(root.dataset.theme==='dark'?'light':'dark');if(D)render();};
/* ---------- tabs ---------- */
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{
 document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on',x===b));
 document.querySelectorAll('.page').forEach(p=>p.classList.toggle('on',p.id==='p-'+b.dataset.p));
 if(b.dataset.p==='iam')loadIam();
});
/* ---------- utils ---------- */
function t(m){toast.textContent=m;toast.classList.add('show');setTimeout(()=>toast.classList.remove('show'),3800);}
function ago(h){if(h==null)return'?';if(h<1)return Math.round(h*60)+' min fa';if(h<48)return h.toFixed(1)+' h fa';return (h/24).toFixed(1)+' g fa';}
function gb(b){return b?(b/1073741824).toFixed(1)+' GB':'-';}
function upd(){const n=new Date();$('clock').textContent=n.toLocaleDateString()+' '+n.toLocaleTimeString();}
setInterval(upd,1000);upd();
function countup(el,val,dec=0,suf=''){
 if(matchMedia('(prefers-reduced-motion: reduce)').matches){el.textContent=val.toFixed(dec)+suf;return;}
 const st=performance.now(),from=0,dur=900;
 function step(ts){const p=Math.min(1,(ts-st)/dur),e=1-Math.pow(1-p,3);
  el.textContent=(from+(val-from)*e).toFixed(dec)+suf;if(p<1)requestAnimationFrame(step);}
 requestAnimationFrame(step);
}
/* ---------- sparkline ---------- */
function css(v){return getComputedStyle(root).getPropertyValue(v).trim();}
let chartRange={cpu:'20m',mem:'20m'};
async function setChartRange(key,r){
 chartRange[key]=r;
 const card=$(key==='cpu'?'c-cpu':'c-mem');
 card.querySelectorAll('.rngbtn').forEach(b=>b.classList.toggle('on',b.dataset.r===r));
 if(r==='20m'){if(D)render();return;}
 try{
  const j=await(await fetch('api/metrics?range='+r)).json();
  const pts=j.points||[];
  spark(card,pts.map(p=>p[key]),css(key==='cpu'?'--s1':'--s2'),pts.map(p=>p.ts));
  if(!pts.length)t('Nessuno storico ancora per questo intervallo');
 }catch(e){t('Impossibile caricare lo storico');}
}
function fmtWhen(ts){
 const secs=Math.max(0,(Date.now()/1000)-ts);
 const rel=secs<5?'ora':secs<60?Math.round(secs)+'s fa':secs<3600?Math.round(secs/60)+'m fa':
  secs<86400?(secs/3600).toFixed(1)+'h fa':(secs/86400).toFixed(1)+'g fa';
 const dt=new Date(ts*1000);
 const abs=dt.toLocaleDateString('it-IT',{day:'2-digit',month:'2-digit'})+' '+
  dt.toLocaleTimeString('it-IT',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
 return rel+' · '+abs;
}
function spark(card,data,color,timestamps){
 const svg=card.querySelector('svg'),tip=card.querySelector('.tip'),axis=card.querySelector('.axis');
 if(!data.length){svg.innerHTML='';if(axis)axis.innerHTML='';return;}
 const W=600,H=96,P=6,n=data.length,max=Math.max(20,...data),min=0;
 const se=(D&&D.sample_every)||10;
 const ts=i=>(timestamps&&timestamps[i]!=null)?timestamps[i]:(Date.now()/1000-(n-1-i)*se);
 const X=i=>P+(W-2*P)*i/Math.max(1,n-1),Y=v=>H-P-(H-2*P)*(v-min)/(max-min);
 let dl='M'+X(0)+','+Y(data[0]);for(let i=1;i<n;i++)dl+=' L'+X(i)+','+Y(data[i]);
 const da=dl+' L'+X(n-1)+','+(H-P)+' L'+X(0)+','+(H-P)+' Z';
 const gid='g'+Math.random().toString(36).slice(2,7);
 let pk=0;for(let i=1;i<n;i++)if(data[i]>data[pk])pk=i;   // peak index
 svg.innerHTML=`<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
  <stop offset="0%" stop-color="${color}" stop-opacity=".28"/><stop offset="100%" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
  <line x1="${P}" y1="${Y(25)}" x2="${W-P}" y2="${Y(25)}" stroke="${css('--grid')}" stroke-width="1"/>
  <line x1="${P}" y1="${Y(50)}" x2="${W-P}" y2="${Y(50)}" stroke="${css('--grid')}" stroke-width="1"/>
  <line x1="${P}" y1="${Y(75)}" x2="${W-P}" y2="${Y(75)}" stroke="${css('--grid')}" stroke-width="1"/>
  <path d="${da}" fill="url(#${gid})"/>
  <path class="line" d="${dl}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round"/>
  <line x1="${X(pk)}" x2="${X(pk)}" y1="${P}" y2="${H-P}" stroke="${css('--crit')}" stroke-width="1" stroke-dasharray="3 3" opacity=".8"/>
  <circle class="dot" r="4" fill="${color}" stroke="${css('--surface')}" stroke-width="2" style="opacity:0"/>
  <line class="cross" y1="${P}" y2="${H-P}" stroke="${css('--line-strong')}" stroke-width="1" style="opacity:0"/>`;
 // at-a-glance axis: start time · the peak (value + when) · now. SVG text would
 // distort under preserveAspectRatio=none, so these are HTML instead.
 if(axis){const hm=t=>{const d=new Date(t*1000);const span=ts(n-1)-ts(0);
   return span>86400?d.toLocaleDateString('it-IT',{day:'2-digit',month:'2-digit'})+' '+d.toLocaleTimeString('it-IT',{hour:'2-digit',minute:'2-digit'})
     :d.toLocaleTimeString('it-IT',{hour:'2-digit',minute:'2-digit'});};
  axis.innerHTML=`<span>${hm(ts(0))}</span><span class="pk" title="quando è stato il picco">▲ picco ${data[pk].toFixed(0)}% · ${hm(ts(pk))}</span><span>adesso</span>`;}
 const dot=svg.querySelector('.dot'),cross=svg.querySelector('.cross');
 svg.onmousemove=e=>{
  const r=svg.getBoundingClientRect(),fx=(e.clientX-r.left)/r.width*W;
  const i=Math.round((fx-P)/((W-2*P)/Math.max(1,n-1)));if(i<0||i>=n)return;
  dot.setAttribute('cx',X(i));dot.setAttribute('cy',Y(data[i]));dot.style.opacity=1;
  cross.setAttribute('x1',X(i));cross.setAttribute('x2',X(i));cross.style.opacity=1;
  const _d=new Date(ts(i)*1000);
  tip.textContent=data[i].toFixed(1)+'% · '+_d.toLocaleDateString('it-IT',{day:'2-digit',month:'2-digit'})+' '+_d.toLocaleTimeString('it-IT',{hour:'2-digit',minute:'2-digit'});
  const cardTop=card.getBoundingClientRect().top;
  const svgOffsetInCard=r.top-cardTop;
  const pointYpx=svgOffsetInCard+Y(data[i])*(r.height/H);
  // flip the tip above/below the point so it's ALWAYS inside the chart and
  // readable while scrubbing: point in the lower half -> tip above it; upper
  // half -> below it. Never clipped at the top or bottom edge.
  const lower=Y(data[i])>H*0.5;
  tip.className='tip '+(lower?'up':'down');
  tip.style.left=Math.max(16,Math.min(84,X(i)/W*100))+'%';
  tip.style.top=(lower?pointYpx-7:pointYpx+13)+'px';
  tip.style.opacity=1;};
 svg.onmouseleave=()=>{dot.style.opacity=0;cross.style.opacity=0;tip.style.opacity=0;};
}
/* ---------- donut ---------- */
function donut(name,pct,sub){
 const r=24,c=2*Math.PI*r,off=c*(1-pct/100);
 const col=pct>=90?css('--crit'):pct>=75?css('--warn'):css('--s1');
 return `<div class="donut" style="--sec:${col}"><svg viewBox="0 0 62 62">
  <circle class="ring" cx="31" cy="31" r="${r}"/>
  <circle class="arc" cx="31" cy="31" r="${r}" stroke="${col}" stroke-dasharray="${c}" stroke-dashoffset="${first?c:off}" data-off="${off}"/>
  <text x="31" y="35" text-anchor="middle" font-size="13" font-weight="800" fill="${css('--ink')}">${pct.toFixed(0)}%</text></svg>
  <div><div class="dl">${name}</div><div class="ds">${sub}</div></div></div>`;
}
/* ---------- modal ---------- */
const mask=$('mask'),modal=$('modal');
function openModal(icon,title,body){$('m-ic').innerHTML=icon;$('m-t').textContent=title;$('m-b').innerHTML=body;mask.classList.add('show');modal.classList.add('show');}
function closeModal(){mask.classList.remove('show');modal.classList.remove('show');}
mask.onclick=closeModal;$('m-x').onclick=closeModal;
addEventListener('keydown',e=>{if(e.key==='Escape')closeModal();});
function mrow(k,v){return `<div class="mrow"><span>${k}</span><span>${v}</span></div>`;}
/* Un tile trova il suo monitor Kuma (e il suo guest) confrontando `kw` col nome.
   I nomi non seguono una convenzione unica -- "Obsidian Sync" ma "app-home-assistant",
   "ops-ntfy", "home-assistant-os" -- quindi il confronto grezzo falliva su spazio vs
   trattino e il tile restava grigio pur essendo il servizio UP. Si azzerano separatori
   e maiuscole da entrambi i lati prima di confrontare. */
const norm=s=>(s||'').toLowerCase().replace(/[^a-z0-9]/g,'');
const kwHit=(name,kw)=>norm(name).includes(norm(kw));
function svcInfo(name){
 const it=(D.links||[]).flatMap(g=>g.items.map(i=>({...i,group:g.group}))).find(x=>x.name===name);if(!it)return;
 const mon=(D.kuma.monitors||[]).find(m=>kwHit(m.name,it.kw));
 const g=D.guests.find(x=>kwHit(x.name,it.kw))||null;
 openModal(`<img src="${it.href.replace(/\/$/,'')}/favicon.ico" onerror="this.outerHTML='${it.icon}'">`,it.name,
  `<p style="margin:0 0 10px;color:var(--ink2)">${it.desc}</p>`
  +mrow('Categoria',it.group)+mrow('URL',`<a href="${it.href}" target="_blank" style="color:var(--accent)">${it.href.replace('https://','')}</a>`)
  +mrow('Monitor',mon?(mon.paused?'🟣 PAUSA':(mon.up?'🟢 UP':'🔴 DOWN'))+' · '+mon.name:'— non monitorato direttamente')
  +(g?mrow('Guest',(g.type==='qemu'?'VM ':'LXC ')+g.vmid+' · CPU '+g.cpu.toFixed(1)+'% · RAM '+g.mem_pct.toFixed(1)+'%'):'')
  +`<button class="btn act" onclick="window.open('${it.href}','_blank')">Apri ${it.name} ↗</button>`
  +(GUIDES[it.slug]?`<button class="btn" style="margin-top:8px" onclick="openGuide('${it.slug}','${it.name} · collegare un dispositivo')">📱 Come collegare i dispositivi</button>`:''));
}
function toggleHero(e){
 if(e)e.stopPropagation();
 const box=$('herobox');if(!box)return;
 const col=!box.classList.contains('collapsed');
 box.classList.toggle('collapsed',col);
 localStorage.setItem('sov-hero-collapsed',col?'1':'0');
 const b=$('herocol');if(b)b.textContent=col?'▸':'▾';
}
function heroInfo(){
 const d=D,down=(d.kuma.monitors||[]).filter(x=>!x.up);
 const up=(d.kuma.active||0)-(d.kuma.down||0),tot=d.kuma.active||0;
 openModal('📊','Panoramica del sistema',
  mrow('Servizi online',`${up}/${tot}`)
  +mrow('Guest attivi',`${d.guests.filter(g=>g.status==='running').length}/${d.guests.length}`)
  +mrow('CPU host',(d.cpu_hist.length?d.cpu_hist[d.cpu_hist.length-1].toFixed(0):'–')+'%')
  +mrow('RAM host',(d.mem_hist.length?d.mem_hist[d.mem_hist.length-1].toFixed(0):'–')+'%')
  +mrow('Foto Immich protette',(d.immich.files??'-')+' · '+gb(d.immich.photos_bytes))
  +(down.length?`<div style="margin-top:10px;font-weight:800;font-size:.78rem;color:var(--led-bad)">🔴 Monitor giù (${down.length})</div>`
     +down.map(m=>mrow(m.name,'DOWN')).join('')
   :`<div style="margin-top:10px;color:var(--led-good);font-weight:700">✅ Tutti i monitor sono su</div>`));
}
let IAM=null,IAMQ='';
function iamAvatar(s){s=s||'?';let h=0;for(let i=0;i<s.length;i++)h=(h*31+s.charCodeAt(i))>>>0;const hue=h%360;
 const initials=((s.match(/[A-Za-z0-9]+/g)||['?']).slice(0,2).map(w=>w[0]).join('')||'?').toUpperCase();
 return{bg:`linear-gradient(135deg,hsl(${hue} 58% 45%),hsl(${(hue+38)%360} 56% 38%))`,initials};}
async function iamPost(body,okCb){
 const r=await fetch('api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 let d;try{d=await r.json();}catch(e){location.reload();return;}
 t(d.detail);if(d.ok){closeModal();if(okCb)okCb();}
}
async function loadIam(){
 try{IAM=await(await fetch('api/iam')).json();}catch(e){IAM=null;}
 if(!IAM||IAM.error){$('iam-users').innerHTML='<div style="padding:16px;color:var(--led-bad)">Authentik non raggiungibile</div>';$('iam-apps').innerHTML='';$('iam-stats').innerHTML='';return;}
 if(IAM.self){renderIamSelf();return;}
 $('iam-tools').style.display='';$('iam-apps-panel').style.display='';$('iam-stats').style.display='';$('iam-vpn-panel').style.display='';
 if($('iam-admin-head').firstChild)$('iam-admin-head').firstChild.textContent='👥 Directory utenze ';
 const U=IAM.users,A=IAM.apps,dp=IAM.deprov||[];
 const nActive=U.filter(u=>u.is_active).length,nAdmin=U.filter(u=>u.is_admin).length;
 $('iam-stats').innerHTML=[
  ['#2dd4a7',U.length,'Utenze totali'],
  ['#43b4c4',nActive,'Attive'],
  ['#f5c451',nAdmin,'Amministratori'],
  ['#9184c6',A.length,'App con SSO'],
  ['#fb7185',dp.length,'Rimozioni programmate']
 ].map(([c,n,l])=>`<div class="iam-stat" style="--sc:${c}"><div class="n">${n}</div><div class="l">${l}</div></div>`).join('');
 $('iam-ucount').textContent=U.length;$('iam-acount').textContent=A.length;
 renderIamUsers();
 const protectedUsers=new Set(U.filter(u=>u.protected).map(u=>u.username));
 $('iam-apps').innerHTML=A.map(a=>{
  const esc=a.slug,escName=a.name.replace(/'/g,"\\'");
  const mem=(a.users||[]);
  const chips=mem.map(u=>`<span class="hchip" style="font-size:.68rem;padding:3px 8px">${u}${protectedUsers.has(u)?' 🔒':` <button class="ibt" style="width:15px;height:15px;font-size:.55rem" title="Revoca" onclick="iamRevoke('${u.replace(/'/g,"\\'")}','${esc}')">✕</button>`}</span>`).join(' ');
  return `<div class="iam-appc"><div class="ah"><span class="an">${a.name}</span><span class="sso">● SSO</span></div>
    <div class="cnt">${mem.length} ${mem.length===1?'utente':'utenti'} con accesso</div>
    <div class="mem">${chips||'<i style="color:var(--muted);font-size:.72rem">nessuno</i>'}</div>
    <button class="btn act" style="margin-top:auto" onclick="iamGrantAccess('${esc}','${escName}')">+ Concedi accesso</button></div>`;
 }).join('');
 renderIamVpn();
 const note=$('iam-note'),oldbanner=document.getElementById('deprov-banner');if(oldbanner)oldbanner.remove();
 if(dp.length){
  const b=document.createElement('div');b.id='deprov-banner';b.className='note';
  b.style.cssText='margin:14px 2px 0;padding:10px 12px;border-radius:10px;border:1px solid color-mix(in srgb,var(--led-warn) 40%,transparent);background:color-mix(in srgb,var(--led-warn) 10%,transparent)';
  b.innerHTML='🧹 <b>Rimozioni programmate:</b> '+dp.map(x=>`${x.user}@${x.slug} (fra ${x.days_left}g)`).join(' · ')+' — riassegna l\'accesso per annullare.';
  note.parentNode.insertBefore(b,note.nextSibling);
 }
}
function iamFilter(){IAMQ=($('iam-search').value||'').toLowerCase();renderIamUsers();}
function renderIamUsers(){
 const rows=IAM.users.filter(u=>!IAMQ||u.username.toLowerCase().includes(IAMQ)||(u.name||'').toLowerCase().includes(IAMQ)||(u.email||'').toLowerCase().includes(IAMQ));
 const ub=u=>{
  if(u.protected)return `<span style="color:var(--muted)" title="account di base: non modificabile da qui">🔒</span>`;
  const esc=u.username.replace(/'/g,"\\'");
  return `<button class="ibt" title="Reset password" onclick="iamResetPw('${esc}')">🔑</button>
   <button class="ibt" title="${u.is_admin?'Togli ruolo admin':'Rendi admin'}" onclick="iamToggleAdmin('${esc}',${!u.is_admin})">${u.is_admin?'👑':'☆'}</button>
   <button class="ibt" title="${u.is_active?'Disattiva':'Riattiva'}" onclick="iamToggleActive('${esc}',${!u.is_active})">${u.is_active?'⏻':'▶'}</button>
   <button class="ibt danger" title="Elimina utenza" onclick="iamDeleteUser('${esc}')">🗑</button>`;
 };
 const mini=u=>u.is_admin
   ?'<span style="color:var(--led-good);font-weight:800;font-size:.7rem">✦ tutti (admin)</span>'
   :((u.apps&&u.apps.length)?u.apps.map(a=>`<span class="hchip" style="font-size:.63rem;padding:2px 7px">${a}</span>`).join(''):'<span style="color:var(--muted);font-style:italic;font-size:.72rem">nessuno</span>');
 $('iam-users').innerHTML=
  '<div class="iam-thead"><span>Utente</span><span>Stato</span><span>Ruolo</span><span>Accessi</span><span style="justify-self:end">Azioni</span></div>'
  +(rows.map(u=>{const av=iamAvatar(u.name||u.username);return `<div class="iam-urow">
    <div class="iam-id"><span class="iam-av" style="background:${av.bg}">${av.initials}</span>
     <span class="iam-nm"><b>${u.username}</b><span>${u.name||''}${u.email?((u.name?' · ':'')+u.email):''}</span></span></div>
    <div><span class="iam-badge ${u.is_active?'ok':'off'}">${u.is_active?'● attivo':'○ disattivo'}</span></div>
    <div><span class="iam-badge ${u.is_admin?'adm':'usr'}">${u.is_admin?'👑 admin':'utente'}</span></div>
    <div class="iam-apps-mini">${mini(u)}</div>
    <div class="iam-acts">${ub(u)}</div></div>`;}).join('')
   ||'<div style="padding:16px;color:var(--muted)">nessun risultato per la ricerca</div>');
}
function renderIamSelf(){
 $('iam-stats').style.display='none';$('iam-tools').style.display='none';$('iam-apps-panel').style.display='none';$('iam-vpn-panel').style.display='none';
 if($('iam-admin-head').firstChild)$('iam-admin-head').firstChild.textContent='👤 Il mio profilo ';
 $('iam-ucount').textContent='';
 const av=iamAvatar(IAM.name||IAM.username||'?');
 $('iam-users').innerHTML=
  `<div style="display:flex;align-items:center;gap:14px;padding:18px">
    <span class="iam-av" style="width:52px;height:52px;font-size:1.2rem;background:${av.bg}">${av.initials}</span>
    <div><b style="font-size:1.05rem">${IAM.username}</b>${IAM.name?' · '+IAM.name:''}<br>
     <span style="color:var(--muted);font-size:.82rem">${IAM.email||''}</span></div>
   </div>
   <div style="padding:0 18px 6px;font-size:.84rem">Le tue app: ${(IAM.apps||[]).length?IAM.apps.map(a=>`<span class="hchip" style="font-size:.68rem;padding:3px 9px">${a}</span>`).join(' '):'<i style="color:var(--muted)">nessuna ancora — chiedi un accesso qui sotto</i>'}</div>
   <div style="display:flex;gap:10px;flex-wrap:wrap;padding:12px 18px 18px">
    <button class="btn act" style="width:auto;padding:9px 16px" onclick="iamMyPassword()">🔑 Cambia la mia password</button>
    <button class="btn act" style="width:auto;padding:9px 16px" onclick="iamAskAccess()">✉️ Chiedi accesso / assistenza</button>
   </div>`;
 $('iam-apps').innerHTML='';
}
function renderIamVpn(){
 const vpn=(IAM&&IAM.vpn)||{},dv=vpn.devices||[];
 $('iam-vpncount').textContent=dv.length;
 if(vpn.ok===false){$('iam-vpn').innerHTML='<span style="color:var(--led-bad)">Headscale non raggiungibile</span>';return;}
 $('iam-vpn').innerHTML='<div class="note" style="margin:0 0 10px">Dispositivi personali sulla VPN di casa (clicca un nome per aprirlo in Headplane). <b>Ospite</b> = temporaneo e limitato a web+DNS, si rimuove da solo alla disconnessione; <b>nuova persona</b> = dispositivo permanente di casa.</div>'
  +(dv.length?dv.map(x=>{const av=iamAvatar(x.name||'?');return `<div class="iam-urow" style="grid-template-columns:1fr auto;padding:9px 2px">
     <div class="iam-id"><span class="iam-av" style="width:30px;height:30px;font-size:.8rem;background:${av.bg}">${av.initials}</span>
      <span class="iam-nm"><b><a href="https://headplane.internal/admin/machines/${x.id}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none">${x.name||'—'}</a></b><span>${x.guest?'ospite (accesso limitato: solo web+DNS)':'dispositivo di casa'}</span></span></div>
     <div style="display:flex;align-items:center;gap:8px">
      <span class="iam-badge ${x.online?'ok':'usr'}">${x.online?'● online':'○ offline'}</span>
      <button class="ibt danger" title="Rimuovi dalla VPN" onclick="vpnRevoke(${x.id},'${(x.name||'').replace(/'/g,"\\'")}')">🗑</button></div>
    </div>`;}).join(''):'<i style="color:var(--muted)">nessun dispositivo personale</i>');
}
function vpnAdd(){
 openModal('🌐','Aggiungi dispositivo VPN',
  `<div class="mrow"><label style="width:100%">Nome (promemoria per te, es. "PC di Marco")<br><input id="f-vpnname" style="width:100%;margin-top:4px" placeholder="nome persona o dispositivo"></label></div>
   <div class="mrow"><label style="width:100%">Tipo di accesso<br>
    <select id="f-vpnkind" style="width:100%;margin-top:4px;padding:8px;border-radius:8px;background:var(--raised);color:var(--ink);border:1px solid var(--line-strong)">
     <option value="guest">Ospite — temporaneo (il dispositivo si rimuove da solo alla disconnessione)</option>
     <option value="person">Nuova persona — dispositivo permanente di casa</option>
    </select></label></div>
   <button class="btn act" id="vpn-go">Genera invito</button>`);
 $('vpn-go').onclick=async()=>{
  const b=$('vpn-go');b.disabled=true;b.textContent='Genero…';
  let j;try{const r=await fetch('api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'vpn-invite',name:$('f-vpnname').value.trim(),kind:$('f-vpnkind').value,reason:'invito VPN da console'})});j=await r.json();}catch(e){j=null;}
  if(!j||!j.ok||!j.detail||!j.detail.command){t((j&&typeof j.detail==='string')?j.detail:'creazione invito fallita');b.disabled=false;b.textContent='Genera invito';return;}
  vpnShowInvite(j.detail);
 };
}
function vpnShowInvite(d){
 const instr="SOVEREIGN VPN — istruzioni per: "+d.label+"\n"
  +"Tipo: "+(d.kind==='guest'?'Ospite (temporaneo)':'Nuova persona (permanente)')+"\n"
  +"Chiave valida "+d.expires+", monouso.\n\n"
  +"1) Installa Tailscale:  https://tailscale.com/download\n"
  +"2) Da terminale (PC/Mac/Linux):\n\n   "+d.command+"\n\n"
  +"   Oppure su telefono: apri Tailscale > \"Use custom coordination server\" > "+d.login_server+"\n"
  +"   e incolla questa chiave:\n   "+d.authkey+"\n";
 openModal('🌐','Invito VPN pronto — '+d.label,
  `<p class="note">Invia queste istruzioni al tuo contatto. La chiave vale <b>${d.expires}</b> ed è monouso.</p>
   <textarea readonly style="width:100%;height:150px;font-family:ui-monospace,monospace;font-size:.72rem;padding:8px;border-radius:8px;background:var(--raised);color:var(--ink);border:1px solid var(--line-strong)">${instr.replace(/</g,'&lt;')}</textarea>
   <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:10px">
    <button class="btn act" style="width:auto;padding:9px 14px" id="vpn-copy">📋 Copia comando</button>
    <button class="btn act" style="width:auto;padding:9px 14px" id="vpn-dl">⬇️ Scarica istruzioni (.txt)</button>
   </div>`);
 $('vpn-copy').onclick=()=>{navigator.clipboard.writeText(d.command).then(()=>t('comando copiato')).catch(()=>t('copia non riuscita'));};
 $('vpn-dl').onclick=()=>{const bl=new Blob([instr],{type:'text/plain'});const u=URL.createObjectURL(bl);const a=document.createElement('a');a.href=u;a.download='vpn-'+((d.label||'invito').replace(/[^\w]+/g,'_'))+'.txt';document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(u);};
}
function vpnRevoke(id,name){
 openModal('🗑','Rimuovere dalla VPN?',
  `<p>Togliere <b>${name||'questo dispositivo'}</b> dalla VPN? Non potrà più collegarsi finché non lo re-inviti.</p>
   <button class="btn stop" id="vpn-rv">Rimuovi dalla VPN</button>`);
 $('vpn-rv').onclick=()=>iamPost({op:'vpn-revoke',node_id:id,reason:'revoca VPN da console'},loadIam);
}
function iamCreateUser(){
 openModal('➕','Nuova utenza',
  `<div class="mrow"><label style="width:100%">Username<br><input id="f-username" style="width:100%;margin-top:4px" placeholder="es. giulia"></label></div>
   <div class="mrow"><label style="width:100%">Nome completo<br><input id="f-name" style="width:100%;margin-top:4px"></label></div>
   <div class="mrow"><label style="width:100%">Email<br><input id="f-email" type="email" style="width:100%;margin-top:4px"></label></div>
   <div class="mrow"><label style="width:100%">Password (min 8 caratteri, usata ovunque via LDAP)<br><input id="f-password" type="password" style="width:100%;margin-top:4px"></label></div>
   <button class="btn act" id="iam-go">Crea utenza</button>`);
 $('iam-go').onclick=()=>iamPost({op:'iam-create-user',reason:'creazione da console IAM',
  username:$('f-username').value.trim(),name:$('f-name').value.trim(),email:$('f-email').value.trim(),password:$('f-password').value},loadIam);
}
function iamGrantAccess(slug,appName){
 openModal('🔑','Concedi accesso a '+appName,
  `<div class="mrow"><label style="width:100%">Username esistente<br><input id="f-grantuser" style="width:100%;margin-top:4px" placeholder="es. giulia"></label></div>
   <button class="btn act" id="iam-grant-go">Concedi accesso</button>`);
 $('iam-grant-go').onclick=()=>iamPost({op:'iam-grant-access',reason:'accesso concesso da console IAM',
  username:$('f-grantuser').value.trim(),app_slug:slug},loadIam);
}
function iamRevoke(user,slug){
 openModal('🚫','Revoca accesso',
  `<p>Togliere a <b>${user}</b> l'accesso a <b>${slug}</b>?</p>
   <button class="btn stop" id="iam-rv-go">Revoca</button>`);
 $('iam-rv-go').onclick=()=>iamPost({op:'iam-revoke-access',reason:'revoca da console IAM',username:user,app_slug:slug},loadIam);
}
function iamResetPw(user){
 openModal('🔑','Reset password · '+user,
  `<div class="mrow"><label style="width:100%">Nuova password (min 8 caratteri)<br><input id="f-newpw" type="password" style="width:100%;margin-top:4px"></label></div>
   <button class="btn act" id="iam-pw-go">Imposta password</button>`);
 $('iam-pw-go').onclick=()=>iamPost({op:'iam-reset-password',reason:'reset password da console IAM',username:user,password:$('f-newpw').value},loadIam);
}
function iamToggleAdmin(user,makeAdmin){
 openModal(makeAdmin?'👑':'☆',(makeAdmin?'Rendere amministratore ':'Togliere il ruolo admin a ')+user+'?',
  `<p style="color:var(--muted)">${makeAdmin?'Vedrà e potrà fare TUTTO sulla dashboard.':'Tornerà a vedere solo i propri servizi.'}</p>
   <button class="btn act" id="iam-adm-go">Conferma</button>`);
 $('iam-adm-go').onclick=()=>iamPost({op:'iam-set-admin',reason:'cambio ruolo da console IAM',username:user,admin:makeAdmin},loadIam);
}
function iamToggleActive(user,makeActive){
 openModal(makeActive?'▶':'⏻',(makeActive?'Riattivare ':'Disattivare ')+user+'?',
  `<p style="color:var(--muted)">${makeActive?'Potrà di nuovo accedere ovunque.':'Non potrà più accedere a nessun servizio (reversibile).'}</p>
   <button class="btn ${makeActive?'act':'stop'}" id="iam-act-go">Conferma</button>`);
 $('iam-act-go').onclick=()=>iamPost({op:'iam-set-active',reason:'cambio stato da console IAM',username:user,active:makeActive},loadIam);
}
function iamDeleteUser(user){
 openModal('🗑','Elimina utenza · '+user,
  `<p style="color:var(--led-bad);font-weight:700">Eliminazione DEFINITIVA.</p>
   <p style="color:var(--muted)">Scrivi <b>${user}</b> per confermare:</p>
   <input id="f-delconf" style="width:100%" placeholder="${user}">
   <button class="btn stop" id="iam-del-go">Elimina per sempre</button>`);
 $('iam-del-go').onclick=()=>{
  if($('f-delconf').value.trim()!==user){t('Conferma non corrispondente');return;}
  iamPost({op:'iam-delete-user',reason:'eliminazione da console IAM',username:user},loadIam);
 };
}
function iamMyPassword(){
 openModal('🔑','Cambia la mia password',
  `<div class="mrow"><label style="width:100%">Nuova password (min 8 caratteri, varrà ovunque)<br><input id="f-mypw" type="password" style="width:100%;margin-top:4px"></label></div>
   <div class="mrow"><label style="width:100%">Ripeti password<br><input id="f-mypw2" type="password" style="width:100%;margin-top:4px"></label></div>
   <button class="btn act" id="iam-mypw-go">Cambia password</button>`);
 $('iam-mypw-go').onclick=()=>{
  if($('f-mypw').value!==$('f-mypw2').value){t('Le password non coincidono');return;}
  iamPost({op:'iam-change-my-password',reason:'cambio password personale',password:$('f-mypw').value},loadIam);
 };
}
function iamAskAccess(){
 const opts=(IAM.all_apps||[]).map(a=>`<option value="${a.slug}">${a.name}</option>`).join('');
 openModal('✉️','Chiedi accesso / assistenza',
  `<div class="mrow"><label style="width:100%">App (opzionale)<br><select id="f-reqapp" style="width:100%;margin-top:4px"><option value="">— nessuna app specifica —</option>${opts}</select></label></div>
   <div class="mrow"><label style="width:100%">Messaggio per l'amministratore<br><textarea id="f-reqmsg" style="width:100%;margin-top:4px" rows="3" placeholder="es. mi serve accesso alle foto"></textarea></label></div>
   <button class="btn act" id="iam-req-go">Invia richiesta</button>`);
 $('iam-req-go').onclick=()=>iamPost({op:'iam-request-access',reason:'richiesta via console IAM',
  app_slug:$('f-reqapp').value,message:$('f-reqmsg').value},null);
}
function wireSearch(inputId,itemSel,nameSel){
 const inp=$(inputId);if(!inp)return;
 inp.oninput=()=>{
  const q=inp.value.trim().toLowerCase();
  document.querySelectorAll(itemSel).forEach(el=>{
   const n=(el.querySelector(nameSel)?.textContent||el.dataset.name||'').toLowerCase();
   el.style.display=(!q||n.includes(q))?'':'none';
  });
 };
}
function fmtUptime(s){if(!s)return'spento';const d=Math.floor(s/86400),h=Math.floor((s%86400)/3600),m=Math.floor((s%3600)/60);
 return(d?d+'g ':'')+(h?h+'h ':'')+m+'m';}
function guestInfo(vmid){
 const g=(D.guests||[]).find(x=>x.vmid===vmid);if(!g)return;
 openModal(g.type==='qemu'?'\u{1F5A5}️':'\u{1F4E6}',(g.name||('vmid '+vmid))+' · '+(g.type==='qemu'?'VM':'LXC')+' '+vmid,
  mrow('Stato',g.status==='running'?'🟢 in esecuzione':'🔴 fermo')
  +mrow('Nodo',g.node||'-')
  +mrow('CPU',g.cpu.toFixed(1)+'%'+(g.maxcpu?' · '+g.maxcpu+' vCPU':''))
  +mrow('RAM',g.mem_pct.toFixed(1)+'%'+(g.maxmem?' · '+gb(g.mem)+' / '+gb(g.maxmem):''))
  +(g.maxdisk?mrow('Disco',gb(g.disk)+' / '+gb(g.maxdisk)):'')
  +mrow('Uptime',fmtUptime(g.uptime))
  +`<button class="btn act" onclick="window.open('https://proxmox.internal','_blank')">Apri in Proxmox ↗</button>`);
}
function appInfo(name){
 const a=(D.apps||[]).find(x=>x.name===name);if(!a)return;
 openModal('🧩',a.name,
  `<p style="margin:0 0 10px;color:var(--ink2)">${a.data?'App con DATI: viene fermata in modo pulito e sicuro.':'App opzionale senza dati critici.'}</p>`
  +Object.entries(a.services).map(([k,v])=>mrow(k,v==='running'?'🟢 running':'🔴 '+v)).join('')
  +mrow('Stato complessivo',a.overall)
  +mrow('Audit',"ogni start/stop chiede nome+motivo, va nell'audit log e invia email")
  +mrow('Allarme Kuma','in pausa automatica durante uno stop voluto'));
}
/* ---------- job-aware button ---------- */
function jobbtn(key,call,label){
 const j=(D&&D.jobs)?D.jobs[key]:null;
 if(j&&j.state==='running'){
  const el=Math.round((Date.now()/1000)-(j.started||Date.now()/1000));
  const mm=Math.floor(el/60),ss=el%60;
  return `<button class="btn act" disabled>⏳ In corso… ${mm}m ${String(ss).padStart(2,'0')}s · email all'esito</button>`;
 }
 let extra='';
 if(j&&j.state==='ok')extra=`<div class="rows" style="color:var(--led-good)">✅ ultimo run OK (${Math.round((j.duration_s||0)/60)}m)</div>`;
 if(j&&j.state==='error')extra=`<div class="rows" style="color:var(--led-bad)">❌ ultimo run fallito${j.detail?': '+j.detail:''}</div>`;
 return extra+`<button class="btn act" onclick="${call}">${label}</button>`;
}
/* ---------- render ---------- */
function render(){
 const d=D,down=d.kuma.down||0,crit=!d.immich.immich_ping;
 const sp=$('statuspill'),stt=$('statustxt');
 stt.textContent=crit?'ATTENZIONE: Immich':down?down+' monitor giù':'tutto operativo';
 sp.querySelector('.led').className='led '+(crit?'dn':down?'wa':'up');
 const m=d.immich.mirror||{};
 const run_g=d.guests.filter(g=>g.status==='running').length;
 const tiles=[
  ['Guest attivi',run_g+'/'+d.guests.length,'VM + LXC','var(--accent)',run_g,0,'/'+d.guests.length],
  ['Monitor OK',((d.kuma.active||0)-down)+'/'+(d.kuma.active||0),down?down+' giù':'tutto su','var(--s2)',(d.kuma.active||0)-down,0,'/'+(d.kuma.active||0)],
  ['Foto Immich',d.immich.files??'-','protette · '+gb(d.immich.photos_bytes),'var(--led-warn)',d.immich.files||0,0,''],
  ['Dump DB',ago(d.immich.protection_dump_age_h),'app-aware giornaliero','var(--s1)',null],
  ['Mirror Windows',m.configured?ago(m.age_h):'non config.',(m.check==='passed'?'check OK ':'')+(m.snapshot?'· '+m.snapshot:''),'var(--accent)',null],
  ['PBS VM811',(d.pbs['811']||'-').slice(5,16).replace('T',' '),'ultimo snapshot','var(--s2)',null],
 ];
 $('tiles').innerHTML=tiles.map((x,i)=>`<div class="tile" style="--tc:${x[3]}"><div class="k">${x[0]}</div><div class="v" id="tv${i}">${x[1]}</div><div class="f">${x[2]}</div></div>`).join('');
 tiles.forEach((x,i)=>{if(first&&x[4]!=null)countup($('tv'+i),x[4],x[5],x[6]);});
 /* charts */
 if(d.cpu_hist.length){$('cpu-now').textContent=d.cpu_hist[d.cpu_hist.length-1].toFixed(0);
  if(chartRange.cpu==='20m')spark($('c-cpu'),d.cpu_hist,css('--s1'));}
 if(d.mem_hist.length){$('mem-now').textContent=d.mem_hist[d.mem_hist.length-1].toFixed(0);
  if(chartRange.mem==='20m')spark($('c-mem'),d.mem_hist,css('--s2'));}
 /* top consumers right now (per-instant; per-guest history isn't stored) */
 const _tc=(key,unit,col)=>{const top=d.guests.slice().sort((a,b)=>(b[key]||0)-(a[key]||0)).slice(0,3);
  const mx=Math.max(1,...top.map(g=>g[key]||0));   // bars scale to the group max, the % label stays truthful
  return top.map((g,i)=>
  `<div class="tc-row"><span class="tc-rank">${i+1}</span><span class="tc-name">${g.name||g.vmid}</span><span class="tc-bar"><i style="width:${Math.min(100,(g[key]||0)/mx*100).toFixed(0)}%;background:${col}"></i></span><span class="tc-val">${(g[key]||0).toFixed(1)}${unit}</span></div>`).join('');};
 $('topcons').innerHTML=`<div class="tc-col"><div class="tc-h" style="color:var(--s1)">🔥 CPU</div>${_tc('cpu','%','var(--s1)')}</div>`
  +`<div class="tc-col"><div class="tc-h" style="color:var(--s2)">🧠 RAM</div>${_tc('mem_pct','%','var(--s2)')}</div>`;
 /* donuts */
 $('donuts').innerHTML=d.storages.map(s=>donut(s.name,s.used_pct,gb(s.used)+' / '+gb(s.total))).join('');
 $('disks').innerHTML=(d.disks||[]).map(x=>`<div class="tile" style="--tc:${x.status==='passed'?'var(--led-good)':'var(--led-bad)'}"><div class="k">${x.name}</div><div class="v">${x.temp?x.temp+'°C':'—'}</div><div class="f">${(x.model||'').slice(0,18)} · ${x.status}</div></div>`).join('')||'<div class="foot" style="color:var(--muted);padding:6px">Scrutiny non raggiungibile</div>';
 requestAnimationFrame(()=>requestAnimationFrame(()=>{document.querySelectorAll('.donut .arc').forEach(a=>a.style.strokeDashoffset=a.dataset.off);}));
 /* guests */
 $('guests').innerHTML=d.guests.map(g=>`<div class="guest ${g.status==='running'?'up':'dn'}" style="--sec:${g.status==='running'?'var(--led-good)':'var(--led-bad)'};cursor:pointer" onclick="guestInfo(${g.vmid})">
  <div class="gt"><span style="display:flex;align-items:center;gap:7px"><span class="led"></span>${g.name||g.vmid}</span><span class="gid">${g.type==='qemu'?'VM':'LXC'} ${g.vmid}</span></div>
  <div class="bar"><i style="width:0" data-w="${Math.min(100,g.cpu)}%"></i></div><div class="bl"><span>CPU</span><span>${g.cpu.toFixed(1)}%</span></div>
  <div class="bar m"><i style="width:0" data-w="${Math.min(100,g.mem_pct)}%"></i></div><div class="bl"><span>RAM</span><span>${g.mem_pct.toFixed(1)}%</span></div></div>`).join('');
 requestAnimationFrame(()=>requestAnimationFrame(()=>{document.querySelectorAll('.guest .bar i').forEach(b=>b.style.width=b.dataset.w);}));
 /* services: app-launcher grid with real favicons + info modals */
 const mons=(d.kuma.monitors||[]).map(x=>({n:x.name,up:x.up,paused:x.paused}));
 function dot(kw){const f=mons.find(x=>kwHit(x.n,kw));return f?(f.paused?'pa':(f.up?'up':'dn')):'nn';}
 function monoOf(n){let h=0;for(const c of n)h=(h*31+c.charCodeAt(0))%360;const ini=n.split(/\s+/).map(w=>w[0]).join('').slice(0,2).toUpperCase();
  return `<span class=&quot;mono&quot; style=&quot;background:linear-gradient(135deg,hsl(${h} 65% 52%),hsl(${(h+40)%360} 65% 42%))&quot;>${ini}</span>`;}
 function favImg(it){
  const override=ICON_OVERRIDE[it.slug];
  if(override)return `<img src="${override}" loading="lazy" alt="">`;
  const cdn=ICON_CDN[it.slug];
  const onerr=cdn?`this.onerror=function(){this.outerHTML='${monoOf(it.name)}'};this.src='${cdn}'`
              :`this.outerHTML='${monoOf(it.name)}'`;
  return `<img src="${it.href.replace(/\/$/,'')}/favicon.ico" loading="lazy" alt="" onerror="${onerr}">`;}
 function ltile(it,small){return `<a class="ltile" href="${it.href}" target="_blank" rel="noopener" data-app="${it.name}">
   <button class="inf" title="Info" onclick="event.preventDefault();event.stopPropagation();svcInfo('${it.name.replace(/'/g,"\\'")}')">i</button>
   <span class="led ${dot(it.kw)}"></span><span class="lic">${favImg(it)}</span><span class="lname">${it.name}</span></a>`;}
 function bapp(it){return `<a class="bapp" href="${it.href}" target="_blank" rel="noopener">
   <button class="inf" title="Info" onclick="event.preventDefault();event.stopPropagation();svcInfo('${it.name.replace(/'/g,"\\'")}')">i</button>
   <span class="led ${dot(it.kw)}"></span><span class="lic">${favImg(it)}</span><span class="bn">${it.name}</span></a>`;}
 const bAcc=['#43b4c4','#60a5fa','#9184c6','#fbbf24','#2dd4a7','#fb7185'];
 const upN=(d.kuma.active||0)-(d.kuma.down||0),totN=d.kuma.active||0;
 const downMon=(d.kuma.monitors||[]).filter(x=>!x.up).map(x=>x.name);
 const alert=downMon.length>0;
 const cpuNow=d.cpu_hist.length?d.cpu_hist[d.cpu_hist.length-1].toFixed(0):'–';
 const ramNow=d.mem_hist.length?d.mem_hist[d.mem_hist.length-1].toFixed(0):'–';
 const gRun=d.guests.filter(g=>g.status==='running').length;
 /* the hero merges the status summary + the quick-launch shelf into one unit */
 const isAdmin=!(d.me&&d.me.is_admin===false);
 const allItems=d.links.flatMap(g=>g.items);
 const adminQuick=['Immich','Vaultwarden','Nextcloud','Obsidian Sync','Authentik','AdGuard Home','Syncthing','Paperless-ngx',
  'Jellyfin','Home Assistant'];
 // admins get the curated shelf; a normal user gets their own granted apps
 const quickHtml=(isAdmin
   ?adminQuick.map(n=>allItems.find(x=>x.name===n||x.name.startsWith(n))).filter(Boolean)
   :allItems).map(it=>ltile(it,1)).join('');
 /* personal home for non-admin users: welcome + big pixel-neon app tiles */
 if(!isAdmin){
  const name=(d.me&&(d.me.username||''))||'';
  const tiles=allItems.map(it=>`<a class="utile" href="${it.href}" target="_blank" rel="noopener">
    <span class="uled ${dot(it.kw)}"></span>
    <span class="uic">${favImg(it)}</span><span class="un">${it.name}</span></a>`).join('');
  $('userhome').innerHTML=
   `<div class="uwelcome"><div class="uhi">Ciao, ${name}</div>
     <div class="usub">${allItems.length?'i tuoi servizi — clicca per entrare, sei gi&agrave; autenticato':'non hai ancora accessi assegnati'}</div></div>`
   +(allItems.length?`<div class="uhsec">I tuoi servizi</div><div class="ugrid">${tiles}</div>`
     :`<div class="uempty">Nessun servizio assegnato al tuo profilo.<br>Vai su <b>IAM</b> e usa &laquo;Chiedi accesso&raquo; per richiederne uno all'amministratore.</div>`)
   +`<div class="uacts">
      <button class="btn act" onclick="document.querySelector('.tab[data-p=iam]').click()">&#128273; Gestisci il mio profilo</button>
     </div>`;
 }
 const heroCol=localStorage.getItem('sov-hero-collapsed')==='1';
 $('hero').innerHTML=
  `<div class="bento hero${alert?' alert':''}${heroCol?' collapsed':''}" id="herobox" title="Clicca per il dettaglio">
     <button class="herocol" id="herocol" title="Comprimi / espandi la panoramica" onclick="toggleHero(event)">${heroCol?'▸':'▾'}</button>
     <div class="hleft"><h3>Panoramica</h3><div class="hnum">${upN}<span style="font-size:1.4rem;opacity:.75">/${totN}</span></div>
       <div class="hsub">servizi online adesso</div><div class="hbar"><i style="width:${totN?Math.round(100*upN/totN):0}%"></i></div></div>
     <div class="hmid">
      ${alert?`<div class="halert">🔴 ${downMon.length} giù: ${downMon.slice(0,3).join(', ')}${downMon.length>3?'…':''}</div>`:''}
      <div id="quick">${quickHtml}</div>
     </div>
     <div class="hstats"><b>${cpuNow}%</b> CPU host<br><b>${ramNow}%</b> RAM host<br><b>${gRun}/${d.guests.length}</b> guest attivi</div>
   </div>`;
 $('herobox').onclick=e=>{if(e.target.closest('#herocol'))return;if(!e.target.closest('#quick'))heroInfo();};
 $('linkgroups').innerHTML=
  `<div class="svcbar"><input id="svc-search" type="search" placeholder="🔎 Cerca un servizio…" autocomplete="off"></div>`
  +d.links.map((g,i)=>`<div class="bento" style="--bc:${bAcc[i%bAcc.length]}"><h3>${g.group}<span class="cnt">${g.items.length}</span></h3>
    <div class="bgrid">${g.items.map(bapp).join('')}</div></div>`).join('');
 wireSearch('svc-search','#linkgroups .bapp','.bn');
 /* data & backup — one consolidated Immich panel (enterprise style, reuses the
    IAM tab's panel/card language) instead of five loose flat cards */
 const iu=d.immich.update||{};
 const immOk=!!d.immich.immich_ping;
 $('dcards').innerHTML=`
  <div class="iam-panel" id="immich-panel" style="grid-column:1/-1">
   <div class="iam-phead">
    <span class="iam-ptitle">📷 Immich <span class="iam-badge ${immOk?'ok':'off'}">${immOk?'● healthy':'○ CHECK'}</span></span>
    <div class="iam-ptools">
     <a class="btn" style="width:auto;margin:0;padding:8px 14px;text-decoration:none;display:inline-block" href="https://foto.internal" target="_blank" rel="noopener">foto.internal ↗</a>
    </div>
   </div>
   <div class="iam-stats" style="margin:14px 18px 0">
    <div class="iam-stat" style="--sc:var(--led-warn)"><div class="n">${d.immich.files??'-'}</div><div class="l">File · ${gb(d.immich.photos_bytes)}</div></div>
    <div class="iam-stat" style="--sc:var(--s1)"><div class="n">${ago(d.immich.protection_dump_age_h)}</div><div class="l">Dump protezione</div></div>
    <div class="iam-stat" style="--sc:var(--accent)"><div class="n">${m.configured?ago(m.age_h):'—'}</div><div class="l">Mirror Windows</div></div>
    <div class="iam-stat" style="--sc:var(--led-good)"><div class="n">${(d.pbs['811']||'-').slice(5,16).replace('T',' ')}</div><div class="l">PBS VM811</div></div>
    <div class="iam-stat" style="--sc:${iu.available?'var(--led-warn)':'var(--led-good)'}"><div class="n">${iu.current||'?'}</div><div class="l">${iu.available?'🆕 aggiornamento disp.':'versione aggiornata'}</div></div>
   </div>
   <div class="iam-appgrid">
    <div class="iam-appc">
     <div class="ah"><span class="an">⬆️ Versione</span><span class="hchip" style="font-size:.6rem;padding:2px 7px;color:var(--s1)">🖧 server</span></div>
     <div class="cnt">Attuale <b>${iu.current||'?'}</b> · ultima <b>${iu.latest||'?'}</b></div>
     <div class="mem">${iu.available?'<span class="iam-badge off" style="color:var(--led-warn);background:color-mix(in srgb,var(--led-warn) 16%,transparent)">🆕 nuova versione</span>':'<span class="iam-badge ok">✅ aggiornato</span>'}
      ${iu.snapshot?`<span class="iam-badge ok" style="color:var(--accent);background:color-mix(in srgb,var(--accent) 14%,transparent)">↩ rollback disponibile${iu.rollback_until?' · scade '+new Date(iu.rollback_until*1000).toLocaleString('it-IT',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}):''}</span>`:''}</div>
     <button class="btn" style="margin-top:auto" onclick="act('immich-check-update',null,this,'Ricontrollare ORA su GitHub se c\\'è una versione più recente di Immich (bypassa la cache)?')">🔍 Cerca aggiornamento</button>
     ${iu.available?jobbtn('immich-update',`act('immich-update',null,this,'AGGIORNA IMMICH a ${iu.latest}: prima uno SNAPSHOT di sicurezza di VM811, poi l\\'aggiornamento. Verifico che le foto siano intatte e l\\'API risponda; se qualcosa va storto torno indietro DA SOLO. Lo snapshot resta 1 giorno per il rollback. Foto e backup non vengono mai toccati.')`,'⬆️ Aggiorna a '+(iu.latest||'')):''}
     ${iu.snapshot?jobbtn('immich-rollback',`act('immich-rollback',null,this,'TORNA INDIETRO: ripristino lo snapshot di VM811 fatto PRIMA dell\\'aggiornamento (versione ${iu.prev_version||'precedente'}). ATTENZIONE: le foto/modifiche caricate DOPO l\\'aggiornamento andrebbero perse.')`,'↩ Torna alla versione precedente'):''}
    </div>
    <div class="iam-appc">
     <div class="ah"><span class="an">🪞 Mirror Windows</span><span class="iam-badge ${m.configured?(m.age_h>168?'off':'ok'):'off'}">${m.configured?ago(m.age_h):'non config.'}</span></div>
     <div class="cnt">Snapshot <b>${m.snapshot||'-'}</b> · check ${m.check||'-'}</div>
     <div class="mem" style="color:var(--muted);font-size:.72rem">Retention: last 3 · daily 7 · weekly 8 · monthly 12. Incrementale quando il PC è online.</div>
     ${jobbtn('mirror',`act('mirror-backup',null,this,'Forzare ORA il backup del mirror Windows? Immich resta acceso durante la copia e si ferma solo per pochi secondi per lo snapshot finale (si riavvia da solo).')`,'⚡ Forza backup Windows')}
    </div>
    <div class="iam-appc" style="grid-column:span 2">
     <div class="ah"><span class="an">🚑 Emergenza Immich su Windows</span><span class="hchip" style="font-size:.6rem;padding:2px 7px;color:#9184c6">🖥️ solo PC Windows</span></div>
     <div class="cnt">Agisce <b>solo sul PC Windows</b> (Podman): il <b>server e i backup non vengono mai toccati</b>. Podman si avvia da solo se serve.</div>
     <div class="mem" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px">
      ${jobbtn('rebuild-windows',`act('rebuild-windows',null,this,'BACKUP FRESCO + RIALZA: eseguo prima un nuovo backup dal server, poi rialzo Immich sul PC Windows con quel backup nuovo. Richiede diversi minuti; ricrea tutto da zero.')`,'🚀 Backup fresco + Rialza')}
      ${jobbtn('raise-windows',`act('raise-windows',null,this,'RIALZA DAL BACKUP SU WINDOWS: rialzo Immich usando il backup GIÀ presente su questo PC, senza farne uno nuovo. Più veloce.')`,'▶️ Rialza dal backup su Windows')}
      ${jobbtn('start-windows',`act('start-windows',null,this,'AVVIA: accendo i container Immich di emergenza GIÀ presenti su questo PC, senza ricrearli. Veloce. Se non esistono ancora, usa prima Rialza.')`,'⏻ Avvia servizio Windows')}
      ${jobbtn('stop-windows',`act('stop-windows',null,this,'FERMA: spengo i container Immich di emergenza SENZA rimuoverli, così liberi CPU/RAM e li riavvii in pochi secondi con Avvia. I backup non vengono toccati.')`,'⏸ Ferma servizio Windows')}
      ${jobbtn('teardown-windows',`act('teardown-windows',null,this,'CANCELLA IL SERVIZIO: spengo e rimuovo la copia d\\'emergenza di Immich dal PC Windows per liberarlo. I BACKUP NON VENGONO TOCCATI e puoi rialzarlo quando vuoi.')`,'🗑 Cancella servizio Windows')}
     </div>
    </div>
    <div class="iam-appc">
     <div class="ah"><span class="an">💾 PBS · VM811</span><span class="iam-badge ok">${(d.pbs['811']||'-').slice(0,16).replace('T',' ')}</span></div>
     <div class="cnt">Storage __PBS__</div>
     <div class="mem" style="color:var(--muted);font-size:.72rem">Retention: ${d.retention||''}</div>
     ${jobbtn('pbs-811',`act('pbs-backup','811',this,'Forzare ORA uno snapshot PBS di VM811?')`,'⚡ Forza backup PBS')}
    </div>
   </div>
  </div>`;
 /* audit + weekly report */
 const abColor=r=>r==='ok'?'var(--led-good)':'var(--led-bad)';
 $('audit').innerHTML=`<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
   <b style="font-size:.85rem">🧾 Ultime azioni</b>
   <span style="margin-left:auto">${jobbtn('weekly-report',`act('weekly-report',null,this,'Generare e inviare ORA il report settimanale via email?')`,'📧 Invia weekly report ora')}</span></div>`
  +((d.audit||[]).map(a=>`<div class="arow">
    <span class="abadge" style="background:color-mix(in srgb,${abColor(a.result)} 15%,transparent);color:${abColor(a.result)}">${a.result}</span>
    <b>${a.op}${a.target?' · '+a.target:''}</b>
    <span style="color:var(--muted)">${a.actor}</span>
    <span style="color:var(--muted);font-style:italic;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:34ch">${a.reason||''}</span>
    <span style="margin-left:auto;color:var(--muted);font-variant-numeric:tabular-nums">${(a.ts||'').replace('T',' ').replace('Z','')}</span></div>`).join('')
   ||'<div style="color:var(--muted);font-size:.8rem;padding:6px">nessuna azione registrata</div>');
 $('pbscards').innerHTML=Object.entries(d.pbs).sort().map(([id,ts])=>{
  const g=d.guests.find(x=>String(x.vmid)===id);
  return `<div class="card" style="--sec:var(--led-good)"><div class="top"><span class="name">${g?g.name:'VMID '+id}</span><span class="gid">${g?(g.type==='qemu'?'VM ':'LXC '):''}${id}</span></div>
   <div class="rows">Ultimo: ${ts.replace('T',' ').replace('Z','')}</div>
   ${jobbtn('pbs-'+id,`act('pbs-backup','${id}',this,'Forzare ORA uno snapshot PBS di ${g?g.name:id}?')`,'⚡ Forza backup')}</div>`;}).join('');
 /* apps */
 $('acards').innerHTML='';
 for(const a of d.apps){const r=a.overall==='running';
  const c=document.createElement('div');c.className='card';c.style.setProperty('--sec',a.data?'var(--led-warn)':'#9184c6');
  c.innerHTML=`<div class="top"><span class="name">${a.data?'💾 ':''}${a.name}
    <button class="inf" style="position:static;opacity:1;width:20px;height:20px;border-radius:50%;border:none;cursor:pointer;font:700 .7rem system-ui;color:var(--muted);background:color-mix(in srgb,var(--muted) 14%,transparent)" title="Info" onclick="appInfo('${a.name}')">i</button></span>
   <span class="state ${r?'up':a.overall==='partial'?'wa':'dn'}"><span class="led"></span>${a.overall}</span></div>
   <div class="rows">${Object.entries(a.services).map(([k,v])=>k+': '+v).join('<br>')}</div>`;
  const b=document.createElement('button');b.className='btn '+(r?'stop':'start');b.textContent=r?'⏹ Stop':'▶ Start';
  const warn=a.data&&r?`⚠️ ${a.name} contiene DATI. Verrà fermato in modo pulito. Continuare?`:null;
  b.onclick=()=>act('app',{service:a.name,action:r?'stop':'start'},b,warn);c.appendChild(b);$('acards').appendChild(c);}
 wireSearch('app-search','#acards .card','.name');
 /* whole-VM power */
 $('vmcards').innerHTML='';
 for(const [vmid,name] of Object.entries(d.guest_power||{})){
  const g=d.guests.find(x=>String(x.vmid)===vmid);const r=g&&g.status==='running';
  const c=document.createElement('div');c.className='card';c.style.setProperty('--sec','#60a5fa');
  c.innerHTML=`<div class="top"><span class="name">🖥️ ${name}</span><span class="state ${r?'up':'dn'}"><span class="led"></span>${g?g.status:'?'} · VM${vmid}</span></div>
   <div class="rows">${r?'CPU '+g.cpu.toFixed(1)+'% · RAM '+g.mem_pct.toFixed(1)+'%':'spenta'}</div>`;
  const b=document.createElement('button');b.className='btn '+(r?'stop':'start');b.textContent=r?'⏹ Spegni VM':'▶ Avvia VM';
  const warn=r?`⚠️ Spegnere l'intera VM ${name} (spegnimento pulito). Continuare?`:null;
  b.onclick=()=>act('guest-power',{vmid,action:r?'stop':'start'},b,warn);c.appendChild(b);$('vmcards').appendChild(c);}
 first=false;assistantTips();
}
/* ---------- assistant (Q&A, no LLM) ---------- */
const asst=$('asst'),bubble=$('bubble'),amsg=$('asstmsg'),qa=$('qa');
if(localStorage.getItem('sov-asst')==='off')asst.classList.add('off');
let voiceOn=localStorage.getItem('sov-voice')==='on';
function speak(t){if(!voiceOn)return;try{const u=new SpeechSynthesisUtterance(t.replace(/<[^>]+>/g,''));u.lang='it-IT';speechSynthesis.cancel();speechSynthesis.speak(u);}catch(e){}}
function QAset(){
 const d=D;if(!d)return [];
 const m=d.immich.mirror||{},down=d.kuma.down||0;
 const hs=(d.storages||[]).slice().sort((a,b)=>b.used_pct-a.used_pct)[0];
 const ht=(d.disks||[]).slice().sort((a,b)=>(b.temp||0)-(a.temp||0))[0];
 /* Le domande sotto parlano di storage, dischi, mirror, backup e stop dei
    servizi: tutta roba da admin. A un utente normale il server svuota quei dati,
    quindi le risposte uscivano vuote o -- peggio -- false ("mirror non
    configurato" quando invece lo e'), e indicavano tab che lui non ha.
    Un utente ha un set suo, sulle sole cose che puo' davvero fare. */
 if(d.me&&d.me.is_admin===false){
  const mine=(d.links||[]).flatMap(g=>g.items).map(x=>x.name);
  return [
   ['I miei servizi funzionano?', down?('<b>'+down+'</b> dei tuoi servizi non risponde adesso. Riprova fra poco: se resta cos&igrave;, avvisa l\'amministratore.'):('S&igrave; ✅ tutti i tuoi servizi rispondono ('+(d.kuma.active||0)+' controllati).')],
   ['A cosa ho accesso?', mine.length?('Hai accesso a: <b>'+mine.join('</b>, <b>')+'</b>. Clicca un riquadro nella Home per entrare: sei gi&agrave; autenticato, non serve una seconda password.'):'Non hai ancora servizi assegnati. Usa <b>IAM → Chiedi accesso</b>.'],
   ['Come chiedo un nuovo servizio?', 'Tab <b>IAM</b> → <b>Chiedi accesso</b>: scegli il servizio e scrivi il motivo. Arriva una mail all\'amministratore, che pu&ograve; darti l\'accesso senza crearti un altro account.'],
   ['Come cambio la mia password?', 'Tab <b>IAM</b> → <b>Cambia la mia password</b>. &Egrave; la stessa password per tutti i servizi del homelab: cambiandola qui, cambia ovunque.'],
   ['Devo ricordare altre password?', 'No. Entri una volta e i servizi a cui hai accesso si aprono gi&agrave; autenticati (SSO). L\'unica password da ricordare &egrave; questa.'],
  ];
 }
 return [
  ['Le mie foto sono al sicuro?', d.immich.immich_ping?('Sì ✅ Immich risponde, protetto da <b>PBS</b> giornaliero, <b>dump</b> app-aware e <b>mirror Windows</b> ('+ago(m.age_h)+'). Restore test superato: 110 GiB.'):'<b>Attenzione:</b> Immich non risponde. Apri la tab Dati.'],
  ['Cosa è giù adesso?', down?('<b>'+down+'</b> monitor giù. Apri Uptime Kuma (tab Servizi) per i dettagli.'):'Tutto verde ✅ ('+d.kuma.active+' monitor OK).'],
  ['Quanto è pieno lo storage?', hs?('Più pieno: <b>'+hs.name+'</b> al <b>'+hs.used_pct+'%</b> ('+gb(hs.used)+'/'+gb(hs.total)+').'+(hs.used_pct>=85?' Valuta pulizia.':'')):'Dati storage non disponibili.'],
  ['I dischi sono caldi?', ht&&ht.temp?('Il più caldo è <b>'+ht.name+'</b> a <b>'+ht.temp+'°C</b> (stato '+ht.status+').'):'Temperature dischi non disponibili (Scrutiny).'],
  ['Il mirror Windows?', m.configured?('Ultimo snapshot <b>'+ago(m.age_h)+'</b> (check '+(m.check||'?')+'). Incrementale quando il PC si collega.'):'Mirror non ancora configurato.'],
  ['Come fermo un servizio?', 'Tab <b>Apps</b> → Stop. Chiede nome+motivo, mette in pausa l\'allarme e invia email. Immich e i critici non sono arrestabili.'],
  ['Come forzo un backup?', 'Tab <b>Dati & Backup</b> → "Forza backup". Ricevi una <b>email con l\'esito</b>; i vecchi backup si cancellano da soli.'],
  ['Se casca il server?', 'Sul PC apri <b>C:\\Sovereign-Restore\\LEGGIMI-EMERGENZA-IMMICH.txt</b>: ricrei Immich dai dati del backup (restore già testato).'],
 ];
}
// Il marchio di Momo, ripreso dal <symbol> disegnato una volta sola nella
// pagina. Nessuna copia del disegno qui dentro: due copie divergono.
// Sotto i 26px si prende la versione ridotta: il marchio pieno a quella
// misura non e' un marchio piccolo, e' una macchia.
function momoIcona(px){
 return '<svg class="momoico" width="'+px+'" height="'+px+'" aria-hidden="true">'
  +'<use href="#'+(px<26?'momo-mini':'momo-marchio')+'"/></svg>';
}
// L'ORB REAGISCE AL TOCCO, e per farlo il disegno va CLONATO dentro di lui.
// Il contenuto di <use> vive in uno shadow tree: "#orb .lente:hover" non ci
// arriva mai. Clonandolo nel documento vero il CSS raggiunge ogni pezzo --
// l'obiettivo che si chiude come un otturatore quando lo premi, l'ottone che
// si accende quando ci passi sopra. Resta UN SOLO originale: questa e' una
// copia fatta a runtime dal simbolo, non una seconda scritta a mano.
(function clonaMarchioNellOrb(){
 const sim=document.getElementById('momo-marchio'), bot=document.querySelector('#orb .bot');
 if(!sim||!bot)return;                       // se manca, resta il <use> di prima
 bot.setAttribute('viewBox', sim.getAttribute('viewBox'));
 bot.innerHTML=sim.innerHTML;
})();
// Chi ha chiesto meno movimento non ha piu' bisogno di JavaScript: il
// movimento e' CSS, quindi lo spegne la media query qui sopra. Questo blocco
// e' stato tolto di proposito -- se un giorno tornasse un <animate> dentro
// l'SVG, servirebbe di nuovo, e servirebbe anche capire perche' e' tornato.

// The canned answers stay: they are instant and work with Momo offline.
// Anything they do not cover goes to Momo, which reads the live system.
//
// Chiesto da Mohamed il 2026-08-02: premendo il robot NON si cambia pagina,
// si apre una finestra che fluttua con una chat veloce. La conversazione e'
// volutamente EFFIMERA -- vive finche' la finestra e' aperta e non viene
// salvata da nessuna parte: il filo lungo e la memoria stanno su Momo, e due
// posti che credono di avere la stessa conversazione sono peggio di uno.
// Da qui si salta al Momo completo con un pulsante.
function apriMomo(q){
 window.open('https://momo.internal/'+(q?('?q='+encodeURIComponent(q)):''),'_blank','noopener');
}
function momoWin(){
 let w=$('momowin');
 if(w) return w;
 w=document.createElement('div');w.id='momowin';w.className='momowin';
 w.innerHTML='<div class="mw-top">'+momoIcona(20)+'<b>Momo</b>'
  +'<span class="mw-sub">chat veloce · non viene salvata</span>'
  +'<button class="mw-full" title="Apri Momo completo">apri Momo &rarr;</button>'
  +'<button class="mw-x" title="Chiudi">&times;</button></div>'
  +'<div class="mw-body" id="mwbody"></div>'
  +'<div class="mw-ask"><input id="mwinp" type="text" placeholder="Scrivi a Momo…" autocomplete="off">'
  +'<button id="mwgo" title="Invia">'+momoIcona(18)+'</button></div>';
 document.body.appendChild(w);
 w.querySelector('.mw-x').onclick=()=>w.classList.remove('show');
 w.querySelector('.mw-full').onclick=()=>apriMomo('');
 const inp=w.querySelector('#mwinp'), go=w.querySelector('#mwgo');
 const invia=()=>{const q=inp.value.trim();if(q){inp.value='';momoChiedi(q);}};
 go.onclick=invia;
 inp.addEventListener('keydown',e=>{if(e.key==='Enter')invia();});
 return w;
}
function mwRiga(chi,testo,classe){
 const b=$('mwbody');if(!b)return null;
 const d=document.createElement('div');d.className='mw-msg '+(classe||chi);
 d.textContent=testo;b.appendChild(d);b.scrollTop=b.scrollHeight;return d;
}
function momoChiedi(q){
 momoWin().classList.add('show');
 mwRiga('io',q);
 const attesa=mwRiga('momo','…sto pensando','momo pending');
 fetch('api/momo/chat',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({q:q})})
  .then(r=>r.json())
  .then(d=>{
    if(attesa){attesa.classList.remove('pending');
      attesa.textContent = d.ok ? (d.risposta||'(nessuna risposta)') : (d.errore||'Momo non risponde');
      if(!d.ok) attesa.classList.add('err');}
    $('mwbody').scrollTop=$('mwbody').scrollHeight;
  })
  .catch(e=>{if(attesa){attesa.classList.remove('pending');attesa.classList.add('err');
    attesa.textContent='Non sono riuscito a raggiungere Momo: '+e;}});
}
function assistantTips(){
 if(!qa)return;qa.innerHTML='';
  // DUE pulsanti, due mestieri diversi, e nessun campo di testo qui: la
 // scrittura sta dentro la finestra, altrimenti si finisce con due caselle
 // sovrapposte che fanno la stessa cosa -- che e' esattamente il difetto
 // segnalato da Mohamed il 2026-08-02.
 const row=document.createElement('div');row.className='momo-ask';
 const chat=document.createElement('button');chat.className='momo-btn';
 chat.innerHTML=momoIcona(18)+'<span>Chat veloce</span>';
 chat.title='Apre una chat qui, senza cambiare pagina. Non viene salvata.';
 chat.onclick=()=>{bubble.classList.remove('show');
   momoWin().classList.add('show');const i=$('mwinp');if(i)i.focus();};
 const full=document.createElement('button');full.className='momo-btn';
 full.innerHTML='<span>Apri Momo &rarr;</span>';
 full.title='Apre Momo per intero: motori, memoria, MASTER';
 full.onclick=()=>apriMomo('');
 row.appendChild(chat);row.appendChild(full);qa.appendChild(row);
}
function openAsst(){if(asst.classList.contains('off')){asst.classList.remove('off');localStorage.removeItem('sov-asst');}amsg.innerHTML='Sono Momo. Guardo lo stato del server, i tuoi appunti e il web.';bubble.classList.add('show');}
$('orb').onclick=openAsst;
$('asstx').onclick=()=>{bubble.classList.remove('show');asst.classList.add('off');localStorage.setItem('sov-asst','off');t('Assistente nascosto — clicca l\'orb');};
setTimeout(()=>{if(!asst.classList.contains('off'))openAsst();},2500);
function applyRole(){
 const me=D&&D.me;if(!me)return;
 const adm=!!me.is_admin;
 document.body.classList.toggle('role-user',!adm);
 // non-admins get a clean 2-tab view: their personal Home + their profile.
 // (their apps live on the Home now, so the separate Servizi tab is redundant)
 document.querySelectorAll('.tab').forEach(b=>{
  const p=b.dataset.p;
  b.style.display=(adm||p==='overview'||p==='iam')?'':'none';
  if(p==='overview')b.textContent=adm?'Overview':'Home';
 });
 if(!adm&&document.querySelector('.tab[data-p=overview]')){
  // make sure a non-admin lands on their Home, not a hidden tab
  const cur=document.querySelector('.tab.on');
  if(cur&&cur.style.display==='none')document.querySelector('.tab[data-p=overview]').click();
 }
 if(me.via==='sso'){
  $('userpill').style.display='';$('username').textContent=me.username;
  $('logoutbtn').style.display='';
  $('logoutbtn').onclick=()=>{location.href='/outpost.goauthentik.io/sign_out';};
 }
 $('iam-note').textContent=adm
  ?'Crea utenze, assegna/revoca accessi e ruoli: con LDAP/SSO la stessa password vale su tutti i servizi collegati. Gli account di base sono protetti (🔒).'
  :'Qui gestisci il tuo profilo: cambi la password (vale ovunque) o chiedi un accesso all\'amministratore.';
 const _ap=$('iam-apps-panel');if(_ap)_ap.style.display=adm?'':'none';
}
async function load(){
 try{
  const r=await fetch('api/overview');
  if(r.redirected||!(r.headers.get('content-type')||'').includes('json')){location.reload();return;}
  if(r.status===401){location.reload();return;}
  D=await r.json();

  const monToVmid = {
      'pbs': 814, 'proxmoxbackup': 814,
      'homeassistant': 813,
      'nextcloud': 812
  };

  (D.kuma.monitors||[]).forEach(m => {
      let isPaused = false;
      const n = norm(m.name);

      for (const [kw, vmid] of Object.entries(monToVmid)) {
          if (n.includes(kw)) {
              const g = D.guests.find(x => x.vmid == vmid);
              if (g && g.status === 'stopped') isPaused = true;
          }
      }

      if (!isPaused) {
          const allItems = D.links.flatMap(g=>g.items);
          const it = allItems.find(i=>kwHit(m.name,i.kw));
          const kw = it ? it.kw : m.name;
          const g = D.guests.find(x=>kwHit(x.name,kw));
          if (g && g.status === 'stopped') isPaused = true;
      }

      if (isPaused) {
          m.up = true;
          m.paused = true;
      }
  });
  D.kuma.down = (D.kuma.monitors||[]).filter(m => !m.up).length;
  applyRole();render();
 }catch(e){$('statustxt').textContent='backend non raggiungibile';}
}
/* ---------- beautiful action modal (replaces ugly prompt/confirm) ---------- */
function act(op,arg,btn,confirmMsg){
 const danger=/stop|spegn/i.test(btn.textContent)||/Spegnere/.test(confirmMsg||'');
 const title=btn.textContent.replace(/^[⏹▶⚡🛑\s]+/,'').trim()||'Conferma azione';
 const meName=(D&&D.me&&D.me.username)||'';
 openModal(danger?'🛑':'⚡',title,
  `${confirmMsg?`<div style="padding:10px 12px;border-radius:10px;margin-bottom:12px;font-size:.82rem;line-height:1.5;
     background:color-mix(in srgb,${danger?'var(--led-bad)':'var(--led-warn)'} 12%,transparent);
     border:1px solid color-mix(in srgb,${danger?'var(--led-bad)':'var(--led-warn)'} 35%,transparent)">${confirmMsg}</div>`:''}
   <div style="font-size:.78rem;color:var(--muted);margin:2px 0 8px">Firmato come <b style="color:var(--ink)">👤 ${meName}</b></div>
   <label style="display:block;font-size:.72rem;color:var(--muted);margin:12px 0 4px;text-transform:uppercase;letter-spacing:.06em">Motivo</label>
   <textarea id="f-reason" rows="2" placeholder="perché lo stai facendo…" style="width:100%;padding:11px 13px;border-radius:10px;border:1px solid var(--line-strong);background:var(--surface);color:var(--ink);font-size:.9rem;resize:vertical"></textarea>
   <div style="display:flex;gap:10px;margin-top:16px">
     <button class="btn" style="flex:1" onclick="closeModal()">Annulla</button>
     <button class="btn ${danger?'stop':'act'}" style="flex:2" id="f-go">${danger?'🛑 Conferma':'⚡ Esegui'}</button>
   </div>`);
 setTimeout(()=>$('f-reason').focus(),150);
 $('f-go').onclick=async()=>{
  const reason=$('f-reason').value.trim();
  if(!reason){$('f-reason').style.borderColor='var(--led-bad)';return;}
  closeModal();
  btn.disabled=true;const old=btn.textContent;btn.textContent='⏳ In corso…';
  const body={op,reason};
  if(op==='app'){body.service=arg.service;body.action=arg.action;}
  if(op==='pbs-backup'){body.vmid=arg;}
  if(op==='guest-power'){body.vmid=arg.vmid;body.action=arg.action;}
  try{const d=await(await fetch('api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
   t(d.ok?'✅ Fatto — registrato'+(/backup/.test(op)?' · email all\'esito':' · email inviata'):'❌ '+(d.detail||d.error||'errore'));}
  catch(e){t('❌ richiesta fallita');}
  btn.textContent=old;setTimeout(()=>{btn.disabled=false;load();},2200);
 };
}
load();setInterval(load,15000);
</script></body></html>""".replace("__PBS__", PBS_STORAGE)


LOGIN_REDIRECT_PAGE = (
    "<!doctype html><html lang=it><meta charset=utf-8>"
    "<meta http-equiv=refresh content='3;url=https://dash.internal/'>"
    "<title>Sovereign Dashboard</title>"
    "<body style='font-family:system-ui;background:#06080b;color:#e5e7eb;display:grid;"
    "place-items:center;height:100vh;margin:0'><div style='text-align:center'>"
    "<div style='font-size:2.4rem'>🔐</div><h2>Accesso richiesto</h2>"
    "<p>Entra dalla porta principale:<br>"
    "<a href='https://dash.internal' style='color:#43b4c4;font-weight:700'>https://dash.internal</a></p>"
    "</div></body></html>"
)

# Ops a non-admin user may invoke; everything else requires the admin role.
SELF_OPS = {"iam-change-my-password", "iam-request-access"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, b'{"status":"ok"}', "application/json")
            return
        # Read-only feeds for machine consumers (Hermes). Authorised by a shared
        # token rather than a session, because the caller is a service on another
        # host with no Authentik login of its own. Read-only by construction:
        # this branch never dispatches an action. Serving identity from here also
        # means Hermes needs no Authentik credential of its own.
        if self.path in {"/api/estate", "/api/iam-read"}:
            token = estate_token()
            offered = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            if not token or not hmac.compare_digest(offered, token):
                self._send(401, b'{"error":"token non valido"}', "application/json")
                return
            try:
                snap = overview(force=False) if self.path == "/api/estate" else iam_data()
                self._send(200, json.dumps(snap).encode("utf-8"), "application/json")
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
            return
        w = who(self)
        if self.path in {"/", "/index.html"}:
            if w is None:
                self._send(200, LOGIN_REDIRECT_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if w is None:
            self._send(401, b'{"error":"non autenticato"}', "application/json")
            return
        if self.path == "/api/overview":
            try:
                self._send(200, json.dumps(overview_for(w)).encode("utf-8"), "application/json")
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
        elif self.path == "/api/iam":
            try:
                payload = iam_data() if w["is_admin"] else iam_self(w["username"])
                self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
        elif self.path.startswith("/api/metrics"):
            if not w["is_admin"]:
                self._send(403, b'{"error":"solo amministratori"}', "application/json")
                return
            qs = urllib.parse.urlparse(self.path).query
            range_key = urllib.parse.parse_qs(qs).get("range", ["20m"])[0]
            if range_key not in {"20m", "2h", "2d", "7d"}:
                range_key = "20m"
            try:
                self._send(200, json.dumps(metrics_range(range_key)).encode("utf-8"), "application/json")
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
        else:
            self._send(404, b'{"error":"not found"}', "application/json")

    def do_POST(self) -> None:
        # La chat veloce della bolla. Un PONTE, non un assistente: la domanda
        # va a Momo e la risposta torna, senza che questa dashboard sappia
        # niente di modelli o di memoria.
        #
        # Perche' un endpoint qui e non una chiamata dal browser: Momo ascolta
        # dentro LXC 803 e il browser non lo raggiunge senza passare dal suo
        # login. Il salto lo fa il server, che e' gia' nella rete e sa gia' chi
        # sei -- l'identita' viene da `who()`, mai dal corpo della richiesta,
        # come per ogni altra azione qui.
        if self.path == "/api/momo/chat":
            w = who(self)
            if w is None:
                self._send(401, b'{"error":"non autenticato"}', "application/json")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 8000:
                self._send(413, b'{"error":"domanda troppo lunga"}', "application/json")
                return
            try:
                domanda = str(json.loads(
                    self.rfile.read(length).decode("utf-8")).get("q", ""))[:2000]
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, b'{"error":"json non valido"}', "application/json")
                return
            if not domanda.strip():
                self._send(400, b'{"error":"domanda vuota"}', "application/json")
                return
            try:
                url = MOMO_CHAT_URL + "?" + urllib.parse.urlencode({"q": domanda})
                req = urllib.request.Request(url, headers={
                    "X-authentik-username": w["username"], "Accept": "text/event-stream"})
                with urllib.request.urlopen(req, timeout=MOMO_CHAT_TIMEOUT) as resp:
                    grezzo = resp.read(400_000).decode("utf-8", "replace")
                # L'assistente risponde in SSE (uno `data:` per pezzo di
                # testo), non in JSON: la bolla vuole una risposta sola, quindi
                # i pezzi si ricuciono qui. Gli eventi che non sono testo --
                # `backend`, che dice quale motore ha risposto -- si saltano.
                pezzi = []
                evento = ""
                for riga in grezzo.splitlines():
                    if riga.startswith("event:"):
                        evento = riga[6:].strip()
                    elif riga.startswith("data:"):
                        dato = riga[5:]
                        if dato.startswith(" "):
                            dato = dato[1:]
                        if evento == "delta":
                            pezzi.append(dato)
                        elif evento in {"", "message"} and dato.strip():
                            try:
                                oggetto = json.loads(dato)
                                if isinstance(oggetto, dict) and oggetto.get("answer"):
                                    pezzi.append(str(oggetto["answer"]))
                            except json.JSONDecodeError:
                                pezzi.append(dato)
                risposta = "".join(pezzi).strip()
                self._send(200, json.dumps({
                    "ok": True, "risposta": risposta or "(nessuna risposta)"}).encode("utf-8"),
                    "application/json")
            except Exception as exc:  # noqa: BLE001 - un ponte riferisce, non muore
                self._send(200, json.dumps({
                    "ok": False,
                    "errore": f"Momo non risponde: {exc}"[:300]}).encode("utf-8"),
                    "application/json")
            return
        if self.path != "/api/action":
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        w = who(self)
        if w is None:
            self._send(401, b'{"error":"non autenticato"}', "application/json")
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > MAX_BODY:
            self._send(413, b'{"error":"bad body"}', "application/json")
            return
        try:
            p = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, b'{"error":"invalid json"}', "application/json")
            return
        op = str(p.get("op", ""))
        # The actor is ALWAYS the authenticated identity; whatever the client
        # sends is ignored so the audit log cannot be spoofed.
        actor = w["username"]
        reason = str(p.get("reason", ""))[:300]
        if op not in SELF_OPS and not w["is_admin"]:
            audit({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "actor": actor,
                   "op": op, "target": p.get("service") or p.get("vmid") or p.get("username") or "",
                   "reason": reason, "result": "denied", "detail": "ruolo insufficiente"})
            self._send(403, json.dumps({"ok": False, "detail": "non autorizzato: serve il ruolo admin"}).encode("utf-8"),
                       "application/json")
            return
        ok, detail = False, "unknown op"
        if op == "app":
            ok, detail = do_app(str(p.get("service", "")), str(p.get("action", "")), actor, reason)
        elif op == "mirror-backup":
            ok, detail = do_mirror_backup(actor, reason)
        elif op == "rebuild-windows":
            ok, detail = do_rebuild_windows(actor, reason)
        elif op == "raise-windows":
            ok, detail = do_raise_windows(actor, reason)
        elif op == "teardown-windows":
            ok, detail = do_teardown_windows(actor, reason)
        elif op == "start-windows":
            ok, detail = do_start_windows(actor, reason)
        elif op == "stop-windows":
            ok, detail = do_stop_windows(actor, reason)
        elif op == "immich-check-update":
            ok, detail = do_immich_check_update(actor, reason)
        elif op == "immich-update":
            ok, detail = do_immich_update(actor, reason)
        elif op == "immich-rollback":
            ok, detail = do_immich_rollback(actor, reason)
        elif op == "vpn-invite":
            ok, detail = do_vpn_invite(actor, str(p.get("name", "")), str(p.get("kind", "")))
        elif op == "vpn-revoke":
            ok, detail = do_vpn_revoke(actor, str(p.get("node_id", "")))
        elif op == "pbs-backup":
            ok, detail = do_pbs_backup(str(p.get("vmid", "")), actor, reason)
        elif op == "guest-power":
            ok, detail = do_guest_power(str(p.get("vmid", "")), str(p.get("action", "")), actor, reason)
        elif op == "weekly-report":
            ok, detail = do_weekly_report(actor)
        elif op == "iam-create-user":
            ok, detail = do_iam_create_user(str(p.get("username", "")), str(p.get("name", "")),
                                             str(p.get("email", "")), str(p.get("password", "")), actor, reason)
        elif op == "iam-grant-access":
            ok, detail = do_iam_grant_access(str(p.get("username", "")), str(p.get("app_slug", "")), actor, reason)
        elif op == "iam-revoke-access":
            ok, detail = do_iam_revoke_access(str(p.get("username", "")), str(p.get("app_slug", "")), actor)
        elif op == "iam-delete-user":
            ok, detail = do_iam_delete_user(str(p.get("username", "")), actor)
        elif op == "iam-set-active":
            ok, detail = do_iam_set_active(str(p.get("username", "")), bool(p.get("active")), actor)
        elif op == "iam-reset-password":
            ok, detail = do_iam_reset_password(str(p.get("username", "")), str(p.get("password", "")), actor)
        elif op == "iam-set-admin":
            ok, detail = do_iam_set_admin(str(p.get("username", "")), bool(p.get("admin")), actor)
        elif op == "iam-change-my-password":
            ok, detail = do_iam_change_my_password(actor, str(p.get("password", "")))
        elif op == "iam-request-access":
            ok, detail = do_iam_request_access(actor, str(p.get("app_slug", "")), str(p.get("message", "")))
        audit({"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "actor": actor,
               "op": op, "target": (p.get("service") or p.get("vmid") or p.get("username")
                                     or p.get("app_slug") or p.get("name") or p.get("node_id") or ""),
               "reason": reason, "result": "ok" if ok else "error", "detail": detail if not ok else ""})
        with _lock:
            _cache["ts"] = 0
        self._send(200 if ok else 500, json.dumps({"ok": ok, "detail": detail}).encode("utf-8"), "application/json")

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}")


def cache_warmer() -> None:
    """Refresh the overview cache continuously so requests are always instant."""
    while True:
        try:
            overview(force=True)
        except Exception as exc:  # noqa: BLE001
            print(f"cache warm failed: {exc}")
        time.sleep(CACHE_TTL)


def main() -> None:
    load_long_history()
    threading.Thread(target=sampler_loop, daemon=True).start()
    threading.Thread(target=cache_warmer, daemon=True).start()
    threading.Thread(target=deprovision_worker, daemon=True).start()
    threading.Thread(target=immich_prune_worker, daemon=True).start()
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"sovereign-master-dashboard listening on {BIND}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
