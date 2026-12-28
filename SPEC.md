# Spec: Lokales Haushaltsbuch (Local-First Web-App)

## 1. Ziel & Privacy-Rahmenbedingungen
- Rein lokale Single-User-Web-App für private Kontoauszugs-CSVs.
- **Zero Cloud / Zero Telemetry:** Alle Daten bleiben lokal. Keine externen APIs, kein CDNs/externe Fonts laden (Chart-Bibliothek lokal bundeln oder via npm/static ausliefern).
- **Netzwerk:** Server bindet strikt an `127.0.0.1` (z. B. Port `8000`), niemals an `0.0.0.0`.
- **Git-Hygiene:** `.gitignore` muss `data/`, `*.db`, `*.sqlite`, `imports/*.csv` ausschließen. Zum Entwickeln/Testen ausschließlich synthetische Dummy-CSVs in `sample_data/` verwenden.

## 2. Tech-Stack (einfach & wartbar)
- **Backend:** Python 3.11+ mit **FastAPI** + `uvicorn`.
- **Datenbank:** **SQLite** (lokale Datei `data/haushaltsbuch.db`) als Single Source of Truth.
- **Regel-Speicher:** SQLite-Tabelle `rules` (optional zusätzlich Export/Import als `rules.json` für Backup/Versionierung).
- **Frontend:** Vanilla HTML/CSS/JS (oder leichtgewichtiges ES-Modules-Setup), ausgeliefert direkt durch FastAPI als Static Files.
- **Charts:** **Apache ECharts** (lokal abgelegt in `static/vendor/echarts.min.js`) für **Pie/Donut-Chart** und **Sankey-Diagramm**.

## 3. Datenmodell (SQLite)
*(Hinweis: `PRAGMA foreign_keys = ON;` wird bei jeder DB-Verbindung aktiviert.)*

### Tabelle `transactions`
- `id` (INTEGER PK)
- `dedup_hash` (TEXT UNIQUE NOT NULL) – SHA-256 aus normalisiertem `account_name|booking_date|amount_cents|iban_or_counterparty|purpose|occurrence_index` (wobei `occurrence_index` pro identischem Buchungstupel `(account_name, booking_date, amount_cents, iban_or_counterparty, purpose)` innerhalb derselben Datei bei `0` beginnend hochgezählt wird)
- `account_name` (TEXT NOT NULL) – z. B. `Girokonto`, `Kreditkarte`, `Tagesgeld`
- `booking_date` (TEXT NOT NULL) – ISO-Format `YYYY-MM-DD`
- `amount_cents` (INTEGER NOT NULL) – Ganzzahl (negativ = Ausgabe, positiv = Einnahme)
- `counterparty` (TEXT) – normalisierter Empfänger/Auftraggeber
- `iban` (TEXT) – bereinigt (Uppercase, ohne Leerzeichen)
- `mandate_ref` (TEXT) – SEPA-Mandatsreferenz (falls vorhanden)
- `purpose` (TEXT) – Verwendungszweck
- `category` (TEXT) – z. B. `Wohnen`, `Lebensmittel`, `Gehalt`, `NULL` wenn unkategorisiert
- `tx_type` (TEXT NOT NULL) – `income` | `expense` | `transfer` (Umbuchungen zwischen eigenen Konten!)
- `category_source` (TEXT) – `rule` | `manual` | `uncategorized`
- `matched_rule_id` (INTEGER NULL, FK -> `rules.id` ON DELETE SET NULL)
- `raw_json` (TEXT) – Originalzeile als JSON zur Nachvollziehbarkeit
- `created_at` (TEXT)

### Tabelle `rules`
- `id` (INTEGER PK)
- `name` (TEXT)
- `priority` (INTEGER NOT NULL) – niedriger Wert = höhere Priorität
- `match_field` (TEXT NOT NULL) – `iban` | `mandate_ref` | `counterparty` | `purpose`
- `match_type` (TEXT NOT NULL) – `exact` | `contains` | `regex`
- `pattern` (TEXT NOT NULL)
- `target_category` (TEXT NOT NULL)
- `target_tx_type` (TEXT NOT NULL) – `income` | `expense` | `transfer`
- `active` (INTEGER DEFAULT 1)

