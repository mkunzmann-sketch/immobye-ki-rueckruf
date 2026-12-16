"""Übersichtsseite: wen Lea angerufen hat und was dabei herauskam."""

ANRUFE_PAGE = r"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Lea – Anrufübersicht</title>
<style>
:root{--ink:#14213d;--muted:#5b6b82;--line:#e3e8f1;--bg:#f6f8fc;--blue:#1f4fd8;--blue-soft:#e8eefc;--navy:#14213d;
--amber:#b7791f;--amber-soft:#fdf3e1;--red:#c0392b;--red-soft:#fbeaea;--gray-soft:#eef1f6}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg)}
header{background:var(--navy);color:#fff;padding:22px 28px}header h1{margin:0;font-size:22px;font-weight:650}
header p{margin:4px 0 0;color:#c9d4ea;font-size:14px}
main{padding:22px 28px;max-width:1400px;margin:0 auto}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.kpi b{display:block;font-size:26px;font-weight:650}.kpi span{color:var(--muted);font-size:13px}
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px}
select,input{padding:8px 10px;border:1px solid #c7d2e3;border-radius:8px;font-size:14px;background:#fff}
input[type=search]{min-width:220px}
.card{background:#fff;border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:14px}th{position:sticky;top:0;background:#fff;text-align:left;
color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em;padding:12px;border-bottom:1px solid var(--line)}
td{padding:12px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
.name{font-weight:600}.sub{color:var(--muted);font-size:12.5px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.badge{display:inline-block;padding:3px 9px;border-radius:999px;font-size:12.5px;font-weight:600;white-space:nowrap}
.b-top{background:var(--blue);color:#fff}.b-pos{background:var(--blue-soft);color:var(--blue)}.b-mid{background:var(--amber-soft);color:var(--amber)}
.b-neg{background:var(--red-soft);color:var(--red)}.b-off{background:var(--gray-soft);color:var(--muted)}
.tag{display:inline-block;font-size:11.5px;padding:2px 7px;border-radius:6px;background:var(--gray-soft);color:var(--muted);margin-left:6px}
.infos div{margin:1px 0}.infos .k{color:var(--muted)}.sum{max-width:380px;line-height:1.4}
.ms{margin-top:6px}.ms summary{cursor:pointer;color:#1f4e79;font-size:12px}.ms pre{white-space:pre-wrap;font-family:inherit;font-size:12px;line-height:1.45;margin:6px 0 0;padding:8px;background:#f3f6fa;border-radius:6px}
.login{max-width:420px;margin:60px auto;background:#fff;border:1px solid var(--line);border-radius:12px;padding:24px}
.login button{margin-top:12px;width:100%;padding:11px;border:0;border-radius:8px;background:var(--blue);color:#fff;font-size:15px;cursor:pointer}
.empty{padding:40px;text-align:center;color:var(--muted)}
</style></head><body>
<header><h1>Lea – Anrufübersicht</h1><p>Wen Lea angerufen hat und was dabei herauskam · aktualisiert sich jede Minute</p></header>
<main id="app"><div class="empty">Lädt …</div></main>
<script>
const K="immobye_rueckruf_admin_token";
const ERG={qualifiziert:["Termin gewünscht","b-top"],interesse_ohne_termin:["Interesse, kein Termin","b-pos"],
rueckruf_gewuenscht:["Rückruf gewünscht","b-mid"],kein_interesse:["Kein Interesse","b-off"],nicht_anrufen:["Nicht mehr anrufen","b-neg"],
falsche_person:["Falsche Person","b-mid"],unklar:["Ohne klares Ergebnis","b-off"],nicht_erreicht:["Nicht erreicht","b-off"],
nummer_ungueltig:["Nummer ungültig","b-neg"],technischer_fehler:["Technischer Fehler","b-neg"]};
const FELDER=[["interesse_aktuell","Interesse"],["nutzung","Nutzung"],["immobilien_im_bestand","Hat Mietwohnungen"],["preisrahmen_passt","Preisrahmen passt"],
["finanzierung","Finanzierung"],["finanzierungspartner_ok","Finanzierungspartner"],["lenz_schwabing_interesse","Beispielrechnung"],
["beratung_wunschzeiten","Wunschzeit Beratung"],["besichtigung_wunschzeiten","Wunschzeit Besichtigung"],["rueckruf_wunschzeit","Rückruf"],
["eigene_immobilie_verkaufen","Muss verkaufen"],["sonstiges","Hinweis"]];
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmtWert=v=>v===true?"ja":v===false?"nein":v;
let rows=[],f={zeit:"7",anlass:"alle",erg:"alle",q:""};
function token(){try{return localStorage.getItem(K)}catch(e){return null}}
function login(msg){document.getElementById("app").innerHTML=`<div class="login"><h3>Admin-Token</h3>
<p class="sub">${msg||"Einmal eintragen, danach merkt sich der Browser ihn."}</p><input id="t" type="password" style="width:100%">
<button onclick="try{localStorage.setItem(K,document.getElementById('t').value)}catch(e){};load()">Anzeigen</button></div>`}
async function load(){const t=token();if(!t)return login();
 const r=await fetch("/admin/anrufe.json",{headers:{"X-Admin-Token":t}});if(r.status===401)return login("Token ist falsch.");
 rows=(await r.json()).anrufe;render()}
function gefiltert(){const now=Date.now();return rows.filter(r=>{
 if(f.zeit!=="alle"&&now-Date.parse(r.ts)>(+f.zeit)*864e5)return false;
 if(f.anlass==="test"?!r.test:(r.test&&f.anlass!=="alle")||(f.anlass!=="alle"&&f.anlass!=="test"&&r.anlass!==f.anlass))return false;
 if(f.erg!=="alle"&&r.ergebnis!==f.erg)return false;
 if(f.q&&!(r.name+" "+r.phone+" "+r.summary).toLowerCase().includes(f.q.toLowerCase()))return false;return true})}
function render(){const L=gefiltert(),erreicht=L.filter(r=>!["nicht_erreicht","nummer_ungueltig","technischer_fehler"].includes(r.ergebnis));
 const n=e=>L.filter(r=>r.ergebnis===e).length, br=L.filter(r=>r.data&&r.data.lenz_schwabing_interesse===true).length;
 const opt=(v,t,cur)=>`<option value="${v}"${v===cur?" selected":""}>${t}</option>`;
 document.getElementById("app").innerHTML=`
 <div class="kpis"><div class="kpi"><b>${L.length}</b><span>Anrufe</span></div><div class="kpi"><b>${erreicht.length}</b><span>erreicht</span></div>
 <div class="kpi"><b>${n("qualifiziert")}</b><span>Termin gewünscht</span></div><div class="kpi"><b>${br}</b><span>Beispielrechnung gewünscht</span></div>
 <div class="kpi"><b>${n("interesse_ohne_termin")+n("rueckruf_gewuenscht")}</b><span>Interesse / Rückruf</span></div>
 <div class="kpi"><b>${n("kein_interesse")+n("nicht_anrufen")}</b><span>kein Interesse / Sperre</span></div></div>
 <div class="bar"><select onchange="f.zeit=this.value;render()">${opt("1","Heute",f.zeit)}${opt("7","Letzte 7 Tage",f.zeit)}${opt("30","Letzte 30 Tage",f.zeit)}${opt("alle","Alle",f.zeit)}</select>
 <select onchange="f.anlass=this.value;render()">${opt("alle","Alle Anrufe",f.anlass)}${opt("kampagne","Kampagne Lenz Schwabing",f.anlass)}${opt("anfrage","Rückrufe auf Anfragen",f.anlass)}${opt("test","Nur Testanrufe",f.anlass)}</select>
 <select onchange="f.erg=this.value;render()">${opt("alle","Alle Ergebnisse",f.erg)}${Object.entries(ERG).map(([k,v])=>opt(k,v[0],f.erg)).join("")}</select>
 <input type="search" placeholder="Name, Nummer oder Stichwort" value="${esc(f.q)}" oninput="f.q=this.value;render()"></div>
 <div class="card">${L.length?`<table><thead><tr><th>Zeit</th><th>Kontakt</th><th>Ergebnis</th><th>Angaben im Gespräch</th><th>Zusammenfassung</th><th>Dauer</th></tr></thead><tbody>
 ${L.map(r=>{const e=ERG[r.ergebnis]||[r.ergebnis,"b-off"],d=r.data||{};
  const infos=FELDER.filter(([k])=>d[k]!==undefined&&d[k]!==""&&d[k]!==null&&d[k]!=="unklar").map(([k,l])=>`<div><span class="k">${l}:</span> ${esc(fmtWert(d[k]))}</div>`).join("");
  const ps=r.client_id?`<a href="https://crm.propstack.de/app/contacts/clients/${r.client_id}/conversation" target="_blank">in Propstack</a>`:"";
  const t=new Date(r.ts);return `<tr><td>${t.toLocaleDateString("de-DE")}<div class="sub">${t.toLocaleTimeString("de-DE",{hour:"2-digit",minute:"2-digit"})}</div></td>
  <td><span class="name">${esc(r.name||"–")}</span>${r.test?'<span class="tag">Test</span>':r.anlass==="kampagne"?'<span class="tag">Kampagne</span>':'<span class="tag">Anfrage</span>'}
  <div class="sub">${esc(r.phone)}${ps?" · "+ps:""}</div><div class="sub">Versuch ${r.versuch||1}${r.mail_am?" · Mail "+new Date(r.mail_am).toLocaleDateString("de-DE"):""}</div>${r.auswahl?`<div class="sub">Ausgewählt (${r.punkte} Punkte): ${esc(r.auswahl)}</div>`:""}</td>
  <td><span class="badge ${e[1]}">${esc(e[0])}</span></td><td class="infos">${infos||'<span class="sub">–</span>'}</td>
  <td class="sum">${esc(r.summary)||'<span class="sub">–</span>'}${r.mitschrift?`<details class="ms"><summary>Mitschrift</summary><pre>${esc(r.mitschrift)}</pre></details>`:""}</td>
  <td>${r.dauer_s?Math.floor(r.dauer_s/60)+":"+String(r.dauer_s%60).padStart(2,"0"):"–"}${r.recording_url?`<div class="sub"><a href="${esc(r.recording_url)}" target="_blank">Aufnahme</a></div>`:""}</td></tr>`}).join("")}
 </tbody></table>`:'<div class="empty">Noch keine Anrufe in diesem Zeitraum.</div>'}</div>`}
load();setInterval(()=>{if(token())load()},60000);
</script></body></html>"""
