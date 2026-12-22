import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.clients import PropstackClient, RetellClient, verify_retell_signature
from app.config import Settings
from app.db import DB
from app.logic import CallWindow, anrede, build_plan, classify_call, normalize_phone, pick_phone
from app.worker import Bot

BER = ZoneInfo("Europe/Berlin")
G = dict(q=725637, k=725638, n=725639, f=725663, v=725664)


# ---------------------------------------------------------------------------
# Hilfen: gefälschtes Propstack und Retell
# ---------------------------------------------------------------------------
class FakeAPIs:
    def __init__(self):
        self.contacts = {
            1: {"id": 1, "salutation": "ms", "first_name": "Anna", "last_name": "Weber", "name": "Anna Weber",
                "home_cell": "0151 23456789", "groups": []},
        }
        self.units = {10: {"id": 10, "title": {"value": "Helle 3-Zimmer-Wohnung in Wersten"}, "city": "Düsseldorf",
                           "broker_id": 7}}
        self.brokers = [{"id": 7, "salutation": "ms", "first_name": "Lisa", "last_name": "Matthijsen",
                         "name": "Lisa Matthijsen"}]
        self.inquiries = []
        self.posts, self.puts, self.calls, self.mails = [], [], [], []
        self.call_counter = 0

    def propstack(self, req: httpx.Request):
        p = req.url.path.replace("/v1", "")
        if req.method == "GET" and p == "/activities":
            cid = req.url.params.get("client_id")
            if cid:
                return httpx.Response(200, json={"data": getattr(self, "kontakt_anfragen", {}).get(int(cid), [])})
            return httpx.Response(200, json={"data": self.inquiries})
        if req.method == "GET" and p.startswith("/contacts/"):
            return httpx.Response(200, json=self.contacts[int(p.split("/")[-1])])
        if req.method == "GET" and p.startswith("/units/"):
            return httpx.Response(200, json=self.units[int(p.split("/")[-1])])
        if req.method == "GET" and p == "/brokers":
            return httpx.Response(200, json=self.brokers)
        if req.method == "POST" and p == "/messages":
            if getattr(self, "mail_fehler", False):
                return httpx.Response(403, json={"error": "forbidden"})
            self.mails.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True, "id": len(self.mails)})
        if req.method == "POST" and p == "/tasks":
            self.posts.append(json.loads(req.content))
            return httpx.Response(201, json={"id": len(self.posts)})
        if req.method == "PUT" and p.startswith("/contacts/"):
            self.puts.append(json.loads(req.content))
            return httpx.Response(200, json={"id": 1})
        return httpx.Response(404)

    def retell(self, req: httpx.Request):
        if req.method == "DELETE" and req.url.path.startswith("/v2/delete-call/"):
            self.geloescht = getattr(self, "geloescht", []) + [req.url.path.split("/")[-1]]
            return httpx.Response(204)
        if req.url.path == "/v2/create-phone-call":
            self.call_counter += 1
            self.calls.append(json.loads(req.content))
            return httpx.Response(201, json={"call_id": f"call{self.call_counter}"})
        return httpx.Response(404)


def make_bot(now, mode="live", **kw):
    apis = FakeAPIs()
    s = Settings()
    s.mode = mode
    s.propstack_api_key = "x"
    s.retell_api_key = "r"
    s.retell_agent_id = "agent"
    s.retell_from_number = "+4921100000"
    s.test_numbers = kw.get("test_numbers", [])
    s.inquiry_delay_min = 5
    s.default_broker_id = 0
    s.kampagne_mail_snippet_id = 0
    s.weekday_start, s.weekday_end, s.saturday_start, s.saturday_end = "09:00", "19:00", "10:00", "14:00"
    s.anfrage_rueckrufe = True
    s.kampagne_min_score = 0
    clock = {"now": now}
    ps = PropstackClient("x", "https://api.propstack.de/v1", dry=(mode == "dry"),
                         transport=httpx.MockTransport(apis.propstack))
    rt = RetellClient("r", transport=httpx.MockTransport(apis.retell))
    bot = Bot(s, DB(":memory:"), ps, rt, clock=lambda: clock["now"])
    return bot, apis, clock


def call_payload(call_id, job_id, reason="agent_hangup", data=None, voicemail=False, summary="Kurz gesprochen."):
    return {"call_id": call_id, "metadata": {"job_id": job_id}, "disconnection_reason": reason,
            "duration_ms": 120000, "call_status": "ended",
            "call_analysis": {"in_voicemail": voicemail, "call_summary": summary, "custom_analysis_data": data or {}}}


# Montag, 26.10.2026, 10:00 Uhr Berlin
MON10 = datetime(2026, 10, 26, 10, 0, tzinfo=BER)


# ---------------------------------------------------------------------------
# Telefonnummern und Anrede
# ---------------------------------------------------------------------------
def test_normalize_phone():
    assert normalize_phone("0151 23456789") == "+4915123456789"
    assert normalize_phone("0049 211 1234567") == "+492111234567"
    assert normalize_phone("+49 (0)211 1234567") == "+492111234567"
    assert normalize_phone("123") is None
    assert normalize_phone(None) is None


def test_pick_phone_prefers_mobile():
    assert pick_phone({"home_phone": "0211 1234567", "home_cell": "0151 23456789"}) == "+4915123456789"
    assert pick_phone({"office_phone": "kaputt"}) is None


def test_anrede_dativ():
    from app.logic import anrede_dativ
    assert anrede_dativ("Herr Kunzmann") == "Herrn Kunzmann"
    assert anrede_dativ("Herrn Kunzmann") == "Herrn Kunzmann"
    assert anrede_dativ("Frau Weber") == "Frau Weber"
    assert anrede_dativ("Tom Meyer") == "Tom Meyer"


def test_anrede():
    assert anrede("ms", "Anna", "Weber") == "Frau Weber"
    assert anrede("mr", "Tom", "Meyer") == "Herr Meyer"
    assert anrede(None, "Tom", "Meyer") == "Tom Meyer"
    assert anrede(None, None, None, "Kunde") == "Kunde"


