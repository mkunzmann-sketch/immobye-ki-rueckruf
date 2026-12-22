"""Webserver des KI-Rückruf-Bots (FastAPI).

Endpunkte:
  GET  /health                 – läuft der Server? welche Einstellungen fehlen?
  POST /webhook/retell         – Retell meldet hier Gesprächsergebnisse
  GET  /admin/status           – letzte Aufträge (Header X-Admin-Token)
  GET  /admin/propstack-check  – Verbindungstest zu Propstack, listet Nutzer und Aktivitätstypen
  POST /admin/testanruf        – sofort einen bestimmten Kontakt anrufen (Testmodus: nur TEST_NUMBERS)
  POST /admin/retell-sync      – Leitfaden und Auswertungsfelder in den Retell-Agenten übertragen
                                 (passiert auch automatisch beim Start)
  GET  /admin                  – Testseite: Demo-Anruf an eine Nummer aus TEST_NUMBERS
"""
from __future__ import annotations

import asyncio
import hmac
import html
import json
import time
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, FastAPI, Form, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import retell_agent
from .anrufe_page import ANRUFE_PAGE
from .clients import PropstackClient, RetellClient, verify_retell_signature
from .config import settings
from .db import DB
from .logic import anrede_dativ, einstieg_text
from .worker import Bot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rueckruf")


def build_bot() -> Bot:
    db = DB(settings.db_path)
    ps = PropstackClient(settings.propstack_api_key, settings.propstack_base_url, dry=settings.dry)
    rt = RetellClient(settings.retell_api_key, settings.retell_base_url) if settings.retell_api_key else None
    return Bot(settings, db, ps, rt)


bot: Bot | None = None
selfcheck: dict = {"status": "läuft noch"}
retell_status: dict = {"status": "noch nicht abgeglichen"}


def run_selfcheck() -> None:
    """Prüft beim Start, ob Propstack mit dem Schlüssel erreichbar ist (ohne Kundendaten auszugeben)."""
    global selfcheck
    res: dict = {}

    def probe(name, fn):
        try:
            res[name] = fn()
        except Exception as e:  # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", None)
            res[name] = f"Fehler {code}" if code else f"Fehler: {type(e).__name__}"

    probe("nutzer", lambda: len(bot.ps.brokers()))
    probe("aktivitaetstypen", lambda: len(bot.ps.activity_types()))
    probe("anfragen_7_tage", lambda: len(bot.ps.inquiries_since(bot.clock() - timedelta(days=7), max_pages=3)))
    res["ok"] = all(isinstance(v, int) for v in res.values())
    selfcheck = res
    log.info("Propstack-Selbsttest: %s", res)


async def _loop(name: str, fn, every: int):
    while True:
        try:
            await asyncio.to_thread(fn)
        except Exception:  # noqa: BLE001
            log.exception("Fehler in %s", name)
        await asyncio.sleep(every)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot
    bot = build_bot()
    problems = settings.problems()
    tasks = []
    if settings.propstack_api_key:
        tasks.append(asyncio.create_task(asyncio.to_thread(run_selfcheck)))
    if settings.retell_api_key and settings.retell_agent_id and settings.public_base_url:
        tasks.append(asyncio.create_task(asyncio.to_thread(run_retell_sync)))
    if problems:
        log.warning("Bot läuft NICHT automatisch – es fehlt: %s", "; ".join(problems))
    else:
        log.info("Bot startet im Modus '%s'", settings.mode)
        tasks.append(asyncio.create_task(_loop("Anfragen", bot.poll_inquiries, settings.poll_interval_sec)))
        tasks.append(asyncio.create_task(_loop("Anrufe", bot.tick, settings.tick_interval_sec)))
        tasks.append(asyncio.create_task(_loop("Kampagne", bot.feed_campaign, 120)))
        tasks.append(asyncio.create_task(_loop("Kampagne-Bewertung", bot.score_campaign, 30)))
        tasks.append(asyncio.create_task(_loop("Kampagne-Mail", bot.mail_campaign, 120)))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Immobye KI-Rückruf", lifespan=lifespan)


def _admin(token: str | None):
    if not settings.admin_token or token != settings.admin_token:
        raise HTTPException(status_code=401, detail="Admin-Token fehlt oder falsch")


