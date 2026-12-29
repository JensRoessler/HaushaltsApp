"""Tests für Regel-Engine und FastAPI-Endpunkte (BLI 3)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import BASE_DIR, init_db
from app.main import app

DUMMY_CSV = BASE_DIR / "sample_data" / "dummy_giro.csv"


class TestRulesAndAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "api_test.db"
        init_db(self.db_path)
        app.state.db_path = self.db_path
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_import_auto_apply_rules_priority_manual_and_analytics(self) -> None:
        # 1. Regeln mit unterschiedlicher Priorität anlegen
        r1 = self.client.post(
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
        self.assertEqual(r1.status_code, 201)

        # Niedrigere Priorität (höherer Zahlenwert) für Bäckerei über Purpose
        r2 = self.client.post(
            "/api/rules",
            json={
                "name": "Bäckerei Fallback",
                "priority": 50,
                "match_field": "purpose",
                "match_type": "contains",
                "pattern": "Kaffee",
                "target_category": "Freizeit",
                "target_tx_type": "expense",
            },
        )
        self.assertEqual(r2.status_code, 201)

        # Höhere Priorität (niedrigerer Zahlenwert) für Bäckerei über IBAN
        r3 = self.client.post(
            "/api/rules",
            json={
                "name": "Bäckerei IBAN",
                "priority": 5,
                "match_field": "iban",
                "match_type": "exact",
                "pattern": "DE21300209000106531065",
                "target_category": "Lebensmittel",
                "target_tx_type": "expense",
            },
        )
        self.assertEqual(r3.status_code, 201)

        # Interne Umbuchung aufs Tagesgeld per Regex
        r4 = self.client.post(
            "/api/rules",
            json={
                "name": "Tagesgeld Umbuchung",
                "priority": 15,
                "match_field": "purpose",
                "match_type": "regex",
                "pattern": r"Umbuchung\s+Rücklage",
                "target_category": "Umbuchung",
                "target_tx_type": "transfer",
            },
        )
        self.assertEqual(r4.status_code, 201)

        # 2. CSV über /api/import hochladen -> wendet Regeln direkt automatisch an
        with DUMMY_CSV.open("rb") as f:
            imp = self.client.post(
                "/api/import",
                data={"account_name": "Girokonto", "profile_name": "default_de"},
                files={"file": ("dummy_giro.csv", f, "text/csv")},
            )
        self.assertEqual(imp.status_code, 200)
        imp_data = imp.json()
        self.assertEqual(imp_data["inserted"], 15)
        self.assertEqual(imp_data["rules_applied"]["categorized"], 4)  # Gehalt, 2x Bäckerei, Tagesgeld

        # Prüfen, dass Priorität 5 (IBAN -> Lebensmittel) gegen Priorität 50 (Freizeit) gewonnen hat
        bakery_txs = self.client.get("/api/transactions", params={"search": "Bäckerei"}).json()["transactions"]
        self.assertEqual(len(bakery_txs), 2)
        self.assertTrue(all(t["category"] == "Lebensmittel" for t in bakery_txs))

        # 3. Manuelle Überschreibung testen + Schutz vor Regel-Überschreibung
        first_bakery_id = bakery_txs[0]["id"]
        patch_res = self.client.patch(
            f"/api/transactions/{first_bakery_id}",
            json={"category": "Geschenke", "tx_type": "expense"},
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["transaction"]["category_source"], "manual")

        # Preview einer neuen Regel zeigt manual_conflicts == 1
        preview = self.client.post(
            "/api/rules/preview",
            json={
                "match_field": "counterparty",
                "match_type": "contains",
                "pattern": "Bäckerei",
                "target_category": "Bäcker",
                "target_tx_type": "expense",
            },
        )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["total_matches"], 2)
        self.assertEqual(preview.json()["manual_conflicts"], 1)

        # Alle Regeln neu anwenden -> manuelle Buchung bleibt unberührt
        reapply = self.client.post("/api/rules/apply", json={"overwrite_manual": False})
        self.assertEqual(reapply.status_code, 200)
        still_manual = self.client.get("/api/transactions", params={"search": "Bäckerei"}).json()["transactions"]
        cats = {t["id"]: t["category"] for t in still_manual}
        self.assertEqual(cats[first_bakery_id], "Geschenke")

        # 4. Analytics: Transfer (-500 EUR) darf weder in Ausgaben noch im Sankey auftauchen
        analytics = self.client.get(
            "/api/analytics",
            params={"from": "2026-11-01", "to": "2026-11-30"},
        )
        self.assertEqual(analytics.status_code, 200)
        adata = analytics.json()
        # Einnahmen: 3450,00 + 19,90 (Retoure als income) = 3469,90 EUR = 346990 Cent
        self.assertEqual(adata["kpis"]["income_cents"], 346990)
        # Transfer (-500 EUR) ist ausgeschlossen
        pie_names = {item["name"] for item in adata["pie_expenses"]}
        self.assertNotIn("Umbuchung", pie_names)
        sankey_nodes = {n["display_name"] for n in adata["sankey"]["nodes"]}
        self.assertNotIn("Umbuchung", sankey_nodes)
        self.assertIn("Ersparnis", sankey_nodes)

        # 5. Regel aktualisieren und löschen (ON DELETE SET NULL)
        rule_id = r3.json()["rule"]["id"]
        upd = self.client.patch(f"/api/rules/{rule_id}", json={"active": 0})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["rule"]["active"], 0)

        dele = self.client.delete(f"/api/rules/{rule_id}")
        self.assertEqual(dele.status_code, 200)
        self.assertTrue(dele.json()["deleted"])

        # 6. Einzelne Buchung löschen
        del_tx = self.client.delete(f"/api/transactions/{first_bakery_id}")
        self.assertEqual(del_tx.status_code, 200)
        self.assertTrue(del_tx.json()["deleted"])
        del_tx_again = self.client.delete(f"/api/transactions/{first_bakery_id}")
        self.assertEqual(del_tx_again.status_code, 404)

        # 7. Buchung mit Kategorie 'Umbuchung' (auch bei tx_type='expense') wird aus Sankey/Analytics ausgeschlossen
        all_txs = self.client.get("/api/transactions").json()["transactions"]
        kiosk = next(t for t in all_txs if t["counterparty"] == "Kiosk am Eck")
        self.client.patch(f"/api/transactions/{kiosk['id']}", json={"category": "Umbuchung", "tx_type": "expense"})
        analytics_after = self.client.get("/api/analytics").json()
        self.assertNotIn("Umbuchung", {i["name"] for i in analytics_after["pie_expenses"]})
        self.assertNotIn("Umbuchung", {n["display_name"] for n in analytics_after["sankey"]["nodes"]})


if __name__ == "__main__":
    unittest.main()