# ---------------------------------------------------------------------------
# Anrufzeiten
# ---------------------------------------------------------------------------
def test_window_weekday_and_sunday():
    w = CallWindow()
    assert w.is_open(MON10)
    assert not w.is_open(datetime(2026, 10, 26, 8, 59, tzinfo=BER))
    assert not w.is_open(datetime(2026, 10, 26, 19, 0, tzinfo=BER))
    assert not w.is_open(datetime(2026, 10, 25, 12, 0, tzinfo=BER))  # Sonntag
    assert w.is_open(datetime(2026, 10, 31, 11, 0, tzinfo=BER))      # Samstag
    assert not w.is_open(datetime(2026, 10, 31, 15, 0, tzinfo=BER))


def test_window_holiday_nrw():
    w = CallWindow()
    allerheiligen = datetime(2026, 11, 1, 11, 0, tzinfo=BER)  # Sonntag + Feiertag
    assert not w.is_open(allerheiligen)
    weihnachten = datetime(2026, 12, 25, 11, 0, tzinfo=BER)
    assert not w.is_open(weihnachten)
    assert w.next_open(weihnachten).date().isoformat() == "2026-12-28"


def test_next_open_evening_goes_to_next_morning():
    w = CallWindow()
    nxt = w.next_open(datetime(2026, 10, 26, 20, 0, tzinfo=BER))
    assert nxt.astimezone(BER) == datetime(2026, 10, 27, 9, 0, tzinfo=BER)
    sat_evening = w.next_open(datetime(2026, 10, 31, 15, 0, tzinfo=BER))
    assert sat_evening.astimezone(BER) == datetime(2026, 11, 2, 9, 0, tzinfo=BER)  # über Sonntag/Allerheiligen


# ---------------------------------------------------------------------------
# Ergebnis bestimmen
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("reason,kind", [
    ("dial_no_answer", "retry"), ("dial_busy", "retry"), ("voicemail_reached", "retry"),
    ("invalid_destination", "invalid"), ("credit_exhausted", "tech"), ("agent_hangup", "talked"),
])
def test_classify_reasons(reason, kind):
    assert classify_call({"disconnection_reason": reason}).kind == kind


def test_classify_voicemail_flag_and_dnc():
    assert classify_call({"disconnection_reason": "agent_hangup", "call_analysis": {"in_voicemail": True}}).kind == "retry"
    r = classify_call({"disconnection_reason": "user_requested_dnc"})
    assert (r.kind, r.ergebnis) == ("talked", "nicht_anrufen")
    r = classify_call({"disconnection_reason": "user_hangup",
                       "call_analysis": {"custom_analysis_data": {"ergebnis": "qualifiziert", "nicht_mehr_anrufen": "true"}}})
    assert r.ergebnis == "nicht_anrufen"
    assert classify_call({"disconnection_reason": "user_hangup",
                          "call_analysis": {"custom_analysis_data": {"ergebnis": "quatsch"}}}).ergebnis == "unklar"


# ---------------------------------------------------------------------------
# Schreibplan nach Leitfaden
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("erg,task,group", [
    ("qualifiziert", True, "group_qualifiziert"),
    ("interesse_ohne_termin", True, None),
    ("rueckruf_gewuenscht", True, None),
    ("kein_interesse", False, "group_kein_interesse"),
    ("nicht_anrufen", False, "group_nicht_anrufen"),
    ("falsche_person", True, None),
    ("unklar", True, None),
    ("nicht_erreicht", False, None),
])
def test_plan_matches_leitfaden(erg, task, group):
    p = build_plan(erg, now=MON10, window=CallWindow())
    assert bool(p.tasks) == task
    assert p.add_group_keys == ([group] if group else [])
    assert p.note_body


def test_plan_qualified_due_two_hours_and_extras():
    p = build_plan("qualifiziert", now=MON10, window=CallWindow(),
                   data={"finanzierungspartner_ok": True, "verkaeufer_ansprache_ok": "true",
                         "besichtigung_wunschzeiten": "Donnerstag ab 17 Uhr", "nutzung": "selbstnutzung"})
    assert p.tasks[0].due == MON10 + timedelta(hours=2)
    assert set(p.add_group_keys) == {"group_qualifiziert", "group_finanzierung_ok", "group_verkaeufer_lead"}
    assert len(p.tasks) == 3
    assert "Donnerstag ab 17 Uhr" in p.note_body and "Selbstnutzung" in p.note_body
    assert "NICHT bestätigt" in p.note_body


def test_plan_escapes_html():
    p = build_plan("unklar", now=MON10, window=CallWindow(), summary="<script>x</script>")
    assert "<script>" not in p.note_body


def test_plan_task_due_after_hours_moves_to_morning():
    evening = datetime(2026, 10, 26, 18, 30, tzinfo=BER)
    p = build_plan("qualifiziert", now=evening, window=CallWindow())
    assert p.tasks[0].due.astimezone(BER) == datetime(2026, 10, 27, 10, 0, tzinfo=BER)


# ---------------------------------------------------------------------------
# Webhook-Signatur
# ---------------------------------------------------------------------------
def test_signature():
    body, key, ts = '{"a":1}', "secret", 1_800_000_000_000
    d = hmac.new(key.encode(), (body + str(ts)).encode(), hashlib.sha256).hexdigest()
    assert verify_retell_signature(body, key, f"v={ts},d={d}", now_ms=ts + 1000)
    assert not verify_retell_signature(body, key, f"v={ts},d={d}", now_ms=ts + 6 * 60 * 1000)  # zu alt
    assert not verify_retell_signature(body + " ", key, f"v={ts},d={d}", now_ms=ts)
    assert not verify_retell_signature(body, key, None)


# ---------------------------------------------------------------------------
# Kompletter Ablauf
# ---------------------------------------------------------------------------
def _inquiry(aid=100, created=MON10):
    return {"id": aid, "client_ids": [1], "property_ids": [10], "broker_id": 7,
            "created_at": created.isoformat()}


def test_first_poll_ignores_backlog():
    bot, apis, clock = make_bot(MON10)
    apis.inquiries = [_inquiry()]
    assert bot.poll_inquiries() == 0
    assert bot.db.recent_jobs() == []


