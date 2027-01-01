"""Telegram as the way out for the home's notices.

Outgoing calls only: this module never reads messages, so nobody can command it.
On when both files below exist (written by /usr/local/sbin/telegram-collega).
Notices wait in a file on disk, are grouped, and are sent later when the line is
down. Telegram can read what a bot sends, so addresses, links, paths and long
codes are removed here, for every caller.
"""
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TOKEN_FILE = Path(os.environ.get("TELEGRAM_TOKEN_FILE", "/root/sovereign-secrets/telegram-token"))
CHAT_FILE = Path(os.environ.get("TELEGRAM_CHAT_FILE", "/root/sovereign-secrets/telegram-chat"))
OUTBOX = Path(os.environ.get("TELEGRAM_OUTBOX", "/var/lib/sovereign-alert-relay/telegram-outbox.json"))
API = "https://api.telegram.org"
GROUP_SECONDS = 60          # wait this long after the first notice, to group the rest
MAX_QUEUE = 300
NOTICES_PER_HOUR = 30       # free-text notices accepted from programs
REPEAT_SECONDS = 86400      # the same result of the periodic checks: once a day
BACKOFF_MAX = 900
ROME = ZoneInfo("Europe/Rome")
_lock = threading.Lock()


def enabled() -> bool:
    return TOKEN_FILE.is_file() and CHAT_FILE.is_file()


_RULES = [
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I), "[link]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[mail]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?:[:/]\d+)?\b"), "[indirizzo]"),
    (re.compile(r"(?<![\w:])(?=[0-9a-f:]*::|(?:[0-9a-f]*:){4})[0-9a-f:]{4,}(?:/\d+)?(?!\w)", re.I), "[indirizzo]"),
    (re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|it|io|dev|internal|local|lan|sh|me|app|eu|xyz)\b(?::\d+)?(?:/\S*)?", re.I), "[indirizzo]"),
    (re.compile(r"(?<!\w)[A-Z]:\\\S+"), "[file]"),
    (re.compile(r"(?<![\w/])/(?:[\w.-]+/)+[\w.-]*"), "[file]"),
    (re.compile(r"\b(?=\w*\d)[\w-]{24,}\b"), "[codice]"),
]


def clean(value, limit: int = 200) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+", " ", str(value))
    for pattern, word in _RULES:
        text = pattern.sub(word, text)
    return re.sub(r" {2,}", " ", text).strip()[:limit]