def _kampagne_info() -> dict:
    if not bot:
        return {}
    monat = bot.clock().strftime("%Y-%m")
    return {"aktiv": bot.kampagne_aktiv(), "tageslimit": settings.kampagne_tageslimit, **bot.db.kampagne_stats(),
            "mail_vorlauf": bot.mail_vorlauf(), "mail_zeit": settings.kampagne_mail_zeit,
            "anruf_ab": settings.kampagne_anruf_ab, "min_score": settings.kampagne_min_score,
            "punkte_verteilung": bot.db.kampagne_verteilung(), "aussortiert_gruende": bot.db.kampagne_gruende(),
            "mail_fehler": bot.db.get_state("kampagne_mail_fehler") or "",
            "budget_usd": settings.kampagne_budget_usd,
            "kampagne_kosten_usd": round(bot.kampagne_kosten_cent() / 100, 2),
            "pause_grund": bot.db.get_state("kampagne_pause_grund") or "",
            "anrufpause": {"von": settings.call_pause_von, "bis": settings.call_pause_bis,
                           "naechster_anruftag": bot.window.next_open(bot.clock()).date().isoformat()},
            "einheit_felder_ohne_rendite": bot.db.get_state("einheit_felder") or "",
            "retell_kosten_usd_monat": round(bot.db.cost(monat) / 100, 2)}


@app.get("/health")
def health():
    return {"ok": True, "mode": settings.mode, "fehlt": settings.problems(), "propstack": selfcheck,
            "retell": retell_status, "kampagne": _kampagne_info()}


class KampagneImport(BaseModel):
    client_ids: list[int]


@app.post("/admin/kampagne/import")
def kampagne_import(body: KampagneImport, x_admin_token: str | None = Header(default=None)):
    """Propstack-Kontakt-IDs mit Einwilligung in die Kampagnenliste aufnehmen (doppelte werden ignoriert)."""
    _admin(x_admin_token)
    neu = bot.db.kampagne_add(body.client_ids)
    return {"neu": neu, **_kampagne_info()}


class KampagneEntfernen(BaseModel):
    client_ids: list[int]
    grund: str = "manuell entfernt"


@app.post("/admin/kampagne/entfernen")
def kampagne_entfernen(body: KampagneEntfernen, x_admin_token: str | None = Header(default=None)):
    """Kontakte aus der Kampagne nehmen (z. B. interne Mitarbeiter), solange sie noch nicht eingeplant sind."""
    _admin(x_admin_token)
    n = bot.db.kampagne_remove(body.client_ids, body.grund[:200])
    return {"entfernt": n, **_kampagne_info()}