def test_full_flow_qualified():
    bot, apis, clock = make_bot(MON10)
    bot.poll_inquiries()
    apis.inquiries = [_inquiry(created=MON10 + timedelta(minutes=1))]
    clock["now"] = MON10 + timedelta(minutes=3)
    assert bot.poll_inquiries() == 1
    assert bot.tick() == 0  # 5 Minuten Wartezeit noch nicht vorbei
    clock["now"] = MON10 + timedelta(minutes=7)
    assert bot.tick() == 1
    call = apis.calls[0]
    assert call["to_number"] == "+4915123456789"
    assert call["retell_llm_dynamic_variables"]["kunde_anrede"] == "Frau Weber"
    assert call["retell_llm_dynamic_variables"]["makler_name"] == "Frau Matthijsen"
    assert "Wersten" in call["retell_llm_dynamic_variables"]["objekt_titel"]

    job = bot.db.recent_jobs()[0]
    res = bot.handle_call(call_payload("call1", job["id"], data={"ergebnis": "qualifiziert",
                                                                   "finanzierungspartner_ok": True}))
    assert res == "qualifiziert"
    notes = [p for p in apis.posts if not p["task"].get("is_reminder")]
    tasks = [p for p in apis.posts if p["task"].get("is_reminder")]
    assert len(notes) == 1 and len(tasks) == 2
    assert tasks[0]["task"]["broker_id"] == 7
    assert apis.puts[0]["client"]["add_group_ids"] == [G["q"], G["f"]]
    # Webhook doppelt -> nichts doppelt geschrieben
    assert bot.handle_call(call_payload("call1", job["id"])) == "doppelt"
    assert len(apis.posts) == 3


def test_retry_three_times_then_not_reached():
    bot, apis, clock = make_bot(MON10)
    job_id = bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    clock["now"] = MON10 + timedelta(minutes=6)
    for i in range(1, 4):
        assert bot.tick() == 1, f"Versuch {i}"
        res = bot.handle_call(call_payload(f"call{i}", job_id, reason="dial_no_answer"))
        job = bot.db.get_job(job_id)
        if i < 3:
            assert res == "erneut"
            clock["now"] = datetime.fromisoformat(job["next_attempt_at"]) + timedelta(seconds=1)
        else:
            assert res == "nicht_erreicht"
    assert len(apis.calls) == 3
    assert not any(p["task"].get("is_reminder") for p in apis.posts)  # keine Aufgabe bei "nicht erreicht"
    assert apis.puts == []


def test_no_second_call_after_conversation():
    bot, apis, clock = make_bot(MON10)
    job_id = bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    clock["now"] = MON10 + timedelta(minutes=6)
    bot.tick()
    bot.handle_call(call_payload("call1", job_id, data={"ergebnis": "interesse_ohne_termin"}))
    # neue Anfrage zum selben Objekt -> nicht erneut anrufen
    bot.enqueue(activity_id=2, client_id=1, property_id=10, broker_id=7, created=clock["now"])
    assert bot.db.recent_jobs()[0]["status"] == "skipped"


def test_do_not_call_blocks_number():
    bot, apis, clock = make_bot(MON10)
    job_id = bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    clock["now"] = MON10 + timedelta(minutes=6)
    bot.tick()
    assert bot.handle_call(call_payload("call1", job_id, reason="user_requested_dnc")) == "nicht_anrufen"
    assert apis.puts[0]["client"]["add_group_ids"] == [G["n"]]
    assert bot.db.is_blocked("+4915123456789")
    bot.enqueue(activity_id=2, client_id=1, property_id=99, broker_id=7, created=clock["now"])
    assert "Sperrliste" in bot.db.recent_jobs()[0]["note"]


def test_skip_contact_with_merkmal_nicht_anrufen():
    bot, apis, clock = make_bot(MON10)
    apis.contacts[1]["groups"] = [{"id": G["n"], "name": "KI: nicht anrufen"}]
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    assert bot.db.recent_jobs()[0]["status"] == "skipped"


def test_no_phone_writes_note_and_skips():
    bot, apis, clock = make_bot(MON10)  # live
    apis.contacts[1]["home_cell"] = None
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    assert bot.db.recent_jobs()[0]["status"] == "skipped"
    assert "keine gültige Telefonnummer" in apis.posts[0]["task"]["title"]


def test_test_mode_only_calls_allowlisted():
    bot, apis, clock = make_bot(MON10, mode="test", test_numbers=["+491700000000"])
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    assert "TEST_NUMBERS" in bot.db.recent_jobs()[0]["note"]
    bot2, apis2, clock2 = make_bot(MON10, mode="test", test_numbers=["+4915123456789"])
    bot2.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    assert bot2.db.recent_jobs()[0]["status"] == "pending"


def test_dry_mode_calls_nobody_writes_nothing():
    bot, apis, clock = make_bot(MON10, mode="dry")
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    clock["now"] = MON10 + timedelta(minutes=6)
    bot.tick()
    assert apis.calls == [] and apis.posts == [] and apis.puts == []


def test_no_calls_outside_window():
    sunday = datetime(2026, 10, 25, 12, 0, tzinfo=BER)
    bot, apis, clock = make_bot(sunday)
    job_id = bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=sunday)
    assert bot.tick() == 0
    job = bot.db.get_job(job_id)
    assert datetime.fromisoformat(job["next_attempt_at"]).astimezone(BER) >= datetime(2026, 10, 26, 9, 0, tzinfo=BER)


def test_parallel_limit():
    bot, apis, clock = make_bot(MON10)
    apis.contacts[2] = dict(apis.contacts[1], id=2, home_cell="0151 99999999")
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    bot.enqueue(activity_id=2, client_id=2, property_id=10, broker_id=7, created=MON10)
    clock["now"] = MON10 + timedelta(minutes=6)
    assert bot.tick() == 1
    assert bot.tick() == 0  # erst wenn der erste fertig ist


def test_no_phone_in_test_mode_writes_nothing():
    bot, apis, clock = make_bot(MON10, mode="test", test_numbers=["+491700000000"])
    apis.contacts[1]["home_cell"] = None
    bot.enqueue(activity_id=1, client_id=1, property_id=10, broker_id=7, created=MON10)
    assert bot.db.recent_jobs()[0]["status"] == "skipped"
    assert apis.posts == []


def test_lenz_schwabing_interest_creates_task():
    from app.logic import build_plan, CallWindow
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 10, 26, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    plan = build_plan("interesse_ohne_termin", now=now, window=CallWindow(),
                      data={"nutzung": "kapitalanlage", "lenz_schwabing_interesse": True})
    assert any("Lenz Schwabing" in t.title for t in plan.tasks)
    assert "Infos Lenz Schwabing gewünscht: ja" in plan.note_body
    plan2 = build_plan("nicht_anrufen", now=now, window=CallWindow(), data={"lenz_schwabing_interesse": True})
    assert not any("Lenz" in t.title for t in plan2.tasks)


