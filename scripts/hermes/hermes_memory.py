"""Hermes' memory, deliberately outside the model.

Three stores, each doing what it is good at:

  Postgres  the facts and the agenda - relational data, queried with SQL, owned
            by a DBA who can inspect it without asking anyone
  Qdrant    meaning - "cosa mi aveva detto Marta sul lavoro?" does not resolve
            with LIKE, and the vault search that counts words is why the vault
            search is bad today
  Valkey    the embedding cache - embedding the same sentence twice on a CPU is
            pure waste, and every search embeds its query

Everything is addressed per owner: the house has more than one user, and a fact
about Marta is not a fact about Mohamed.

Dependency note: this is the one module that is not standard-library only. It
uses `python3-psycopg2` from Debian's own archive (not pip), because the
alternative was hand-rolling the Postgres wire protocol including SCRAM. Every
Postgres call lives in this file, so swapping it out means touching one module.
Qdrant and Valkey are spoken to with the standard library.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

# LXC 803 runs on Etc/UTC, so "domani alle 10:30" parsed against the machine's
# own clock landed two hours late for the person who said it. The house is in
# Italy: the timezone is stated here instead of inherited from wherever the code
# happens to run.
HOUSE_TZ = ZoneInfo(os.environ.get("HERMES_TZ", "Europe/Rome"))

SECRETS_DIR = Path(os.environ.get("HERMES_SECRETS_DIR", "/root/sovereign-secrets/hermes"))
QDRANT_URL = os.environ.get("HERMES_QDRANT_URL", "http://127.0.0.1:6333")
VALKEY_HOST = os.environ.get("HERMES_VALKEY_HOST", "127.0.0.1")
VALKEY_PORT = int(os.environ.get("HERMES_VALKEY_PORT", "6379"))
COLLECTION = "hermes_knowledge"
VECTOR_SIZE = 768               # embeddinggemma
EMBED_MODEL = os.environ.get("HERMES_EMBED_MODEL", "embeddinggemma")
# The PC's GPU first, and it is not a small preference: measured on this estate,
# the same model on the same input takes 97 ms on the RTX 5080 and 18 s on
# the server's CPU - even with the model already loaded. The server stays in the
# list because embeddings must not stop working when the PC is off, but it is
# the slow lane, and the Valkey cache exists mostly to spare it.
EMBED_ENDPOINTS = [
    os.environ.get("HERMES_EMBED_URL", "http://192.0.2.60:11434"),
    "http://127.0.0.1:11434",
]
# Keep the embedding model resident: a cold load costs ~20 s on either engine,
# and the default 5 minutes means almost every search pays it.
EMBED_KEEP_ALIVE = os.environ.get("HERMES_EMBED_KEEP_ALIVE", "24h")
EMBED_CACHE_TTL = 60 * 60 * 24 * 30
MAX_TEXT = 4000
# Un documento lungo va spezzato, non troncato: prima di questo la coda di una
# nota oltre MAX_TEXT era irraggiungibile dalla ricerca. La sovrapposizione
# serve perché una frase tagliata a metà fra due pezzi resti cercabile in
# almeno uno dei due. Idea presa dal TextChunker di un altro progetto.
CHUNK_SIZE = int(os.environ.get("HERMES_CHUNK_SIZE", "1000"))
CHUNK_OVERLAP = int(os.environ.get("HERMES_CHUNK_OVERLAP", "200"))
# Un solo documento non deve poter occupare l'indice da solo.
MAX_CHUNKS_PER_DOC = 40


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping pieces, cutting on a separator when possible.

    Cutting mid-sentence costs retrieval quality, so the split point is pulled
    back to the last paragraph break, newline, full stop or space in the second
    half of the window - and only falls back to a hard cut when there is none.
    """
    text = (text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    pieces: list[str] = []
    start = 0
    while start < len(text) and len(pieces) < MAX_CHUNKS_PER_DOC:
        end = start + size
        if end >= len(text):
            piece = text[start:].strip()
            if piece:
                pieces.append(piece)
            break
        cut = -1
        for separator in ("\n\n", "\n", ". ", " "):
            found = text.rfind(separator, start + size // 2, end)
            if found > cut:
                cut = found + len(separator)
        if cut <= start:
            cut = end
        piece = text[start:cut].strip()
        if piece:
            pieces.append(piece)
        # Step forward by at least one character, or a long line without any
        # separator would loop forever.
        start = max(cut - overlap, start + 1)
    return pieces

KINDS = ("fatto", "persona", "preferenza", "progetto", "luogo", "abitudine", "scadenza")
SOURCES = ("detto", "dedotto")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def house_time(moment: datetime | None) -> str:
    """Render a stored instant in the timezone the household actually lives in.

    Postgres hands timestamps back in UTC. Printing those to the model - and so
    to the person - would announce a 10:30 appointment as 08:30.
    """
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(HOUSE_TZ).isoformat(timespec="minutes")


def _read_secret(name: str) -> str:
    try:
        return (SECRETS_DIR / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# --------------------------------------------------------------- valkey (RESP)

class Valkey:
    """The few commands the cache needs, spoken directly over RESP.

    A real client would be nicer, but this is GET/SETEX/PING against loopback -
    forty lines of protocol beat another dependency.
    """

    def __init__(self, host: str, port: int, password: str) -> None:
        self.host, self.port, self.password = host, port, password
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None

    def _connect(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=3)
        sock.settimeout(3)
        self._sock = sock
        if self.password:
            self._command("AUTH", self.password)
        return sock

    def _send(self, sock: socket.socket, args: Iterable[str]) -> None:
        parts = [f"*{len(list(args := list(args)))}\r\n".encode()]
        for arg in args:
            raw = arg.encode()
            parts.append(b"$%d\r\n%s\r\n" % (len(raw), raw))
        sock.sendall(b"".join(parts))

    def _read_reply(self, fh: Any) -> Any:
        line = fh.readline()
        if not line:
            raise ConnectionError("valkey closed the connection")
        kind, body = line[:1], line[1:].strip()
        if kind == b"+":
            return body.decode()
        if kind == b"-":
            raise RuntimeError(body.decode())
        if kind == b":":
            return int(body)
        if kind == b"$":
            length = int(body)
            if length == -1:
                return None
            data = fh.read(length + 2)[:-2]
            return data.decode("utf-8", "replace")
        if kind == b"*":
            return [self._read_reply(fh) for _ in range(int(body))]
        raise RuntimeError(f"unexpected reply {line!r}")

    def _command(self, *args: str) -> Any:
        sock = self._sock or self._connect()
        try:
            self._send(sock, args)
            with sock.makefile("rb") as fh:
                return self._read_reply(fh)
        except (OSError, ConnectionError):
            # One reconnect, then give up: the cache is optional by design.
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
            return None

    def get(self, key: str) -> str | None:
        with self._lock:
            try:
                return self._command("GET", key)
            except RuntimeError:
                return None

    def setex(self, key: str, seconds: int, value: str) -> None:
        with self._lock:
            try:
                self._command("SETEX", key, str(seconds), value)
            except RuntimeError:
                pass

    def alive(self) -> bool:
        with self._lock:
            try:
                return self._command("PING") == "PONG"
            except RuntimeError:
                return False


# ------------------------------------------------------------------ the store

class MemoryStore:
    """Everything Hermes remembers. Degrades instead of failing.

    If Qdrant is down, the facts are still readable from Postgres and search
    falls back to SQL. If Postgres is down, memory is unavailable and the tools
    say so - they do not pretend to have remembered something.
    """

    def __init__(self) -> None:
        self.dsn = _read_secret("memory-postgres-dsn")
        self.qdrant_key = _read_secret("memory-qdrant-key")
        self.valkey = Valkey(VALKEY_HOST, VALKEY_PORT, _read_secret("memory-valkey-password"))
        self._psycopg = None
        self._pg_lock = threading.Lock()
        self._collection_ready = False

    # -- plumbing ----------------------------------------------------------

    @property
    def configured(self) -> bool:
        return bool(self.dsn)

    def _driver(self):
        if self._psycopg is None:
            import psycopg2  # noqa: PLC0415 - optional at import time on purpose
            import psycopg2.extras  # noqa: PLC0415
            self._psycopg = psycopg2
        return self._psycopg

    def _query(self, sql: str, params: tuple = (), *, fetch: str = "all") -> Any:
        """One short-lived connection per call.

        Hermes serves a handful of requests a minute; a pool would be more
        machinery than the traffic justifies, and a connection that dies between
        requests cannot poison anything.
        """
        if not self.configured:
            raise RuntimeError("memoria non configurata: manca memory-postgres-dsn")
        driver = self._driver()
        with self._pg_lock:
            conn = driver.connect(self.dsn, connect_timeout=5)
            try:
                conn.autocommit = False
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    result: Any = None
                    if fetch == "all" and cur.description:
                        cols = [d[0] for d in cur.description]
                        result = [dict(zip(cols, row)) for row in cur.fetchall()]
                    elif fetch == "one" and cur.description:
                        row = cur.fetchone()
                        result = dict(zip([d[0] for d in cur.description], row)) if row else None
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _qdrant(self, method: str, path: str, payload: Any = None,
                timeout: int = 15) -> tuple[bool, Any]:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(QDRANT_URL + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              "api-key": self.qdrant_key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            return True, (json.loads(body) if body.strip() else None)
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.read()[:200].decode('utf-8', 'replace')}"
        except Exception as exc:  # noqa: BLE001 - the caller degrades
            return False, str(exc)

    def ensure_collection(self) -> bool:
        if self._collection_ready:
            return True
        ok, _ = self._qdrant("GET", f"/collections/{COLLECTION}")
        if not ok:
            ok, err = self._qdrant("PUT", f"/collections/{COLLECTION}", {
                "vectors": {"size": VECTOR_SIZE, "distance": "Cosine"},
                # Small collection: on-disk indexing would cost more than it saves.
                "optimizers_config": {"default_segment_number": 2},
            })
            if not ok:
                return False
            # Filtering by owner happens on every search, so it gets an index.
            for field in ("owner", "origin"):
                self._qdrant("PUT", f"/collections/{COLLECTION}/index",
                             {"field_name": field, "field_schema": "keyword"})
        self._collection_ready = True
        return True

    # -- embeddings --------------------------------------------------------

    def embed(self, text: str) -> list[float] | None:
        """Vector for one piece of text, cached.

        Returns None when no engine answers - callers must treat that as "no
        semantic search available", never as "no results".
        """
        text = text.strip()[:MAX_TEXT]
        if not text:
            return None
        key = "emb:" + hashlib.sha256(f"{EMBED_MODEL}|{text}".encode()).hexdigest()
        cached = self.valkey.get(key)
        if cached:
            try:
                return json.loads(cached)
            except json.JSONDecodeError:
                pass
        for base in EMBED_ENDPOINTS:
            payload = {"model": EMBED_MODEL, "input": text,
                       "keep_alive": EMBED_KEEP_ALIVE}
            req = urllib.request.Request(base.rstrip("/") + "/api/embed",
                                         data=json.dumps(payload).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                vector = (data.get("embeddings") or [None])[0]
                if isinstance(vector, list) and len(vector) == VECTOR_SIZE:
                    self.valkey.setex(key, EMBED_CACHE_TTL, json.dumps(vector))
                    return vector
            except Exception:  # noqa: BLE001,PERF203 - try the next engine
                continue
        return None

    def _upsert_vector(self, point_id: str, vector: list[float], payload: dict) -> bool:
        if not self.ensure_collection():
            return False
        ok, _ = self._qdrant("PUT", f"/collections/{COLLECTION}/points?wait=true",
                             {"points": [{"id": point_id, "vector": vector, "payload": payload}]})
        return ok

    def _delete_vector(self, point_id: str) -> None:
        self._qdrant("POST", f"/collections/{COLLECTION}/points/delete?wait=true",
                     {"points": [point_id]})

    @staticmethod
    def _point_id(origin: str, ref: str) -> str:
        # Deterministic, so re-indexing the same note updates it instead of
        # adding a duplicate.
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"hermes://{origin}/{ref}"))

    # -- facts -------------------------------------------------------------

    def remember(self, owner: str, content: str, *, subject: str = "io",
                 kind: str = "fatto", source: str = "detto",
                 confidence: float = 1.0) -> dict[str, Any]:
        content = (content or "").strip()[:MAX_TEXT]
        if not content:
            return {"ok": False, "error": "non c'è niente da ricordare"}
        kind = kind if kind in KINDS else "fatto"
        source = source if source in SOURCES else "detto"
        confidence = min(1.0, max(0.01, float(confidence)))
        subject = (subject or "io").strip()[:120]

        row = self._query(
            """INSERT INTO facts (owner, subject, kind, content, source, confidence)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (owner, subject, kind, content) DO UPDATE
                   SET source = EXCLUDED.source, confidence = EXCLUDED.confidence
               RETURNING id, created_at, updated_at,
                         (created_at <> updated_at) AS was_already_there""",
            (owner, subject, kind, content, source, confidence), fetch="one")

        indexed = False
        vector = self.embed(f"{subject}: {content}")
        if vector:
            point = self._point_id("fatto", str(row["id"]))
            indexed = self._upsert_vector(point, vector, {
                "owner": owner, "origin": "fatto", "ref": str(row["id"]),
                "subject": subject, "kind": kind, "text": content,
                "source": source, "created_at": house_time(row["created_at"]),
            })
            if indexed:
                self._query(
                    """INSERT INTO vector_index
                           (point_id, collection, origin, origin_ref, fingerprint, owner)
                       VALUES (%s, %s, 'fatto', %s, %s, %s)
                       ON CONFLICT (point_id) DO UPDATE
                           SET fingerprint = EXCLUDED.fingerprint, indexed_at = now()""",
                    (point, COLLECTION, str(row["id"]),
                     hashlib.sha256(content.encode()).hexdigest(), owner), fetch="none")

        self._log(owner, "ricorda", ref_id=row["id"], subject=subject,
                  detail=f"kind={kind} source={source} indexed={indexed}")
        return {"ok": True, "id": row["id"], "già_presente": row["was_already_there"],
                "ricerca_per_significato": indexed}

    def recall(self, owner: str, query: str, *, limit: int = 8,
               include_vault: bool = True,
               origins: Iterable[str] | None = None) -> dict[str, Any]:
        """Semantic search first, SQL as the honest fallback."""
        query = (query or "").strip()
        if not query:
            return {"ok": False, "error": "serve qualcosa da cercare"}
        limit = min(25, max(1, int(limit)))

        vector = self.embed(query)
        if vector and self.ensure_collection():
            # `runbook` sono i documenti del repository: la procedura scritta.
            # Servono a tutti, non solo al proprietario - un utente di casa può
            # chiedere «come si fa» senza avere accesso agli appunti privati.
            origins = list(origins) if origins else (
                ["fatto", "vault", "runbook"] if include_vault else ["fatto", "runbook"])
            ok, data = self._qdrant("POST", f"/collections/{COLLECTION}/points/query", {
                "query": vector,
                "limit": limit,
                "with_payload": True,
                "filter": {"must": [
                    {"key": "owner", "match": {"value": owner}},
                    {"key": "origin", "match": {"any": origins}},
                ]},
            })
            if ok and isinstance(data, dict):
                points = (data.get("result") or {}).get("points") or []
                hits = [{
                    "testo": p["payload"].get("text", ""),
                    "soggetto": p["payload"].get("subject"),
                    "origine": p["payload"].get("origin"),
                    "riferimento": p["payload"].get("ref"),
                    "quando": p["payload"].get("created_at"),
                    "somiglianza": round(float(p.get("score", 0)), 3),
                } for p in points]
                return {"ok": True, "modo": "significato", "risultati": hits}

        rows = self._query(
            """SELECT id, subject, kind, content, source, created_at
                 FROM facts
                WHERE owner = %s AND content ILIKE %s
             ORDER BY created_at DESC
                LIMIT %s""",
            (owner, f"%{query}%", limit))
        return {"ok": True,
                "modo": "parole (la ricerca per significato non è disponibile)",
                "risultati": [{
                    "testo": r["content"], "soggetto": r["subject"],
                    "origine": "fatto", "riferimento": str(r["id"]),
                    "quando": house_time(r["created_at"]),
                } for r in rows]}

    def forget(self, owner: str, ref: str) -> dict[str, Any]:
        """Delete for real. The log keeps that it happened, not what it said."""
        ref = str(ref).strip()
        if ref.isdigit():
            row = self._query("DELETE FROM facts WHERE owner = %s AND id = %s "
                              "RETURNING id, subject", (owner, int(ref)), fetch="one")
        else:
            row = self._query("DELETE FROM facts WHERE owner = %s AND content ILIKE %s "
                              "RETURNING id, subject", (owner, f"%{ref}%"), fetch="one")
        if not row:
            return {"ok": False, "error": "non ho trovato niente da dimenticare"}
        point = self._point_id("fatto", str(row["id"]))
        self._delete_vector(point)
        self._query("DELETE FROM vector_index WHERE point_id = %s", (point,), fetch="none")
        self._log(owner, "dimentica", ref_id=row["id"], subject=row["subject"],
                  detail="contenuto non registrato di proposito")
        return {"ok": True, "dimenticato_id": row["id"], "soggetto": row["subject"]}

    def facts_recent(self, owner: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._query(
            """SELECT id, subject, kind, content, source, confidence, created_at
                 FROM facts WHERE owner = %s
             ORDER BY created_at DESC LIMIT %s""", (owner, min(100, max(1, limit))))
        return [{"id": r["id"], "soggetto": r["subject"], "tipo": r["kind"],
                 "testo": r["content"], "origine": r["source"],
                 "quando": house_time(r["created_at"])} for r in rows]

    # -- agenda ------------------------------------------------------------

    def agenda_add(self, owner: str, what: str, when_at: str, *, place: str = "",
                   notes: str = "", all_day: bool = False,
                   source: str = "detto") -> dict[str, Any]:
        what = (what or "").strip()[:500]
        if not what:
            return {"ok": False, "error": "serve dire cosa"}
        moment = parse_when(when_at)
        if moment is None:
            return {"ok": False, "error": f"non capisco la data «{when_at}». "
                                          "Usa 2026-08-14 18:30, oppure domani, dopodomani, lunedì"}
        row = self._query(
            """INSERT INTO agenda (owner, what, when_at, all_day, place, notes, source)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (owner, what, when_at) DO UPDATE
                   SET place = EXCLUDED.place, notes = EXCLUDED.notes
               RETURNING id, when_at""",
            (owner, what, moment, all_day, place[:200] or None, notes[:1000] or None,
             source if source in SOURCES else "detto"), fetch="one")
        self._log(owner, "agenda_aggiungi", ref_id=row["id"], subject=what[:120],
                  detail=house_time(row["when_at"]))
        return {"ok": True, "id": row["id"], "quando": house_time(row["when_at"])}

    def agenda_read(self, owner: str, *, days: int = 14,
                    include_done: bool = False) -> dict[str, Any]:
        days = min(365, max(1, int(days)))
        rows = self._query(
            """SELECT id, what, when_at, all_day, place, notes, done
                 FROM agenda
                WHERE owner = %s
                  AND when_at >= now() - interval '1 day'
                  AND when_at <= now() + (%s || ' days')::interval
                  AND (%s OR NOT done)
             ORDER BY when_at""", (owner, str(days), include_done))
        return {"ok": True, "finestra_giorni": days, "impegni": [{
            "id": r["id"], "cosa": r["what"],
            "quando": house_time(r["when_at"]),
            "tutto_il_giorno": r["all_day"],
            "dove": r["place"], "note": r["notes"], "fatto": r["done"],
        } for r in rows]}

    def agenda_done(self, owner: str, ref: int) -> dict[str, Any]:
        row = self._query("UPDATE agenda SET done = true WHERE owner = %s AND id = %s "
                          "RETURNING id, what", (owner, int(ref)), fetch="one")
        if not row:
            return {"ok": False, "error": "impegno non trovato"}
        self._log(owner, "agenda_fatto", ref_id=row["id"], subject=row["what"][:120])
        return {"ok": True, "id": row["id"], "cosa": row["what"]}

    # -- procedures --------------------------------------------------------

    def procedure_save(self, owner: str, name: str, steps: Iterable[str], *,
                       purpose: str = "", tags: Iterable[str] = (),
                       source: str = "detto") -> dict[str, Any]:
        """Store a how-to as an ordered list of steps.

        In Postgres, not among the vectors, and on purpose: a procedure gets
        followed step by step, so it has to come back *exactly*, not
        approximately. A near-miss answer is fine for "what did I say about
        work"; it is not fine for "how do I restore the photos".
        """
        name = (name or "").strip()[:200]
        if not name:
            return {"ok": False, "error": "serve un nome per la procedura"}
        clean = [str(s).strip() for s in steps if str(s).strip()][:60]
        if not clean:
            return {"ok": False, "error": "serve almeno un passo"}
        row = self._query(
            """INSERT INTO procedures (owner, name, purpose, steps, tags, source)
               VALUES (%s, %s, %s, %s::jsonb, %s, %s)
               ON CONFLICT (owner, name) DO UPDATE
                   SET purpose = EXCLUDED.purpose, steps = EXCLUDED.steps,
                       tags = EXCLUDED.tags, source = EXCLUDED.source
               RETURNING id, (created_at <> updated_at) AS aggiornata""",
            (owner, name, purpose.strip()[:1000], json.dumps(clean, ensure_ascii=False),
             [str(t).strip()[:40] for t in tags if str(t).strip()][:12],
             source if source in SOURCES else "detto"), fetch="one")
        # Il testo resta in Postgres, che è la verità; nell'indice vettoriale va
        # solo un puntatore cercabile. Serve perché la ricerca testuale di
        # Postgres cerca parole: «foto perse» non trovava «Ripristinare le foto
        # di Immich», e chi ha un problema lo descrive con le sue parole, non
        # con il titolo che aveva scelto mesi prima.
        indexed = self.index_texts(owner, [(
            str(row["id"]), name,
            f"{purpose}\n" + "\n".join(clean))], origin="procedura", force=True)
        self._log(owner, "procedura_salva", ref_id=row["id"], subject=name,
                  detail=f"passi={len(clean)} indicizzata={indexed.get('pezzi', 0)}")
        return {"ok": True, "id": row["id"], "nome": name, "passi": len(clean),
                "aggiornata": row["aggiornata"],
                "ricerca_per_significato": bool(indexed.get("pezzi"))}

    def procedure_find(self, owner: str, query: str = "", limit: int = 5) -> dict[str, Any]:
        """Exact name first, then Postgres' own Italian text search."""
        limit = min(20, max(1, int(limit)))
        query = (query or "").strip()
        if not query:
            rows = self._query(
                """SELECT id, name, purpose, steps, tags, times_used, updated_at
                     FROM procedures WHERE owner = %s
                 ORDER BY times_used DESC, updated_at DESC LIMIT %s""", (owner, limit))
        else:
            rows = self._query(
                """SELECT id, name, purpose, steps, tags, times_used, updated_at,
                          ts_rank(search, websearch_to_tsquery('italian', %s)) AS rank
                     FROM procedures
                    WHERE owner = %s
                      AND (name ILIKE %s
                           OR search @@ websearch_to_tsquery('italian', %s))
                 ORDER BY (name ILIKE %s) DESC, rank DESC NULLS LAST, times_used DESC
                    LIMIT %s""",
                (query, owner, f"%{query}%", query, f"%{query}%", limit))
            if not rows:
                # Le parole non hanno funzionato: si prova il significato, e poi
                # si ricaricano le righe VERE da Postgres. I passi che tornano
                # sono sempre quelli del database, mai quelli dell'indice: una
                # procedura approssimata sarebbe peggio di nessuna procedura.
                found = self.recall(owner, query, limit=limit, origins=["procedura"])
                ids = []
                for hit in found.get("risultati") or []:
                    ref = str(hit.get("riferimento", ""))
                    if ref.isdigit() and int(ref) not in ids:
                        ids.append(int(ref))
                if ids:
                    rows = self._query(
                        """SELECT id, name, purpose, steps, tags, times_used, updated_at
                             FROM procedures WHERE owner = %s AND id = ANY(%s)""",
                        (owner, ids))
                    order = {pid: n for n, pid in enumerate(ids)}
                    rows.sort(key=lambda r: order.get(r["id"], 99))
        return {"ok": True, "procedure": [{
            "id": r["id"], "nome": r["name"], "scopo": r["purpose"],
            "passi": r["steps"], "etichette": list(r["tags"] or []),
            "usata_volte": r["times_used"],
            "aggiornata": house_time(r["updated_at"]),
        } for r in rows]}

    def procedure_used(self, owner: str, ref: str) -> dict[str, Any]:
        """Count a run. Knowing which procedures are never used is worth having."""
        where = "id = %s" if str(ref).isdigit() else "name ILIKE %s"
        value: Any = int(ref) if str(ref).isdigit() else f"%{ref}%"
        row = self._query(
            f"""UPDATE procedures SET times_used = times_used + 1, last_used_at = now()
                 WHERE owner = %s AND {where} RETURNING id, name, times_used""",
            (owner, value), fetch="one")
        if not row:
            return {"ok": False, "error": "procedura non trovata"}
        return {"ok": True, "id": row["id"], "nome": row["name"],
                "usata_volte": row["times_used"]}

    def procedure_forget(self, owner: str, ref: str | int) -> dict[str, Any]:
        """Delete a procedure for real — the verb this store was missing.

        Added on 2026-08-02 for `/memoria`, which lets the owner review and
        remove what Momo learned by itself (docs/04_apps/momo-memoria-automatica.md).
        It belongs HERE and not in Momo's plugin: this class is the one memory
        of this house, and writing a second DELETE beside it would be exactly
        the divergence that «non reimplementarla» exists to prevent.

        Mirrors `forget()` deliberately, including its promise: the row goes,
        every vector chunk goes, and the log keeps that it happened and which
        procedure it was — never the steps. A procedure you can undelete is
        not forgotten.

        Unlike a fact, a procedure has SEVERAL points in Qdrant (index_texts
        splits it into overlapping chunks), so the point ids are read back
        from `vector_index` instead of being recomputed: recomputing them
        would silently leave the chunks of a long procedure behind, still
        answering searches for something that no longer exists.
        """
        where = "id = %s" if str(ref).isdigit() else "name ILIKE %s"
        value: Any = int(ref) if str(ref).isdigit() else f"%{ref}%"
        row = self._query(
            f"DELETE FROM procedures WHERE owner = %s AND {where} RETURNING id, name",
            (owner, value), fetch="one")
        if not row:
            return {"ok": False, "error": "procedura non trovata"}

        points = self._query(
            "SELECT point_id FROM vector_index WHERE owner = %s AND origin = 'procedura' "
            "AND origin_ref = %s", (owner, str(row["id"])))
        for point in points:
            self._delete_vector(point["point_id"])
        self._query("DELETE FROM vector_index WHERE owner = %s AND origin = 'procedura' "
                    "AND origin_ref = %s", (owner, str(row["id"])), fetch="none")

        self._log(owner, "procedura_dimentica", ref_id=row["id"], subject=row["name"],
                  detail=f"passi non registrati di proposito, pezzi={len(points)}")
        return {"ok": True, "dimenticata_id": row["id"], "nome": row["name"],
                "pezzi_indice": len(points)}

    # -- contacts (W4) -------------------------------------------------------

    def contact_add(self, owner: str, name: str, email: str, *, note: str = "") -> dict[str, Any]:
        name = (name or "").strip()[:120]
        email = (email or "").strip().lower()[:200]
        if not name or not email:
            return {"ok": False, "error": "servono nome ed email"}
        if not _EMAIL_RE.match(email):
            return {"ok": False, "error": f"«{email}» non sembra un indirizzo email valido"}
        row = self._query(
            """INSERT INTO contacts (owner, name, email, note)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (owner, email) DO UPDATE
                   SET name = EXCLUDED.name, note = EXCLUDED.note
               RETURNING id""",
            (owner, name, email, (note or "").strip()[:500] or None), fetch="one")
        self._log(owner, "rubrica_aggiungi", ref_id=row["id"], subject=name)
        return {"ok": True, "id": row["id"], "nome": name, "email": email}

    def contact_find(self, owner: str, query: str) -> dict[str, Any] | None:
        """Exact email match first, then a name search. Only `allowed` contacts
        come back: the column exists so a contact can be switched off without
        losing how many times he was written to."""
        query = (query or "").strip()
        if not query:
            return None
        row = self._query(
            """SELECT id, name, email, note, times_used FROM contacts
                WHERE owner = %s AND allowed AND email = %s""",
            (owner, query.lower()), fetch="one")
        if not row:
            row = self._query(
                """SELECT id, name, email, note, times_used FROM contacts
                    WHERE owner = %s AND allowed AND name ILIKE %s
                 ORDER BY times_used DESC, last_used_at DESC NULLS LAST LIMIT 1""",
                (owner, f"%{query}%"), fetch="one")
        if not row:
            return None
        return {"id": row["id"], "name": row["name"], "email": row["email"],
                "note": row["note"], "times_used": row["times_used"]}

    def contact_used(self, owner: str, contact_id: int) -> None:
        self._query(
            """UPDATE contacts SET times_used = times_used + 1, last_used_at = now()
                WHERE owner = %s AND id = %s""",
            (owner, contact_id), fetch="none")

    def contact_list(self, owner: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._query(
            """SELECT id, name, email, note, allowed, times_used, created_at
                 FROM contacts WHERE owner = %s
             ORDER BY name LIMIT %s""", (owner, min(200, max(1, limit))))
        return [{"id": r["id"], "nome": r["name"], "email": r["email"],
                 "nota": r["note"], "attivo": r["allowed"], "usato_volte": r["times_used"],
                 "creato": house_time(r["created_at"])} for r in rows]

    # -- master mode audit log (W5) ------------------------------------------

    def master_log(self, owner: str, action: str, params: dict[str, Any],
                   comando: str, esito: str, dettaglio: str) -> None:
        """Append-only by design: no method here ever updates or deletes a
        row. See memory-schema.sql for why the Postgres-level REVOKE is
        defense in depth, not the primary guarantee -- `hermes` is the
        instance's own initdb superuser and superusers bypass REVOKE, so the
        guarantee that actually holds today is architectural: this table has
        no UPDATE/DELETE code path at all, not even one guarded by a flag.
        """
        self._query(
            """INSERT INTO master_log (owner, action, parametri, comando, esito, dettaglio)
               VALUES (%s, %s, %s::jsonb, %s, %s, %s)""",
            (owner, action, json.dumps(params, ensure_ascii=False), comando, esito, dettaglio),
            fetch="none")

    def master_log_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._query(
            """SELECT id, at, owner, action, parametri, comando, esito, dettaglio
                 FROM master_log ORDER BY at DESC LIMIT %s""", (min(200, max(1, limit)),))
        return [{"id": r["id"], "quando": house_time(r["at"]), "chi": r["owner"],
                 "azione": r["action"], "parametri": r["parametri"], "comando": r["comando"],
                 "esito": r["esito"], "dettaglio": r["dettaglio"]} for r in rows]

    # -- vault indexing ----------------------------------------------------

    def index_texts(self, owner: str, items: Iterable[tuple[str, str, str]], *,
                    origin: str = "vault", force: bool = False) -> dict[str, Any]:
        """Index (ref, title, text) triples, split into overlapping chunks.

        Only what changed is re-embedded: the fingerprint of each document is
        kept in Postgres, so a nightly re-index costs almost nothing. A document
        whose text changed has all its old chunks removed first, otherwise the
        leftovers of a shortened note would keep answering searches.
        """
        if not self.ensure_collection():
            return {"ok": False, "error": "Qdrant non risponde"}
        known: dict[str, set[str]] = {}
        fingerprints: dict[str, str] = {}
        for row in self._query(
                "SELECT point_id, origin_ref, fingerprint FROM vector_index "
                "WHERE origin = %s AND owner = %s", (origin, owner)):
            known.setdefault(row["origin_ref"], set()).add(row["point_id"])
            fingerprints[row["origin_ref"]] = row["fingerprint"]

        documents = chunks = skipped = failed = 0
        for ref, title, text in items:
            text = (text or "").strip()
            if not text:
                continue
            fingerprint = hashlib.sha256(text.encode()).hexdigest()
            # `force` esiste perché il fingerprint copre il testo, non il MODO in
            # cui è stato indicizzato: quando è cambiato lo spezzettamento, i
            # documenti erano identici e sarebbero stati saltati tutti, lasciando
            # nell'indice i vecchi punti troncati.
            if not force and fingerprints.get(ref) == fingerprint:
                skipped += 1
                continue
            pieces = chunk_text(f"{title}\n\n{text}")
            if not pieces:
                continue
            # Out with the old chunks of this document, before the new ones go in.
            for stale in known.get(ref, set()):
                self._delete_vector(stale)
            self._query("DELETE FROM vector_index WHERE origin = %s AND origin_ref = %s "
                        "AND owner = %s", (origin, ref, owner), fetch="none")

            written = 0
            for index, piece in enumerate(pieces):
                vector = self.embed(piece)
                if not vector:
                    failed += 1
                    continue
                point = self._point_id(origin, f"{ref}#{index}")
                if self._upsert_vector(point, vector, {
                        "owner": owner, "origin": origin, "ref": ref,
                        "subject": title, "text": piece,
                        "chunk": index, "chunks": len(pieces),
                        "created_at": house_time(datetime.now(timezone.utc))}):
                    self._query(
                        """INSERT INTO vector_index
                               (point_id, collection, origin, origin_ref, fingerprint, owner)
                           VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (point_id) DO UPDATE
                               SET fingerprint = EXCLUDED.fingerprint, indexed_at = now()""",
                        (point, COLLECTION, origin, ref, fingerprint, owner), fetch="none")
                    written += 1
                else:
                    failed += 1
            if written:
                documents += 1
                chunks += written
        self._log(owner, f"indicizza_{origin}",
                  detail=f"documenti={documents} pezzi={chunks} invariati={skipped} falliti={failed}")
        return {"ok": True, "documenti": documents, "pezzi": chunks,
                "invariati": skipped, "falliti": failed}

    # -- housekeeping ------------------------------------------------------

    def _log(self, owner: str, action: str, *, ref_id: int | None = None,
             subject: str | None = None, detail: str | None = None) -> None:
        try:
            self._query("INSERT INTO memory_log (owner, action, ref_id, subject, detail) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (owner, action, ref_id, subject, detail), fetch="none")
        except Exception:  # noqa: BLE001 - never fail a write because the log failed
            pass

    def status(self) -> dict[str, Any]:
        """Honest health, for the settings page and for `estate_status`."""
        out: dict[str, Any] = {"configurata": self.configured}
        try:
            counts = self._query(
                """SELECT (SELECT count(*) FROM facts)  AS fatti,
                          (SELECT count(*) FROM agenda WHERE NOT done) AS impegni,
                          (SELECT count(*) FROM procedures) AS procedure,
                          (SELECT count(*) FROM vector_index) AS vettori""", fetch="one")
            out["postgres"] = True
            out.update({k: int(v) for k, v in (counts or {}).items()})
        except Exception as exc:  # noqa: BLE001
            out["postgres"] = False
            out["postgres_errore"] = str(exc)[:200]
        # Reachability, not just "does the collection exist yet": a fresh install
        # has no collection, and reporting that as "Qdrant down" would send
        # someone chasing a problem that is not there.
        reachable, _ = self._qdrant("GET", "/collections", timeout=6)
        out["qdrant"] = bool(reachable)
        ok, data = self._qdrant("GET", f"/collections/{COLLECTION}", timeout=6)
        out["qdrant_collezione"] = bool(ok)
        if ok and isinstance(data, dict):
            out["qdrant_punti"] = (data.get("result") or {}).get("points_count")
        out["valkey"] = self.valkey.alive()
        started = time.monotonic()
        out["embedding"] = self.embed("prova") is not None
        out["embedding_ms"] = int((time.monotonic() - started) * 1000)
        return out


# ------------------------------------------------------------ date parsing

_WEEKDAYS = {"lunedì": 0, "lunedi": 0, "martedì": 1, "martedi": 1, "mercoledì": 2,
             "mercoledi": 2, "giovedì": 3, "giovedi": 3, "venerdì": 4, "venerdi": 4,
             "sabato": 5, "domenica": 6}


def parse_when(text: str) -> datetime | None:
    """Accept both a real timestamp and the way a person actually talks.

    A model asked for a date will hand back "domani alle 18" as often as an ISO
    string, and refusing that would make the tool useless in conversation.
    """
    raw = (text or "").strip().lower()
    if not raw:
        return None
    local = datetime.now(HOUSE_TZ)

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            parsed = datetime.strptime(raw[:len("2026-08-14T18:30:00")].strip(), fmt)
            return parsed.replace(tzinfo=HOUSE_TZ)
        except ValueError:
            continue
    try:  # ISO with an offset already in it
        parsed = datetime.fromisoformat(raw)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=HOUSE_TZ)
    except ValueError:
        pass

    hour, minute = 9, 0
    import re
    clock = re.search(r"(?:alle\s*)?(\d{1,2})[:.](\d{2})", raw)
    if clock:
        hour, minute = int(clock.group(1)), int(clock.group(2))
    else:
        only_hour = re.search(r"alle\s+(\d{1,2})\b", raw)
        if only_hour:
            hour = int(only_hour.group(1))
    if hour > 23 or minute > 59:
        return None

    base = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if "dopodomani" in raw:
        return base + timedelta(days=2)
    if "domani" in raw:
        return base + timedelta(days=1)
    if "oggi" in raw or "stasera" in raw:
        return base
    for name, index in _WEEKDAYS.items():
        if name in raw:
            ahead = (index - base.weekday()) % 7 or 7
            return base + timedelta(days=ahead)
    days = re.search(r"fra\s+(\d{1,3})\s+giorn", raw)
    if days:
        return base + timedelta(days=int(days.group(1)))
    return None
