"""Tests für CSV-Normalisierer und Deduplizierung (BLI 2)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import BASE_DIR, get_connection, init_db
from app.normalizer import (
    import_csv_bytes,
    import_csv_file,
    normalize_iban,
    parse_date_iso,
    parse_german_amount_cents,
)

DUMMY_CSV = BASE_DIR / "sample_data" / "dummy_giro.csv"


class TestNormalizer(unittest.TestCase):
    def test_parsing_helpers(self) -> None:
        self.assertEqual(parse_german_amount_cents("3.450,00"), 345000)
        self.assertEqual(parse_german_amount_cents("-1.120,00"), -112000)
        self.assertEqual(parse_german_amount_cents("-4,80 EUR"), -480)
        self.assertEqual(parse_date_iso("05.11.2026"), "2026-11-05")
        self.assertEqual(normalize_iban(" de89 3704 0044 0532 0130 00 "), "DE89370400440532013000")

    def test_double_import_dummy_giro_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            init_db(db_path)

            first = import_csv_file(DUMMY_CSV, account_name="Girokonto", db_path=db_path)
            self.assertEqual(first["inserted"], 15)
            self.assertEqual(first["skipped"], 0)
            self.assertEqual(first["errors"], [])

            second = import_csv_file(DUMMY_CSV, account_name="Girokonto", db_path=db_path)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["skipped"], 15)
            self.assertEqual(second["errors"], [])

            with get_connection(db_path) as conn:
                rows = conn.execute("SELECT * FROM transactions ORDER BY booking_date, id").fetchall()
                self.assertEqual(len(rows), 15)
                self.assertTrue(all(r["category_source"] == "uncategorized" for r in rows))

                bakery = [r for r in rows if r["counterparty"] == "Bäckerei Müller"]
                self.assertEqual(len(bakery), 2)
                self.assertEqual(bakery[0]["amount_cents"], -480)
                self.assertEqual(bakery[0]["booking_date"], "2026-11-05")
                self.assertNotEqual(bakery[0]["dedup_hash"], bakery[1]["dedup_hash"])

    def test_cp1252_comma_metadata_and_soll_haben(self) -> None:
        csv_text = (
            "Kontoauszug;Girokonto\n"
            "Zeitraum;November 2026\n"
            "\n"
            "Buchungstag,Empfänger,IBAN,Verwendungszweck,Soll,Haben,Status\n"
            "10.11.2026,Bäckerei Straße, de12 3456 ,Brötchen für Büro,\"12,30\",,Gebucht\n"
            "11.11.2026,Arbeitgeber AG,DE99887766,Gehalt,,\"2.500,00\",Gebucht\n"
            "12.11.2026,Vorab-Buchung,DE11223344,Wird ignoriert,\"5,00\",,Vorgemerkt\n"
        )
        raw_bytes = csv_text.encode("cp1252")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_cp1252.db"
            init_db(db_path)

            stats = import_csv_bytes(raw_bytes, account_name="Girokonto", db_path=db_path)
            self.assertEqual(stats["inserted"], 2)
            self.assertEqual(stats["skipped"], 0)
            self.assertEqual(stats["ignored"], 1)
            self.assertEqual(stats["errors"], [])

            with get_connection(db_path) as conn:
                rows = conn.execute("SELECT * FROM transactions ORDER BY booking_date").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["counterparty"], "Bäckerei Straße")
                self.assertEqual(rows[0]["iban"], "DE123456")
                self.assertEqual(rows[0]["amount_cents"], -1230)
                self.assertEqual(rows[0]["tx_type"], "expense")
                self.assertEqual(rows[1]["amount_cents"], 250000)
                self.assertEqual(rows[1]["tx_type"], "income")


if __name__ == "__main__":
    unittest.main()