def test_note_hides_unclear_and_undiscussed_fields():
    from app.logic import build_plan, CallWindow
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 10, 26, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    plan = build_plan("interesse_ohne_termin", now=now, window=CallWindow(), data={
        "interesse_aktuell": "ja", "nutzung": "unklar", "finanzierung": "unklar",
        "finanzierungspartner_ok": False, "eigene_immobilie_verkaufen": "unklar",
        "verkaeufer_ansprache_ok": False})
    body = plan.note_body
    assert "Interesse noch aktuell: ja" in body
    assert "unklar" not in body and "Finanzierungspartner" not in body and "Verkauf der eigenen" not in body
    plan2 = build_plan("interesse_ohne_termin", now=now, window=CallWindow(), data={
        "finanzierung": "offen", "finanzierungspartner_ok": False})
    assert "Kontakt Finanzierungspartner gewünscht: nein" in plan2.note_body


# ---------------------------------------------------------------------------
# Neubauprojekt Lenz Schwabing
# ---------------------------------------------------------------------------
def test_gespraechsart_by_title_and_id():
    from app.logic import gespraechsart
    assert gespraechsart({"title": {"value": "Lenz Schwabing – Apartments"}}, 99, []) == "neubau_schwabing"
    assert gespraechsart({"title": "Helle 3-Zimmer-Wohnung"}, 55, [55]) == "neubau_schwabing"
    assert gespraechsart({"title": "Helle 3-Zimmer-Wohnung"}, 55, []) == "bestand"
    assert gespraechsart(None, None, []) == "bestand"


def test_schwabing_call_gets_variable_and_writes_beratung_task():
    bot, apis, clock = make_bot(MON10)
    apis.units[10] = {"id": 10, "title": {"value": "Lenz Schwabing"}, "city": "München", "broker_id": 7}
    bot.poll_inquiries()
    apis.inquiries = [_inquiry(created=MON10 + timedelta(minutes=1))]
    clock["now"] = MON10 + timedelta(minutes=7)
    bot.poll_inquiries()
    assert bot.tick() == 1
    assert apis.calls[0]["retell_llm_dynamic_variables"]["gespraechsart"] == "neubau_schwabing"
    job = bot.db.recent_jobs()[0]
    res = bot.handle_call(call_payload("call1", job["id"], data={
        "ergebnis": "qualifiziert", "nutzung": "kapitalanlage", "immobilien_im_bestand": "ja",
        "preisrahmen_passt": "ja", "lenz_schwabing_interesse": True, "beratung_wunschzeiten": "Dienstag ab 18 Uhr"}))
    assert res == "qualifiziert"
    titles = [p["task"]["title"] for p in apis.posts]
    assert "KI-Rückruf: Lenz Schwabing: Qualifiziert – Beratungsgespräch gewünscht" in titles
    assert "Lenz Schwabing: Beratungsgespräch vereinbaren" in titles
    assert "Lenz Schwabing: Beispielrechnung an Interessent schicken" in titles
    body = apis.posts[0]["task"]["body"]
    assert "Wunschzeiten Beratungsgespräch: Dienstag ab 18 Uhr" in body
    assert "Beispielrechnung gewünscht: ja" in body
    assert "Terminwunsch für das Beratungsgespräch ist noch NICHT bestätigt" in body


def test_bestand_call_has_bestand_variable():
    bot, apis, clock = make_bot(MON10)
    bot.poll_inquiries()
    apis.inquiries = [_inquiry(created=MON10 + timedelta(minutes=1))]
    clock["now"] = MON10 + timedelta(minutes=7)
    bot.poll_inquiries()
    bot.tick()
    assert apis.calls[0]["retell_llm_dynamic_variables"]["gespraechsart"] == "bestand"


def test_prompt_has_both_parts():
    from app.retell_agent import PROMPT, ANALYSIS_FIELDS
    assert "TEIL A: Bestandsobjekt" in PROMPT and "TEIL B: Neubauprojekt Lenz Schwabing" in PROMPT
    assert "{{gespraechsart}}" in PROMPT
    names = {f["name"] for f in ANALYSIS_FIELDS}
    assert {"immobilien_im_bestand", "preisrahmen_passt", "beratung_wunschzeiten"} <= names


def test_bestand_call_with_schwabing_pitch_goes_to_schwabing_broker():
    bot, apis, clock = make_bot(MON10)
    bot.s.schwabing_broker_id = 99
    bot.poll_inquiries()
    apis.inquiries = [_inquiry(created=MON10 + timedelta(minutes=1))]
    clock["now"] = MON10 + timedelta(minutes=7)
    bot.poll_inquiries()
    bot.tick()
    job = bot.db.recent_jobs()[0]
    bot.handle_call(call_payload("call1", job["id"], data={
        "ergebnis": "qualifiziert", "nutzung": "selbstnutzung", "lenz_schwabing_angesprochen": True,
        "lenz_schwabing_interesse": True, "beratung_wunschzeiten": "Freitag 10 Uhr"}))
    tasks = {p["task"]["title"]: p["task"].get("broker_id") for p in apis.posts if p["task"].get("is_reminder")}
    assert tasks["Lenz Schwabing: Beratungsgespräch vereinbaren"] == 99
    assert tasks["Lenz Schwabing: Beispielrechnung an Interessent schicken"] == 99
    assert tasks["Rückruf Interessent – Qualifiziert – Besichtigung gewünscht"] == 7
    body = [p for p in apis.posts if not p["task"].get("is_reminder")][0]["task"]["body"]
    assert "Infos Lenz Schwabing gewünscht: ja" in body and "Lenz Schwabing vorgestellt: ja" in body


# ---------------------------------------------------------------------------
# Kampagne
# ---------------------------------------------------------------------------
def _kampagne_bot(n=6, **kw):
    bot, apis, clock = make_bot(MON10, **kw)
    for i in range(2, 2 + n):
        apis.contacts[i] = {"id": i, "salutation": "mr", "first_name": "K", "last_name": f"Kunde{i}",
                            "name": f"K Kunde{i}", "home_cell": f"0151 1234567{i}", "groups": []}
    apis.brokers.append({"id": 208152, "salutation": "mr", "first_name": "Marco", "last_name": "Kunzmann",
                         "name": "Marco Kunzmann"})
    bot.s.schwabing_broker_id = 208152
    bot.db.kampagne_add(list(range(2, 2 + n)))
    return bot, apis, clock


