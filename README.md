# Immobye KI-Rückruf

Ruft Interessenten kurz nach ihrer Objektanfrage zurück, stellt die Fragen aus dem Gesprächsleitfaden
und schreibt das Ergebnis als Notiz, Aufgabe und Merkmal nach Propstack.

## Ablauf

1. Alle 3 Minuten holt der Server neue **Interessenten-Anfragen** aus Propstack.
2. Pro Anfrage wird geprüft: Telefonnummer vorhanden? Merkmal „KI: nicht anrufen“? Interne Sperrliste?
   Schon einmal mit dieser Person zu diesem Objekt gesprochen? Kontakt archiviert oder DSGVO widerrufen?
3. Ca. 5 Minuten nach Eingang ruft der Assistent über Retell an – nur **Mo–Fr 9–19 Uhr, Sa 10–14 Uhr**,
   nie sonntags oder an NRW-Feiertagen.
4. Niemand dran oder Mailbox: neuer Versuch nach 2 Stunden, dann am nächsten Tag. Nach 3 Versuchen Schluss.
   Sobald ein Gespräch zustande kam, wird nie ein zweites Mal angerufen.
5. Nach dem Gespräch schickt Retell die Auswertung; der Server legt in Propstack an:

| Ergebnis | Notiz | Aufgabe | Merkmal |
|---|---|---|---|
| Qualifiziert (Besichtigung gewünscht) | ja | ja, fällig in 2 Std. | KI: qualifiziert |
| Interesse, noch kein Termin | ja | ja | – |
| Rückruf gewünscht | ja | ja | – |
| Kein Interesse mehr | ja | nein | KI: kein Interesse |
| Möchte nicht mehr angerufen werden | ja | nein | KI: nicht anrufen + Sperrliste |
| Falsche Person | ja | ja | – |
| Ohne klares Ergebnis | ja | ja | – |
| Nicht erreicht (3 Versuche) | ja | nein | – |

Zusätzlich: Zustimmung Finanzierungspartner → „KI: Finanzierungspartner ok“ + Aufgabe;
Zustimmung zur Verkaufsansprache → „KI: Verkäufer-Lead“ + Aufgabe.
Aufgaben gehen an den Betreuer des Objekts. Fällt eine Aufgabe in den Feierabend, wird sie auf den nächsten
Morgen gelegt.

## Neubauprojekt Lenz Schwabing

Für Anfragen zu Lenz Schwabing nutzt Lea einen eigenen Gesprächsteil (TEIL B im Leitfaden): statt Besichtigung
ein Beratungsgespräch per Video/Telefon, dazu Fragen nach Anlageerfahrung und Preisrahmen und das Angebot einer
Beispielrechnung. Erkannt wird das Projekt am Objekttitel (enthält „Lenz“ und „Schwabing“) oder über
`SCHWABING_PROPERTY_IDS` (Propstack-Objekt-IDs, kommagetrennt). In Propstack entstehen dann Aufgaben wie
„Lenz Schwabing: Beratungsgespräch vereinbaren“ und „Lenz Schwabing: Beispielrechnung an Interessent schicken“ –
zugewiesen an den Betreuer des Objekts. Auf der Testseite `/admin` lässt sich die Gesprächsart auswählen.

## Kampagne (Kontakte mit Einwilligung)

Für Lenz Schwabing ruft Lea zusätzlich Kontakte an, die ausdrücklich in Telefonwerbung eingewilligt haben.
- `POST /admin/kampagne/import` mit `{"client_ids": [...]}` (Propstack-Kontakt-IDs) nimmt Kontakte in die Liste auf.
- Start/Pause über die Testseite `/admin` oder `POST /admin/kampagne/start` bzw. `/pause` (Standard: pausiert).
- Pro Tag höchstens `KAMPAGNE_TAGESLIMIT` neue Kontakte (Standard 50), immer nur `KAMPAGNE_PUFFER` (3) auf
  einmal, damit Rückrufe auf echte Anfragen Vorrang haben. Gleiche Prüfungen wie bei Anfragen (Sperrliste,
  Merkmal „KI: nicht anrufen“, archiviert, DSGVO widerrufen, Testmodus).
