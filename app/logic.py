"""Reine Geschäftslogik ohne Netzwerkzugriff – gut testbar.

- Telefonnummern normalisieren und auswählen
- Anrufzeiten (Mo–Fr, Sa, keine Sonn- und NRW-Feiertage)
- Gesprächsergebnis aus dem Retell-Webhook bestimmen
- Plan, was in Propstack geschrieben wird (Notiz, Aufgabe, Merkmale)
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import holidays
import phonenumbers

# ---------------------------------------------------------------------------
# Telefonnummern
# ---------------------------------------------------------------------------

PHONE_FIELDS = ("home_cell", "office_cell", "home_phone", "office_phone", "phone")


def normalize_phone(raw: str | None, region: str = "DE") -> str | None:
    """Gibt die Nummer im E.164-Format zurück (+49...) oder None, wenn ungültig."""
    if not raw:
        return None
    raw = str(raw).strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    try:
        num = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def pick_phone(contact: dict) -> str | None:
    """Erste gültige Nummer, Mobilnummern zuerst."""
    for f in PHONE_FIELDS:
        n = normalize_phone(contact.get(f))
        if n:
            return n
    return None


# ---------------------------------------------------------------------------
# Anrede
# ---------------------------------------------------------------------------

def anrede(salutation: str | None, first: str | None, last: str | None, fallback: str = "") -> str:
    """'Frau Weber' / 'Herr Meyer'; ohne Anrede der volle Name."""
    last = (last or "").strip()
    first = (first or "").strip()
    if last and salutation in ("ms", "mrs"):
        return f"Frau {last}"
    if last and salutation == "mr":
        return f"Herr {last}"
    full = f"{first} {last}".strip()
    return full or fallback


def anrede_dativ(anrede_text: str) -> str:
    """'Herr Meyer' -> 'Herrn Meyer' (für 'Spreche ich mit ...?'). 'Frau Weber' bleibt."""
    t = (anrede_text or "").strip()
    if t.startswith("Herr ") and not t.startswith("Herrn "):
        return "Herrn " + t[5:]
    return t


def tagesgruss(local: datetime) -> str:
    """Begrüßung passend zur Uhrzeit vor Ort."""
    if local.hour < 11:
        return "Schönen guten Morgen"
    if local.hour < 17:
        return "Schönen guten Tag"
    return "Schönen guten Abend"


def anfrage_bezug(grund: str | None) -> str:
    """Worauf sich Lea im Kampagnen-Einstieg bezieht – nur, was laut Auswahlgrund wirklich stimmt."""
    g = grund or ""
    if "Anfrage in München" in g:
        return "Sie hatten sich bei uns mal eine Immobilie in München angeschaut"
    if "Rendite" in g or "Kapitalanlage" in g:
        return "Sie hatten sich bei uns mal nach einer Kapitalanlage erkundigt"
    return "Sie hatten sich bei uns mal für eine Immobilie interessiert"


def einstieg_text(kunde: str, local: datetime, firma: str, makler_vollname: str,
                  kampagne: bool, grund: str | None = None) -> str:
    """Leas erster Satz. Kampagne: Name, Anlass, KI mit Augenzwinkern. Sonst die klassische Vorstellung."""
    kunde = (kunde or "").strip()
    if not kampagne:
        return (f"Hallo, hier ist Lea, die KI-Assistentin von {makler_vollname} bei {firma}. "
                f"Spreche ich mit {anrede_dativ(kunde)}?")
    gruss = tagesgruss(local)
    # Ohne Anrede (nur Vor- und Nachname) lieber ohne Namen grüßen als "Guten Abend, Thordis Geiger".
    gruss = f"{gruss}, {kunde}!" if kunde.startswith(("Herr ", "Frau ")) else f"{gruss}!"
    return (f"{gruss} Lea hier, von {firma}. {anfrage_bezug(grund)}, deshalb melde ich mich. "
            "Ich bin zwar nur eine KI, aber über Kapitalanlagen rede ich wirklich gern. Haben Sie zwei Minuten?")


# ---------------------------------------------------------------------------
# Anrufzeiten
# ---------------------------------------------------------------------------

def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class CallWindow:
    tz: str = "Europe/Berlin"
    weekday_start: str = "09:00"
    weekday_end: str = "19:00"
    saturday_start: str = "10:00"
    saturday_end: str = "14:00"
    pause_von: str = ""   # Anrufpause (z. B. Weihnachten): erster und letzter Tag ohne Anrufe, JJJJ-MM-TT
    pause_bis: str = ""

    def __post_init__(self):
        self.zone = ZoneInfo(self.tz)
        self._hol = holidays.Germany(subdiv="NW")
        self._pause = None
        if self.pause_von and self.pause_bis:
            self._pause = (date.fromisoformat(self.pause_von), date.fromisoformat(self.pause_bis))

    def in_pause(self, d) -> bool:
        return bool(self._pause) and self._pause[0] <= d <= self._pause[1]

    def _bounds(self, d) -> tuple[time, time] | None:
        if d in self._hol or self.in_pause(d):
            return None
        wd = d.weekday()
        if wd < 5:
            b = _hm(self.weekday_start), _hm(self.weekday_end)
        elif wd == 5:
            b = _hm(self.saturday_start), _hm(self.saturday_end)
        else:
            return None
        return b if b[0] < b[1] else None   # gleiche Start- und Endzeit = an diesem Tag keine Anrufe

    def is_open(self, when: datetime) -> bool:
        local = when.astimezone(self.zone)
        b = self._bounds(local.date())
        return bool(b) and b[0] <= local.time() < b[1]

    def next_open(self, when: datetime) -> datetime:
        """Frühester erlaubter Zeitpunkt ab `when` (inklusive)."""
        local = when.astimezone(self.zone)
        for i in range(0, 90):
            day = (local + timedelta(days=i)).date()
            b = self._bounds(day)
            if not b:
                continue
            start = datetime.combine(day, b[0], self.zone)
            end = datetime.combine(day, b[1], self.zone)
            if i == 0 and local >= end:
                continue
            return max(start, local) if i == 0 else start
        return local  # sollte nie passieren

    def task_due(self, when: datetime, hours: float) -> datetime:
        """Fälligkeit für eine Makler-Aufgabe: `hours` später, aber in Bürozeiten."""
        due = when + timedelta(hours=hours)
        if self.is_open(due):
            return due
        return self.next_open(due) + timedelta(hours=1)


# ---------------------------------------------------------------------------
# Gesprächsergebnis
# ---------------------------------------------------------------------------

# Niemand erreicht -> erneut versuchen
RETRY_REASONS = {"dial_no_answer", "dial_busy", "voicemail_reached", "user_declined", "ivr_reached"}
# Nummer falsch -> nicht erneut versuchen
INVALID_REASONS = {"invalid_destination"}
# Technischer Fehler auf unserer Seite / beim Anbieter
TECH_REASONS = {
    "dial_failed", "telephony_provider_permission_denied", "telephony_provider_unavailable",
    "sip_routing_error", "marked_as_spam", "network_blocked", "concurrency_limit_reached",
    "no_concurrency_fallback", "no_valid_payment", "credit_exhausted", "budget_reached",
    "error_llm_websocket_open", "error_llm_websocket_lost_connection", "error_llm_websocket_runtime",
    "error_llm_websocket_corrupt_payload", "error_no_audio_received", "error_asr", "error_retell",
    "error_unknown", "error_user_not_joined", "registered_call_timeout", "scam_detected",
}

ERGEBNISSE = (
    "qualifiziert", "interesse_ohne_termin", "rueckruf_gewuenscht", "kein_interesse",
    "nicht_anrufen", "falsche_person", "unklar",
)


@dataclass
class CallResult:
    kind: str  # "retry" | "invalid" | "tech" | "talked"
    ergebnis: str = ""  # nur bei "talked"
    data: dict = field(default_factory=dict)
    summary: str = ""
    duration_s: int = 0
    reason: str = ""


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("true", "ja", "yes", "1")
    return bool(v)


def classify_call(call: dict) -> CallResult:
    reason = call.get("disconnection_reason") or ""
    analysis = call.get("call_analysis") or {}
    data = analysis.get("custom_analysis_data") or {}
    summary = analysis.get("call_summary") or ""
    dur = int((call.get("duration_ms") or 0) / 1000)

    if reason in INVALID_REASONS:
        return CallResult("invalid", reason=reason, duration_s=dur)
    if reason in RETRY_REASONS or analysis.get("in_voicemail"):
        return CallResult("retry", reason=reason or "voicemail", duration_s=dur)
    if reason in TECH_REASONS:
        return CallResult("tech", reason=reason, duration_s=dur)

    # Ab hier kam ein Gespräch zustande.
    if reason == "user_requested_dnc":
        erg = "nicht_anrufen"
    else:
        erg = str(data.get("ergebnis") or "").strip().lower()
        if erg not in ERGEBNISSE:
            erg = "unklar"
    # Ein klares "nicht mehr anrufen" geht immer vor
    if _truthy(data.get("nicht_mehr_anrufen")):
        erg = "nicht_anrufen"
    return CallResult("talked", ergebnis=erg, data=data, summary=summary, duration_s=dur, reason=reason)


# ---------------------------------------------------------------------------
# Was nach Propstack geschrieben wird
# ---------------------------------------------------------------------------

ERGEBNIS_TEXT = {
    "qualifiziert": "Qualifiziert – Besichtigung gewünscht",
    "interesse_ohne_termin": "Interesse, noch kein Termin",
    "rueckruf_gewuenscht": "Rückruf gewünscht",
    "kein_interesse": "Kein Interesse mehr",
    "nicht_anrufen": "Möchte nicht mehr angerufen werden",
    "falsche_person": "Falsche Person am Telefon",
    "unklar": "Gespräch ohne klares Ergebnis",
    "nicht_erreicht": "Nicht erreicht",
    "nummer_ungueltig": "Telefonnummer ungültig",
    "technischer_fehler": "Anruf technisch fehlgeschlagen",
}

# Ergebnis -> (Aufgabe anlegen?, Fälligkeit in Std., Merkmal-Schlüssel)
ERGEBNIS_REGELN = {
    "qualifiziert": (True, 2, "group_qualifiziert"),
    "interesse_ohne_termin": (True, 4, None),
    "rueckruf_gewuenscht": (True, 4, None),
    "kein_interesse": (False, 0, "group_kein_interesse"),
    "nicht_anrufen": (False, 0, "group_nicht_anrufen"),
    "falsche_person": (True, 4, None),
    "unklar": (True, 4, None),
    "nicht_erreicht": (False, 0, None),
    "nummer_ungueltig": (True, 4, None),
    "technischer_fehler": (True, 4, None),
}

FELD_LABELS = [
    ("interesse_aktuell", "Interesse noch aktuell"),
    ("nutzung", "Nutzung"),
    ("finanzierung", "Finanzierung"),
    ("finanzierungspartner_ok", "Kontakt Finanzierungspartner gewünscht"),
    ("eigene_immobilie_verkaufen", "Muss eigene Immobilie verkaufen"),
    ("verkaeufer_ansprache_ok", "Ansprache zum Verkauf der eigenen Immobilie ok"),
    ("kaufzeitraum", "Kaufzeitraum"),
    ("lenz_schwabing_angesprochen", "Lenz Schwabing vorgestellt"),
    ("lenz_schwabing_interesse", "Infos Lenz Schwabing gewünscht"),
    ("immobilien_im_bestand", "Hat schon vermietete Immobilien"),
    ("preisrahmen_passt", "Preisrahmen ca. 500.000 € (EK nur Kaufnebenkosten) passt"),
    ("beratung_wunschzeiten", "Wunschzeiten Beratungsgespräch"),
    ("besichtigung_wunschzeiten", "Wunschzeiten Besichtigung"),
    ("rueckruf_wunschzeit", "Wunschzeit Rückruf"),
    ("sonstiges", "Sonstiges"),
]

WERT_TEXT = {
    "selbstnutzung": "Selbstnutzung", "kapitalanlage": "Kapitalanlage",
    "geklaert": "geklärt", "offen": "offen", "unklar": "unklar",
    "ja": "ja", "nein": "nein", True: "ja", False: "nein",
}


@dataclass
class Task:
    title: str
    due: datetime


@dataclass
class WritePlan:
    ergebnis: str
    note_title: str
    note_body: str
    tasks: list[Task] = field(default_factory=list)
    add_group_keys: list[str] = field(default_factory=list)
    block_number: bool = False


def _fmt(v) -> str:
    if isinstance(v, str):
        return html.escape(WERT_TEXT.get(v.strip().lower(), v.strip()))
    return html.escape(str(WERT_TEXT.get(v, v)))


# Ja/Nein-Felder, die nur Sinn ergeben, wenn das Thema im Gespräch dran war
_NUR_WENN = {
    "finanzierungspartner_ok": ("finanzierung", "offen"),
    "verkaeufer_ansprache_ok": ("eigene_immobilie_verkaufen", "ja"),
    "lenz_schwabing_interesse": ("nutzung", "kapitalanlage"),
}


SCHWABING = "neubau_schwabing"


def gespraechsart(unit: dict | None, property_id: int | None, schwabing_ids: list[int]) -> str:
    """Welcher Teil des Leitfadens gilt: Bestandsobjekt oder Neubauprojekt Lenz Schwabing."""
    if property_id and property_id in schwabing_ids:
        return SCHWABING
    unit = unit or {}
    t = unit.get("title")
    if isinstance(t, dict):
        t = t.get("value")
    text = f"{t or ''} {unit.get('name') or ''}".lower()
    return SCHWABING if "lenz" in text and "schwabing" in text else "bestand"


def _zeigen(key: str, data: dict, art: str = "bestand") -> bool:
    """Nur Angaben in die Notiz, die im Gespräch wirklich geklärt wurden."""
    v = data.get(key)
    if v in (None, "", []):
        return False
    if isinstance(v, str) and v.strip().lower() == "unklar":
        return False
    if key in _NUR_WENN and not _truthy(v) and not (art == SCHWABING and key == "lenz_schwabing_interesse"):
        feld, wert = _NUR_WENN[key]
        return str(data.get(feld, "")).strip().lower() == wert
    return True


def build_plan(
    ergebnis: str,
    *,
    now: datetime,
    window: CallWindow,
    data: dict | None = None,
    summary: str = "",
    objekt: str = "",
    attempts: int = 1,
    extra: str = "",
    art: str = "bestand",
) -> WritePlan:
    data = data or {}
    schwabing = art == SCHWABING
    titel = ERGEBNIS_TEXT[ergebnis]
    if schwabing and ergebnis == "qualifiziert":
        titel = "Qualifiziert – Beratungsgespräch gewünscht"
    praefix = "Lenz Schwabing: " if schwabing else ""
    task_needed, hours, group_key = ERGEBNIS_REGELN[ergebnis]

    zeilen = [f"<b>KI-Rückruf: {html.escape(titel)}</b>"]
    if objekt:
        zeilen.append(f"Objekt: {html.escape(objekt)}")
    zeilen.append(f"Anrufversuche: {attempts}")
    if extra:
        zeilen.append(html.escape(extra))
    umbenennen = {"lenz_schwabing_interesse": "Beispielrechnung gewünscht",
                  "interesse_aktuell": "Interesse an neuen Kapitalanlagen"}
    labels = [(k, umbenennen.get(k, lab) if schwabing else lab) for k, lab in FELD_LABELS]
    angaben = [(label, data.get(key)) for key, label in labels if _zeigen(key, data, art)]
    if angaben:
        zeilen.append("<br><b>Angaben im Gespräch</b>")
        zeilen += [f"{html.escape(label)}: {_fmt(v)}" for label, v in angaben]
    if summary:
        zeilen.append("<br><b>Zusammenfassung</b>")
        zeilen.append(html.escape(summary))
    if ergebnis == "qualifiziert":
        was = "Terminwunsch für das Beratungsgespräch" if schwabing else "Besichtigungswunsch"
        zeilen.append(f"<br>Hinweis: {was} ist noch NICHT bestätigt.")
    plan = WritePlan(ergebnis=ergebnis, note_title=f"KI-Rückruf: {praefix}{titel}", note_body="<br>".join(zeilen))

    if task_needed:
        aufgabe = (f"{praefix}Beratungsgespräch vereinbaren" if schwabing and ergebnis == "qualifiziert"
                   else f"{praefix}Rückruf Interessent – {titel}")
        plan.tasks.append(Task(aufgabe, window.task_due(now, hours)))
    if group_key:
        plan.add_group_keys.append(group_key)
    if ergebnis == "nicht_anrufen":
        plan.block_number = True

    # Zusätzlich, unabhängig vom Ergebnis (nur wenn ein Gespräch stattfand)
    if ergebnis not in ("nicht_erreicht", "nummer_ungueltig", "technischer_fehler", "nicht_anrufen"):
        if _truthy(data.get("finanzierungspartner_ok")):
            plan.add_group_keys.append("group_finanzierung_ok")
            plan.tasks.append(Task("Kontakt zum Finanzierungspartner herstellen", window.task_due(now, 24)))
        if _truthy(data.get("verkaeufer_ansprache_ok")):
            plan.add_group_keys.append("group_verkaeufer_lead")
            plan.tasks.append(Task("Verkäufer-Lead: Interessent zur eigenen Immobilie ansprechen", window.task_due(now, 24)))
        if _truthy(data.get("lenz_schwabing_interesse")):
            plan.tasks.append(Task("Lenz Schwabing: Beispielrechnung an Interessent schicken", window.task_due(now, 24)))
        # Beratungswunsch zu Schwabing aus einem Bestandsgespräch (im Schwabing-Gespräch gibt es die Aufgabe schon)
        if not (schwabing and ergebnis == "qualifiziert") and str(data.get("beratung_wunschzeiten") or "").strip():
            plan.tasks.append(Task("Lenz Schwabing: Beratungsgespräch vereinbaren", window.task_due(now, 24)))
    return plan


# ---------------------------------------------------------------------------
# Kampagne: Wen lohnt es sich anzurufen?
# ---------------------------------------------------------------------------

_ANLEGER_WORTE = ("kapitalanl", "investor", "anleger", "webinar", "investment")


def _datum(raw) -> datetime | None:
    if not raw:
        return None
    try:
        d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=ZoneInfo("Europe/Berlin"))


def _monate_her(d: datetime | None, now: datetime) -> float | None:
    return None if d is None else max((now - d).days, 0) / 30.4


def kontakt_email(contact: dict) -> str | None:
    kandidaten = [contact.get("email")] + list(contact.get("emails") or [])
    for e in kandidaten:
        e = (e or "").strip() if isinstance(e, str) else ""
        if "@" in e and "." in e.split("@")[-1]:
            return e
    return None


def kampagne_ausschluss(contact: dict, *, sperr_gruppen: set[int], braucht_mail: bool) -> str | None:
    """Grund, warum dieser Kontakt gar nicht angerufen werden soll – oder None."""
    gruppen = set(contact.get("group_ids") or []) | {g["id"] for g in contact.get("groups") or []
                                                     if isinstance(g, dict) and g.get("id")}
    if contact.get("archived"):
        return "Kontakt archiviert"
    if contact.get("gdpr_status") == 3:
        return "DSGVO-Einwilligung widerrufen"
    if gruppen & sperr_gruppen:
        return "Merkmal 'KI: nicht anrufen'"
    if contact.get("locked"):
        return "Kontakt gesperrt"
    if str(contact.get("warning_notice") or "").strip():
        return "Warnhinweis am Kontakt"
    if contact.get("is_company"):
        return "Firmenkontakt"
    if not pick_phone(contact):
        return "keine gültige Telefonnummer"
    if braucht_mail and not kontakt_email(contact):
        return "keine E-Mail-Adresse"
    if braucht_mail and contact.get("newsletter_unsubscribed"):
        return "von E-Mails abgemeldet"
    return None


def _wert(unit: dict, key: str):
    """Feldwert einer Propstack-Einheit – mit new=1 stecken Werte in {"value": ...}."""
    v = unit.get(key)
    if isinstance(v, dict):
        v = v.get("value")
    return v


def _zahl(v) -> float | None:
    if v in (None, "", False):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).replace("€", "").replace("%", "").replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


_RENDITE_FELDER = ("yield_actual", "yield_target", "yield", "rendite", "return_on_investment")
_FAKTOR_FELDER = ("price_multiplier", "purchase_price_multiplier", "multiplier", "faktor")
_JAHRESMIETE_FELDER = ("rental_income", "rental_income_actual", "rental_income_target", "net_rental_income",
                       "rent_income", "annual_rent", "jahresnettomiete")
MUENCHEN_PLZ = ("80", "81", "82", "85")   # München und direktes Umland


def einheit_rendite(unit: dict) -> float | None:
    """Mietrendite in Prozent, soweit sie sich aus der Einheit ablesen oder errechnen lässt."""
    for k in _RENDITE_FELDER:
        r = _zahl(_wert(unit, k))
        if r and 0 < r < 25:
            return r
    for k in _FAKTOR_FELDER:
        f = _zahl(_wert(unit, k))
        if f and 5 < f < 80:
            return 100 / f
    preis = _zahl(_wert(unit, "price")) or _zahl(_wert(unit, "purchase_price"))
    if preis and preis > 20000:
        for k in _JAHRESMIETE_FELDER:
            miete = _zahl(_wert(unit, k))
            if miete and miete > 0:
                r = miete / preis * 100
                if r < 1.5:      # Monatsmiete statt Jahresmiete eingetragen
                    r *= 12
                if 0.5 < r < 25:
                    return r
    return None


def einheit_in_muenchen(unit: dict) -> bool:
    ort = f"{_wert(unit, 'city') or ''} {_wert(unit, 'region') or ''}".lower()
    plz = str(_wert(unit, "zip_code") or "").strip()
    return "münchen" in ort or "muenchen" in ort or "munich" in ort or (len(plz) == 5 and plz[:2] in MUENCHEN_PLZ)


def einheit_ist_kauf(unit: dict) -> bool:
    return str(_wert(unit, "marketing_type") or "").upper() != "RENT"


def anfragen_signale(einheiten: list[dict]) -> dict:
    """Was die bisherigen Objektanfragen eines Kontakts über ihn verraten."""
    kauf = [u for u in einheiten if u and einheit_ist_kauf(u)]
    renditen = [r for r in (einheit_rendite(u) for u in kauf) if r is not None]
    preise = [p for p in (_zahl(_wert(u, "price")) for u in kauf) if p]
    anlage = [u for u in kauf if "invest" in f"{_wert(u, 'rs_type') or ''} {_wert(u, 'object_type') or ''} "
                                             f"{_wert(u, 'rs_category') or ''}".lower() or einheit_rendite(u) is not None]
    return {
        "anfragen": len(einheiten), "kaufanfragen": len(kauf), "anlage": len(anlage),
        "muenchen": any(einheit_in_muenchen(u) for u in kauf),
        "min_rendite": min(renditen) if renditen else None,
        "max_preis": max(preise) if preise else None,
    }


def kampagne_score(contact: dict, now: datetime, signale: dict | None = None) -> tuple[int, str]:
    """Punkte 0–100: je höher, desto eher lohnt der Anruf. Dazu eine kurze Begründung.

    Gesucht sind Privatpersonen, die schon einmal in München oder bei Objekten mit niedriger Rendite
    angefragt haben – wer 3 % Rendite akzeptiert, schreckt vor Schwabing nicht zurück."""
    punkte, gruende = 0, []
    s = signale or {}
    if s.get("muenchen"):
        punkte += 30
        gruende.append("Anfrage in München")
    r = s.get("min_rendite")
    if r is not None:
        p = 25 if r <= 3.5 else 18 if r <= 4.5 else 8 if r <= 5.5 else 0
        punkte += p
        gruende.append(f"Anfrage bei {r:.1f} % Rendite".replace(".", ","))
    elif s.get("anlage"):
        punkte += 8
        gruende.append("Anfrage Kapitalanlage")
    if (s.get("max_preis") or 0) >= 350000:
        punkte += 5
        gruende.append("Preisrahmen ab 350.000 €")
    if s.get("kaufanfragen", 0) >= 3:
        punkte += 5
        gruende.append(f"{s['kaufanfragen']} Kaufanfragen")
    # Privatperson ohne Firmenbezug bevorzugt
    if str(contact.get("company") or "").strip():
        punkte -= 15
        gruende.append("mit Firma")
    # Letzter echter Kontakt (höchstens 35 Punkte)
    m = _monate_her(_datum(contact.get("last_contact_at")), now)
    if m is not None:
        p = 20 if m <= 6 else 16 if m <= 12 else 10 if m <= 24 else 5 if m <= 36 else 0
        punkte += p
        gruende.append(f"letzter Kontakt vor {int(m)} Mon.")
    # Wie neu der Kontakt ist (höchstens 25 Punkte)
    m = _monate_her(_datum(contact.get("created_at")), now)
    if m is not None:
        p = 10 if m <= 6 else 8 if m <= 12 else 5 if m <= 24 else 2 if m <= 48 else 0
        punkte += p
        gruende.append(f"angelegt vor {int(m)} Mon.")
    # Merkmale, die auf Kapitalanleger hindeuten (15 Punkte)
    namen = " ".join(str(g.get("name") or "").lower() for g in contact.get("groups") or [] if isinstance(g, dict))
    if any(w in namen for w in _ANLEGER_WORTE):
        punkte += 10
        gruende.append("Merkmal Kapitalanleger")
    # Bewertung in Propstack (höchstens 15 Punkte)
    try:
        rating = int(contact.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    if rating > 0:
        punkte += min(rating, 3) * 3
        gruende.append(f"Bewertung {rating}")
    # Mobil erreichbar und mit Namen ansprechbar (je 5 Punkte)
    if normalize_phone(contact.get("home_cell")) or normalize_phone(contact.get("office_cell")):
        punkte += 3
        gruende.append("Mobilnummer")
    if (contact.get("last_name") or "").strip() and contact.get("salutation") in ("mr", "ms", "mrs"):
        punkte += 2
    return max(0, min(punkte, 100)), ", ".join(gruende) or "keine Anhaltspunkte"


def next_attempt_at(now: datetime, attempts_done: int, delays_min: list[int], window: CallWindow) -> datetime:
    idx = min(attempts_done - 1, len(delays_min) - 1)
    return window.next_open(now + timedelta(minutes=delays_min[idx]))
