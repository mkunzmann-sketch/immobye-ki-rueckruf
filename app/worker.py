"""Der eigentliche Ablauf: Anfragen holen, anrufen, Ergebnis nach Propstack schreiben."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .clients import PropstackClient, RetellClient
from .config import Settings
from .db import DB, iso, now_iso, parse_iso
from .logic import (
    SCHWABING, CallWindow, _hm, anfragen_signale, anrede, anrede_dativ, build_plan, classify_call, einheit_rendite, einstieg_text,
    gespraechsart, kampagne_ausschluss, kampagne_score, kontakt_email, next_attempt_at, pick_phone,
)

log = logging.getLogger("rueckruf")

SCORE_VERSION = "2"        # bei geänderten Bewertungsregeln hochzählen – dann wird die Liste neu bewertet
STUCK_AFTER_MIN = 20       # danach wird bei Retell nachgefragt
GIVE_UP_AFTER_MIN = 90     # danach gilt der Anruf als technisch gescheitert


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _title(unit: dict) -> str:
    t = unit.get("title")
    if isinstance(t, dict):
        t = t.get("value")
    return (t or unit.get("short_address") or unit.get("name") or "").strip()


def _art(job) -> str | None:
    try:
        return job["art"]
    except (IndexError, KeyError):
        return None


def _mitschrift(call: dict) -> str:
    """Wörtliche Mitschrift von Retell, mit Lea/Kunde statt Agent/User. Leer, wenn keine vorliegt."""
    t = (call.get("transcript") or "").strip()
    if not t:
        return ""
    zeilen = []
    for z in t.splitlines():
        if z.startswith("Agent:"):
            z = "Lea:" + z[6:]
        elif z.startswith("User:"):
            z = "Kunde:" + z[5:]
        zeilen.append(z)
    return "\n".join(zeilen)[:20000]


def _group_ids(contact: dict) -> set[int]:
    ids = set(contact.get("group_ids") or [])
    for g in contact.get("groups") or []:
        if isinstance(g, dict) and g.get("id"):
            ids.add(g["id"])
    return ids


class Bot:
    def __init__(self, s: Settings, db: DB, propstack: PropstackClient, retell: RetellClient | None, clock=utcnow):
        self.s = s
        self.db = db
        self.ps = propstack
        self.retell = retell
        self.clock = clock
        self.window = CallWindow(s.timezone, s.weekday_start, s.weekday_end, s.saturday_start, s.saturday_end,
                                 s.call_pause_von, s.call_pause_bis)
        self._einheiten: dict[int, dict] = {}   # Zwischenspeicher für die Bewertung

    # ------------------------------------------------------------------
    # 1) Neue Anfragen abholen
    # ------------------------------------------------------------------
    def poll_inquiries(self) -> int:
        now = self.clock()
        last = parse_iso(self.db.get_state("last_poll"))
        if last is None:
            # Erster Start: alte Anfragen nicht nachträglich abtelefonieren
            self.db.set_state("last_poll", iso(now))
            log.info("Erster Start – Anfragen ab jetzt werden bearbeitet.")
            return 0
        if self.s.mode == "live" and not self.s.anfrage_rueckrufe:
            # Live läuft vorerst nur die Kampagne; Anfragen aus dieser Zeit werden später nicht nachgeholt
            self.db.set_state("last_poll", iso(now))
            return 0
        since = last - timedelta(minutes=10)  # Überlappung, Duplikate fängt die DB ab
        items = self.ps.inquiries_since(since)
        n = 0
        for it in items:
            if self._handle_inquiry(it, now):
                n += 1
        self.db.set_state("last_poll", iso(now))
        return n

    def _handle_inquiry(self, it: dict, now: datetime) -> bool:
        aid = it.get("id")
        if not aid or self.db.job_exists(aid):
            return False
        created = parse_iso(it.get("created_at")) or now
        if created < now - timedelta(hours=self.s.max_inquiry_age_hours):
            return False
        clients = it.get("client_ids") or []
        props = it.get("property_ids") or []
        if not clients:
            return False
        self.enqueue(activity_id=aid, client_id=clients[0], property_id=props[0] if props else None,
                     broker_id=it.get("broker_id"), created=created)
        return True

    def enqueue(self, *, activity_id, client_id, property_id, broker_id, created: datetime, force: bool = False,
                art: str | None = None) -> int:
        """Prüft, ob angerufen werden darf, und legt den Auftrag an."""
        def skip(reason: str, phone=None) -> int:
            log.info("Anfrage %s / Kontakt %s übersprungen: %s", activity_id, client_id, reason)
            return self.db.add_job(activity_id=activity_id, client_id=client_id, property_id=property_id,
                                   broker_id=broker_id, phone=phone, status="skipped", note=reason, art=art)

        if not force and self.db.talked_before(client_id, property_id):
            return skip("bereits angerufen bzw. Auftrag läuft")
        contact = self.ps.contact(client_id)
        if contact.get("archived"):
            return skip("Kontakt archiviert")
        if contact.get("gdpr_status") == 3:
            return skip("DSGVO-Einwilligung widerrufen")
        if self.s.group_nicht_anrufen in _group_ids(contact):
            return skip("Merkmal 'KI: nicht anrufen'")
        phone = pick_phone(contact)
        if not phone:
            if self.s.mode == "live":
                self._note_only(client_id, property_id, "KI-Rückruf: keine gültige Telefonnummer",
                                "Der KI-Assistent konnte nicht anrufen, weil keine gültige Telefonnummer hinterlegt ist.")
            return skip("keine gültige Telefonnummer")
        if self.db.is_blocked(phone):
            return skip("Nummer auf interner Sperrliste", phone)
        if self.s.mode == "test" and phone not in self.s.test_numbers:
            return skip("Testmodus: Nummer nicht in TEST_NUMBERS", phone)

        if force:
            when = self.clock()
        else:
            # Wartezeit zählt ab Eingang der Anfrage
            when = self.window.next_open(max(created + timedelta(minutes=self.s.inquiry_delay_min), self.clock()))
        return self.db.add_job(activity_id=activity_id, client_id=client_id, property_id=property_id,
                               broker_id=broker_id, phone=phone, status="pending", next_attempt_at=iso(when), art=art)

    # ------------------------------------------------------------------
    # 1b) Kampagne: Kontakte aus der Liste nach und nach einplanen
    # ------------------------------------------------------------------
    def kampagne_aktiv(self) -> bool:
        return self.db.get_state("kampagne_aktiv") == "1"

    def set_kampagne_aktiv(self, aktiv: bool) -> None:
        self.db.set_state("kampagne_aktiv", "1" if aktiv else "0")
        if aktiv:
            # Jeder Start gibt das Budget neu frei
            self.db.set_state("kampagne_budget_bis", str(self.kampagne_kosten_cent() + self.s.kampagne_budget_usd * 100))
            self.db.set_state("kampagne_pause_grund", "")

    def kampagne_kosten_cent(self) -> float:
        return float(self.db.get_state("kosten_cent_kampagne") or 0)

    def budget_erreicht(self) -> bool:
        if self.s.kampagne_budget_usd <= 0:
            return False
        grenze = float(self.db.get_state("kampagne_budget_bis") or self.s.kampagne_budget_usd * 100)
        return self.kampagne_kosten_cent() >= grenze

    def _budget_pause(self) -> None:
        self.db.set_state("kampagne_aktiv", "0")
        self.db.set_state("kampagne_pause_grund",
                          f"Budget von {self.s.kampagne_budget_usd} $ erreicht – Kampagne pausiert, weiter mit „Kampagne starten“")
        log.info("Kampagne: Budget erreicht – pausiert")

    def _tagesbeginn(self, now: datetime) -> datetime:
        local = now.astimezone(self.window.zone)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    def mail_vorlauf(self) -> bool:
        """Mit Mail-Vorlauf bekommt das Tagespaket morgens eine Mail, Lea ruft erst nachmittags an."""
        return self.s.kampagne_mail_snippet_id > 0

    def score_campaign(self) -> int:
        """Bewertet nach und nach alle offenen Kontakte: Wer gar nicht passt, wird aussortiert,
        alle anderen bekommen Punkte. Angerufen werden später die mit den meisten Punkten zuerst."""
        if self.db.get_state("score_version") != SCORE_VERSION:
            neu = self.db.kampagne_reset_scores()
            self.db.set_state("score_version", SCORE_VERSION)
            log.info("Kampagne: Bewertungsregeln geändert – %s Kontakte werden neu bewertet", neu)
        rows = self.db.kampagne_unbewertet(self.s.kampagne_bewerten_pro_lauf)
        now = self.clock()
        n = 0
        for row in rows:
            cid = row["client_id"]
            try:
                contact = self.ps.contact(cid)
            except Exception as e:  # noqa: BLE001
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code == 404:
                    self.db.kampagne_set_score(cid, 0, "Kontakt in Propstack nicht gefunden", aussortiert=True)
                    n += 1
                    continue
                log.warning("Kampagne: Kontakt %s nicht bewertbar: %s", cid, e)
                break  # Propstack gerade nicht erreichbar – beim nächsten Durchlauf weiter
            grund = kampagne_ausschluss(contact, sperr_gruppen={self.s.group_nicht_anrufen},
                                        braucht_mail=self.mail_vorlauf())
            if grund:
                self.db.kampagne_set_score(cid, 0, grund, aussortiert=True)
            else:
                try:
                    signale = self._anfragen_signale(cid)
                except Exception as e:  # noqa: BLE001
                    log.warning("Kampagne: Anfragen von Kontakt %s nicht lesbar: %s", cid, e)
                    break
                score, warum = kampagne_score(contact, now, signale)
                self.db.kampagne_set_score(cid, score, warum)
            n += 1
        return n

    def _einheit(self, property_id: int) -> dict:
        if property_id not in self._einheiten:
            try:
                self._einheiten[property_id] = self.ps.unit(property_id)
            except Exception as e:  # noqa: BLE001
                if getattr(getattr(e, "response", None), "status_code", None) in (403, 404):
                    self._einheiten[property_id] = {}   # gelöscht oder nicht freigegeben
                else:
                    raise
            u = self._einheiten[property_id]
            if u and not self.db.get_state("einheit_felder"):
                # Einmal festhalten, welche Miet-/Rendite-Felder Propstack liefert (für /health)
                treffer = sorted(k for k in u if any(w in k.lower() for w in ("rent", "yield", "rendite", "multipl", "income", "faktor")))
                if treffer and einheit_rendite(u) is None:
                    self.db.set_state("einheit_felder", ", ".join(treffer)[:500])
        return self._einheiten[property_id]

    def _anfragen_signale(self, client_id: int) -> dict:
        """Liest die bisherigen Objektanfragen des Kontakts und wertet die angefragten Objekte aus."""
        ids: list[int] = []
        for a in self.ps.inquiries_of(client_id):
            for pid in a.get("property_ids") or []:
                if pid not in ids:
                    ids.append(pid)
        return anfragen_signale([self._einheit(pid) for pid in ids[:15]])

    def mail_campaign(self) -> int:
        """Schickt morgens die Kampagnen-Mail an das Tagespaket (die besten offenen Kontakte)."""
        if not self.kampagne_aktiv() or not self.mail_vorlauf() or self.s.dry:
            return 0
        if self.budget_erreicht():
            return 0  # keine neuen Tagespakete mehr; wer seine Mail schon hat, wird noch angerufen
        now = self.clock()
        local = now.astimezone(self.window.zone)
        if not self.window._bounds(local.date()):
            return 0  # Sonntag oder Feiertag
        if not (_hm(self.s.kampagne_mail_zeit) <= local.time() < _hm(self.s.kampagne_anruf_ab)):
            return 0
        if self.db.kampagne_unbewertet_anzahl():
            return 0  # erst alle bewerten, sonst stimmt die Reihenfolge nicht
        frei = self.s.kampagne_tageslimit - self.db.kampagne_mails_since(iso(self._tagesbeginn(now)))
        if frei <= 0:
            return 0
        verschickt = 0
        for row in self.db.kampagne_next(frei * 3, self.s.kampagne_min_score):
            if verschickt >= frei:
                break
            cid = row["client_id"]
            try:
                contact = self.ps.contact(cid)
            except Exception as e:  # noqa: BLE001
                log.warning("Kampagne: Kontakt %s nicht lesbar: %s", cid, e)
                break
            grund = kampagne_ausschluss(contact, sperr_gruppen={self.s.group_nicht_anrufen}, braucht_mail=True)
            phone = pick_phone(contact)
            if not grund and self.db.is_blocked(phone):
                grund = "Nummer auf interner Sperrliste"
            if not grund and self.s.mode == "test" and phone not in self.s.test_numbers:
                grund = "Testmodus: Nummer nicht in TEST_NUMBERS"
            if not grund and self.db.talked_before(cid, self.s.kampagne_objekt_id or None):
                grund = "bereits angerufen bzw. Auftrag läuft"
            if grund:
                self.db.kampagne_mark(cid, "uebersprungen", note=grund, at=iso(now))
                continue
            try:
                self.ps.send_snippet_mail(broker_id=self.s.schwabing_broker_id, to=kontakt_email(contact),
                                          snippet_id=self.s.kampagne_mail_snippet_id, client_id=cid,
                                          property_id=self.s.kampagne_objekt_id or None)
            except Exception as e:  # noqa: BLE001
                code = getattr(getattr(e, "response", None), "status_code", None)
                self.db.set_state("kampagne_mail_fehler", f"{iso(now)}: Mailversand fehlgeschlagen ({code or type(e).__name__})")
                log.exception("Kampagne: Mail an Kontakt %s fehlgeschlagen – Versand für jetzt gestoppt", cid)
                break
            self.db.kampagne_mark_mail(cid, iso(now))
            self.db.set_state("kampagne_mail_fehler", "")
            verschickt += 1
        if verschickt:
            log.info("Kampagne: %s Mails verschickt", verschickt)
        return verschickt

    def _anruf_reif(self, row, now: datetime) -> bool:
        """Mail gestern oder früher verschickt – oder heute, und es ist schon Anrufzeit."""
        mail_at = parse_iso(row["mail_at"])
        if not mail_at:
            return False
        local = now.astimezone(self.window.zone)
        if mail_at.astimezone(self.window.zone).date() < local.date():
            return True
        return local.time() >= _hm(self.s.kampagne_anruf_ab)

    def feed_campaign(self) -> int:
        """Plant bis zum Tageslimit neue Kampagnen-Kontakte ein, immer nur wenige auf einmal,
        damit Rückrufe auf echte Anfragen nicht warten müssen."""
        if not self.kampagne_aktiv():
            return 0
        now = self.clock()
        if not self.window.is_open(now):
            return 0
        if self.mail_vorlauf():
            # Das Tageslimit gilt für die Mails; angerufen wird, wer seine Mail schon hat.
            frei = self.s.kampagne_puffer - self.db.kampagne_open_jobs()
            wartend = self.db.kampagne_mail_wartend(max(frei, 0) * 4 + 50)
            kandidaten = [r for r in wartend if self._anruf_reif(r, now)]
            if self.budget_erreicht() and not wartend and not self.db.kampagne_open_jobs():
                self._budget_pause()
                return 0
        elif self.budget_erreicht():
            self._budget_pause()
            return 0
        else:
            heute = self.db.kampagne_planned_since(iso(self._tagesbeginn(now)))
            frei = min(self.s.kampagne_tageslimit - heute, self.s.kampagne_puffer - self.db.kampagne_open_jobs())
            kandidaten = self.db.kampagne_next(max(frei, 0) * 4, self.s.kampagne_min_score)
        if frei <= 0:
            return 0
        eingeplant = 0
        for row in kandidaten:
            if eingeplant >= frei:
                break
            cid = row["client_id"]
            try:
                job_id = self.enqueue(activity_id=None, client_id=cid, property_id=self.s.kampagne_objekt_id or None,
                                      broker_id=self.s.schwabing_broker_id or None, created=now - timedelta(minutes=10),
                                      art=SCHWABING)
            except Exception as e:  # noqa: BLE001
                log.warning("Kampagne: Kontakt %s nicht einplanbar: %s", cid, e)
                self.db.kampagne_mark(cid, "uebersprungen", note=f"Fehler: {e}"[:200], at=iso(now))
                continue
            job = self.db.get_job(job_id)
            if job["status"] == "skipped":
                self.db.kampagne_mark(cid, "uebersprungen", job_id, job["note"], at=iso(now))
            else:
                self.db.kampagne_mark(cid, "eingeplant", job_id, at=iso(now))
                eingeplant += 1
        if eingeplant:
            log.info("Kampagne: %s Kontakte eingeplant", eingeplant)
        return eingeplant

    def _mail_bekommen(self, job) -> bool:
        """Hat dieser Kontakt die Kampagnen-Mail bekommen? Dann erwähnt Lea sie im Gespräch."""
        if job["activity_id"] is None:
            row = self.db.kampagne_row(job["client_id"])
            if row and row["mail_at"]:
                return True
        return self.s.kampagne_mail in ("ja", "1", "true")

    # ------------------------------------------------------------------
    # 2) Fällige Anrufe starten
    # ------------------------------------------------------------------
    def tick(self, *, ignore_window: bool = False) -> int:
        self.recover_stuck()
        now = self.clock()
        if not ignore_window and not self.window.is_open(now):
            return 0
        free = self.s.max_parallel_calls - len(self.db.calling_jobs())
        if free <= 0:
            return 0
        started = 0
        for job in self.db.due_jobs(iso(now), free):
            if self.start_call(job):
                started += 1
        return started

    def start_call(self, job) -> bool:
        contact = self.ps.contact(job["client_id"])
        if self.s.group_nicht_anrufen in _group_ids(contact) or self.db.is_blocked(job["phone"]):
            self.db.update_job(job["id"], status="skipped", note="vor dem Anruf gesperrt")
            return False
        unit = self.ps.unit(job["property_id"]) if job["property_id"] else {}
        art = _art(job) or gespraechsart(unit, job["property_id"], self.s.schwabing_property_ids)
        broker_id = unit.get("broker_id") or job["broker_id"] or contact.get("broker_id") or self.s.default_broker_id
        if art == SCHWABING and self.s.schwabing_broker_id:
            broker_id = self.s.schwabing_broker_id
        broker = self.ps.broker(broker_id) or {}
        kunde = anrede(contact.get("salutation"), contact.get("first_name"), contact.get("last_name"),
                       contact.get("name") or "")
        kampagne = job["activity_id"] is None and art == SCHWABING
        k_row = self.db.kampagne_row(job["client_id"]) if kampagne else None
        makler_vollname = (f"{broker.get('first_name') or ''} {broker.get('last_name') or ''}".strip()
                           or broker.get("name") or "dem Team")
        variables = {
            "einstieg": einstieg_text(kunde, utcnow().astimezone(self.window.zone), self.s.firma_gesprochen,
                                      makler_vollname, kampagne, (k_row["grund"] if k_row else "") or ""),
            "kunde_anrede": kunde,
            "kunde_anrede_dativ": anrede_dativ(kunde),
            "kunde_name": contact.get("name") or "",
            "objekt_titel": _title(unit) or ("Lenz Schwabing" if art == SCHWABING else "Ihre Immobilienanfrage"),
            "objekt_ort": unit.get("city") or "",
            "makler_name": anrede(broker.get("salutation"), broker.get("first_name"), broker.get("last_name"),
                                  broker.get("name") or "unser Team"),
            "makler_vollname": makler_vollname,
            "firma": self.s.firma_gesprochen,
            "gespraechsart": art,
            "anlass": "kampagne" if kampagne else "anfrage",
            "kampagne_mail": "ja" if self._mail_bekommen(job) else "nein",
        }
        attempt = job["attempts"] + 1
        if self.s.dry or not self.retell:
            log.info("[dry] Würde %s anrufen (Versuch %s): %s", job["phone"], attempt, variables)
            self.db.update_job(job["id"], status="skipped", attempts=attempt, note="Trockenlauf – nicht angerufen")
            return False
        try:
            res = self.retell.create_call(
                from_number=self.s.retell_from_number, to_number=job["phone"], agent_id=self.s.retell_agent_id,
                variables=variables,
                metadata={"job_id": job["id"], "client_id": job["client_id"], "property_id": job["property_id"],
                          "attempt": attempt},
                idempotency_key=f"job{job['id']}-try{attempt}",
            )
        except Exception as e:  # noqa: BLE001
            log.exception("Anruf konnte nicht gestartet werden (Auftrag %s)", job["id"])
            self.db.update_job(job["id"], attempts=attempt, note=f"Start fehlgeschlagen: {e}"[:300])
            self._after_failed_attempt(self.db.get_job(job["id"]), final_ergebnis="technischer_fehler")
            return False
        self.db.update_job(job["id"], status="calling", attempts=attempt, last_call_id=res.get("call_id"),
                           call_started_at=now_iso(), broker_id=broker_id or None)
        log.info("Anruf gestartet: Auftrag %s, Versuch %s, Call %s", job["id"], attempt, res.get("call_id"))
        return True

    # ------------------------------------------------------------------
    # 3) Ergebnis verarbeiten (aus dem Webhook oder per Nachfrage)
    # ------------------------------------------------------------------
    def handle_call(self, call: dict) -> str:
        call_id = call.get("call_id") or ""
        if not self.db.mark_processed(f"analyzed:{call_id}"):
            return "doppelt"
        try:
            cents = float(((call.get("call_cost") or {}).get("combined_cost")) or 0)
            if cents:
                self.db.add_cost(self.clock().strftime("%Y-%m"), cents)
        except (TypeError, ValueError):
            pass
        meta = call.get("metadata") or {}
        if meta.get("demo"):
            log.info("Demo-Anruf %s beendet: %s", call_id, (call.get("call_analysis") or {}).get("custom_analysis_data"))
            self._log(call, None, classify_call(call), test=True)
            return "demo"
        job = self.db.get_job(int(meta["job_id"])) if meta.get("job_id") else None
        job = job or self.db.job_by_call(call_id)
        if not job:
            log.warning("Unbekannter Anruf %s", call_id)
            return "unbekannt"
        if job["status"] != "calling" or job["last_call_id"] != call_id:
            return "veraltet"

        if job["activity_id"] is None and _art(job) == SCHWABING:
            try:
                kosten = float(((call.get("call_cost") or {}).get("combined_cost")) or 0)
                self.db.set_state("kosten_cent_kampagne", str(self.kampagne_kosten_cent() + kosten))
            except (TypeError, ValueError):
                pass
        res = classify_call(call)
        log.info("Auftrag %s: Call %s -> %s %s", job["id"], call_id, res.kind, res.ergebnis or res.reason)
        if (res.data or {}).get("aufzeichnung_abgelehnt") is True:
            call = self._aufnahme_loeschen(call)
            res.summary = "Aufzeichnung abgelehnt – Aufnahme gelöscht. Bitte persönlich zurückrufen."
            if res.kind == "talked" and res.ergebnis in ("unklar", "qualifiziert", "interesse_ohne_termin"):
                res.ergebnis = "rueckruf_gewuenscht"
        self._log(call, job, res)
        if res.kind == "retry":
            return self._after_failed_attempt(job, final_ergebnis="nicht_erreicht")
        if res.kind == "tech":
            return self._after_failed_attempt(job, final_ergebnis="technischer_fehler",
                                              extra=f"Technischer Grund: {res.reason}")
        if res.kind == "invalid":
            return self._finish(job, "nummer_ungueltig", extra="Die hinterlegte Nummer ist nicht erreichbar/ungültig.")
        return self._finish(job, res.ergebnis, data=res.data, summary=res.summary)

    def _aufnahme_loeschen(self, call: dict) -> dict:
        """Die Person wollte keine Aufzeichnung: Aufnahme bei Retell löschen und nirgends verlinken."""
        ohne = {k: v for k, v in call.items() if k not in ("recording_url", "transcript", "transcript_object")}
        try:
            if self.retell and call.get("call_id"):
                self.retell.delete_call(call["call_id"])
        except Exception:  # noqa: BLE001
            log.exception("Aufnahme von Anruf %s konnte bei Retell nicht gelöscht werden", call.get("call_id"))
            self.db.set_state("aufnahme_loeschen_fehler", f"{iso(self.clock())}: Anruf {call.get('call_id')}")
        return ohne

    def _log(self, call: dict, job, res, test: bool = False) -> None:
        """Jeden beendeten Anruf für die Übersichtsseite festhalten (Fehler hier stören den Ablauf nie)."""
        try:
            v = call.get("retell_llm_dynamic_variables") or {}
            ergebnis = res.ergebnis if res.kind == "talked" else {
                "retry": "nicht_erreicht", "tech": "technischer_fehler", "invalid": "nummer_ungueltig"}.get(res.kind, res.kind)
            self.db.log_call(
                call_id=call.get("call_id") or "", ts=iso(self.clock()),
                job_id=job["id"] if job else None, client_id=job["client_id"] if job else None,
                name=v.get("kunde_anrede") or "", phone=(job["phone"] if job else None) or call.get("to_number") or "",
                art=(_art(job) if job else None) or v.get("gespraechsart") or "",
                anlass=v.get("anlass") or ("kampagne" if job and job["activity_id"] is None else "anfrage"),
                versuch=job["attempts"] if job else 1, ergebnis=ergebnis,
                data_json=json.dumps(res.data or {}, ensure_ascii=False), summary=res.summary or "",
                dauer_s=res.duration_s, recording_url=call.get("recording_url") or "", test=1 if test else 0,
                mitschrift=_mitschrift(call))
        except Exception:  # noqa: BLE001
            log.exception("Anruf konnte nicht protokolliert werden")

    def _after_failed_attempt(self, job, *, final_ergebnis: str, extra: str = "") -> str:
        if job["attempts"] < self.s.max_attempts:
            nxt = next_attempt_at(self.clock(), job["attempts"], self.s.retry_delays_min, self.window)
            self.db.update_job(job["id"], status="pending", next_attempt_at=iso(nxt))
            return "erneut"
        return self._finish(job, final_ergebnis, extra=extra)

    def _finish(self, job, ergebnis: str, *, data: dict | None = None, summary: str = "", extra: str = "") -> str:
        objekt, unit = "", {}
        try:
            if job["property_id"]:
                unit = self.ps.unit(job["property_id"])
                objekt = _title(unit)
        except Exception:  # noqa: BLE001
            pass
        art = _art(job) or gespraechsart(unit, job["property_id"], self.s.schwabing_property_ids)
        if art == SCHWABING and not objekt:
            objekt = "Lenz Schwabing (Kampagne)"
        plan = build_plan(ergebnis, now=self.clock(), window=self.window, data=data, summary=summary,
                          objekt=objekt, attempts=job["attempts"], extra=extra, art=art)
        cid, pid = job["client_id"], job["property_id"]
        self.ps.create_note(title=plan.note_title, body=plan.note_body, client_id=cid, property_id=pid,
                            note_type_id=self.s.note_type_id)
        broker_id = job["broker_id"] or self.s.default_broker_id or None
        for t in plan.tasks:
            zustaendig = broker_id
            if t.title.startswith("Lenz Schwabing") and self.s.schwabing_broker_id:
                zustaendig = self.s.schwabing_broker_id
            self.ps.create_task(title=t.title, body=plan.note_body, due=t.due, client_id=cid, property_id=pid,
                                broker_id=zustaendig, note_type_id=self.s.task_type_id)
        groups = [getattr(self.s, k) for k in plan.add_group_keys]
        self.ps.add_groups(cid, groups)
        if plan.block_number and job["phone"]:
            self.db.block(job["phone"], cid)
        self.db.update_job(job["id"], status="done", outcome=ergebnis)
        return ergebnis

    def _note_only(self, client_id, property_id, title, text):
        try:
            self.ps.create_note(title=title, body=text, client_id=client_id, property_id=property_id,
                                note_type_id=self.s.note_type_id)
        except Exception:  # noqa: BLE001
            log.exception("Notiz konnte nicht geschrieben werden")

    # ------------------------------------------------------------------
    # 4) Hängende Anrufe aufräumen (falls ein Webhook verloren ging)
    # ------------------------------------------------------------------
    def recover_stuck(self) -> None:
        if not self.retell:
            return
        now = self.clock()
        for job in self.db.calling_jobs():
            started = parse_iso(job["call_started_at"]) or now
            age = now - started
            if age < timedelta(minutes=STUCK_AFTER_MIN):
                continue
            try:
                call = self.retell.get_call(job["last_call_id"])
            except Exception:  # noqa: BLE001
                call = None
            if call and call.get("call_status") in ("ended", "error", "not_connected") and (
                    call.get("call_analysis") is not None or age > timedelta(minutes=GIVE_UP_AFTER_MIN)):
                self.handle_call(call)
            elif age > timedelta(minutes=GIVE_UP_AFTER_MIN):
                self._after_failed_attempt(job, final_ergebnis="technischer_fehler",
                                           extra="Kein Ergebnis von Retell erhalten.")
