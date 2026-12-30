"""Regel-Engine: Matching, Prioritäten, Conflict-Preview und Anwendung."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.db import DEFAULT_DB_PATH, get_connection, init_db

VALID_MATCH_FIELDS = {"iban", "mandate_ref", "counterparty", "purpose"}
VALID_MATCH_TYPES = {"exact", "contains", "regex"}
VALID_TX_TYPES = {"income", "expense", "transfer", "savings"}


def validate_rule_spec(rule: Mapping[str, Any]) -> None:
    """Validiert Felder, Match-Typ, Ziel-Typ und Regex-Syntax einer Regel."""
    match_field = rule.get("match_field")
    match_type = rule.get("match_type")
    target_tx_type = rule.get("target_tx_type")
    pattern = (rule.get("pattern") or "").strip()
    target_category = (rule.get("target_category") or "").strip()

    if match_field not in VALID_MATCH_FIELDS:
        raise ValueError(f"Ungültiges match_field: {match_field}")
    if match_type not in VALID_MATCH_TYPES:
        raise ValueError(f"Ungültiger match_type: {match_type}")
    if target_tx_type not in VALID_TX_TYPES:
        raise ValueError(f"Ungültiger target_tx_type: {target_tx_type}")
    if not pattern:
        raise ValueError("Pattern darf nicht leer sein.")
    if not target_category:
        raise ValueError("Zielkategorie darf nicht leer sein.")

    if match_type == "regex":
        try:
            re.compile(pattern, flags=re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Ungültiger regulärer Ausdruck: {exc}") from exc


def matches_rule(tx_row: Mapping[str, Any], rule: Mapping[str, Any]) -> bool:
    """Prüft, ob eine Buchung auf eine Regel zutrifft (exact, contains, regex)."""
    match_field = rule["match_field"]
    match_type = rule["match_type"]
    pattern = (rule["pattern"] or "").strip()
    raw_val = tx_row.get(match_field)

    if not raw_val or not pattern:
        return False

    value = str(raw_val).strip()
    if match_field == "iban":
        value = re.sub(r"\s+", "", value).upper()
        pattern_cmp = re.sub(r"\s+", "", pattern).upper()
    else:
        pattern_cmp = pattern

    if match_type == "exact":
        return value.lower() == pattern_cmp.lower()
    if match_type == "contains":
        return pattern_cmp.lower() in value.lower()
    if match_type == "regex":
        return re.search(pattern, value, flags=re.IGNORECASE) is not None

    return False


def preview_rule(
    rule_spec: Mapping[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
    limit: int = 50,
) -> dict[str, Any]:
    """Zeigt an, auf wie viele Buchungen eine Regel zutrifft und wie viele davon 'manual' sind."""
    validate_rule_spec(rule_spec)
    init_db(db_path)

    matches: list[dict[str, Any]] = []
    total_matches = 0
    manual_conflicts = 0

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, account_name, booking_date, amount_cents, counterparty, iban,
                   mandate_ref, purpose, category, tx_type, category_source
            FROM transactions
            ORDER BY booking_date DESC, id DESC
            """
        ).fetchall()

    for row in rows:
        row_dict = dict(row)
        if matches_rule(row_dict, rule_spec):
            total_matches += 1
            if row_dict["category_source"] == "manual":
                manual_conflicts += 1
            if len(matches) < limit:
                matches.append(
                    {
                        "id": row_dict["id"],
                        "booking_date": row_dict["booking_date"],
                        "amount_cents": row_dict["amount_cents"],
                        "counterparty": row_dict["counterparty"],
                        "purpose": row_dict["purpose"],
                        "category": row_dict["category"],
                        "tx_type": row_dict["tx_type"],
                        "category_source": row_dict["category_source"],
                    }
                )

    return {
        "total_matches": total_matches,
        "manual_conflicts": manual_conflicts,
        "non_manual_matches": total_matches - manual_conflicts,
        "sample_transactions": matches,
    }


def apply_rules(
    db_path: Path | str = DEFAULT_DB_PATH,
    only_uncategorized: bool = False,
    overwrite_manual: bool = False,
) -> dict[str, int]:
    """Wendet aktive Regeln nach priority ASC auf Buchungen an.

    Standardmäßig bleiben Buchungen mit category_source == 'manual' unberührt.
    """
    init_db(db_path)
    processed = 0
    categorized = 0
    reset_to_uncategorized = 0
    unchanged = 0

    with get_connection(db_path) as conn:
        rules = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM rules WHERE active = 1 ORDER BY priority ASC, id ASC"
            ).fetchall()
        ]

        if only_uncategorized:
            tx_query = "SELECT * FROM transactions WHERE COALESCE(category_source, 'uncategorized') = 'uncategorized'"
        elif not overwrite_manual:
            tx_query = "SELECT * FROM transactions WHERE COALESCE(category_source, '') != 'manual'"
        else:
            tx_query = "SELECT * FROM transactions"

        tx_rows = [dict(t) for t in conn.execute(tx_query).fetchall()]

        for tx in tx_rows:
            processed += 1
            if not overwrite_manual and tx.get("category_source") == "manual":
                unchanged += 1
                continue

            matched_rule: dict[str, Any] | None = None
            for rule in rules:
                if matches_rule(tx, rule):
                    matched_rule = rule
                    break

            if matched_rule is not None:
                new_cat = matched_rule["target_category"]
                new_type = matched_rule["target_tx_type"]
                new_rule_id = matched_rule["id"]

                if (
                    tx["category"] == new_cat
                    and tx["tx_type"] == new_type
                    and tx["category_source"] == "rule"
                    and tx["matched_rule_id"] == new_rule_id
                ):
                    unchanged += 1
                else:
                    conn.execute(
                        """
                        UPDATE transactions
                        SET category = ?, tx_type = ?, category_source = 'rule', matched_rule_id = ?
                        WHERE id = ?
                        """,
                        (new_cat, new_type, new_rule_id, tx["id"]),
                    )
                    categorized += 1
            else:
                if tx.get("category_source") == "manual":
                    unchanged += 1
                    continue
                if tx["category_source"] != "uncategorized":
                    default_type = "income" if tx["amount_cents"] > 0 else "expense"
                    conn.execute(
                        """
                        UPDATE transactions
                        SET category = NULL, tx_type = ?, category_source = 'uncategorized', matched_rule_id = NULL
                        WHERE id = ?
                        """,
                        (default_type, tx["id"]),
                    )
                    reset_to_uncategorized += 1
                else:
                    unchanged += 1

        conn.commit()

    return {
        "processed": processed,
        "categorized": categorized,
        "reset_to_uncategorized": reset_to_uncategorized,
        "unchanged": unchanged,
    }
