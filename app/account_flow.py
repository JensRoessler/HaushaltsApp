"""Kontenfluss-Berechnung, Konten-Registry-IBAN-Mapping und 1:1-Transfer-Pairing (PV-Schema)."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.db import DEFAULT_DB_PATH, get_connection, init_db


def _parse_iso_date(raw: str) -> date:
    return datetime.strptime(raw[:10], "%Y-%m-%d").date()


def normalize_iban_value(value: str | None) -> str | None:
    """Normalisiert eine IBAN (Großbuchstaben, ohne Leerzeichen) oder gibt None zurück."""
    if not value:
        return None
    cleaned = re.sub(r"\s+", "", str(value)).upper()
    return cleaned or None


def compute_account_flow(
    db_path: Path | str = DEFAULT_DB_PATH,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Berechnet Konten-Summen, Knoten, Kanten (IBAN-Mapping -> Pairing -> Fallback) und ungepaarte Transfers."""
    init_db(db_path)

    clauses: list[str] = []
    params: list[Any] = []
    if date_from:
        clauses.append("booking_date >= ?")
        params.append(date_from.strip())
    if date_to:
        clauses.append("booking_date <= ?")
        params.append(date_to.strip())

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_connection(db_path) as conn:
        registry_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, account_type, iban, parent_account, is_external_tracked, notes, opening_balance_cents FROM accounts"
            ).fetchall()
        ]
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT id, booking_date, account_name, amount_cents,
                       counterparty, iban, purpose, category, tx_type
                FROM transactions
                {where_sql}
                ORDER BY booking_date ASC, id ASC
                """,
                params,
            ).fetchall()
        ]

    registry_by_name: dict[str, dict[str, Any]] = {}
    iban_to_account: dict[str, dict[str, Any]] = {}
    parent_by_lower: dict[str, str] = {}
    display_by_lower: dict[str, str] = {}
    for acc in registry_rows:
        name = (acc["name"] or "").strip()
        if not name:
            continue
        norm_iban = normalize_iban_value(acc.get("iban"))
        parent_raw = (acc.get("parent_account") or "").strip() or None
        acc_clean = {**acc, "name": name, "iban": norm_iban, "parent_account": parent_raw}
        registry_by_name[name] = acc_clean
        display_by_lower[name.lower()] = name
        if parent_raw:
            parent_by_lower[name.lower()] = parent_raw
        if norm_iban:
            iban_to_account[norm_iban] = acc_clean

    def resolve_account_name(raw_name: str) -> str:
        cur = raw_name
        visited: set[str] = set()
        while cur.lower() in parent_by_lower and cur.lower() not in visited:
            visited.add(cur.lower())
            cur = parent_by_lower[cur.lower()]
        return display_by_lower.get(cur.lower(), cur)

    account_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"inflow_cents": 0, "outflow_cents": 0, "tx_count": 0}
    )

    # Key: (source, target, kind, mapping_source, paired)
    edge_agg: dict[tuple[str, str, str, str, bool], dict[str, Any]] = defaultdict(
        lambda: {"value_cents": 0, "tx_count": 0, "transactions": []}
    )
    transfer_candidates: list[dict[str, Any]] = []

    def _tx_summary(tx_row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": tx_row["id"],
            "booking_date": tx_row["booking_date"],
            "account_name": tx_row.get("raw_account_name") or tx_row["account_name"],
            "amount_cents": int(tx_row["amount_cents"]),
            "counterparty": tx_row.get("counterparty"),
            "iban": normalize_iban_value(tx_row.get("iban")),
            "purpose": tx_row.get("purpose"),
            "category": tx_row.get("category"),
            "tx_type": tx_row["tx_type"],
        }

    for row in rows:
        raw_acct = (row["account_name"] or "").strip() or "Unbekanntes Konto"
        acct = resolve_account_name(raw_acct)
        amount = int(row["amount_cents"])
        tx_type = row["tx_type"]
        row_with_raw = {**row, "raw_account_name": raw_acct}

        stats = account_stats[acct]
        stats["tx_count"] += 1
        if amount > 0:
            stats["inflow_cents"] += amount
        elif amount < 0:
            stats["outflow_cents"] += -amount

        if tx_type == "income":
            if amount > 0:
                key = ("ext:income", f"acc:{acct}", "income", "paired", True)
                edge_agg[key]["value_cents"] += amount
                edge_agg[key]["tx_count"] += 1
                edge_agg[key]["transactions"].append(_tx_summary(row_with_raw))
            elif amount < 0:
                key = (f"acc:{acct}", "ext:income", "income", "paired", True)
                edge_agg[key]["value_cents"] += -amount
                edge_agg[key]["tx_count"] += 1
                edge_agg[key]["transactions"].append(_tx_summary(row_with_raw))
        elif tx_type == "expense":
            if amount < 0:
                key = (f"acc:{acct}", "ext:expense", "expense", "paired", True)
                edge_agg[key]["value_cents"] += -amount
                edge_agg[key]["tx_count"] += 1
                edge_agg[key]["transactions"].append(_tx_summary(row_with_raw))
            elif amount > 0:
                key = ("ext:expense", f"acc:{acct}", "expense", "paired", True)
                edge_agg[key]["value_cents"] += amount
                edge_agg[key]["tx_count"] += 1
                edge_agg[key]["transactions"].append(_tx_summary(row_with_raw))
        elif tx_type in ("transfer", "savings"):
            transfer_candidates.append(
                {
                    **row_with_raw,
                    "account_name": acct,
                    "amount_cents": amount,
                    "iban": normalize_iban_value(row.get("iban")),
                }
            )

    resolved_ids: set[int] = set()
    referenced_accounts: set[str] = set()

    # Priorität 1: Explizites IBAN-Mapping gegen accounts.iban
    # Falls beidseitig importiert + IBAN hinterlegt, zugehörige Gegenbuchung ebenfalls als aufgelöst markieren,
    # um doppelte Kanten zu vermeiden.
    for tx in transfer_candidates:
        if tx["id"] in resolved_ids:
            continue
        tx_iban = tx["iban"]
        if not tx_iban or tx_iban not in iban_to_account:
            continue

        target_acc = iban_to_account[tx_iban]
        target_name = resolve_account_name(target_acc["name"])
        src_name = tx["account_name"]
        if target_name == src_name:
            continue

        resolved_ids.add(tx["id"])
        referenced_accounts.add(target_name)
        amount = tx["amount_cents"]
        tx_type = tx["tx_type"]

        # Prüfen, ob eine Gegenbuchung auf target_name existiert (bei beidseitigem CSV-Import)
        tx_date = _parse_iso_date(tx["booking_date"])
        eligible_counterparts: list[tuple[int, str, int, dict[str, Any]]] = []
        for other in transfer_candidates:
            if other["id"] in resolved_ids:
                continue
            if other["account_name"] != target_name:
                continue
            if other["amount_cents"] != -amount:
                continue
            day_diff = abs((tx_date - _parse_iso_date(other["booking_date"])).days)
            if day_diff <= 2:
                eligible_counterparts.append((day_diff, other["booking_date"], other["id"], other))
        counterpart_tx = None
        if eligible_counterparts:
            eligible_counterparts.sort(key=lambda x: (x[0], x[1], x[2]))
            counterpart_tx = eligible_counterparts[0][3]
            resolved_ids.add(counterpart_tx["id"])
        else:
            target_stats = account_stats[target_name]
            target_stats["tx_count"] += 1
            if amount < 0:
                target_stats["inflow_cents"] += -amount
            elif amount > 0:
                target_stats["outflow_cents"] += amount

        if amount < 0:
            key = (f"acc:{src_name}", f"acc:{target_name}", tx_type, "iban", True)
            edge_agg[key]["value_cents"] += -amount
            edge_agg[key]["tx_count"] += 1
            edge_agg[key]["transactions"].append(_tx_summary(tx))
            if counterpart_tx is not None:
                edge_agg[key]["transactions"].append(_tx_summary(counterpart_tx))
        elif amount > 0:
            key = (f"acc:{target_name}", f"acc:{src_name}", tx_type, "iban", True)
            edge_agg[key]["value_cents"] += amount
            edge_agg[key]["tx_count"] += 1
            edge_agg[key]["transactions"].append(_tx_summary(tx))
            if counterpart_tx is not None:
                edge_agg[key]["transactions"].append(_tx_summary(counterpart_tx))

    # Priorität 2: 1:1-Gegenbuchungs-Pairing für verbleibende transfer/savings-Buchungen
    remaining = [c for c in transfer_candidates if c["id"] not in resolved_ids]
    outflows = [c for c in remaining if c["amount_cents"] < 0]
    inflows = [c for c in remaining if c["amount_cents"] > 0]

    for out_tx in outflows:
        if out_tx["id"] in resolved_ids:
            continue
        out_date = _parse_iso_date(out_tx["booking_date"])
        eligible: list[tuple[int, str, int, dict[str, Any]]] = []
        for in_tx in inflows:
            if in_tx["id"] in resolved_ids:
                continue
            if in_tx["account_name"] == out_tx["account_name"]:
                continue
            if out_tx["amount_cents"] != -in_tx["amount_cents"]:
                continue
            day_diff = abs((out_date - _parse_iso_date(in_tx["booking_date"])).days)
            if day_diff <= 2:
                eligible.append((day_diff, in_tx["booking_date"], in_tx["id"], in_tx))

        if eligible:
            eligible.sort(key=lambda x: (x[0], x[1], x[2]))
            best_in = eligible[0][3]
            resolved_ids.add(out_tx["id"])
            resolved_ids.add(best_in["id"])

            kind = (
                "savings"
                if out_tx["tx_type"] == "savings" or best_in["tx_type"] == "savings"
                else "transfer"
            )
            key = (f"acc:{out_tx['account_name']}", f"acc:{best_in['account_name']}", kind, "paired", True)
            edge_agg[key]["value_cents"] += -out_tx["amount_cents"]
            edge_agg[key]["tx_count"] += 1
            edge_agg[key]["transactions"].append(_tx_summary(out_tx))
            edge_agg[key]["transactions"].append(_tx_summary(best_in))

    # Priorität 3: Fallback / Unzugeordnet
    unpaired_transfers: list[dict[str, Any]] = []
    for tx in transfer_candidates:
        if tx["id"] in resolved_ids:
            continue

        unpaired_transfers.append(
            {
                "id": tx["id"],
                "booking_date": tx["booking_date"],
                "account_name": tx["account_name"],
                "amount_cents": tx["amount_cents"],
                "iban": tx["iban"],
                "counterparty": tx.get("counterparty"),
                "purpose": tx.get("purpose"),
                "tx_type": tx["tx_type"],
            }
        )

        amount = tx["amount_cents"]
        acct = tx["account_name"]
        tx_type = tx["tx_type"]
        if amount < 0:
            target = "ext:savings_target" if tx_type == "savings" else "ext:missing"
            key = (f"acc:{acct}", target, tx_type, "unmapped", False)
            edge_agg[key]["value_cents"] += -amount
            edge_agg[key]["tx_count"] += 1
            edge_agg[key]["transactions"].append(_tx_summary(tx))
        elif amount > 0:
            key = ("ext:missing", f"acc:{acct}", tx_type, "unmapped", False)
            edge_agg[key]["value_cents"] += amount
            edge_agg[key]["tx_count"] += 1
            edge_agg[key]["transactions"].append(_tx_summary(tx))

    all_account_names = set(account_stats.keys()) | referenced_accounts
    accounts = []
    for acct in sorted(
        all_account_names,
        key=lambda name: (
            name.lower() != "girokonto",
            -account_stats[name]["tx_count"],
            name.lower(),
        ),
    ):
        s = account_stats[acct]
        reg = registry_by_name.get(acct, {})
        accounts.append(
            {
                "account_name": acct,
                "account_type": reg.get("account_type", "checking"),
                "iban": reg.get("iban"),
                "inflow_cents": s["inflow_cents"],
                "outflow_cents": s["outflow_cents"],
                "net_cents": s["inflow_cents"] - s["outflow_cents"],
                "tx_count": s["tx_count"],
            }
        )

    edges = [
        {
            "source": src,
            "target": tgt,
            "value_cents": vals["value_cents"],
            "kind": kind,
            "mapping_source": mapping_source,
            "paired": paired,
            "tx_count": vals["tx_count"],
            "transactions": sorted(
                vals["transactions"],
                key=lambda t: (t["booking_date"], t["id"]),
            ),
        }
        for (src, tgt, kind, mapping_source, paired), vals in sorted(
            edge_agg.items(),
            key=lambda item: (-item[1]["value_cents"], item[0][0], item[0][1]),
        )
        if vals["value_cents"] > 0
    ]

    external_meta = {
        "ext:income": "Externe Einnahmen",
        "ext:expense": "Ausgaben",
        "ext:savings_target": "Depot / Sparziel",
        "ext:missing": "Gegenseite fehlt",
    }

    used_node_ids: set[str] = {f"acc:{a['account_name']}" for a in accounts}
    for e in edges:
        used_node_ids.add(e["source"])
        used_node_ids.add(e["target"])

    nodes: list[dict[str, str]] = []
    if "ext:income" in used_node_ids:
        nodes.append({"id": "ext:income", "label": external_meta["ext:income"], "node_type": "external"})
    for a in accounts:
        nodes.append({"id": f"acc:{a['account_name']}", "label": a["account_name"], "node_type": "account"})
    for ext_id in ("ext:expense", "ext:savings_target", "ext:missing"):
        if ext_id in used_node_ids:
            nodes.append({"id": ext_id, "label": external_meta[ext_id], "node_type": "external"})

    return {
        "accounts": accounts,
        "nodes": nodes,
        "edges": edges,
        "unpaired_transfers": unpaired_transfers,
    }
