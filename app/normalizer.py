"""CSV-Normalisierer, Bank-Profile und Deduplizierung."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.db import BASE_DIR, DEFAULT_DB_PATH, get_connection, init_db

DEFAULT_PROFILES_PATH = BASE_DIR / "config" / "bank_profiles.json"


def load_bank_profile(
    profile_name: str = "default_de",
    profiles_path: Path | str = DEFAULT_PROFILES_PATH,
) -> dict[str, Any]:
    """Lädt ein Bank-Profil aus config/bank_profiles.json."""
    path = Path(profiles_path)
    with path.open("r", encoding="utf-8") as f:
        profiles = json.load(f)
    if profile_name not in profiles:
        available = ", ".join(sorted(profiles.keys()))
        raise ValueError(f"Unbekanntes Bank-Profil '{profile_name}'. Verfügbar: {available}")
    return profiles[profile_name]


def decode_csv_bytes(
    raw_bytes: bytes,
    primary_encoding: str = "utf-8-sig",
    fallback_encodings: list[str] | None = None,
) -> str:
    """Dekodiert CSV-Bytes mit automatischem Encoding-Fallback (utf-8-sig -> cp1252 -> latin-1)."""
    encodings = [primary_encoding] + (fallback_encodings or ["cp1252", "latin-1"])
    tried: list[str] = []
    for enc in encodings:
        if enc in tried:
            continue
        tried.append(enc)
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"CSV konnte mit keinem Encoding dekodiert werden ({', '.join(tried)}).")


def normalize_text(value: str | None) -> str:
    """Normalisiert Freitext (mehrfache Leerzeichen/Zeilenumbrüche zusammenfassen)."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def normalize_iban(value: str | None) -> str:
    """Bereinigt IBAN (Uppercase, ohne Leerzeichen)."""
    if not value:
        return ""
    return re.sub(r"\s+", "", value).upper()


def parse_german_amount_cents(
    raw_value: str,
    decimal_separator: str = ",",
    thousands_separator: str = ".",
) -> int:
    """Parst deutsches Zahlenformat (z. B. '1.234,56' oder '-68,45 EUR') in Integer-Cent."""
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError("Leerer Betrag")

    # Währungssymbole und Leerzeichen entfernen
    cleaned = re.sub(r"[€$A-Za-z\s]", "", cleaned)
    if not cleaned:
        raise ValueError(f"Ungültiger Betrag: '{raw_value}'")

    # Nachgestelltes Minus (z. B. '123,45-') unterstützen
    if cleaned.endswith("-") and not cleaned.startswith("-"):
        cleaned = "-" + cleaned[:-1]

    if thousands_separator:
        cleaned = cleaned.replace(thousands_separator, "")
    if decimal_separator and decimal_separator != ".":
        cleaned = cleaned.replace(decimal_separator, ".")

    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Ungültiger Betrag: '{raw_value}'") from exc

    return int((dec * 100).quantize(Decimal("1")))


def parse_date_iso(raw_date: str, date_format: str = "%d.%m.%Y") -> str:
    """Parst ein Datum (Standard: DD.MM.YYYY) ins ISO-Format YYYY-MM-DD."""
    cleaned = raw_date.strip()
    if not cleaned:
        raise ValueError("Leeres Buchungsdatum")

    formats = [date_format, "%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"]
    tried: list[str] = []
    for fmt in formats:
        if fmt in tried:
            continue
        tried.append(fmt)
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Ungültiges Datum: '{raw_date}'")