def test_kampagne_paused_does_nothing():
    bot, apis, clock = _kampagne_bot()
    assert bot.feed_campaign() == 0


def test_kampagne_buffer_daily_limit_and_schwabing_call():
    bot, apis, clock = _kampagne_bot(n=6)
    bot.s.kampagne_tageslimit = 4
    bot.s.kampagne_puffer = 3
    bot.set_kampagne_aktiv(True)
    assert bot.feed_campaign() == 3          # Puffer
    assert bot.feed_campaign() == 0          # Puffer voll
    assert bot.tick() == 1
    call = apis.calls[0]
    v = call["retell_llm_dynamic_variables"]
    assert v["gespraechsart"] == "neubau_schwabing" and v["makler_vollname"] == "Marco Kunzmann"
    assert v["anlass"] == "kampagne" and v["kampagne_mail"] == "nein"
    job = [j for j in bot.db.recent_jobs() if j["status"] == "calling"][0]
    bot.handle_call(call_payload("call1", job["id"], data={"ergebnis": "kein_interesse"}))
    assert bot.feed_campaign() == 1          # Tageslimit 4 erreicht
    assert bot.feed_campaign() == 0
    clock["now"] = MON10 + timedelta(days=1)
    for j in bot.db.recent_jobs():
        if j["status"] in ("pending", "calling"):
            bot.db.update_job(j["id"], status="done", outcome="kein_interesse")
    assert bot.feed_campaign() == 2          # neuer Tag, Rest der Liste
    stats = bot.db.kampagne_stats()
    assert stats["eingeplant"] == 6 and stats.get("offen", 0) == 0


def test_kampagne_test_mode_skips_unlisted_numbers():
    bot, apis, clock = _kampagne_bot(n=2, mode="test", test_numbers=["+4915112345672"])
    bot.set_kampagne_aktiv(True)
    assert bot.feed_campaign() == 1
    stats = bot.db.kampagne_stats()
    assert stats["eingeplant"] == 1 and stats["uebersprungen"] == 1


def test_kampagne_import_ignores_duplicates_and_tracks_cost():
    bot, apis, clock = _kampagne_bot(n=2)
    assert bot.db.kampagne_add([2, 3, 99]) == 1
    bot.handle_call({"call_id": "x", "metadata": {"demo": True}, "call_cost": {"combined_cost": 27.2}})
    assert round(bot.db.cost("2026-10"), 1) == 27.2


def test_calls_are_logged_for_overview():
    bot, apis, clock = make_bot(MON10)
    bot.poll_inquiries()
    apis.inquiries = [_inquiry(created=MON10 + timedelta(minutes=1))]
    clock["now"] = MON10 + timedelta(minutes=7)
    bot.poll_inquiries()
    bot.tick()
    job = bot.db.recent_jobs()[0]
    bot.handle_call(call_payload("call1", job["id"], data={"ergebnis": "qualifiziert", "besichtigung_wunschzeiten": "Do 17 Uhr"},
                                 summary="Will besichtigen."))
    bot.handle_call({"call_id": "demo1", "metadata": {"demo": True}, "disconnection_reason": "user_hangup",
                     "call_analysis": {"custom_analysis_data": {"ergebnis": "kein_interesse"}, "call_summary": "Test."},
                     "retell_llm_dynamic_variables": {"kunde_anrede": "Herr Kunzmann", "gespraechsart": "neubau_schwabing"}})
    rows = {r["call_id"]: dict(r) for r in bot.db.calls()}
    assert rows["call1"]["ergebnis"] == "qualifiziert" and rows["call1"]["client_id"] == 1 and not rows["call1"]["test"]
    assert "Do 17 Uhr" in rows["call1"]["data_json"] and rows["call1"]["summary"] == "Will besichtigen."
    assert rows["demo1"]["test"] == 1 and rows["demo1"]["name"] == "Herr Kunzmann" and rows["demo1"]["ergebnis"] == "kein_interesse"


def test_kampagne_remove_internal():
    bot, apis, clock = _kampagne_bot(n=3)
    assert bot.db.kampagne_remove([2, 99], "intern") == 1
    bot.set_kampagne_aktiv(True)
    assert bot.feed_campaign() == 2


# ---------------------------------------------------------------------------
# Kampagne: Auswahl der Kontakte und Mail-Vorlauf
# ---------------------------------------------------------------------------
from app.logic import kampagne_ausschluss, kampagne_score, kontakt_email  # noqa: E402


def _kontakt(i, **kw):
    c = {"id": i, "salutation": "mr", "first_name": "Max", "last_name": f"Muster{i}", "name": f"Max Muster{i}",
         "home_cell": f"0151 2345{i:04d}", "email": f"max{i}@example.com", "groups": [],
         "created_at": "2021-01-10T10:00:00+01:00", "last_contact_at": "2022-01-10T10:00:00+01:00"}
    c.update(kw)
    return c


def test_ausschluss_gruende():
    sperre = {G["n"]}
    ok = _kontakt(1)
    assert kampagne_ausschluss(ok, sperr_gruppen=sperre, braucht_mail=True) is None
    assert kampagne_ausschluss(_kontakt(2, is_company=True), sperr_gruppen=sperre, braucht_mail=True) == "Firmenkontakt"
    assert "Telefon" in kampagne_ausschluss(_kontakt(3, home_cell="123"), sperr_gruppen=sperre, braucht_mail=True)
    assert "E-Mail" in kampagne_ausschluss(_kontakt(4, email=""), sperr_gruppen=sperre, braucht_mail=True)
    assert kampagne_ausschluss(_kontakt(4, email=""), sperr_gruppen=sperre, braucht_mail=False) is None
    assert "abgemeldet" in kampagne_ausschluss(_kontakt(5, newsletter_unsubscribed=True), sperr_gruppen=sperre, braucht_mail=True)
    assert "nicht anrufen" in kampagne_ausschluss(_kontakt(6, groups=[{"id": G["n"]}]), sperr_gruppen=sperre, braucht_mail=True)
    assert "archiviert" in kampagne_ausschluss(_kontakt(7, archived=True), sperr_gruppen=sperre, braucht_mail=True)
    assert "widerrufen" in kampagne_ausschluss(_kontakt(8, gdpr_status=3), sperr_gruppen=sperre, braucht_mail=True)
    assert kontakt_email({"email": None, "emails": ["a@b.de"]}) == "a@b.de"


