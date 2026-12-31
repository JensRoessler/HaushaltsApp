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
        edge_map = {
            (e["source"], e["target"], e["kind"], e["mapping_source"], e["paired"]): e
            for e in edges
        }

        # Gepaarte Hin- und Rückbuchung als zwei getrennte Kanten
        self.assertIn(("acc:Girokonto", "acc:Tagesgeld", "transfer", "paired", True), edge_map)
        self.assertEqual(
            edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", "paired", True)]["value_cents"],
            50000,
        )
        self.assertEqual(
            edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", "paired", True)]["tx_count"],
            1,
        )
        paired_txs = edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", "paired", True)]["transactions"]
        self.assertEqual(len(paired_txs), 2)
        self.assertEqual({t["account_name"] for t in paired_txs}, {"Girokonto", "Tagesgeld"})

        self.assertIn(("acc:Tagesgeld", "acc:Girokonto", "transfer", "paired", True), edge_map)
        self.assertEqual(
            edge_map[("acc:Tagesgeld", "acc:Girokonto", "transfer", "paired", True)]["value_cents"],
            20000,
        )
        self.assertEqual(
            edge_map[("acc:Tagesgeld", "acc:Girokonto", "transfer", "paired", True)]["tx_count"],
            1,
        )

        # Ungepaarte Kanten (paired == False, mapping_source == "unmapped")
        self.assertIn(("acc:Girokonto", "ext:savings_target", "savings", "unmapped", False), edge_map)
        self.assertEqual(
            edge_map[("acc:Girokonto", "ext:savings_target", "savings", "unmapped", False)]["value_cents"],
            25000,
        )

        self.assertIn(("acc:Girokonto", "ext:missing", "transfer", "unmapped", False), edge_map)
        self.assertEqual(
            edge_map[("acc:Girokonto", "ext:missing", "transfer", "unmapped", False)]["value_cents"],
            10000,
        )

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

    def test_accounts_registry_and_iban_mapping(self) -> None:
        with get_connection(self.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, iban, purpose, category, tx_type, category_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("ib1", "Girokonto", "2026-12-01", 300000, "Arbeitgeber", "DE1111", "Gehalt", "Gehalt", "income", "manual"),
                    # Abfluss auf Girokonto mit IBAN eines externen Tagesgelds (kein Tagesgeld-CSV importiert)
                    ("ib2", "Girokonto", "2026-12-05", -40000, "ING Extra", "DE89 3704 0044 0532 0130 00", "Tagesgeld", "Umbuchung", "transfer", "manual"),
                    # Sparrate auf Girokonto mit IBAN des Aktiendepots
                    ("ib3", "Girokonto", "2026-12-10", -25000, "Trade Republic", "DE22999988887777666655", "ETF Sparplan", "Sparen", "savings", "manual"),
                ],
            )
            conn.commit()

        # 1. Vor Registry-Eintrag: Girokonto erscheint als nicht-registriert, beide Abflüsse sind ungepaart
        acc_list_before = self.client.get("/api/accounts").json()["accounts"]
        self.assertEqual(len(acc_list_before), 1)
        self.assertEqual(acc_list_before[0]["name"], "Girokonto")
        self.assertFalse(acc_list_before[0]["registered"])

        flow_before = self.client.get("/api/accounts/flow").json()
        self.assertEqual(len(flow_before["unpaired_transfers"]), 2)
        self.assertEqual(
            {u["iban"] for u in flow_before["unpaired_transfers"]},
            {"DE89370400440532013000", "DE22999988887777666655"},
        )

        # 2. Tagesgeld und Aktiendepot per POST /api/accounts mit IBAN anlegen
        r_tg = self.client.post(
            "/api/accounts",
            json={
                "name": "Tagesgeld",
                "account_type": "savings",
                "iban": "de89 3704 0044 0532 0130 00",
                "is_external_tracked": 1,
            },
        )
        self.assertEqual(r_tg.status_code, 200)
        self.assertEqual(r_tg.json()["account"]["iban"], "DE89370400440532013000")

        # Doppelte IBAN wird abgelehnt
        r_dup = self.client.post(
            "/api/accounts",
            json={"name": "Anderes Konto", "account_type": "savings", "iban": "DE89370400440532013000"},
        )
        self.assertEqual(r_dup.status_code, 400)

        r_dep = self.client.post(
            "/api/accounts",
            json={
                "name": "Aktiendepot",
                "account_type": "brokerage",
                "iban": "DE22999988887777666655",
                "is_external_tracked": 1,
            },
        )
        self.assertEqual(r_dep.status_code, 200)

        # 3. Kontenfluss nutzt jetzt explizites IBAN-Mapping (mapping_source == "iban")
        flow_after = self.client.get("/api/accounts/flow").json()
        self.assertEqual(flow_after["unpaired_transfers"], [])
        accounts_after = {a["account_name"]: a for a in flow_after["accounts"]}
        self.assertEqual(accounts_after["Tagesgeld"]["inflow_cents"], 40000)
        self.assertEqual(accounts_after["Tagesgeld"]["outflow_cents"], 0)
        self.assertEqual(accounts_after["Tagesgeld"]["net_cents"], 40000)
        self.assertEqual(accounts_after["Tagesgeld"]["tx_count"], 1)
        self.assertEqual(accounts_after["Aktiendepot"]["inflow_cents"], 25000)
        self.assertEqual(accounts_after["Aktiendepot"]["outflow_cents"], 0)
        self.assertEqual(accounts_after["Aktiendepot"]["net_cents"], 25000)
        self.assertEqual(accounts_after["Aktiendepot"]["tx_count"], 1)
        edge_map = {
            (e["source"], e["target"], e["kind"], e["mapping_source"], e["paired"]): e
            for e in flow_after["edges"]
        }
        self.assertEqual(
            edge_map[("acc:Girokonto", "acc:Tagesgeld", "transfer", "iban", True)]["value_cents"],
            40000,
        )
        self.assertEqual(
            edge_map[("acc:Girokonto", "acc:Aktiendepot", "savings", "iban", True)]["value_cents"],
            25000,
        )

        # 4. Registry-Eintrag löschen lässt transactions unberührt
        tg_id = r_tg.json()["account"]["id"]
        del_res = self.client.delete(f"/api/accounts/{tg_id}")
        self.assertEqual(del_res.status_code, 200)
        txs = self.client.get("/api/transactions").json()["transactions"]
        self.assertEqual(len(txs), 3)

    def test_parent_account_alias_merges_stock_and_sales_account(self) -> None:
        with get_connection(self.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("st1", "Aktien", "2026-12-01", 500000, "Arbeitgeber", "RSU Vesting", "Gehalt (Aktien)", "income", "manual"),
                    ("st2", "Aktien_Verkauf", "2026-12-10", -150000, "Girokonto", "Aktienverkauf", "Umbuchung", "transfer", "manual"),
                    ("st3", "Girokonto", "2026-12-11", 150000, "Broker", "Aktienverkauf", "Umbuchung", "transfer", "manual"),
                ],
            )
            conn.commit()

        # Selbst-Referenz wird abgelehnt
        r_self = self.client.post(
            "/api/accounts",
            json={"name": "Aktien", "account_type": "brokerage", "parent_account": "Aktien"},
        )
        self.assertEqual(r_self.status_code, 400)

        # Aktien-Hauptkonto und Alias Aktien_Verkauf -> Aktien anlegen
        self.assertEqual(
            self.client.post("/api/accounts", json={"name": "Aktien", "account_type": "brokerage"}).status_code,
            200,
        )
        r_alias = self.client.post(
            "/api/accounts",
            json={"name": "Aktien_Verkauf", "account_type": "brokerage", "parent_account": "Aktien"},
        )
        self.assertEqual(r_alias.status_code, 200)
        self.assertEqual(r_alias.json()["account"]["parent_account"], "Aktien")

        # Zyklus Aktien -> Aktien_Verkauf -> Aktien wird abgelehnt
        r_cycle = self.client.post(
            "/api/accounts",
            json={"name": "Aktien", "account_type": "brokerage", "parent_account": "Aktien_Verkauf"},
        )
        self.assertEqual(r_cycle.status_code, 400)

        # Im Kontenfluss erscheinen nur noch Aktien und Girokonto
        flow = self.client.get("/api/accounts/flow", params={"from": "2026-12-01", "to": "2026-12-31"}).json()
        accounts = {a["account_name"]: a for a in flow["accounts"]}
        self.assertEqual(set(accounts.keys()), {"Aktien", "Girokonto"})
        self.assertEqual(accounts["Aktien"]["inflow_cents"], 500000)
        self.assertEqual(accounts["Aktien"]["outflow_cents"], 150000)
        self.assertEqual(accounts["Aktien"]["net_cents"], 350000)
        self.assertEqual(accounts["Aktien"]["tx_count"], 2)

        edge_keys = {(e["source"], e["target"], e["kind"], e["value_cents"]) for e in flow["edges"]}
        self.assertIn(("ext:income", "acc:Aktien", "income", 500000), edge_keys)
        self.assertIn(("acc:Aktien", "acc:Girokonto", "transfer", 150000), edge_keys)

    def test_rename_account_propagates_to_transactions_and_flow(self) -> None:
        with get_connection(self.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("rn1", "DE89370400440532013000", "2026-12-01", 250000, "Arbeitgeber", "Gehalt", "Gehalt", "income", "manual"),
                    ("rn2", "DE89370400440532013000", "2026-12-02", -50000, "Vermieter", "Miete", "Wohnen", "expense", "manual"),
                ],
            )
            conn.commit()

        # 1. Unregistriertes CSV-Konto (IBAN als Name) beim ersten Speichern umbenennen
        r1 = self.client.post(
            "/api/accounts",
            json={
                "name": "Hausbank Giro",
                "source_name": "DE89370400440532013000",
                "account_type": "checking",
                "iban": "DE89370400440532013000",
            },
        )
        self.assertEqual(r1.status_code, 200)
        acc_id = r1.json()["account"]["id"]

        flow1 = self.client.get("/api/accounts/flow").json()
        self.assertEqual([a["account_name"] for a in flow1["accounts"]], ["Hausbank Giro"])
        self.assertEqual(flow1["accounts"][0]["inflow_cents"], 250000)

        # 2. Registriertes Konto erneut umbenennen
        r2 = self.client.post(
            "/api/accounts",
            json={
                "id": acc_id,
                "name": "Hauptkonto",
                "account_type": "checking",
                "iban": "DE89370400440532013000",
            },
        )
        self.assertEqual(r2.status_code, 200)

        flow2 = self.client.get("/api/accounts/flow").json()
        self.assertEqual([a["account_name"] for a in flow2["accounts"]], ["Hauptkonto"])
        self.assertIn("acc:Hauptkonto", {n["id"] for n in flow2["nodes"]})

        # 3. Weiteres unregistriertes CSV-Konto auf bereits existierenden Namen 'Hauptkonto' umbenennen
        with get_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO transactions (
                    dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, purpose, category, tx_type, category_source
                ) VALUES ('rn3', 'DE0011223344', '2026-12-03', 10000, 'Erstattung', 'Test', 'Sonstiges', 'income', 'manual')
                """
            )
            conn.commit()

        r3 = self.client.post(
            "/api/accounts",
            json={
                "name": "Hauptkonto",
                "source_name": "DE0011223344",
                "account_type": "checking",
            },
        )
        self.assertEqual(r3.status_code, 200)

        flow3 = self.client.get("/api/accounts/flow").json()
        self.assertEqual([a["account_name"] for a in flow3["accounts"]], ["Hauptkonto"])
        self.assertEqual(flow3["accounts"][0]["inflow_cents"], 260000)


if __name__ == "__main__":
    unittest.main()