def _load() -> dict:
    try:
        box = json.loads(OUTBOX.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        box = {}
    for name, empty in (("items", []), ("recent", {}), ("hour", [])):
        box.setdefault(name, empty)
    return box


def _save(box: dict) -> None:
    OUTBOX.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTBOX.with_suffix(".tmp")
    tmp.write_text(json.dumps(box), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(OUTBOX)


def _push(box: dict, item: dict) -> None:
    box["next"] = int(box.get("next", 0)) + 1
    item["id"] = box["next"]
    box["items"].append(item)
    if len(box["items"]) > MAX_QUEUE:
        lost = len(box["items"]) - MAX_QUEUE
        box["items"] = box["items"][lost:]
        box["lost"] = int(box.get("lost", 0)) + lost


def service(kind: str, name: str, since: float, at: float) -> None:
    """kind: down, warning or up. `since` is when the trouble began."""
    with _lock:
        box = _load()
        _push(box, {"kind": kind, "name": clean(name, 60), "since": int(since),
                    "at": int(at), "queued": int(time.time())})
        _save(box)


# Programs with a key of their own: it opens /notice alone, from one address, and
# lets one link through. Removing the file takes the key away at once.
CALLERS = {"neroid": {"file": Path("/root/sovereign-secrets/telegram-door-neroid"),
                      "from": "192.0.2.19", "link": "https://iam.example.com/"}}


def caller(authorization: str, address: str) -> str:
    for name, rule in CALLERS.items():
        try:
            key = rule["file"].read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if len(key) >= 32 and address == rule["from"] and hmac.compare_digest(
                authorization.encode("utf-8", "replace"), f"Bearer {key}".encode()):
            return name
    return ""


def notice(title, text="", link="", who="", once=False) -> bool:
    """Free text from a program. False when the hourly limit is reached."""
    if link:
        allowed = CALLERS.get(who, {}).get("link", "")
        if not allowed or not re.fullmatch(re.escape(allowed) + r"[A-Za-z0-9/_-]{0,80}", str(link)):
            raise ValueError("link not allowed")
    title, text, now = clean(title, 150), clean(text, 500), int(time.time())
    if not title:
        raise ValueError("title is empty")
    body = title + (f"\n{text}" if text else "") + (f"\n{link}" if link else "")
    with _lock:
        box = _load()
        box["recent"] = {k: t for k, t in box["recent"].items() if now - t < REPEAT_SECONDS}
        if once and body in box["recent"]:
            return True
        box["hour"] = [pair for pair in box["hour"] if now - pair[0] < 3600]
        if sum(1 for pair in box["hour"] if pair[1] == who) >= NOTICES_PER_HOUR:
            return False
        box["hour"].append([now, who])
        box["recent"][body] = now
        _push(box, {"kind": "text", "body": body, "at": now, "queued": now})
        _save(box)
    return True


def report(subject, text) -> bool:
    """The older /report callers. Check results keep their headings only, the
    details stay at home; for everything else only the subject is passed on."""
    found = re.findall(r"^\[(\w+)\] (.+?)(?: — .*)?$", str(text), re.M)
    if found:
        return notice("🔴 Controlli di casa" if any(s.lower() == "critical" for s, _ in found)
                      else "🟠 Controlli di casa", "; ".join(what for _, what in found), once=True)
    return notice(subject)


def _when(stamp: int, now: int) -> str:
    moment, today = datetime.fromtimestamp(stamp, ROME), datetime.fromtimestamp(now, ROME)
    return moment.strftime("%H:%M" if moment.date() == today.date() else "%d/%m %H:%M")


def _lasting(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 2880:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes // 1440} giorni"


def compose(items: list, now: int) -> list:
    down, weak, up, passed, texts = {}, {}, {}, {}, []
    for item in items:
        kind = item["kind"]
        if kind == "text":
            texts.append(item["body"])
            continue
        name = item["name"]
        if kind == "up":
            if down.pop(name, None) or weak.pop(name, None):
                passed[name] = item       # began and ended before we could tell
            else:
                up[name] = item
        else:
            (weak if kind == "warning" else down)[name] = item
    lines = []
    for group, one, many in ((down, "🔴 {n} non risponde (dalle {w})", "🔴 Non rispondono {c} servizi:"),
                             (weak, "🟠 {n} risponde a tratti (dalle {w})", "🟠 Rispondono a tratti {c} servizi:"),
                             (passed, "🟡 {n} si è fermato alle {w} per {d}, ora funziona",
                              "🟡 Si sono fermati per un po', ora funzionano {c} servizi:"),
                             (up, "🟢 {n} funziona di nuovo (fermo per {d})", "🟢 Funzionano di nuovo {c} servizi:")):
        if len(group) == 1:
            name, item = next(iter(group.items()))
            lines.append(one.format(n=name, w=_when(item["since"], now), d=_lasting(item["at"] - item["since"])))
        elif group:
            lines.append(many.format(c=len(group)) + "\n" + ", ".join(group))
    blocks, messages = (["\n".join(lines)] if lines else []) + texts, []
    for block in blocks:
        block = block[:3500]
        if messages and len(messages[-1]) + len(block) < 3500:
            messages[-1] += "\n\n" + block
        else:
            messages.append(block)
    return messages


def call(token: str, method: str, data: dict, timeout: float = 20) -> dict:
    """One call to Telegram. Errors never carry the token."""
    request = urllib.request.Request(f"{API}/bot{token}/{method}", data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as exc:
        try:
            return json.load(exc)
        except ValueError:
            return {"ok": False, "error_code": exc.code, "description": "unreadable answer"}
    except Exception as exc:  # noqa: BLE001 - no connection, wrong certificate, timeout
        return {"ok": False, "error_code": 0, "description": type(exc).__name__}


def flush() -> None:
    now = int(time.time())
    with _lock:
        box = _load()
        items = box["items"]
        if not items or now < box.get("retry_at", 0) or now - items[0]["queued"] < GROUP_SECONDS:
            return
        messages, last, lost = compose(items, now), items[-1]["id"], int(box.get("lost", 0))
    done = 0
    if lost and messages:
        messages[0] += f"\n\n({lost} avvisi più vecchi persi: la coda era piena)"
    token, chat = TOKEN_FILE.read_text().strip(), CHAT_FILE.read_text().strip()
    failure = None
    for text in messages[done:]:
        answer = call(token, "sendMessage", {"chat_id": int(chat), "text": text,
                                             "link_preview_options": {"is_disabled": True}})
        if not answer.get("ok"):
            failure = answer
            break
        done += 1
        time.sleep(1.1)
    with _lock:
        box = _load()
        if failure is None:
            box["items"] = [i for i in box["items"] if i["id"] > last]
            box["fails"], box["retry_at"], box["lost"] = 0, 0, 0
            print(f"telegram: {len(messages)} message(s) sent", flush=True)
        else:
            box["fails"] = int(box.get("fails", 0)) + 1
            pause = min(BACKOFF_MAX, 30 * 2 ** min(box["fails"] - 1, 10))
            pause = max(pause, int((failure.get("parameters") or {}).get("retry_after", 0)))
            box["retry_at"] = now + pause
            if done:                       # do not repeat the part already delivered
                rest = [{"kind": "text", "body": m, "at": now, "queued": items[0]["queued"], "id": last}
                        for m in messages[done:]]
                box["items"], box["lost"] = rest + [i for i in box["items"] if i["id"] > last], 0
            print(f"telegram: not sent ({failure.get('error_code')} {failure.get('description')}), "
                  f"next try in {pause}s", flush=True)
        _save(box)


def loop() -> None:
    while True:
        time.sleep(5)
        try:
            if enabled():
                flush()
        except Exception as exc:  # noqa: BLE001 - the door must stay open
            print(f"telegram: {type(exc).__name__}", flush=True)
