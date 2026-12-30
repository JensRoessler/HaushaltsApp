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
    profile_name: str = "sparkasse_camt",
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


def _clean_header_token(value: str) -> str:
    """Bereinigt BOM, Anführungszeichen und Whitespaces aus Header- oder Alias-Namen."""
    return value.strip().lstrip("\ufeff").strip('"').strip().lower()


def _as_alias_list(value: Any) -> list[str]:
    """Normalisiert Alias-Konfigurationen (Liste oder Einzel-String) zu einer String-Liste."""
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value]
    return []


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
    amount_is_cents: bool = False,
) -> int:
    """Parst deutsches Zahlenformat (z. B. '1.234,56' oder '-68,45 EUR') in Integer-Cent."""
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError("Leerer Betrag")

    # Währungssymbole und Leerzeichen entfernen
    cleaned = re.sub(r"[€$A-Za-z\s\u00a0]", "", cleaned)
    if not cleaned:
        raise ValueError(f"Ungültiger Betrag: '{raw_value}'")

    # Nachgestelltes Minus (z. B. '123,45-') unterstützen
    if cleaned.endswith("-") and not cleaned.startswith("-"):
        cleaned = "-" + cleaned[:-1]

    if amount_is_cents and re.fullmatch(r"[+-]?\d+", cleaned):
        return int(cleaned)

    if thousands_separator:
        cleaned = cleaned.replace(thousands_separator, "")
    if decimal_separator and decimal_separator != ".":
        cleaned = cleaned.replace(decimal_separator, ".")

    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Ungültiger Betrag: '{raw_value}'") from exc

    return int((dec * 100).quantize(Decimal("1")))


_MONTH_MAP = {
    "jan": "01", "january": "01",
    "feb": "02", "february": "02",
    "mar": "03", "march": "03", "mär": "03", "märz": "03",
    "apr": "04", "april": "04",
    "may": "05", "mai": "05",
    "jun": "06", "june": "06", "juni": "06",
    "jul": "07", "july": "07", "juli": "07",
    "aug": "08", "august": "08",
    "sep": "09", "sept": "09", "september": "09",
    "oct": "10", "october": "10", "okt": "10", "oktober": "10",
    "nov": "11", "november": "11",
    "dec": "12", "december": "12", "dez": "12", "dezember": "12",
}