## 4. Kern-Logik & Anforderungen

### A. CSV-Normalisierer (Backend)
- Unterstützt flexible CSV-Dialekte:
  - Trennzeichen `;` oder `,` (automatisch erkannt oder per Profil konfiguriert).
  - Encoding: automatisches Fallback-Decoding (`utf-8-sig` → `cp1252` / Latin-1).
  - Deutsches Zahlenformat `1.234,56` → `-123456` Cent, deutsches Datum `DD.MM.YYYY` → `YYYY-MM-DD`.
- Konfigurierbares Bank-Profil in `config/bank_profiles.json` (mit einem generischen Default-Profil):
  - Spalten-Mapping auf Ziel-Felder inkl. Unterstützung für **getrennte Betragsspalten** (`Soll`/`Haben` bzw. Betrag + `Soll/Haben`-Kennzeichen `S`/`H`).
  - Unterstützung für **Metadaten-Header & Fußzeilen** (z. B. `skip_rows` oder automatische Header-Zeilen-Erkennung anhand erwarteter Spaltennamen).
  - Optionales Filtern/Überspringen von **vorgemerkten/ungebuchten Umsätzen** (z. B. über Status-Spalte oder fehlendes Buchungsdatum).
- **Deduplizierung:** Zeilen mit bereits existierendem `dedup_hash` werden übersprungen (mit Import-Zusammenfassung: *X neu, Y übersprungen, Z ignoriert/vorgemerkt*).

### B. Regel-Engine (Backend)
- Prioritätsreihenfolge beim Kategorisieren:
  1. `category_source == 'manual'` bleibt **unberührt** (Manual Override gewinnt immer, außer `overwrite_manual=true` wird explizit übergeben).
  2. Aktive Regeln (`active == 1`) sortiert nach `priority` ASC (`iban`/`mandate_ref` typischerweise vor `counterparty`/`purpose`).
  3. Keine Treffer → `category = NULL`, `category_source = 'uncategorized'`, `matched_rule_id = NULL`.
- **Regel-Vorschau (Conflict Check):** Vor dem Speichern/Anwenden einer neuen Regel zeigt das Backend an, auf wie viele bestehende Buchungen sie zutrifft und wie viele davon `manual` sind (werden standardmäßig **nicht** überschrieben, außer der Nutzer bestätigt explizit über `overwrite_manual: true`).
- **Löschen einer Regel:** Durch `ON DELETE SET NULL` bleiben bereits kategorisierte Buchungen zunächst erhalten (oder können über „Alle Regeln neu anwenden“ neu berechnet werden).

### C. REST-API (FastAPI)
- `POST /api/import` – Multipart-CSV-Upload + `account_name` + `profile_name` → normalisiert, dedupliziert, wendet aktive Regeln an, liefert Statistik.
- `GET /api/transactions` – Filterbar nach `month`, `category`, `tx_type`, `status=uncategorized`, `search`.
- `PATCH /api/transactions/{id}` – Setzt manuelle Kategorie/`tx_type` (`category_source='manual'`, `matched_rule_id=NULL`).
- `GET /api/categories` – Liefert die verfügbaren Kategorien (Kombination aus Default-Taxonomie in `config/categories.json` und bereits in `transactions`/`rules` verwendeten Kategorien).
- `GET /api/rules` / `POST /api/rules` / `PATCH /api/rules/{id}` / `DELETE /api/rules/{id}` – CRUD für Regeln inkl. Aktivieren/Deaktivieren, Priorität und Pattern-Bearbeitung. `POST /api/rules` unterstützt `apply_immediately: bool = true` und `overwrite_manual: bool = false`.
- `POST /api/rules/preview` – Gibt betroffene Buchungen & Konfliktzahl (`manual_conflicts`) für eine geplante Regel zurück.
- `POST /api/rules/apply` – Wendet alle aktiven Regeln auf nicht-manuelle Buchungen an (optional `overwrite_manual: bool = false`).
- `GET /api/analytics?from=...&to=...` – Aggregierte Daten (ohne `tx_type='transfer'`):
  - **KPIs:** Einnahmen, Ausgaben, Saldo, Anzahl unkategorisiert.
  - **Pie/Donut-Daten:** Netto-Ausgaben nach Kategorie (Erstattungen innerhalb einer Ausgabenkategorie werden gegengerechnet; Kategorien mit Gesamtwert <= 0 werden im Pie-Chart ausgeblendet). Unkategorisierte Ausgaben erscheinen als `Unkategorisiert`.
  - **Sankey-Daten:** `Einnahmen-Kategorien -> Gesamtbudget -> Ausgaben-Kategorien` (inkl. `Unkategorisiert` für konsistente Summen zu den KPIs).
    - Bei Überschuss (`Einnahmen > Ausgaben`): Knoten `Ersparnis` auf der Ausgabenseite.
    - Bei Defizit (`Ausgaben > Einnahmen`): Knoten `Rücklagen / Defizit -> Gesamtbudget` auf der Einnahmenseite.
    - **Zyklus-Schutz für ECharts:** Knoten-IDs werden intern nach Seite gepräfixt (z. B. `in:Sonstiges`, `out:Sonstiges`), sodass gleichnamige Kategorien auf beiden Seiten keinen Zyklus erzeugen; im UI-Label wird der Präfix ausgeblendet.