- Gespräch nach TEIL B des Leitfadens, Lea als Assistentin von Marco Kunzmann (`SCHWABING_BROKER_ID`),
  Notizen am Objekt `KAMPAGNE_OBJEKT_ID`, sobald gesetzt.
- `/health` zeigt den Stand der Kampagne und die Retell-Kosten des Monats.

### Auswahl: wen Lea anruft

Jeder importierte Kontakt wird einmal aus Propstack gelesen und bewertet (läuft automatisch im Hintergrund,
15 Kontakte alle 30 Sekunden).
- **Aussortiert** (kein Anruf): archiviert, gesperrt, DSGVO widerrufen, Merkmal „KI: nicht anrufen“, Warnhinweis,
  Firmenkontakt, keine gültige Telefonnummer; mit Mail-Vorlauf zusätzlich: keine E-Mail-Adresse oder von E-Mails
  abgemeldet.
- **Punkte 0–100** für alle anderen. Gesucht sind Privatpersonen, die schon in München oder bei Objekten mit
  niedriger Rendite angefragt haben. Dafür liest der Bot die bisherigen Objektanfragen des Kontakts:
  Kaufanfrage in München/Umland (30), niedrigste angefragte Rendite bis 3,5 % (25), bis 4,5 % (18), bis 5,5 % (8),
  sonst Anfrage auf eine Kapitalanlage (8), Preisrahmen ab 350.000 € (5), drei oder mehr Kaufanfragen (5).
  Dazu: letzter Kontakt (bis 20), wie neu der Kontakt ist (bis 10), Merkmal mit „Kapitalanleger/Investor/Webinar“
  (10), Bewertung in Propstack (bis 9), Mobilnummer (3), Anrede und Nachname (2). Kontakt mit Firmenname: −15.
  Die Rendite kommt aus dem Rendite- oder Faktor-Feld des Objekts oder aus Jahresmiete und Kaufpreis.
  Werden die Regeln geändert (`SCORE_VERSION` in `app/worker.py`), bewertet der Bot die Liste neu.
- Die Anrufübersicht zeigt bei jedem Kampagnen-Anruf die Punkte und den Grund der Auswahl.
- Angerufen wird in der Reihenfolge der Punkte, die besten zuerst. Mit `KAMPAGNE_MIN_SCORE` lässt sich eine
  Untergrenze setzen (Standard 0 = keine). Die Testseite `/admin` und `/health` zeigen die Punkteverteilung und
  die Gründe fürs Aussortieren.

### Mail-Vorlauf in Tagespaketen

Ist `KAMPAGNE_MAIL_SNIPPET_ID` gesetzt (ID eines Propstack-Textbausteins, Text siehe `docs/kampagne-mail.md`),
läuft die Kampagne so:
1. Ab `KAMPAGNE_MAIL_ZEIT` (Standard 09:00) geht die Mail an das Tagespaket: die `KAMPAGNE_TAGESLIMIT` besten
   offenen Kontakte. Versand über Propstack (`POST /messages`) aus dem Postfach von `SCHWABING_BROKER_ID`.
2. Ab `KAMPAGNE_ANRUF_AB` (Standard 15:00) ruft Lea genau diese Kontakte an und erwähnt die Mail.
   Wer am selben Tag nicht mehr drankommt, wird am nächsten Werktag ab 9 Uhr angerufen.
3. Vor jedem Anruf wird das Merkmal „KI: nicht anrufen“ erneut geprüft – so greifen Absagen per Mail.
Schlägt der Mailversand fehl (z. B. fehlendes Recht), stoppt der Versand, kein Kontakt geht verloren, und die
Testseite zeigt den Fehler. Im Testmodus gehen Mails nur an Kontakte, deren Nummer in `TEST_NUMBERS` steht.
Ohne `KAMPAGNE_MAIL_SNIPPET_ID` ruft Lea wie bisher direkt an (ohne Mail), aber ebenfalls die besten zuerst.

