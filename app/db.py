"""SQLite-Datenbankinitialisierung und Verbindungs-Helper."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(
    os.environ.get("HAUSHALTSBUCH_DB", str(BASE_DIR / "data" / "haushaltsbuch.db"))
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    priority INTEGER NOT NULL,
    match_field TEXT NOT NULL CHECK (match_field IN ('iban', 'mandate_ref', 'counterparty', 'purpose')),
    match_type TEXT NOT NULL CHECK (match_type IN ('exact', 'contains', 'regex')),
    pattern TEXT NOT NULL,
    target_category TEXT NOT NULL,
    target_tx_type TEXT NOT NULL CHECK (target_tx_type IN ('income', 'expense', 'transfer', 'savings')),
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS transactions (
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
    tx_type TEXT NOT NULL CHECK (tx_type IN ('income', 'expense', 'transfer', 'savings')),
    category_source TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category_source IN ('rule', 'manual', 'uncategorized')),
    matched_rule_id INTEGER NULL REFERENCES rules(id) ON DELETE SET NULL,
    raw_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    account_type TEXT NOT NULL DEFAULT 'checking' CHECK (account_type IN ('checking', 'savings', 'brokerage', 'cash')),
    iban TEXT,
    parent_account TEXT,
    is_external_tracked INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    opening_balance_cents INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_transactions_booking_date ON transactions(booking_date);
CREATE INDEX IF NOT EXISTS idx_transactions_category_source ON transactions(category_source);
CREATE INDEX IF NOT EXISTS idx_transactions_tx_type ON transactions(tx_type);
CREATE INDEX IF NOT EXISTS idx_rules_active_priority ON rules(active, priority);
CREATE INDEX IF NOT EXISTS idx_accounts_iban ON accounts(iban);
"""


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Öffnet eine SQLite-Verbindung mit aktiviertem Foreign-Key-Support."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _migrate_tx_type_constraints(conn: sqlite3.Connection) -> None:
    """Migriert bestehende SQLite-Tabellen sicher auf den erweiterten CHECK-Constraint inkl. 'savings'."""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name IN ('rules', 'transactions')"
    ).fetchall()
    ddl_by_table = {row["name"]: (row["sql"] or "") for row in rows}

    migrate_rules = "rules" in ddl_by_table and "'savings'" not in ddl_by_table["rules"]
    migrate_transactions = "transactions" in ddl_by_table and "'savings'" not in ddl_by_table["transactions"]

    if not migrate_rules and not migrate_transactions:
        return

    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN;")
        if migrate_rules:
            conn.execute(
                """
                CREATE TABLE rules_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT,
                    priority INTEGER NOT NULL,
                    match_field TEXT NOT NULL CHECK (match_field IN ('iban', 'mandate_ref', 'counterparty', 'purpose')),
                    match_type TEXT NOT NULL CHECK (match_type IN ('exact', 'contains', 'regex')),
                    pattern TEXT NOT NULL,
                    target_category TEXT NOT NULL,
                    target_tx_type TEXT NOT NULL CHECK (target_tx_type IN ('income', 'expense', 'transfer', 'savings')),
                    active INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            conn.execute(
                """
                INSERT INTO rules_new (
                    id, name, priority, match_field, match_type, pattern,
                    target_category, target_tx_type, active
                )
                SELECT
                    id, name, priority, match_field, match_type, pattern,
                    target_category, target_tx_type, active
                FROM rules;
                """
            )
            conn.execute("DROP TABLE rules;")
            conn.execute("ALTER TABLE rules_new RENAME TO rules;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_active_priority ON rules(active, priority);")

        if migrate_transactions:
            conn.execute(
                """
                CREATE TABLE transactions_new (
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
                    tx_type TEXT NOT NULL CHECK (tx_type IN ('income', 'expense', 'transfer', 'savings')),
                    category_source TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category_source IN ('rule', 'manual', 'uncategorized')),
                    matched_rule_id INTEGER NULL REFERENCES rules(id) ON DELETE SET NULL,
                    raw_json TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            conn.execute(
                """
                INSERT INTO transactions_new (
                    id, dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, iban, mandate_ref, purpose, category,
                    tx_type, category_source, matched_rule_id, raw_json, created_at
                )
                SELECT
                    id, dedup_hash, account_name, booking_date, amount_cents,
                    counterparty, iban, mandate_ref, purpose, category,
                    tx_type, category_source, matched_rule_id, raw_json, created_at
                FROM transactions;
                """
            )
            conn.execute("DROP TABLE transactions;")
            conn.execute("ALTER TABLE transactions_new RENAME TO transactions;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_booking_date ON transactions(booking_date);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_category_source ON transactions(category_source);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_tx_type ON transactions(tx_type);")

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_accounts_columns(conn: sqlite3.Connection) -> None:
    """Ergänzt optionale Spalten der Tabelle accounts für bestehende Datenbanken."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    if cols and "parent_account" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN parent_account TEXT;")
        conn.commit()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> Path:
    """Initialisiert das SQLite-Schema (idempotent) und gibt den DB-Pfad zurück."""
    path = Path(db_path)
    with get_connection(path) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_tx_type_constraints(conn)
        _migrate_accounts_columns(conn)
        conn.execute(
            """
            UPDATE transactions
            SET tx_type = 'income'
            WHERE tx_type = 'savings'
              AND amount_cents > 0
              AND (
                  LOWER(COALESCE(category, '')) LIKE '%aktien%'
                  OR LOWER(COALESCE(category, '')) LIKE '%rsu%'
                  OR LOWER(COALESCE(account_name, '')) = 'aktien_gehalt'
              )
            """
        )
        conn.commit()
    return path


if __name__ == "__main__":
    created_path = init_db()
    print(f"Datenbank initialisiert: {created_path}")