@app.post("/admin/kampagne/{aktion}")
def kampagne_schalter(aktion: str, x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    if aktion not in ("start", "pause"):
        raise HTTPException(status_code=404, detail="start oder pause")
    bot.set_kampagne_aktiv(aktion == "start")
    return _kampagne_info()


@app.post("/webhook/retell")
async def retell_webhook(request: Request, background: BackgroundTasks):
    raw = (await request.body()).decode("utf-8")
    if not verify_retell_signature(raw, settings.retell_api_key, request.headers.get("x-retell-signature")):
        raise HTTPException(status_code=401, detail="Signatur ungültig")
    payload = json.loads(raw)
    if payload.get("event") == "call_analyzed" and bot:
        background.add_task(bot.handle_call, payload.get("call") or {})
    return Response(status_code=204)


@app.get("/admin/status")
def admin_status(x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    return {"mode": settings.mode, "jobs": [dict(r) for r in bot.db.recent_jobs(50)]}


@app.get("/admin/propstack-check")
def propstack_check(x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    out: dict = {}
    try:
        out["nutzer"] = [{"id": b["id"], "name": b.get("name")} for b in bot.ps.brokers()]
    except Exception as e:  # noqa: BLE001
        out["nutzer_fehler"] = str(e)
    try:
        out["aktivitaetstypen"] = [{"id": t["id"], "name": t.get("name"), "kategorie": t.get("category")}
                                   for t in bot.ps.activity_types()]
    except Exception as e:  # noqa: BLE001
        out["aktivitaetstypen_fehler"] = str(e)
    try:
        since = bot.clock() - timedelta(days=7)
        out["anfragen_letzte_7_tage"] = len(bot.ps.inquiries_since(since, max_pages=3))
    except Exception as e:  # noqa: BLE001
        out["anfragen_fehler"] = str(e)
    return out


class TestCall(BaseModel):
    client_id: int
    property_id: int | None = None


@app.post("/admin/testanruf")
def testanruf(body: TestCall, x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    job_id = bot.enqueue(activity_id=None, client_id=body.client_id, property_id=body.property_id,
                         broker_id=None, created=bot.clock(), force=True)
    job = bot.db.get_job(job_id)
    if job["status"] == "skipped":
        return {"gestartet": False, "grund": job["note"]}
    started = bot.start_call(job)
    return {"gestartet": started, "auftrag": dict(bot.db.get_job(job_id))}


def do_retell_sync(publish: bool = True) -> dict:
    """Überträgt Leitfaden, Auswertungsfelder und Webhook in den Retell-Agenten.

    Veröffentlichte Versionen sind bei Retell schreibgeschützt. Deshalb wird bei Bedarf
    zuerst ein Entwurf angelegt, dieser bearbeitet und anschließend veröffentlicht.
    """
    if not bot.retell or not settings.retell_agent_id or not settings.public_base_url:
        return {"ok": False, "grund": "RETELL_API_KEY, RETELL_AGENT_ID oder PUBLIC_BASE_URL fehlt"}
    rt, aid = bot.retell, settings.retell_agent_id
    agent = rt.get_agent(aid)
    if agent.get("is_published"):
        agent = rt.create_agent_version(aid, int(agent["version"]))
    engine = agent.get("response_engine") or {}
    if engine.get("type") != "retell-llm":
        return {"ok": False, "grund": f"Agent nutzt '{engine.get('type')}', erwartet Single-Prompt (retell-llm)"}
    version = agent.get("version")
    rt.update_llm(engine["llm_id"], retell_agent.llm_update_body(), version=engine.get("version"))
    body = retell_agent.agent_update_body(f"{settings.public_base_url}/webhook/retell")
    if settings.retell_voice_id:
        body["voice_id"] = settings.retell_voice_id
    updated = rt.update_agent(aid, body, version=version)
    version = updated.get("version", version)
    result = {"ok": True, "agent_version": version}
    if publish and version is not None:
        rt.publish_agent(aid, int(version))
        result["veroeffentlicht"] = True
    return result


def run_retell_sync() -> None:
    global retell_status
    try:
        retell_status = do_retell_sync(publish=True)
    except Exception as e:  # noqa: BLE001
        code = getattr(getattr(e, "response", None), "status_code", None)
        detail = ""
        try:
            detail = e.response.text[:200]  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        retell_status = {"ok": False, "grund": f"Fehler {code or type(e).__name__} {detail}".strip()}
    log.info("Retell-Abgleich: %s", retell_status)


@app.post("/admin/retell-sync")
def retell_sync(publish: bool = True, x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    run_retell_sync()
    return retell_status


# ---------------------------------------------------------------------------
# Testseite: Demo-Anruf an eine freigegebene Testnummer (ohne Propstack)
# ---------------------------------------------------------------------------
ADMIN_PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>KI-Rückruf Test</title>
<style>body{font-family:system-ui,sans-serif;max-width:520px;margin:40px auto;padding:0 16px;color:#1b2a41}
h1{font-size:22px}label{display:block;margin:14px 0 4px;font-weight:600}
input,select{width:100%;padding:10px;border:1px solid #c7d2e3;border-radius:8px;font-size:16px;box-sizing:border-box}
button{margin-top:20px;width:100%;padding:12px;border:0;border-radius:8px;background:#1f4fd8;color:#fff;font-size:16px;cursor:pointer}
.hint{color:#5b6b82;font-size:14px}.msg{margin-top:18px;padding:12px;border-radius:8px;background:#eef3ff}</style></head>
<body><h1>Immobye KI-Rückruf – Testanruf</h1>
<p class="hint">Ruft eine freigegebene Testnummer an, damit die Stimme und der Leitfaden geprüft werden können.
In Propstack wird dabei nichts geschrieben.</p>
<form method="post" action="/admin/demo-anruf">
<label>Admin-Token</label><input id="token" name="token" type="password" required autocomplete="off">
<label style="display:flex;gap:8px;align-items:center;font-weight:400;margin-top:8px">
<input id="merken" type="checkbox" style="width:auto"> Auf diesem Gerät merken</label>
<label>Testnummer</label><select name="nummer">{optionen}</select>
<label>Gesprächsart</label><select name="art" id="art">
<option value="bestand">Bestandsobjekt</option><option value="neubau_schwabing">Neubau Lenz Schwabing</option></select>
<label>Anrede im Gespräch</label><input name="kunde" value="Herr Kunzmann">
<label>Objekt</label><input name="objekt" id="objekt" value="Helle 3-Zimmer-Wohnung in Wersten">
<label>Makler (Anrede)</label><input name="makler" id="makler" value="Herr Gottschalk">
<label>Makler (voller Name)</label><input name="makler_voll" id="makler_voll" value="Timon Gottschalk">
<button type="submit">Jetzt anrufen</button></form>{meldung}
<p style="margin-top:24px"><a href="/admin/anrufe" style="font-weight:600">→ Anrufübersicht: wen Lea angerufen hat und was dabei herauskam</a></p>
<h1 style="margin-top:40px">Kampagne Lenz Schwabing</h1>
<p class="hint">{kampagne}</p>
<form method="post" action="/admin/kampagne-schalter"><input type="hidden" name="token" class="tok">
<button name="aktion" value="start" type="submit">Kampagne starten</button>
<button name="aktion" value="pause" type="submit" style="background:#5b6b82">Kampagne pausieren</button></form>
<script>
(function(){
  var K="immobye_rueckruf_admin_token", t=document.getElementById("token"), m=document.getElementById("merken");
  try { var v=localStorage.getItem(K); if(v){ t.value=v; m.checked=true; } } catch(e) {}
  document.querySelectorAll(".tok").forEach(function(h){ h.form.addEventListener("submit", function(){ h.value=t.value; }); });
  var V={bestand:["Helle 3-Zimmer-Wohnung in Wersten","Herr Gottschalk","Timon Gottschalk"],
         neubau_schwabing:["Lenz Schwabing","Herr Kunzmann","Marco Kunzmann"]};
  document.getElementById("art").addEventListener("change", function(e){
    var w=V[e.target.value]; document.getElementById("objekt").value=w[0];
    document.getElementById("makler").value=w[1]; document.getElementById("makler_voll").value=w[2];
  });
  document.querySelector("form").addEventListener("submit", function(){
    try { if(m.checked){ localStorage.setItem(K, t.value); } else { localStorage.removeItem(K); } } catch(e) {}
  });
})();
</script></body></html>"""


def _admin_page(meldung: str = "") -> HTMLResponse:
    opts = "".join(f"<option>{html.escape(n)}</option>" for n in settings.test_numbers) or "<option disabled>keine TEST_NUMBERS eingetragen</option>"
    msg = f'<div class="msg">{html.escape(meldung)}</div>' if meldung else ""
    k = _kampagne_info()
    ktext = (f"Status: {'läuft' if k.get('aktiv') else 'pausiert'} · Tageslimit {k.get('tageslimit')} · "
             f"offen {k.get('offen', 0)} (davon noch unbewertet {k.get('unbewertet', 0)}) · "
             f"Mail verschickt, Anruf steht aus {k.get('mail', 0)} · eingeplant {k.get('eingeplant', 0)} · "
             f"übersprungen {k.get('uebersprungen', 0)} · aussortiert {k.get('aussortiert', 0)} · "
             f"Retell-Kosten diesen Monat {k.get('retell_kosten_usd_monat', 0)} $")
    if k.get("mail_vorlauf"):
        ktext += f" · Mail um {k.get('mail_zeit')}, Anrufe ab {k.get('anruf_ab')}"
    else:
        ktext += " · ohne Mail-Vorlauf (KAMPAGNE_MAIL_SNIPPET_ID fehlt)"
    if k.get("punkte_verteilung"):
        ktext += " · Punkte: " + ", ".join(f"{b}: {n}" for b, n in k["punkte_verteilung"].items())
    if k.get("aussortiert_gruende"):
        ktext += " · Aussortiert: " + ", ".join(f"{g}: {n}" for g, n in k["aussortiert_gruende"].items())
    if k.get("mail_fehler"):
        ktext += f" · ACHTUNG: {k['mail_fehler']}"
    if k.get("budget_usd"):
        ktext += f" · Kampagnen-Kosten bisher {k.get('kampagne_kosten_usd', 0)} $ (Pause nach je {k['budget_usd']} $)"
    if k.get("pause_grund"):
        ktext += f" · {k['pause_grund']}"
    return HTMLResponse(ADMIN_PAGE.replace("{optionen}", opts).replace("{meldung}", msg).replace("{kampagne}", html.escape(ktext)))


@app.get("/admin/anrufe", response_class=HTMLResponse)
def anrufe_page():
    return HTMLResponse(ANRUFE_PAGE)


@app.get("/admin/anrufe.json")
def anrufe_json(x_admin_token: str | None = Header(default=None)):
    _admin(x_admin_token)
    out = []
    for r in bot.db.calls(2000):
        d = dict(r)
        try:
            d["data"] = json.loads(d.pop("data_json") or "{}")
        except ValueError:
            d["data"] = {}
        d["test"] = bool(d["test"])
        k = bot.db.kampagne_row(d["client_id"]) if d.get("client_id") else None
        d["punkte"] = k["score"] if k else None
        d["auswahl"] = (k["grund"] or "") if k else ""
        d["mail_am"] = (k["mail_at"] or "") if k else ""
        out.append(d)
    return {"anrufe": out}


@app.post("/admin/kampagne-schalter", response_class=HTMLResponse)
def kampagne_schalter_form(token: str = Form(""), aktion: str = Form(...)):
    if not settings.admin_token or not hmac.compare_digest(token, settings.admin_token):
        return _admin_page("Admin-Token ist falsch (oben eintragen und „Auf diesem Gerät merken“).")
    bot.set_kampagne_aktiv(aktion == "start")
    return _admin_page("Kampagne läuft." if aktion == "start" else "Kampagne pausiert.")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return _admin_page()


@app.post("/admin/demo-anruf", response_class=HTMLResponse)
def demo_anruf(token: str = Form(...), nummer: str = Form(...), kunde: str = Form(""), objekt: str = Form(""),
               makler: str = Form(""), makler_voll: str = Form(""), art: str = Form("bestand")):
    if not settings.admin_token or not hmac.compare_digest(token, settings.admin_token):
        return _admin_page("Admin-Token ist falsch.")
    if nummer not in settings.test_numbers:
        return _admin_page("Diese Nummer ist nicht in TEST_NUMBERS freigegeben.")
    if not bot.retell or not settings.retell_agent_id or not settings.retell_from_number:
        return _admin_page("Retell ist noch nicht vollständig eingerichtet.")
    try:
        res = bot.retell.create_call(
            from_number=settings.retell_from_number, to_number=nummer, agent_id=settings.retell_agent_id,
            variables={"einstieg": einstieg_text(kunde or "Herr Kunzmann", datetime.now(ZoneInfo(settings.timezone)),
                                                 settings.firma_gesprochen, makler_voll or "Timon Gottschalk",
                                                 art == "neubau_schwabing", "Anfrage in München"),
                       "kunde_anrede": kunde or "Herr Kunzmann",
                       "kunde_anrede_dativ": anrede_dativ(kunde or "Herr Kunzmann"), "kunde_name": kunde,
                       "objekt_titel": objekt or "Ihre Immobilienanfrage", "objekt_ort": "",
                       "makler_name": makler or "unser Team", "makler_vollname": makler_voll or "Timon Gottschalk",
                       "firma": settings.firma_gesprochen,
                       "gespraechsart": "neubau_schwabing" if art == "neubau_schwabing" else "bestand",
                       "anlass": "kampagne" if art == "neubau_schwabing" else "anfrage",
                       "kampagne_mail": "ja" if settings.kampagne_mail in ("ja", "1", "true") else "nein"},
            metadata={"demo": True}, idempotency_key=f"demo-{int(time.time())}",
        )
    except Exception as e:  # noqa: BLE001
        code = getattr(getattr(e, "response", None), "status_code", None)
        detail = ""
        try:
            detail = e.response.text[:300]  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        return _admin_page(f"Anruf fehlgeschlagen (Fehler {code}): {detail}")
    return _admin_page(f"Anruf gestartet – Ihr Telefon sollte gleich klingeln. (Call-ID {res.get('call_id')})")
