"""SQLite-Datenbankinitialisierung und Verbindungs-Helper."""

from __future__ import annotations

import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "haushaltsbuch.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rules (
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
    tx_type TEXT NOT NULL CHECK (tx_type IN ('income', 'expense', 'transfer')),
    category_source TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category_source IN ('rule', 'manual', 'uncategorized')),
    matched_rule_id INTEGER NULL REFERENCES rules(id) ON DELETE SET NULL,
    raw_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transactions_booking_date ON transactions(booking_date);
CREATE INDEX IF NOT EXISTS idx_transactions_category_source ON transactions(category_source);
CREATE INDEX IF NOT EXISTS idx_transactions_tx_type ON transactions(tx_type);
CREATE INDEX IF NOT EXISTS idx_rules_active_priority ON rules(active, priority);
"""


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Öffnet eine SQLite-Verbindung mit aktiviertem Foreign-Key-Support."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> Path:
    """Initialisiert das SQLite-Schema (idempotent) und gibt den DB-Pfad zurück."""
    path = Path(db_path)
    with get_connection(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    return path


if __name__ == "__main__":
    created_path = init_db()
    print(f"Datenbank initialisiert: {created_path}")
