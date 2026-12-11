# Sichere Abrechnung und Korrekturen

## Vor dem Versand

`wallbox_billing.send_invoice` verlangt jetzt `confirmed_meter_reading`.
Dieser Wert muss direkt vom physischen Zähler abgelesen werden. Nicht einfach
den Sensorwert einsetzen, sonst wird die Prüfung wirkungslos. Mehr als 0,01 kWh
Abweichung, negative Verbräuche und nicht endliche Werte stoppen den Versand.
Verwende für die monatliche Automation die Aktion
`wallbox_billing.send_monthly_invoice`. Der manuelle Versandknopf führt
zur Ablesebestätigung in Entwicklerwerkzeuge → Aktionen.
Für eine Vorschau ohne E-Mail wähle die Monatsaktion mit `preview: true`.

Kalendertagswerte sind nur Zusatzinformationen, nicht die Erstattungsforderung.
Datenlücken und rückläufige Summen werden als unbekannt dargestellt. Kalibrierungen
können die Statistik verfälschen und müssen separat geprüft werden.

## Monatsabrechnung prüfen

1. Rufe `wallbox_billing.send_monthly_invoice` mit `preview: true` auf.
   Für einen konkreten Monat ergänze `invoice_month` im Format `YYYY-MM`.
2. Prüfe Startwert, Monatsendwert und Betrag in der Antwort. `period_end`
   bezeichnet den lokalen Monatswechsel, ab dem der nächste Zeitraum beginnt.
3. Sende den geprüften Monat über dieselbe Aktion mit `preview: false` und
   `allow_send: true`. Bei bestätigter SMTP-Annahme aktualisiert die
   Integration den gespeicherten Stand und liefert `status: sent`.

Die Monatsaktion braucht lückenlose stündliche Langzeitwerte des
Wallbox-Zählers. Bei einem Zählerrückgang oder fehlender Stunde prüfe unter
**Entwicklerwerkzeuge → Statistik** den konfigurierten Energiesensor und die
betroffene Zeit. Nach einer Korrektur des gespeicherten Startwerts prüft die
Integration die Recorder-Historie ab der ersten vollen Stunde nach der
protokollierten Korrektur. Der korrigierte Startwert bleibt Grundlage der
Verbrauchsberechnung.

## Unklare E-Mail-Zustellung klären

Die Integration reserviert den Abrechnungsmonat im lokalen Speicher vor der
SMTP-Übergabe. Bleibt die Zustellung unklar, blockiert die Reservierung weitere
Rechnungen für diese Wallbox, auch nach einem Neustart. Der bestehende
Abrechnungsstand bleibt für die Klärung verfügbar.

1. Ermittle den betroffenen Monat über **Einstellungen → System → Protokolle**
   mit dem Filter `wallbox_billing`. Prüfe anhand von Monat und Versandzeit
   die SMTP-Annahme für alle konfigurierten Empfänger.
2. Bei Teilzustellung kläre mit dem fehlenden Empfänger den Einzelversand.
   Bei unklarem Status bleibt die Reservierung bis zur Klärung bestehen.
3. Sichere den Wallbox-Store vor einer Wartung. Der Eintrag
   `monthly_delivery_pending` enthält den betroffenen Monat, die Historienwerte
   und `attempted_at`. Beauftrage die gezielte Wiederherstellung des
   Abrechnungsstands. Bei belegter Annahme für alle Empfänger übernimmt die
   Wiederherstellung den historischen Endstand und den Versandnachweis. Bei
   belegter Nichtzustellung gibt sie nach Behebung der Ursache den Monat
   für den erneuten Versand frei.

## Bereits gespeicherten Abrechnungsstart korrigieren

Unter Entwicklerwerkzeuge > Aktionen `wallbox_billing.correct_last_reading` wählen.
Der Dienst ist nur für Administratoren vorgesehen und sendet keine E-Mail.

1. Softwarezähler, physischen Zähler und den letzten eingereichten Beleg abgleichen.
2. Altwert und Attribut `billing_datetime` des Sensors „Zählerstand letzte
   Abrechnung“ notieren. Nur diese Daten sichern, keine SMTP-Konfiguration.
3. Den passenden `entry_id`, `expected_last_reading`, `expected_last_datetime`,
   `corrected_reading` und einen kurzen Belegverweis als `reason` angeben.
4. Der Dienst verweigert veraltete Altwerte und einen Start oberhalb des aktuellen
   Zählers. Er speichert vor dem Aktualisieren der Sensoren und protokolliert die
   Änderung dauerhaft im vorhandenen Store. Das Abrechnungsdatum bleibt erhalten.
5. Zählerstand und Verbrauch seit letzter Abrechnung anschließend prüfen.

Dieser Dienst verändert weder ESPHome noch Recorder und ist kein allgemeiner
Kalibrierungsdienst. Vor einer Hardwarekorrektur immer auch deren Wirkung auf die
Recorder-Summen prüfen. Niemals `.storage` oder die Datenbank von Hand überschreiben.
Eine Rücknahme erfolgt über denselben Dienst mit erneut geprüftem Istwert.

## Installieren und testen

Python 3.14 und `uv` werden vorausgesetzt. Alle Tests verwenden synthetische Daten;
SMTP, PDF-Ausgabe, Recorder-Abfrage und Persistenz werden an den Grenzen ersetzt.

```sh
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -p test_billing_corrections.py -v
.venv/bin/python -m unittest discover -s tests -p test_monthly_billing.py -v
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check custom_components/wallbox_billing tests
.venv/bin/python -m compileall -q custom_components/wallbox_billing tests
docker run --rm -v "$PWD:/github/workspace" ghcr.io/home-assistant/hassfest
```

## Diagnose und Grenzen

Home Assistant > Einstellungen > System > Protokolle, Filter `wallbox_billing`.
INFO zeigt erfolgreiche Korrekturen; Validierungsfehler erscheinen direkt beim
Dienstaufruf. Für den geprüften Stundenbereich kann vorübergehend über
`logger.set_level` der Logger `custom_components.wallbox_billing.monthly` auf
`debug` gesetzt werden. ERROR erfasst Recorder-, PDF-, Speicher- und
SMTP-Fehler ohne Zugangsdaten und SMTP-Serverantworten. Keine kompletten
Konfigurationen als Diagnoseausgabe teilen.

Die Bestätigung ersetzt keine physische Ablesung. Sie kann einen falsch
abgetippten, zum ebenfalls falsch gesetzten Softwarezähler passenden Wert nicht
erkennen. Bei Abweichungen Foto/Ziffern unabhängig prüfen. Ein Pulseingang kann
nicht nachträglich entscheiden, ob verlorene oder zusätzliche Impulse echt waren.