def compute_dedup_hash(
    account_name: str,
    booking_date: str,
    amount_cents: int,
    iban_or_counterparty: str,
    purpose: str,
    occurrence_index: int,
) -> str:
    """Berechnet den stabilen SHA-256 Deduplizierungs-Hash gemäß SPEC.md."""
    payload = "|".join(
        [
            normalize_text(account_name).lower(),
            booking_date,
            str(amount_cents),
            iban_or_counterparty,
            purpose.lower(),
            str(occurrence_index),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _detect_header_and_delimiter(
    lines: list[str],
    profile: dict[str, Any],
) -> tuple[int, str]:
    """Findet die Header-Zeile (überspringt optional Metadaten) und erkennt ';' vs ','."""
    skip_rows = int(profile.get("skip_rows", 0))
    candidate_lines = lines[skip_rows:]
    configured_delim = profile.get("delimiter", ";")
    delimiters = [configured_delim] + [d for d in (";", ",") if d != configured_delim]

    known_headers: set[str] = set()
    for aliases in profile.get("columns", {}).values():
        for alias in aliases:
            known_headers.add(alias.strip().lower())

    if profile.get("auto_detect_header", True):
        for idx, line in enumerate(candidate_lines):
            stripped = line.strip()
            if not stripped:
                continue
            best_delim = configured_delim
            best_matches = 0
            for delim in delimiters:
                cols = [c.strip().strip('"').lower() for c in next(csv.reader([stripped], delimiter=delim))]
                matches = sum(1 for c in cols if c in known_headers)
                if matches > best_matches:
                    best_matches = matches
                    best_delim = delim
            if best_matches >= 2:
                return skip_rows + idx, best_delim

    # Fallback: erste nicht-leere Zeile nach skip_rows
    for idx, line in enumerate(candidate_lines):
        if line.strip():
            # Wähle Trennzeichen mit mehr Spalten
            best_delim = configured_delim
            best_len = 0
            for delim in delimiters:
                cols = next(csv.reader([line], delimiter=delim))
                if len(cols) > best_len:
                    best_len = len(cols)
                    best_delim = delim
            return skip_rows + idx, best_delim

    return skip_rows, configured_delim


def _resolve_column_map(header: list[str], columns_cfg: dict[str, list[str]]) -> dict[str, str]:
    """Ordnet logische Zielfelder den tatsächlichen CSV-Spaltennamen zu."""
    header_lookup = {col.strip().lower(): col for col in header}
    resolved: dict[str, str] = {}
    for field, aliases in columns_cfg.items():
        for alias in aliases:
            key = alias.strip().lower()
            if key in header_lookup:
                resolved[field] = header_lookup[key]
                break
    return resolved


def _extract_amount_cents(
    row: dict[str, str],
    col_map: dict[str, str],
    decimal_sep: str,
    thousands_sep: str,
) -> int:
    """Extrahiert den Betrag in Cent (einzelne Spalte oder getrennte Soll/Haben-Spalten)."""
    if "amount" in col_map and row.get(col_map["amount"], "").strip():
        cents = parse_german_amount_cents(
            row[col_map["amount"]],
            decimal_separator=decimal_sep,
            thousands_separator=thousands_sep,
        )
        if "debit_credit_indicator" in col_map:
            indicator = row.get(col_map["debit_credit_indicator"], "").strip().upper()
            if indicator in {"S", "SOLL", "D", "DEBIT"} and cents > 0:
                cents = -cents
            elif indicator in {"H", "HABEN", "C", "CREDIT"} and cents < 0:
                cents = abs(cents)
        return cents

    debit_col = col_map.get("debit_column")
    credit_col = col_map.get("credit_column")
    debit_raw = row.get(debit_col, "").strip() if debit_col else ""
    credit_raw = row.get(credit_col, "").strip() if credit_col else ""

    if debit_raw:
        cents = parse_german_amount_cents(debit_raw, decimal_sep, thousands_sep)
        return -abs(cents)
    if credit_raw:
        cents = parse_german_amount_cents(credit_raw, decimal_sep, thousands_sep)
        return abs(cents)

    raise ValueError("Kein Betrag in Zeile gefunden")


def import_csv_bytes(
    raw_bytes: bytes,
    account_name: str,
    profile_name: str = "default_de",
    db_path: Path | str = DEFAULT_DB_PATH,
    profiles_path: Path | str = DEFAULT_PROFILES_PATH,
) -> dict[str, Any]:
    """Normalisiert CSV-Bytes, dedupliziert per SHA-256 und speichert neue Buchungen in SQLite."""
    profile = load_bank_profile(profile_name=profile_name, profiles_path=profiles_path)
    text = decode_csv_bytes(
        raw_bytes,
        primary_encoding=profile.get("encoding", "utf-8-sig"),
        fallback_encodings=profile.get("fallback_encodings", ["cp1252", "latin-1"]),
    )

    lines = text.splitlines()
    if not any(line.strip() for line in lines):
        return {"inserted": 0, "skipped": 0, "ignored": 0, "errors": []}

    header_idx, delimiter = _detect_header_and_delimiter(lines, profile)
    csv_body = "\n".join(lines[header_idx:])
    reader = csv.DictReader(io.StringIO(csv_body), delimiter=delimiter)
    if not reader.fieldnames:
        return {"inserted": 0, "skipped": 0, "ignored": 0, "errors": ["Keine CSV-Header gefunden."]}

    col_map = _resolve_column_map(reader.fieldnames, profile.get("columns", {}))
    decimal_sep = profile.get("decimal_separator", ",")
    thousands_sep = profile.get("thousands_separator", ".")
    date_format = profile.get("date_format", "%d.%m.%Y")
    pending_statuses = {s.strip().lower() for s in profile.get("skip_pending_status", [])}

    occurrence_counter: dict[tuple[str, str, int, str, str], int] = defaultdict(int)
    inserted = 0
    skipped = 0
    ignored = 0
    errors: list[str] = []

    init_db(db_path)
    with get_connection(db_path) as conn:
        for row_num, raw_row in enumerate(reader, start=header_idx + 2):
            # Komplett leere Zeilen überspringen
            if not raw_row or all(not (v or "").strip() for v in raw_row.values()):
                continue

            # Vorgemerkte/ungebuchte Umsätze optional überspringen
            status_col = col_map.get("status")
            if status_col and pending_statuses:
                status_val = (raw_row.get(status_col) or "").strip().lower()
                if status_val in pending_statuses:
                    ignored += 1
                    continue

            try:
                date_col = col_map.get("booking_date")
                if not date_col:
                    raise ValueError("Spalte für Buchungsdatum nicht im CSV-Header gefunden")
                booking_date = parse_date_iso(raw_row.get(date_col, ""), date_format=date_format)

                amount_cents = _extract_amount_cents(raw_row, col_map, decimal_sep, thousands_sep)

                counterparty = normalize_text(raw_row.get(col_map.get("counterparty", ""), ""))
                iban = normalize_iban(raw_row.get(col_map.get("iban", ""), ""))
                mandate_ref = normalize_text(raw_row.get(col_map.get("mandate_ref", ""), ""))
                purpose = normalize_text(raw_row.get(col_map.get("purpose", ""), ""))

                iban_or_counterparty = iban if iban else counterparty.lower()
                tuple_key = (
                    normalize_text(account_name).lower(),
                    booking_date,
                    amount_cents,
                    iban_or_counterparty,
                    purpose.lower(),
                )
                occ_idx = occurrence_counter[tuple_key]
                occurrence_counter[tuple_key] += 1

                dedup_hash = compute_dedup_hash(
                    account_name=account_name,
                    booking_date=booking_date,
                    amount_cents=amount_cents,
                    iban_or_counterparty=iban_or_counterparty,
                    purpose=purpose,
                    occurrence_index=occ_idx,
                )

                tx_type = "income" if amount_cents > 0 else "expense"
                raw_json = json.dumps(raw_row, ensure_ascii=False)

                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO transactions (
                        dedup_hash, account_name, booking_date, amount_cents,
                        counterparty, iban, mandate_ref, purpose,
                        category, tx_type, category_source, matched_rule_id, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 'uncategorized', NULL, ?)
                    """,
                    (
                        dedup_hash,
                        normalize_text(account_name),
                        booking_date,
                        amount_cents,
                        counterparty or None,
                        iban or None,
                        mandate_ref or None,
                        purpose or None,
                        tx_type,
                        raw_json,
                    ),
                )
                if cursor.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1

            except Exception as exc:
                errors.append(f"Zeile {row_num}: {exc}")

        conn.commit()

    return {
        "inserted": inserted,
        "skipped": skipped,
        "ignored": ignored,
        "errors": errors,
    }


def import_csv_file(
    csv_path: Path | str,
    account_name: str,
    profile_name: str = "default_de",
    db_path: Path | str = DEFAULT_DB_PATH,
    profiles_path: Path | str = DEFAULT_PROFILES_PATH,
) -> dict[str, Any]:
    """Liest eine CSV-Datei von der Festplatte und importiert sie."""
    raw_bytes = Path(csv_path).read_bytes()
    return import_csv_bytes(
        raw_bytes=raw_bytes,
        account_name=account_name,
        profile_name=profile_name,
        db_path=db_path,
        profiles_path=profiles_path,
    )