## 5. UI-Struktur (3 Tabs, einheitliche Seite)
*(Sicherheit: Alle aus CSVs stammenden Buchungsfelder wie `counterparty`, `purpose`, `iban` werden im DOM ausschließlich sicher über `textContent` gerendert, niemals unescaped via `innerHTML`.)*
1. **Dashboard:** Zeitraum-Filter, KPI-Karten, Pie-Chart (Ausgaben), Sankey-Diagramm (Cashflow ohne Transfers).
2. **Import & Aufräumen:** Drag-&-Drop CSV-Upload mit Konto-Auswahl + Tabelle aller **unkategorisierten Buchungen**. Pro Zeile: Dropdown/Autocomplete (mit Default-Kategorien + freier Eingabe) für Kategorie + Typ (`expense`/`income`/`transfer`) + Button *„Nur hier speichern“* vs. *„Als Regel merken“* (öffnet kleine Vorschau inkl. Konflikt-Hinweis).
3. **Regeln & Buchungen:** Durchsuchbare Gesamtliste der Buchungen + Verwaltung der Regeln (anlegen, bearbeiten/aktivieren, testen/Vorschau, löschen, „Alle Regeln neu anwenden“).

## 6. Projektstruktur
```text
haushaltsbuch/
├── app/
│   ├── main.py            # FastAPI-App, Static-Mount, API-Routen
│   ├── db.py              # SQLite-Init & Helper
│   ├── normalizer.py      # CSV-Parsing, Bank-Profile, Dedup-Hash
│   └── rules_engine.py    # Matching, Prioritäten, Conflict-Preview
├── static/
│   ├── index.html
│   ├── app.js
│   ├── styles.css
│   └── vendor/
│       └── echarts.min.js # Lokal gebündeltes Apache ECharts (kein CDN)
├── config/
│   ├── bank_profiles.json
│   └── categories.json    # Default-Kategorien für initialen Start
├── sample_data/           # Nur synthetische Dummy-CSVs!
│   └── dummy_giro.csv
├── data/                  # In .gitignore (echte DB)
├── requirements.txt
└── .gitignore
```

## 7. Akzeptanzkriterien für MVP
- Start über einen Befehl (z. B. `uvicorn app.main:app --host 127.0.0.1 --port 8000`).
- Einmaliger Import von `sample_data/dummy_giro.csv` legt Buchungen an; ein zweiter Import derselben Datei erzeugt 0 Duplikate.
- Interne Umbuchungen (`tx_type='transfer'`) verfälschen weder Pie-Chart noch Sankey.
- Neue Regel aus der UI-Aufräum-Liste kategorisiert sofort passende bestehende (nicht-manuelle) und zukünftige Buchungen.
- App funktioniert komplett offline ohne externe Requests im Browser-Netzwerk-Tab.