def test_score_frische_kapitalanleger_vorn():
    now = datetime(2026, 12, 7, 9, 0, tzinfo=BER)
    alt = _kontakt(1, created_at="2019-03-01T10:00:00+01:00", last_contact_at="2020-05-01T10:00:00+02:00")
    frisch = _kontakt(2, created_at="2026-09-01T10:00:00+02:00", last_contact_at="2026-11-20T10:00:00+01:00",
                      groups=[{"id": 5, "name": "Kapitalanleger neu"}], rating=2)
    s_alt, _ = kampagne_score(alt, now)
    s_frisch, warum = kampagne_score(frisch, now)
    assert s_frisch > s_alt + 40
    assert "Kapitalanleger" in warum
    assert kampagne_score({"id": 3}, now)[0] == 0


def _mail_bot(now, n=6, **kw):
    bot, apis, clock = make_bot(now, **kw)
    bot.s.kampagne_mail_snippet_id = 77
    bot.s.kampagne_tageslimit = 3
    bot.s.kampagne_puffer = 2
    bot.s.schwabing_broker_id = 208152
    apis.brokers.append({"id": 208152, "salutation": "mr", "first_name": "Marco", "last_name": "Kunzmann",
                         "name": "Marco Kunzmann"})
    for i in range(1, n + 1):
        # je höher die Nummer, desto frischer der Kontakt
        apis.contacts[100 + i] = _kontakt(100 + i, last_contact_at=f"202{i}-06-01T10:00:00+02:00")
    bot.db.kampagne_add([100 + i for i in range(1, n + 1)])
    bot.set_kampagne_aktiv(True)
    return bot, apis, clock


def test_bewertung_sortiert_aus_und_vergibt_punkte():
    now = datetime(2026, 12, 7, 8, 0, tzinfo=BER)
    bot, apis, _ = _mail_bot(now)
    apis.contacts[103]["is_company"] = True
    assert bot.score_campaign() == 6
    assert bot.db.kampagne_row(103)["status"] == "aussortiert"
    assert bot.db.kampagne_row(103)["grund"] == "Firmenkontakt"
    assert bot.db.kampagne_row(106)["score"] > bot.db.kampagne_row(101)["score"]
    assert bot.db.kampagne_unbewertet_anzahl() == 0
    assert [r["client_id"] for r in bot.db.kampagne_next(2)] == [106, 105]


def test_mail_vorlauf_erst_mail_dann_anruf_am_nachmittag():
    now = datetime(2026, 12, 7, 8, 30, tzinfo=BER)  # Montag
    bot, apis, clock = _mail_bot(now)
    assert bot.mail_campaign() == 0          # noch nichts bewertet
    bot.score_campaign()
    assert bot.mail_campaign() == 0          # vor 9 Uhr
    clock["now"] = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    assert bot.mail_campaign() == 3          # Tageslimit, die besten zuerst
    assert [m["message"]["client_ids"][0] for m in apis.mails] == [106, 105, 104]
    m = apis.mails[0]["message"]
    assert m["snippet_id"] == 77 and m["broker_id"] == 208152 and m["to"] == ["max106@example.com"]
    assert bot.mail_campaign() == 0          # heute nichts mehr
    assert bot.feed_campaign() == 0          # vor 15 Uhr kein Anruf
    clock["now"] = datetime(2026, 12, 7, 15, 2, tzinfo=BER)
    assert bot.mail_campaign() == 0          # nach 15 Uhr keine Mails mehr
    assert bot.feed_campaign() == 2          # Puffer
    assert bot.tick() == 1
    v = apis.calls[0]["retell_llm_dynamic_variables"]
    assert v["kampagne_mail"] == "ja" and v["anlass"] == "kampagne" and v["gespraechsart"] == "neubau_schwabing"
    assert "nur eine KI" in v["einstieg"] and "Spreche ich mit" not in v["einstieg"]
    assert apis.calls[0]["metadata"]["client_id"] == 106
    assert bot.db.kampagne_row(101)["status"] == "offen"   # hat keine Mail, wird nicht angerufen


def test_mail_vorlauf_reste_am_naechsten_morgen_und_neues_paket():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, clock = _mail_bot(now)
    bot.score_campaign()
    assert bot.mail_campaign() == 3
    clock["now"] = datetime(2026, 12, 8, 9, 10, tzinfo=BER)
    assert bot.mail_campaign() == 3                         # neues Tagespaket
    assert len(apis.mails) == 6
    assert bot.feed_campaign() == 2                         # Reste von gestern schon morgens
    eingeplant = [r["client_id"] for r in bot.db.q("SELECT client_id FROM kampagne WHERE status='eingeplant'")]
    assert set(eingeplant) <= {106, 105, 104}


def test_absage_zwischen_mail_und_anruf_wird_beachtet():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, clock = _mail_bot(now)
    bot.score_campaign()
    bot.mail_campaign()
    apis.contacts[106]["groups"] = [{"id": G["n"]}]          # hat per Mail abgesagt
    clock["now"] = datetime(2026, 12, 7, 15, 5, tzinfo=BER)
    bot.feed_campaign()
    assert bot.db.kampagne_row(106)["status"] == "uebersprungen"
    bot.tick()
    assert all(c["metadata"]["client_id"] != 106 for c in apis.calls)


def test_mail_vorlauf_im_testmodus_nur_testnummern():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, _ = _mail_bot(now, mode="test", test_numbers=["+4915123450106"])
    bot.score_campaign()
    assert bot.mail_campaign() == 1
    assert apis.mails[0]["message"]["to"] == ["max106@example.com"]
    assert bot.db.kampagne_row(105)["status"] == "uebersprungen"


def test_mailfehler_stoppt_versand_ohne_kontakte_zu_verbrennen():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, _ = _mail_bot(now)
    bot.score_campaign()
    apis.mail_fehler = True
    assert bot.mail_campaign() == 0
    assert "403" in bot.db.get_state("kampagne_mail_fehler")
    assert bot.db.kampagne_stats().get("offen") == 6


