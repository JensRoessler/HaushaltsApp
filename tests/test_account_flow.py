"""Tests für Kontenfluss-Ansicht (PV-Schema) und Transfer-Pairing."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import get_connection, init_db
from app.main import app


class TestAccountFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "account_flow_test.db"
        init_db(self.db_path)
        app.state.db_path = self.db_path
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_paired_bidirectional_and_unpaired_transfers_and_account_balances(self) -> None:
        with get_connection(self.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    # Einnahme auf Girokonto
                    ("af1", "Girokonto", "2026-12-01", 300000, "Arbeitgeber", "Gehalt", "Gehalt", "income", "manual"),
                    # Ausgabe auf Girokonto
                    ("af2", "Girokonto", "2026-12-02", -120000, "Vermieter", "Miete", "Wohnen", "expense", "manual"),
                    # Gepaarte Umbuchung Girokonto -> Tagesgeld innerhalb von +2 Tagen (500 EUR)
                    ("af3", "Girokonto", "2026-12-01", -50000, "Tagesgeld", "Rücklage", "Umbuchung", "transfer", "manual"),
                    ("af4", "Tagesgeld", "2026-12-03", 50000, "Girokonto", "Rücklage", "Umbuchung", "transfer", "manual"),
                    # Gegenläufige gepaarte Umbuchung Tagesgeld -> Girokonto im selben Monat (200 EUR)
                    ("af5", "Tagesgeld", "2026-12-10", -20000, "Girokonto", "Rückbuchung", "Umbuchung", "transfer", "manual"),
                    ("af6", "Girokonto", "2026-12-10", 20000, "Tagesgeld", "Rückbuchung", "Umbuchung", "transfer", "manual"),
                    # Ungepaarte Sparrate (kein Depot-CSV importiert)
                    ("af7", "Girokonto", "2026-12-15", -25000, "Broker", "ETF Sparplan", "Sparen", "savings", "manual"),
                    # Ungepaarter Transfer (zu großer Datumsabstand > 2 Tage / Gegenseite fehlt)
                    ("af8", "Girokonto", "2026-12-20", -10000, "Unbekannt", "Umbuchung offen", "Umbuchung", "transfer", "manual"),
                    # Buchung außerhalb des Dezember-Filters
                    ("af9", "Girokonto", "2026-11-28", -5000, "Shop", "Nov", "Sonstiges", "expense", "manual"),
                ],
            )
            conn.commit()

        res = self.client.get("/api/accounts/flow", params={"from": "2026-12-01", "to": "2026-12-31"})
        self.assertEqual(res.status_code, 200)
        data = res.json()

        # 1. Konto-Summen: inflow_cents - outflow_cents == net_cents auf den Cent genau
        accounts = {a["account_name"]: a for a in data["accounts"]}
        self.assertEqual(set(accounts.keys()), {"Girokonto", "Tagesgeld"})
        for acct in accounts.values():
            self.assertEqual(acct["inflow_cents"] - acct["outflow_cents"], acct["net_cents"])

        # Girokonto: In = 300000 + 20000 = 320000, Out = 120000 + 50000 + 25000 + 10000 = 205000
        self.assertEqual(accounts["Girokonto"]["inflow_cents"], 320000)
        self.assertEqual(accounts["Girokonto"]["outflow_cents"], 205000)
        self.assertEqual(accounts["Girokonto"]["net_cents"], 115000)
        self.assertEqual(accounts["Girokonto"]["tx_count"], 6)

        # Tagesgeld: In = 50000, Out = 20000
        self.assertEqual(accounts["Tagesgeld"]["inflow_cents"], 50000)
        self.assertEqual(accounts["Tagesgeld"]["outflow_cents"], 20000)
        self.assertEqual(accounts["Tagesgeld"]["net_cents"], 30000)
        self.assertEqual(accounts["Tagesgeld"]["tx_count"], 2)

        # 2. Kanten prüfen
        edges = data["edges"]
        edge_map = {(e["source"], e["target"], e["kind"], e["paired"]): e for e in edges}

        # Gepaarte Hin- und Rückbuchung als zwei getrennte Kanten
        self.assertIn(("acc:Girokonto", "acc:Tagesgeld", "transfer", True), edge_map)
        self.assertEqual(edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", True)]["value_cents"], 50000)
        self.assertEqual(edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", True)]["tx_count"], 1)

        self.assertIn(("acc:Tagesgeld", "acc:Girokonto", "transfer", True), edge_map)
        self.assertEqual(edge_map[("acc:Tagesgeld", "acc:Girokonto", "transfer", True)]["value_cents"], 20000)
        self.assertEqual(edge_map[("acc:Tagesgeld", "acc:Girokonto", "transfer", True)]["tx_count"], 1)

        # Ungepaarte Kanten (paired == False)
        self.assertIn(("acc:Girokonto", "ext:savings_target", "savings", False), edge_map)
        self.assertEqual(edge_map[("acc:Girokonto", "ext:savings_target", "savings", False)]["value_cents"], 25000)

        self.assertIn(("acc:Girokonto", "ext:unpaired", "transfer", False), edge_map)
        self.assertEqual(edge_map[("acc:Girokonto", "ext:unpaired", "transfer", False)]["value_cents"], 10000)

        # 3. Kontroll-Liste ungepaarter Transfers
        unpaired_purposes = {u["purpose"] for u in data["unpaired_transfers"]}
        self.assertEqual(unpaired_purposes, {"ETF Sparplan", "Umbuchung offen"})

        # 4. Bestehendes /api/analytics bleibt unverändert funktional
        analytics = self.client.get("/api/analytics", params={"from": "2026-12-01", "to": "2026-12-31"})
        self.assertEqual(analytics.status_code, 200)
        akpis = analytics.json()["kpis"]
        self.assertEqual(akpis["income_cents"], 300000)
        self.assertEqual(akpis["expense_cents"], 120000)
        self.assertEqual(akpis["savings_cents"], 25000)


if __name__ == "__main__":
    unittest.main()