def parse_date_iso(raw_date: str, date_format: str = "%d.%m.%Y") -> str:
    """Parst ein Datum (inkl. '4 Dec 2026' / '4 Dez 2026') ins ISO-Format YYYY-MM-DD."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip().strip('"'))
    if not cleaned:
        raise ValueError("Leeres Buchungsdatum")

    # Englisches/deutsches Monatsformat wie '4 Dec 2026' oder '04 Dec, 2026'
    m = re.fullmatch(r"(\d{1,2})\s+([A-Za-zäöüÄÖÜ]+),?\s+(\d{4})", cleaned)
    if m:
        day = int(m.group(1))
        month = _MONTH_MAP.get(m.group(2).lower())
        year = int(m.group(3))
        if month:
            return f"{year:04d}-{month}-{day:02d}"

    formats = [date_format, "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y"]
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
    """Findet die Header-Zeile (überspringt optional Metadaten) und erkennt ';', ',' oder '\\t'."""
    skip_rows = int(profile.get("skip_rows", 0))
    candidate_lines = lines[skip_rows:]
    configured_delim = profile.get("delimiter", ";")
    delimiters = [configured_delim] + [d for d in (";", ",", "\t") if d != configured_delim]

    known_headers: set[str] = set()
    for raw_aliases in profile.get("columns", {}).values():
        for alias in _as_alias_list(raw_aliases):
            known_headers.add(_clean_header_token(alias))

    if profile.get("auto_detect_header", True):
        for idx, line in enumerate(candidate_lines):
            stripped = line.strip()
            if not stripped:
                continue
            best_delim = configured_delim
            best_matches = 0
            for delim in delimiters:
                cols = [
                    _clean_header_token(c)
                    for c in next(csv.reader([stripped], delimiter=delim, quotechar='"'))
                ]
                matches = sum(1 for c in cols if c in known_headers)
                if matches > best_matches:
                    best_matches = matches
                    best_delim = delim
            if best_matches >= 2:
                return skip_rows + idx, best_delim

    for idx, line in enumerate(candidate_lines):
        if line.strip():
            best_delim = configured_delim
            best_len = 0
            for delim in delimiters:
                cols = next(csv.reader([line], delimiter=delim, quotechar='"'))
                if len(cols) > best_len:
                    best_len = len(cols)
                    best_delim = delim
            return skip_rows + idx, best_delim

    return skip_rows, configured_delim


def _resolve_column_map(header: list[str], columns_cfg: dict[str, Any]) -> dict[str, str]:
    """Ordnet logische Zielfelder den tatsächlichen CSV-Spaltennamen zu."""
    header_lookup = {_clean_header_token(col): col for col in header}
    resolved: dict[str, str] = {}
    for field, raw_aliases in columns_cfg.items():
        for alias in _as_alias_list(raw_aliases):
            key = _clean_header_token(alias)
            if key in header_lookup:
                resolved[field] = header_lookup[key]
                break
    return resolved


def _extract_amount_cents(
    row: dict[str, str],
    col_map: dict[str, str],
    decimal_sep: str,
    thousands_sep: str,
    amount_is_cents: bool = False,
) -> int:
    """Extrahiert den Betrag in Cent (einzelne Spalte oder getrennte Soll/Haben-Spalten)."""
    if "amount" in col_map and (row.get(col_map["amount"]) or "").strip():
        cents = parse_german_amount_cents(
            row[col_map["amount"]],
            decimal_separator=decimal_sep,
            thousands_separator=thousands_sep,
            amount_is_cents=amount_is_cents,
        )
        if "debit_credit_indicator" in col_map:
            indicator = (row.get(col_map["debit_credit_indicator"]) or "").strip().upper()
            if indicator in {"S", "SOLL", "D", "DEBIT"} and cents > 0:
                cents = -cents
            elif indicator in {"H", "HABEN", "C", "CREDIT"} and cents < 0:
                cents = abs(cents)
        return cents

    debit_col = col_map.get("debit_column")
    credit_col = col_map.get("credit_column")
    debit_raw = (row.get(debit_col) or "").strip() if debit_col else ""
    credit_raw = (row.get(credit_col) or "").strip() if credit_col else ""

    if debit_raw:
        cents = parse_german_amount_cents(
            debit_raw, decimal_sep, thousands_sep, amount_is_cents=amount_is_cents
        )
        return -abs(cents)
    if credit_raw:
        cents = parse_german_amount_cents(
            credit_raw, decimal_sep, thousands_sep, amount_is_cents=amount_is_cents
        )
        return abs(cents)

    raise ValueError("Kein Betrag in Zeile gefunden")


def _extract_purpose(row: dict[str, str], col_map: dict[str, str], columns_cfg: dict[str, Any]) -> str:
    """Baut den Verwendungszweck entweder aus `purpose` oder aus `purpose_parts` zusammen."""
    if "purpose" in col_map:
        val = normalize_text(row.get(col_map["purpose"], ""))
        if val:
            return val

    parts = _as_alias_list(columns_cfg.get("purpose_parts"))
    if parts:
        header_lookup = {_clean_header_token(k): k for k in row.keys()}
        collected: list[str] = []
        for part in parts:
            actual_key = header_lookup.get(_clean_header_token(part))
            if actual_key:
                piece = normalize_text(row.get(actual_key, ""))
                if piece:
                    collected.append(piece)
        if collected:
            return " | ".join(collected)

    return ""


def import_csv_bytes(
    raw_bytes: bytes,
    account_name: str,
    profile_name: str = "sparkasse_camt",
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
        return {"inserted": 0, "skipped": 0, "ignored": 0, "errors": [], "detected_headers": []}

    header_idx, delimiter = _detect_header_and_delimiter(lines, profile)
    csv_body = "\n".join(lines[header_idx:])
    reader = csv.DictReader(io.StringIO(csv_body), delimiter=delimiter, quotechar='"')
    if not reader.fieldnames:
        return {
            "inserted": 0,
            "skipped": 0,
            "ignored": 0,
            "errors": ["Keine CSV-Header gefunden."],
            "detected_headers": [],
        }

    detected_headers = [_clean_header_token(h) for h in reader.fieldnames if h is not None]
    columns_cfg = profile.get("columns", {})
    col_map = _resolve_column_map(reader.fieldnames, columns_cfg)

    decimal_sep = profile.get("decimal_separator", ",")
    thousands_sep = profile.get("thousands_separator", ".")
    amount_is_cents = bool(profile.get("amount_is_cents", False))
    date_format = profile.get("date_format", "%d.%m.%Y")
    pending_statuses = {s.strip().lower() for s in profile.get("skip_pending_status", [])}

    default_tx_type = profile.get("default_tx_type")
    default_category = profile.get("default_category")
    default_counterparty = normalize_text(profile.get("default_counterparty"))

    occurrence_counter: dict[tuple[str, str, int, str, str], int] = defaultdict(int)
    inserted = 0
    skipped = 0
    ignored = 0
    errors: list[str] = []

    init_db(db_path)
    with get_connection(db_path) as conn:
        for row_num, raw_row in enumerate(reader, start=header_idx + 2):
            if not raw_row or all(not (v or "").strip() for v in raw_row.values()):
                continue

            status_col = col_map.get("status")
            if status_col and pending_statuses:
                status_val = (raw_row.get(status_col) or "").strip().lower()
                if status_val in pending_statuses:
                    ignored += 1
                    continue

            try:
                date_col = col_map.get("booking_date")
                fallback_date_col = col_map.get("fallback_date")
                raw_date = (raw_row.get(date_col) or "").strip() if date_col else ""
                if not raw_date and fallback_date_col:
                    raw_date = (raw_row.get(fallback_date_col) or "").strip()
                if not date_col and not fallback_date_col:
                    raise ValueError(
                        f"Spalte für Buchungsdatum nicht im CSV-Header gefunden (Header: {detected_headers})"
                    )
                booking_date = parse_date_iso(raw_date, date_format=date_format)

                amount_cents = _extract_amount_cents(
                    raw_row,
                    col_map,
                    decimal_sep=decimal_sep,
                    thousands_sep=thousands_sep,
                    amount_is_cents=amount_is_cents,
                )

                counterparty = normalize_text(raw_row.get(col_map.get("counterparty", ""), "")) or default_counterparty
                iban = normalize_iban(raw_row.get(col_map.get("iban", ""), ""))
                mandate_ref = normalize_text(raw_row.get(col_map.get("mandate_ref", ""), ""))
                purpose = _extract_purpose(raw_row, col_map, columns_cfg)

                resolved_account = (
                    normalize_text(raw_row.get(col_map.get("account_name", ""), ""))
                    or normalize_text(account_name)
                )

                iban_or_counterparty = iban if iban else counterparty.lower()
                tuple_key = (
                    resolved_account.lower(),
                    booking_date,
                    amount_cents,
                    iban_or_counterparty,
                    purpose.lower(),
                )
                occ_idx = occurrence_counter[tuple_key]
                occurrence_counter[tuple_key] += 1

                dedup_hash = compute_dedup_hash(
                    account_name=resolved_account,
                    booking_date=booking_date,
                    amount_cents=amount_cents,
                    iban_or_counterparty=iban_or_counterparty,
                    purpose=purpose,
                    occurrence_index=occ_idx,
                )

                tx_type = default_tx_type if default_tx_type else ("income" if amount_cents > 0 else "expense")
                category = default_category if default_category else None
                category_source = "rule" if default_category else "uncategorized"
                raw_json = json.dumps(raw_row, ensure_ascii=False)

                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO transactions (
                        dedup_hash, account_name, booking_date, amount_cents,
                        counterparty, iban, mandate_ref, purpose,
                        category, tx_type, category_source, matched_rule_id, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        dedup_hash,
                        resolved_account,
                        booking_date,
                        amount_cents,
                        counterparty or None,
                        iban or None,
                        mandate_ref or None,
                        purpose or None,
                        category,
                        tx_type,
                        category_source,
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
        "detected_headers": detected_headers,
    }


def import_csv_file(
    csv_path: Path | str,
    account_name: str,
    profile_name: str = "sparkasse_camt",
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