def test_min_score_haelt_schwache_kontakte_zurueck():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, _ = _mail_bot(now)
    bot.score_campaign()
    bot.s.kampagne_min_score = bot.db.kampagne_row(105)["score"]
    bot.s.kampagne_tageslimit = 10
    assert bot.mail_campaign() == 2
    assert {m["message"]["client_ids"][0] for m in apis.mails} == {106, 105}


def test_ohne_snippet_bleibt_alter_ablauf_aber_beste_zuerst():
    now = datetime(2026, 12, 7, 10, 0, tzinfo=BER)
    bot, apis, _ = _mail_bot(now)
    bot.s.kampagne_mail_snippet_id = 0
    bot.score_campaign()
    assert bot.mail_campaign() == 0
    assert bot.feed_campaign() == 2
    assert bot.db.kampagne_row(106)["status"] == "eingeplant"
    assert not apis.mails


# ---------------------------------------------------------------------------
# Auswahl nach bisherigen Anfragen: München, niedrige Rendite, Privatpersonen
# ---------------------------------------------------------------------------
from app.logic import anfragen_signale, einheit_in_muenchen, einheit_rendite  # noqa: E402


def test_einheit_rendite_aus_feld_faktor_oder_miete():
    assert einheit_rendite({"yield_actual": {"value": "3,2"}}) == pytest.approx(3.2)
    assert einheit_rendite({"price_multiplier": 28}) == pytest.approx(100 / 28)
    assert einheit_rendite({"price": {"value": 400000}, "rental_income": {"value": 14000}}) == pytest.approx(3.5)
    assert einheit_rendite({"price": 400000, "rental_income": 1200}) == pytest.approx(3.6)   # Monatsmiete
    assert einheit_rendite({"price": {"value": 400000}}) is None
    assert einheit_in_muenchen({"city": "München"}) and einheit_in_muenchen({"zip_code": {"value": "80804"}})
    assert not einheit_in_muenchen({"city": "Düsseldorf", "zip_code": "40213"})


def test_signale_und_punkte_muenchen_und_niedrige_rendite():
    now = datetime(2026, 12, 7, 9, 0, tzinfo=BER)
    muc = {"city": "München", "marketing_type": "BUY", "price": 520000, "price_multiplier": 31}
    dus = {"city": "Düsseldorf", "marketing_type": "BUY", "price": 300000, "yield_actual": 6.1}
    miete = {"city": "München", "marketing_type": "RENT"}
    s_muc = anfragen_signale([muc])
    assert s_muc["muenchen"] and s_muc["min_rendite"] == pytest.approx(100 / 31) and s_muc["max_preis"] == 520000
    assert not anfragen_signale([miete])["muenchen"]          # Mietanfragen zählen nicht
    basis = _kontakt(1)
    p_muc, warum = kampagne_score(basis, now, s_muc)
    p_dus, _ = kampagne_score(basis, now, anfragen_signale([dus]))
    p_ohne, _ = kampagne_score(basis, now, anfragen_signale([]))
    assert p_muc == p_ohne + 60 and p_dus == p_ohne      # 6,1 % Rendite bringt keine Punkte
    assert "München" in warum and "Rendite" in warum
    p_firma, w = kampagne_score(_kontakt(2, company="Muster Invest GmbH"), now, s_muc)
    assert p_firma == p_muc - 15 and "Firma" in w


def test_bewertung_liest_anfragen_und_bewertet_bei_neuen_regeln_neu():
    now = datetime(2026, 12, 7, 8, 0, tzinfo=BER)
    bot, apis, _ = _mail_bot(now)
    apis.units[900] = {"id": 900, "city": "München", "zip_code": "80804", "marketing_type": "BUY",
                       "price": {"value": 480000}, "yield_actual": {"value": 3.1}}
    apis.kontakt_anfragen = {101: [{"id": 1, "property_ids": [900]}]}
    bot.score_campaign()
    # 101 ist der älteste Kontakt, steht wegen der München-Anfrage aber ganz vorn
    assert bot.db.kampagne_next(1)[0]["client_id"] == 101
    assert "München" in bot.db.kampagne_row(101)["grund"]
    bot.db.set_state("score_version", "alt")
    apis.contacts[102]["is_company"] = True
    bot.score_campaign()
    assert bot.db.kampagne_row(102)["status"] == "aussortiert"
    assert bot.db.kampagne_unbewertet_anzahl() == 0


def test_budget_pausiert_kampagne_nach_100_dollar_und_start_gibt_neu_frei():
    now = datetime(2026, 12, 7, 9, 5, tzinfo=BER)
    bot, apis, clock = _mail_bot(now)
    bot.s.kampagne_budget_usd = 100
    bot.set_kampagne_aktiv(True)
    bot.score_campaign()
    assert bot.mail_campaign() == 3
    clock["now"] = datetime(2026, 12, 7, 15, 5, tzinfo=BER)
    bot.feed_campaign()
    bot.tick()
    job = [j for j in bot.db.recent_jobs() if j["status"] == "calling"][0]
    payload = call_payload("call1", job["id"], data={"ergebnis": "kein_interesse"})
    payload["call_cost"] = {"combined_cost": 10050}          # 100,50 $ in Cent
    bot.handle_call(payload)
    assert bot.budget_erreicht()
    clock["now"] = datetime(2026, 12, 8, 9, 5, tzinfo=BER)
    assert bot.mail_campaign() == 0                         # kein neues Tagespaket
    assert bot.kampagne_aktiv()                             # wer seine Mail hat, wird noch angerufen
    for _ in range(6):
        bot.feed_campaign()
        for j in bot.db.recent_jobs():
            if j["status"] in ("pending", "calling"):
                bot.db.update_job(j["id"], status="done", outcome="kein_interesse")
    assert not bot.kampagne_aktiv()
    assert "Budget" in bot.db.get_state("kampagne_pause_grund")
    bot.set_kampagne_aktiv(True)                            # Marco startet neu: weitere 100 $
    assert not bot.budget_erreicht() and bot.mail_campaign() == 3


def test_live_ohne_anfrage_rueckrufe_ruft_nur_kampagne_an():
    bot, apis, clock = make_bot(MON10)
    bot.s.anfrage_rueckrufe = False
    bot.db.set_state("last_poll", (MON10 - timedelta(minutes=5)).isoformat())
    apis.inquiries = [{"id": 501, "client_ids": [1], "property_ids": [10], "created_at": MON10.isoformat()}]
    assert bot.poll_inquiries() == 0
    assert not bot.db.job_exists(501)