### Live nur mit Kampagne

Im Modus `live` ruft der Bot neue Objektanfragen nur zurück, wenn `ANFRAGE_RUECKRUFE=ja` gesetzt ist.
Ohne diese Einstellung läuft live ausschließlich die Kampagne. Der Mail-Vorlauf ist aus, solange
`KAMPAGNE_MAIL_SNIPPET_ID` nicht gesetzt ist (Textbaustein-ID 1173297).

### Anrufzeiten und Aufzeichnung

- Angerufen wird nur montags bis freitags von 17:30 bis 19:00 Uhr (`CALL_WEEKDAY_START`/`CALL_WEEKDAY_END`),
  nie an Feiertagen (NRW). Samstag ist aus: gleiche Start- und Endzeit bedeutet „an diesem Tag keine Anrufe“.
- Lea sagt zu Beginn, dass das Gespräch aufgezeichnet wird, und fragt nach dem Einverständnis. Lehnt die Person ab,
  beendet Lea das Gespräch, der Bot löscht den Anruf bei Retell (`DELETE /v2/delete-call/{id}`), verlinkt keine
  Aufnahme und legt eine Rückruf-Aufgabe für den Makler an.

### Kostenbremse

Nach `KAMPAGNE_BUDGET_USD` (Standard 100 $) Retell-Kosten für Kampagnen-Anrufe gehen keine neuen Tagespakete mehr
raus. Wer seine Mail schon bekommen hat, wird noch angerufen, danach pausiert die Kampagne von selbst. Ein Klick auf
„Kampagne starten“ gibt denselben Betrag erneut frei. Die Testseite zeigt die bisherigen Kampagnen-Kosten.

## Betriebsarten (`MODE`)

- `dry` – holt Anfragen und protokolliert, ruft niemanden an, schreibt nichts nach Propstack.
- `test` – ruft nur Nummern aus `TEST_NUMBERS` an und schreibt nur für diese nach Propstack.
- `live` – Echtbetrieb.

## Einrichtung bei Render

1. Repository mit Render verbinden („New → Blueprint“ nutzt `render.yaml`).
2. Unter *Environment* eintragen: `PROPSTACK_API_KEY`, `RETELL_API_KEY`, `RETELL_AGENT_ID`,
   `RETELL_FROM_NUMBER`, `PUBLIC_BASE_URL` (die Render-Adresse), `TEST_NUMBERS`.
3. `GET /admin/propstack-check` (Header `X-Admin-Token`) – prüft die Verbindung und zeigt Nutzer- und
   Aktivitätstyp-IDs. Passende IDs bei Bedarf als `PROPSTACK_NOTE_TYPE_ID`, `PROPSTACK_TASK_TYPE_ID`,
   `PROPSTACK_DEFAULT_BROKER_ID` eintragen.
4. `POST /admin/retell-sync?publish=true` – überträgt Leitfaden, Auswertungsfelder und Webhook-Adresse in
   den Retell-Agenten.
5. `MODE=test`, dann `POST /admin/testanruf` mit `{"client_id": …, "property_id": …}` für einen
   Testkontakt mit eigener Handynummer.
6. Nach erfolgreichem Probebetrieb `MODE=live`.

## Propstack-Rechte des API-Schlüssels

Kontakte: Lesen, Anzeigen, Aktualisieren · Objekte: Lesen, Anzeigen · **Aktivitäten: Lesen, Anzeigen** ·
Notizen/Aufgaben/Termine: Lesen, Anzeigen, Erstellen, Aktualisieren · Merkmale: Lesen, Anzeigen ·
Nutzer: Lesen · Aktivitätstypen: Lesen · für den Mail-Vorlauf zusätzlich **E-Mails/Nachrichten: Erstellen**.

## Leitfaden ändern

Gesprächstext und Auswertungsfelder stehen in `app/retell_agent.py`. Nach einer Änderung neu ausrollen und
`/admin/retell-sync?publish=true` aufrufen.

## Tests

```
pip install -r requirements-dev.txt
pytest
```
