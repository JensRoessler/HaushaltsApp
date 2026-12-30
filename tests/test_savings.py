"""Tests für Transaktionstyp 'savings' (Sparen & Investments) inkl. SQLite-Migration."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import BASE_DIR, get_connection, init_db
from app.main import app

DUMMY_CSV = BASE_DIR / "sample_data" / "dummy_giro.csv"


class TestSavingsTxType(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "savings_test.db"
        init_db(self.db_path)
        app.state.db_path = self.db_path
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_sqlite_migration_preserves_data_and_allows_savings(self) -> None:
        legacy_db = Path(self.tmpdir.name) / "legacy.db"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT,
                    priority INTEGER NOT NULL,
                    match_field TEXT NOT NULL CHECK (match_field IN ('iban', 'mandate_ref', 'counterparty', 'purpose')),
                    match_type TEXT NOT NULL CHECK (match_type IN ('exact', 'contains', 'regex')),
                    pattern TEXT NOT NULL,
                    target_category TEXT NOT NULL,
                    target_tx_type TEXT NOT NULL CHECK (target_tx_type IN ('income', 'expense', 'transfer')),
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_hash TEXT UNIQUE NOT NULL,
                    account_name TEXT NOT NULL,
                    booking_date TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    counterparty TEXT,
                    iban TEXT,
                    mandate_ref TEXT,
                    purpose TEXT,
                    category TEXT,
                    tx_type TEXT NOT NULL CHECK (tx_type IN ('income', 'expense', 'transfer')),
                    category_source TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category_source IN ('rule', 'manual', 'uncategorized')),
                    matched_rule_id INTEGER NULL REFERENCES rules(id) ON DELETE SET NULL,
                    raw_json TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            conn.execute(
                """
                INSERT INTO rules (id, name, priority, match_field, match_type, pattern, target_category, target_tx_type, active)
                VALUES (7, 'Alt-Regel', 10, 'purpose', 'contains', 'Miete', 'Wohnen', 'expense', 1)
                """
            )
            conn.execute(
                """
                INSERT INTO transactions (
                    id, dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source, matched_rule_id
                ) VALUES (
                    42, 'hash-42', 'Girokonto', '2026-11-01', -100000,
                    'Vermieter', 'Miete Nov', 'Wohnen', 'expense', 'rule', 7
                )
                """
            )
            conn.commit()

        # Migration via init_db ausführen
        init_db(legacy_db)

        with get_connection(legacy_db) as conn:
            # Bestehende Daten und IDs erhalten
            rule = conn.execute("SELECT * FROM rules WHERE id = 7").fetchone()
            self.assertIsNotNone(rule)
            self.assertEqual(rule["target_tx_type"], "expense")

            tx = conn.execute("SELECT * FROM transactions WHERE id = 42").fetchone()
            self.assertIsNotNone(tx)
            self.assertEqual(tx["matched_rule_id"], 7)

            # Neue 'savings'-Einträge werden akzeptiert
            conn.execute(
                """
                INSERT INTO rules (name, priority, match_field, match_type, pattern, target_category, target_tx_type, active)
                VALUES ('ETF', 20, 'purpose', 'contains', 'ETF', 'Sparen', 'savings', 1)
                """
            )
            conn.execute(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES (
                    'hash-sav', 'Girokonto', '2026-11-05', -25000,
                    'Broker', 'ETF Sparplan', 'Sparen', 'savings', 'manual'
                )
                """
            )
            conn.commit()

    def test_savings_rule_manual_override_analytics_and_sankey(self) -> None:
        # 1. Regeln anlegen (inkl. target_tx_type = 'savings')
        r_income = self.client.post(
            "/api/rules",
            json={
                "name": "Gehalt",
                "priority": 10,
                "match_field": "purpose",
                "match_type": "contains",
                "pattern": "Gehalt",
                "target_category": "Gehalt",
                "target_tx_type": "income",
            },
        )
        self.assertEqual(r_income.status_code, 201)

        r_savings = self.client.post(
            "/api/rules",
            json={
                "name": "ETF Sparplan",
                "priority": 15,
                "match_field": "purpose",
                "match_type": "contains",
                "pattern": "ETF",
                "target_category": "Sparen",
                "target_tx_type": "savings",
            },
        )
        self.assertEqual(r_savings.status_code, 201)
        self.assertEqual(r_savings.json()["rule"]["target_tx_type"], "savings")

        # Preview mit target_tx_type = 'savings' funktioniert ohne 422
        preview = self.client.post(
            "/api/rules/preview",
            json={
                "match_field": "purpose",
                "match_type": "contains",
                "pattern": "ETF",
                "target_category": "Sparen",
                "target_tx_type": "savings",
            },
        )
        self.assertEqual(preview.status_code, 200)

        # 2. CSV-Import mit Gehalt, Konsumausgabe, Sparplan und Umbuchung
        csv_content = (
            "Buchungstag;Begünstigter/Zahlungspflichtiger;Kontonummer/IBAN;Verwendungszweck;Betrag\n"
            "01.11.26;Arbeitgeber GmbH;DE1111111111;Gehalt November;3.000,00\n"
            "05.11.26;Supermarkt;DE2222222222;Einkauf;-500,00\n"
            "10.11.26;Trade Republic;DE3333333333;ETF Sparplan MSCI World;-250,00\n"
            "12.11.26;Tagesgeld;DE4444444444;Interne Umbuchung;-400,00\n"
            "15.11.26;Rücklage Kinder;DE5555555555;Sparrate Kinder;-150,00\n"
        ).encode("cp1252")

        imp = self.client.post(
            "/api/import",
            data={"account_name": "Girokonto", "profile_name": "sparkasse_camt"},
            files={"file": ("test.csv", csv_content, "text/csv")},
        )
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["inserted"], 5)

        txs = self.client.get("/api/transactions").json()["transactions"]
        by_cp = {t["counterparty"]: t for t in txs}

        # ETF Sparplan wurde per Regel als savings kategorisiert
        self.assertEqual(by_cp["Trade Republic"]["tx_type"], "savings")
        self.assertEqual(by_cp["Trade Republic"]["category"], "Sparen")
        self.assertEqual(by_cp["Trade Republic"]["category_source"], "rule")

        # Tagesgeld manuell als transfer markieren
        res_transfer = self.client.patch(
            f"/api/transactions/{by_cp['Tagesgeld']['id']}",
            json={"category": "Umbuchung", "tx_type": "transfer"},
        )
        self.assertEqual(res_transfer.status_code, 200)

        # Rücklage Kinder manuell als savings markieren (ohne 422)
        res_manual_sav = self.client.patch(
            f"/api/transactions/{by_cp['Rücklage Kinder']['id']}",
            json={"category": "Sparen Kinder", "tx_type": "savings"},
        )
        self.assertEqual(res_manual_sav.status_code, 200)
        self.assertEqual(res_manual_sav.json()["transaction"]["tx_type"], "savings")
        self.assertEqual(res_manual_sav.json()["transaction"]["category_source"], "manual")

        # Regeln erneut anwenden -> manuelle Buchung bleibt geschützt
        reapply = self.client.post(
            "/api/rules/apply",
            json={"only_uncategorized": False, "overwrite_manual": False},
        )
        self.assertEqual(reapply.status_code, 200)
        txs_after = self.client.get("/api/transactions").json()["transactions"]
        kinder_tx = next(t for t in txs_after if t["counterparty"] == "Rücklage Kinder")
        self.assertEqual(kinder_tx["tx_type"], "savings")
        self.assertEqual(kinder_tx["category"], "Sparen Kinder")
        self.assertEqual(kinder_tx["category_source"], "manual")

        # Selbst bei overwrite_manual=True darf eine nicht-gematchte manuelle Buchung nie auf uncategorized zurückgesetzt werden
        reapply_force = self.client.post(
            "/api/rules/apply",
            json={"only_uncategorized": False, "overwrite_manual": True},
        )
        self.assertEqual(reapply_force.status_code, 200)
        txs_after_force = self.client.get("/api/transactions").json()["transactions"]
        kinder_tx_force = next(t for t in txs_after_force if t["counterparty"] == "Rücklage Kinder")
        self.assertEqual(kinder_tx_force["tx_type"], "savings")
        self.assertEqual(kinder_tx_force["category"], "Sparen Kinder")
        self.assertEqual(kinder_tx_force["category_source"], "manual")

        # 3. Analytics & Sankey prüfen
        analytics = self.client.get("/api/analytics").json()
        kpis = analytics["kpis"]

        # Einnahmen: 3000,00 EUR = 300000 Cent
        self.assertEqual(kpis["income_cents"], 300000)
        # Ausgaben: 500,00 EUR = 50000 Cent (ohne Sparraten und ohne Umbuchung)
        self.assertEqual(kpis["expense_cents"], 50000)
        # Sparen: 250,00 + 150,00 = 400,00 EUR = 40000 Cent
        self.assertEqual(kpis["savings_cents"], 40000)
        # Freier Überschuss: 300000 - 50000 - 40000 = 210000 Cent
        self.assertEqual(kpis["balance_cents"], 210000)
        self.assertEqual(
            kpis["balance_cents"],
            kpis["income_cents"] - kpis["expense_cents"] - kpis["savings_cents"],
        )

        # Pie-Chart enthält nur echte Konsumausgaben (Supermarkt -> Unkategorisiert)
        pie_names = {item["name"] for item in analytics["pie_expenses"]}
        self.assertNotIn("Sparen", pie_names)
        self.assertNotIn("Sparen Kinder", pie_names)
        self.assertNotIn("Umbuchung", pie_names)
        self.assertEqual(sum(item["value_cents"] for item in analytics["pie_expenses"]), 50000)

        # Sankey enthält beide Spar-Kategorien als sav:-Zielknoten und Rest-Ersparnis
        sankey_nodes = {n["name"]: n["display_name"] for n in analytics["sankey"]["nodes"]}
        self.assertIn("sav:Sparen", sankey_nodes)
        self.assertEqual(sankey_nodes["sav:Sparen"], "Sparen (Sparen)")
        self.assertIn("sav:Sparen Kinder", sankey_nodes)
        self.assertEqual(sankey_nodes["sav:Sparen Kinder"], "Sparen Kinder (Sparen)")
        self.assertNotIn("out:Umbuchung", sankey_nodes)
        self.assertNotIn("savings_rate_pct", kpis)
        self.assertEqual(kpis["stock_income_cents"], 0)

        links_by_target = {
            (l["source"], l["target"]): l["value_cents"]
            for l in analytics["sankey"]["links"]
        }
        self.assertEqual(links_by_target[("budget", "sav_group:Sparen")], 40000)
        self.assertEqual(links_by_target[("sav_group:Sparen", "sav:Sparen")], 25000)
        self.assertEqual(links_by_target[("sav_group:Sparen", "sav:Sparen Kinder")], 15000)
        self.assertEqual(links_by_target[("budget", "out:Rest / Puffer")], 210000)
        self.assertEqual(kpis["total_saved_cents"], 40000)

    def test_sankey_no_collision_and_stock_income_kpi(self) -> None:
        with get_connection(self.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("h1", "Girokonto", "2026-11-01", 300000, "Arbeitgeber", "Gehalt", "Gehalt", "income", "manual"),
                    ("h2", "Depot", "2026-11-02", 50000, "Arbeitgeber (Aktienprogramm)", "RSU", "Gehalt (Aktien)", "income", "manual"),
                    # Fälschlich als savings markierte positive Aktien-Gutschrift über account_name='aktien_gehalt'
                    ("h2b", "aktien_gehalt", "2026-11-02", 25000, "Arbeitgeber", "Vesting", "Sonstiges", "savings", "manual"),
                    ("h3", "Girokonto", "2026-11-03", -10000, "Shop", "Gebühr", "Sonstiges", "expense", "manual"),
                    ("h4", "Girokonto", "2026-11-04", -20000, "Broker", "Sparrate", "Sonstiges", "savings", "manual"),
                ],
            )
            conn.commit()

        # Einmalige/idempotente DB-Korrektur durch init_db setzt h2b auf 'income' zurück
        init_db(self.db_path)
        with get_connection(self.db_path) as conn:
            h2b = conn.execute("SELECT tx_type FROM transactions WHERE dedup_hash = 'h2b'").fetchone()
            self.assertEqual(h2b["tx_type"], "income")

        analytics = self.client.get("/api/analytics").json()
        kpis = analytics["kpis"]
        self.assertEqual(kpis["income_cents"], 375000)
        self.assertEqual(kpis["stock_income_cents"], 75000)
        self.assertEqual(kpis["expense_cents"], 10000)
        self.assertEqual(kpis["savings_cents"], 20000)
        self.assertEqual(kpis["total_saved_cents"], kpis["stock_income_cents"] + kpis["savings_cents"])
        self.assertEqual(kpis["total_saved_cents"], 95000)
        self.assertEqual(kpis["balance_cents"], 345000)
        self.assertNotIn("savings_rate_pct", kpis)

        sankey = analytics["sankey"]
        node_map = {n["name"]: n["display_name"] for n in sankey["nodes"]}
        self.assertEqual(node_map["in:Aktien Arbeitgeber"], "Aktien Arbeitgeber")
        self.assertEqual(node_map["sav_group:Sparen"], "Sparen")
        self.assertEqual(node_map["sav:Aktien Arbeitgeber"], "Aktien Arbeitgeber (Sparen)")
        self.assertNotIn("in:Gehalt (Aktien)", node_map)
        self.assertEqual(node_map["out:Sonstiges"], "Sonstiges")
        self.assertEqual(node_map["sav:Sonstiges"], "Sonstiges (Sparen)")
        self.assertEqual(node_map["out:Rest / Puffer"], "Rest / Puffer")

        link_targets = [(l["source"], l["target"]) for l in sankey["links"]]
        self.assertIn(("in:Aktien Arbeitgeber", "budget"), link_targets)
        self.assertIn(("budget", "sav_group:Sparen"), link_targets)
        self.assertIn(("sav_group:Sparen", "sav:Aktien Arbeitgeber"), link_targets)
        self.assertIn(("sav_group:Sparen", "sav:Sonstiges"), link_targets)
        # Keine doppelten Links trotz gleichnamiger Kategorie 'Sonstiges'
        self.assertEqual(len(link_targets), len(set(link_targets)))

        # Sankey-Fluss ist exakt balanciert: sum(links in) == sum(links out) für budget und sav_group:Sparen
        sum_in = sum(l["value_cents"] for l in sankey["links"] if l["target"] == "budget")
        sum_out = sum(l["value_cents"] for l in sankey["links"] if l["source"] == "budget")
        self.assertEqual(sum_in, sum_out)
        self.assertEqual(sum_in, 375000)

        sav_in = sum(l["value_cents"] for l in sankey["links"] if l["target"] == "sav_group:Sparen")
        sav_out = sum(l["value_cents"] for l in sankey["links"] if l["source"] == "sav_group:Sparen")
        self.assertEqual(sav_in, sav_out)
        self.assertEqual(sav_in, 95000)


if __name__ == "__main__":
    unittest.main()