def test_standard_anruffenster_nur_werktags_1730_bis_1900():
    s = Settings()
    w = CallWindow(s.timezone, s.weekday_start, s.weekday_end, s.saturday_start, s.saturday_end)
    assert not w.is_open(datetime(2026, 12, 9, 9, 0, tzinfo=BER))      # Mittwochmorgen
    assert not w.is_open(datetime(2026, 12, 9, 17, 29, tzinfo=BER))
    assert w.is_open(datetime(2026, 12, 9, 17, 30, tzinfo=BER))
    assert w.is_open(datetime(2026, 12, 9, 18, 59, tzinfo=BER))
    assert not w.is_open(datetime(2026, 12, 9, 19, 0, tzinfo=BER))
    assert not w.is_open(datetime(2026, 12, 9, 23, 0, tzinfo=BER))     # nie nachts
    assert not w.is_open(datetime(2026, 12, 12, 11, 0, tzinfo=BER))    # Samstag
    assert not w.is_open(datetime(2026, 12, 13, 18, 0, tzinfo=BER))    # Sonntag
    # Freitag 19:05 -> nächster Anruf Montag 17:30
    assert w.next_open(datetime(2026, 12, 11, 19, 5, tzinfo=BER)) == datetime(2026, 12, 14, 17, 30, tzinfo=BER)


def test_aufzeichnung_abgelehnt_loescht_aufnahme_und_legt_rueckruf_an():
    bot, apis, clock = make_bot(MON10)
    bot.db.set_state("last_poll", (MON10 - timedelta(minutes=20)).isoformat())
    apis.inquiries = [{"id": 601, "client_ids": [1], "property_ids": [10], "created_at": (MON10 - timedelta(minutes=10)).isoformat()}]
    bot.poll_inquiries()
    bot.tick()
    job = [j for j in bot.db.recent_jobs() if j["status"] == "calling"][0]
    payload = call_payload("call1", job["id"], data={"ergebnis": "unklar", "aufzeichnung_abgelehnt": True})
    payload["recording_url"] = "https://example.com/aufnahme.wav"
    assert bot.handle_call(payload) == "rueckruf_gewuenscht"
    assert apis.geloescht == ["call1"]
    zeile = bot.db.calls(5)[0]
    assert zeile["recording_url"] == "" and "Aufzeichnung abgelehnt" in zeile["summary"]


def test_einstieg_kampagne_und_anfrage():
    from app.logic import anfrage_bezug, einstieg_text, tagesgruss
    abend = datetime(2026, 12, 14, 17, 35, tzinfo=BER)
    t = einstieg_text("Herr Koch", abend, "Immobye", "Marco Kunzmann", True, "Anfrage in München, Mobilnummer")
    assert t.startswith("Schönen guten Abend, Herr Koch! Lea hier, von Immobye.")
    assert "Immobilie in München angeschaut" in t and "nur eine KI" in t and t.endswith("Haben Sie zwei Minuten?")
    assert "Spreche ich mit" not in t and "KI-Assistentin" not in t
    # ohne Anrede kein voller Name in der Begrüßung
    t2 = einstieg_text("Thordis Geiger", abend, "Immobye", "Marco Kunzmann", True, "Anfrage bei 3,3 % Rendite")
    assert t2.startswith("Schönen guten Abend! Lea hier") and "nach einer Kapitalanlage erkundigt" in t2
    assert "für eine Immobilie interessiert" in anfrage_bezug("Mobilnummer") and "München" not in anfrage_bezug("")
    assert tagesgruss(datetime(2026, 12, 14, 9, 0, tzinfo=BER)) == "Schönen guten Morgen"
    assert tagesgruss(datetime(2026, 12, 14, 13, 0, tzinfo=BER)) == "Schönen guten Tag"
    # Rückruf auf eine Anfrage: klassische Vorstellung bleibt
    t3 = einstieg_text("Herr Meyer", abend, "Immobye", "Timon Gottschalk", False)
    assert t3 == "Hallo, hier ist Lea, die KI-Assistentin von Timon Gottschalk bei Immobye. Spreche ich mit Herrn Meyer?"


def test_prompt_einstieg_und_aufzeichnung_nach_ja():
    from app.retell_agent import BEGIN_MESSAGE, PROMPT
    assert BEGIN_MESSAGE == "{{einstieg}}" and '"{{einstieg}}"' in PROMPT
    assert 'Frag NIE "Spreche ich mit ...?"' in PROMPT
    assert "direkt nach dem ersten Ja auf deinen Einstieg" in PROMPT
    assert "Behaupte niemals, ein Mensch zu sein" in PROMPT


def test_mitschrift_format():
    from app.worker import _mitschrift
    assert _mitschrift({"transcript": "Agent: Guten Abend!\nUser: Ja, hallo?\n"}) == "Lea: Guten Abend!\nKunde: Ja, hallo?"
    assert _mitschrift({}) == "" and _mitschrift({"transcript": None}) == ""


def test_anrufpause_ueber_jahreswechsel():
    w = CallWindow(weekday_start="17:30", weekday_end="19:00", saturday_start="00:00", saturday_end="00:00",
                   pause_von="2026-12-22", pause_bis="2027-01-10")
    assert w.is_open(datetime(2026, 12, 21, 17, 45, tzinfo=BER))          # heute wird noch angerufen
    assert not w.is_open(datetime(2026, 12, 22, 17, 45, tzinfo=BER))      # erster Pausentag
    assert not w.is_open(datetime(2027, 1, 8, 17, 45, tzinfo=BER))        # letzter Werktag in der Pause
    assert w.is_open(datetime(2027, 1, 11, 17, 45, tzinfo=BER))           # Montag danach läuft es wieder
    # Wiederholungen vom 21.12. landen erst nach der Pause
    assert w.next_open(datetime(2026, 12, 21, 19, 30, tzinfo=BER)) == datetime(2027, 1, 11, 17, 30, tzinfo=BER)


def test_ohne_anrufpause_wie_bisher():
    w = CallWindow(weekday_start="17:30", weekday_end="19:00")
    assert w.is_open(datetime(2026, 12, 22, 17, 45, tzinfo=BER))
