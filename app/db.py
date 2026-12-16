"""Kleine SQLite-Datenbank für Anrufaufträge, Sperrliste und bereits verarbeitete Webhooks."""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER UNIQUE,
    client_id INTEGER NOT NULL,
    property_id INTEGER,
    broker_id INTEGER,
    phone TEXT,
    status TEXT NOT NULL,          -- pending | calling | done | skipped
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_call_id TEXT,
    call_started_at TEXT,
    outcome TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS jobs_client_prop ON jobs(client_id, property_id);

CREATE TABLE IF NOT EXISTS blocklist (phone TEXT PRIMARY KEY, client_id INTEGER, created_at TEXT);

CREATE TABLE IF NOT EXISTS processed (key TEXT PRIMARY KEY, created_at TEXT);

-- Kampagne: Kontakte mit Einwilligung, die Lea nacheinander anruft
CREATE TABLE IF NOT EXISTS kampagne (
    client_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,          -- offen | mail | eingeplant | uebersprungen | aussortiert
    job_id INTEGER,
    note TEXT,
    added_at TEXT NOT NULL,
    planned_at TEXT
);
CREATE INDEX IF NOT EXISTS kampagne_status ON kampagne(status, added_at);

-- Protokoll aller beendeten Anrufe (auch Testanrufe) für die Übersichtsseite
CREATE TABLE IF NOT EXISTS anrufe (
    call_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    job_id INTEGER,
    client_id INTEGER,
    name TEXT,
    phone TEXT,
    art TEXT,
    anlass TEXT,
    versuch INTEGER,
    ergebnis TEXT,
    data_json TEXT,
    summary TEXT,
    dauer_s INTEGER,
    recording_url TEXT,
    test INTEGER NOT NULL DEFAULT 0,
    mitschrift TEXT
);
CREATE INDEX IF NOT EXISTS anrufe_ts ON anrufe(ts);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso(dt: datetime) -> str:
    """Einheitlich UTC speichern, damit Textvergleiche in SQLite stimmen."""
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s)


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.conn.executescript(SCHEMA)
        try:  # Spalte für die Gesprächsart nachrüsten (ältere Datenbanken)
            self.conn.execute("ALTER TABLE jobs ADD COLUMN art TEXT")
        except sqlite3.OperationalError:
            pass
        # Kampagne: Bewertung und Mail-Vorlauf nachrüsten (ältere Datenbanken)
        for spalte in ("score INTEGER", "grund TEXT", "mail_at TEXT"):
            try:
                self.conn.execute(f"ALTER TABLE kampagne ADD COLUMN {spalte}")
            except sqlite3.OperationalError:
                pass
        try:  # Anrufübersicht: wörtliche Mitschrift des Gesprächs nachrüsten
            self.conn.execute("ALTER TABLE anrufe ADD COLUMN mitschrift TEXT")
        except sqlite3.OperationalError:
            pass

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    # --- state ---------------------------------------------------------------
    def get_state(self, key: str) -> str | None:
        r = self.q("SELECT value FROM state WHERE key=?", (key,))
        return r[0]["value"] if r else None

    def set_state(self, key: str, value: str) -> None:
        self.x("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # --- jobs ----------------------------------------------------------------
    def job_exists(self, activity_id: int) -> bool:
        return bool(self.q("SELECT 1 FROM jobs WHERE activity_id=?", (activity_id,)))

    def talked_before(self, client_id: int, property_id: int | None) -> bool:
        """Wurde mit diesem Kontakt zu diesem Objekt schon ein Gespräch geführt bzw. läuft ein Auftrag?"""
        rows = self.q(
            "SELECT status, outcome FROM jobs WHERE client_id=? AND IFNULL(property_id,0)=IFNULL(?,0)",
            (client_id, property_id),
        )
        for r in rows:
            if r["status"] in ("pending", "calling"):
                return True
            if r["outcome"] and r["outcome"] not in ("nicht_erreicht", "nummer_ungueltig", "technischer_fehler"):
                return True
        return False

    def add_job(self, *, activity_id, client_id, property_id, broker_id, phone, status, next_attempt_at=None, note=None,
                art=None) -> int:
        ts = now_iso()
        return self.x(
            """INSERT INTO jobs(activity_id,client_id,property_id,broker_id,phone,status,next_attempt_at,note,created_at,updated_at,art)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (activity_id, client_id, property_id, broker_id, phone, status, next_attempt_at, note, ts, ts, art),
        )

    def update_job(self, job_id: int, **fields) -> None:
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    def get_job(self, job_id: int):
        r = self.q("SELECT * FROM jobs WHERE id=?", (job_id,))
        return r[0] if r else None

    def job_by_call(self, call_id: str):
        r = self.q("SELECT * FROM jobs WHERE last_call_id=?", (call_id,))
        return r[0] if r else None

    def due_jobs(self, now: str, limit: int):
        return self.q(
            "SELECT * FROM jobs WHERE status='pending' AND next_attempt_at<=? ORDER BY next_attempt_at LIMIT ?",
            (now, limit),
        )

    def calling_jobs(self):
        return self.q("SELECT * FROM jobs WHERE status='calling'")

    def recent_jobs(self, limit: int = 50):
        return self.q("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))

    # --- Sperrliste ----------------------------------------------------------
    def is_blocked(self, phone: str | None) -> bool:
        return bool(phone) and bool(self.q("SELECT 1 FROM blocklist WHERE phone=?", (phone,)))

    def block(self, phone: str, client_id: int | None) -> None:
        self.x("INSERT OR IGNORE INTO blocklist(phone,client_id,created_at) VALUES(?,?,?)", (phone, client_id, now_iso()))

    # --- Kampagne -------------------------------------------------------------
    def kampagne_add(self, client_ids: list[int]) -> int:
        neu = 0
        ts = now_iso()
        with self.lock:
            for cid in client_ids:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO kampagne(client_id,status,added_at) VALUES(?,?,?)", (int(cid), "offen", ts))
                neu += cur.rowcount
        return neu

    def kampagne_remove(self, client_ids: list[int], note: str) -> int:
        n = 0
        with self.lock:
            for cid in client_ids:
                cur = self.conn.execute(
                    "UPDATE kampagne SET status='uebersprungen', note=? WHERE client_id=? AND status='offen'", (note, int(cid)))
                n += cur.rowcount
        return n

    def kampagne_next(self, limit: int, min_score: int = 0):
        """Offene Kontakte, die besten zuerst. Unbewertete zählen wie 0 Punkte und kommen zuletzt."""
        return self.q(
            """SELECT * FROM kampagne WHERE status='offen' AND (? <= 0 OR IFNULL(score, -1) >= ?)
               ORDER BY IFNULL(score, -1) DESC, added_at, client_id LIMIT ?""", (min_score, min_score, limit))

    def kampagne_row(self, client_id: int):
        r = self.q("SELECT * FROM kampagne WHERE client_id=?", (client_id,))
        return r[0] if r else None

    def kampagne_unbewertet(self, limit: int):
        return self.q("SELECT * FROM kampagne WHERE status='offen' AND score IS NULL ORDER BY added_at, client_id LIMIT ?",
                      (limit,))

    def kampagne_unbewertet_anzahl(self) -> int:
        return self.q("SELECT COUNT(*) n FROM kampagne WHERE status='offen' AND score IS NULL")[0]["n"]

    def kampagne_set_score(self, client_id: int, score: int, grund: str, aussortiert: bool = False) -> None:
        if aussortiert:
            self.x("UPDATE kampagne SET score=?, grund=?, status='aussortiert', note=? WHERE client_id=? AND status='offen'",
                   (score, grund[:300], grund[:200], client_id))
        else:
            self.x("UPDATE kampagne SET score=?, grund=? WHERE client_id=?", (score, grund[:300], client_id))

    def kampagne_reset_scores(self) -> int:
        """Alle noch offenen Kontakte neu bewerten lassen (nach geänderten Regeln)."""
        with self.lock:
            cur = self.conn.execute("UPDATE kampagne SET score=NULL, grund=NULL WHERE status='offen'")
            n = cur.rowcount
            cur = self.conn.execute(
                "UPDATE kampagne SET status='offen', score=NULL, grund=NULL, note=NULL WHERE status='aussortiert'")
            return n + cur.rowcount

    def kampagne_mark_mail(self, client_id: int, at: str) -> None:
        self.x("UPDATE kampagne SET status='mail', mail_at=? WHERE client_id=?", (at, client_id))

    def kampagne_mails_since(self, since: str) -> int:
        return self.q("SELECT COUNT(*) n FROM kampagne WHERE mail_at>=?", (since,))[0]["n"]

    def kampagne_mail_wartend(self, limit: int):
        """Kontakte, die die Mail bekommen haben und noch nicht angerufen wurden – älteste Mail zuerst."""
        return self.q("SELECT * FROM kampagne WHERE status='mail' ORDER BY mail_at, IFNULL(score, -1) DESC, client_id LIMIT ?",
                      (limit,))

    def kampagne_verteilung(self) -> dict:
        """Wie viele offene, bewertete Kontakte in welchem Punktebereich liegen."""
        out = {}
        for r in self.q("""SELECT (score / 10) * 10 AS b, COUNT(*) n FROM kampagne
                           WHERE status='offen' AND score IS NOT NULL GROUP BY b ORDER BY b DESC"""):
            out[f"{r['b']}-{r['b'] + 9}"] = r["n"]
        return out

    def kampagne_gruende(self) -> dict:
        return {r["grund"]: r["n"] for r in self.q(
            "SELECT grund, COUNT(*) n FROM kampagne WHERE status='aussortiert' GROUP BY grund ORDER BY n DESC")}

    def kampagne_mark(self, client_id: int, status: str, job_id: int | None = None, note: str | None = None,
                      at: str | None = None) -> None:
        self.x("UPDATE kampagne SET status=?, job_id=?, note=?, planned_at=? WHERE client_id=?",
               (status, job_id, note, at or now_iso(), client_id))

    def kampagne_planned_since(self, since: str) -> int:
        return self.q("SELECT COUNT(*) n FROM kampagne WHERE status='eingeplant' AND planned_at>=?", (since,))[0]["n"]

    def kampagne_open_jobs(self) -> int:
        return self.q("""SELECT COUNT(*) n FROM jobs j JOIN kampagne k ON k.job_id=j.id
                         WHERE j.status IN ('pending','calling') AND j.attempts=0""")[0]["n"]

    def kampagne_stats(self) -> dict:
        out = {r["status"]: r["n"] for r in self.q("SELECT status, COUNT(*) n FROM kampagne GROUP BY status")}
        for r in self.q("""SELECT IFNULL(j.outcome, j.status) erg, COUNT(*) n FROM kampagne k JOIN jobs j ON j.id=k.job_id
                           WHERE k.status='eingeplant' GROUP BY erg"""):
            out[f"ergebnis_{r['erg']}"] = r["n"]
        out["unbewertet"] = self.kampagne_unbewertet_anzahl()
        return out

    # --- Anrufprotokoll ------------------------------------------------------
    def log_call(self, **f) -> None:
        cols = ",".join(f)
        self.x(f"INSERT OR REPLACE INTO anrufe({cols}) VALUES({','.join('?' * len(f))})", tuple(f.values()))

    def calls(self, limit: int = 500):
        return self.q("SELECT * FROM anrufe ORDER BY ts DESC LIMIT ?", (limit,))

    # --- Kosten (laut Retell) -------------------------------------------------
    def add_cost(self, month: str, cents: float) -> None:
        key = f"kosten_cent_{month}"
        with self.lock:
            cur = float(self.get_state(key) or 0)
            self.set_state(key, str(cur + cents))

    def cost(self, month: str) -> float:
        return float(self.get_state(f"kosten_cent_{month}") or 0)

    # --- Webhook-Deduplizierung ---------------------------------------------
    def mark_processed(self, key: str) -> bool:
        """True, wenn der Schlüssel neu war (also jetzt verarbeitet werden soll)."""
        with self.lock:
            try:
                self.conn.execute("INSERT INTO processed(key,created_at) VALUES(?,?)", (key, now_iso()))
                return True
            except sqlite3.IntegrityError:
                return False
