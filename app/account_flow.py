"""Kontenfluss-Berechnung und 1:1-Transfer-Pairing (PV-Schema)."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.db import DEFAULT_DB_PATH, get_connection, init_db


def _parse_iso_date(raw: str) -> date:
    return datetime.strptime(raw[:10], "%Y-%m-%d").date()


def compute_account_flow(
    db_path: Path | str = DEFAULT_DB_PATH,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Berechnet Konten-Summen, Knoten, Kanten (inkl. Transfer-Pairing) und ungepaarte Transfers."""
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
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT id, booking_date, account_name, amount_cents,
                       counterparty, purpose, category, tx_type
                FROM transactions
                {where_sql}
                ORDER BY booking_date ASC, id ASC
                """,
                params,
            ).fetchall()
        ]

    account_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"inflow_cents": 0, "outflow_cents": 0, "tx_count": 0}
    )

    edge_agg: dict[tuple[str, str, str, bool], dict[str, int]] = defaultdict(
        lambda: {"value_cents": 0, "tx_count": 0}
    )
    transfer_candidates: list[dict[str, Any]] = []

    for row in rows:
        acct = (row["account_name"] or "").strip() or "Unbekanntes Konto"
        amount = int(row["amount_cents"])
        tx_type = row["tx_type"]

        stats = account_stats[acct]
        stats["tx_count"] += 1
        if amount > 0:
            stats["inflow_cents"] += amount
        elif amount < 0:
            stats["outflow_cents"] += -amount

        if tx_type == "income":
            if amount > 0:
                key = ("ext:income", f"acc:{acct}", "income", True)
                edge_agg[key]["value_cents"] += amount
                edge_agg[key]["tx_count"] += 1
            elif amount < 0:
                key = (f"acc:{acct}", "ext:income", "income", True)
                edge_agg[key]["value_cents"] += -amount
                edge_agg[key]["tx_count"] += 1
        elif tx_type == "expense":
            if amount < 0:
                key = (f"acc:{acct}", "ext:expense", "expense", True)
                edge_agg[key]["value_cents"] += -amount
                edge_agg[key]["tx_count"] += 1
            elif amount > 0:
                key = ("ext:expense", f"acc:{acct}", "expense", True)
                edge_agg[key]["value_cents"] += amount
                edge_agg[key]["tx_count"] += 1
        elif tx_type in ("transfer", "savings"):
            transfer_candidates.append({**row, "account_name": acct, "amount_cents": amount})

    # 1:1-Greedy-Pairing für transfer- und savings-Buchungen
    outflows = [c for c in transfer_candidates if c["amount_cents"] < 0]
    inflows = [c for c in transfer_candidates if c["amount_cents"] > 0]
    matched_inflow_ids: set[int] = set()
    matched_outflow_ids: set[int] = set()

    for out_tx in outflows:
        out_date = _parse_iso_date(out_tx["booking_date"])
        eligible: list[tuple[int, str, int, dict[str, Any]]] = []
        for in_tx in inflows:
            if in_tx["id"] in matched_inflow_ids:
                continue
            if in_tx["account_name"] == out_tx["account_name"]:
                continue
            if out_tx["amount_cents"] != -in_tx["amount_cents"]:
                continue
            in_date = _parse_iso_date(in_tx["booking_date"])
            day_diff = abs((out_date - in_date).days)
            if day_diff <= 2:
                eligible.append((day_diff, in_tx["booking_date"], in_tx["id"], in_tx))

        if eligible:
            eligible.sort(key=lambda x: (x[0], x[1], x[2]))
            best_in = eligible[0][3]
            matched_outflow_ids.add(out_tx["id"])
            matched_inflow_ids.add(best_in["id"])

            kind = (
                "savings"
                if out_tx["tx_type"] == "savings" or best_in["tx_type"] == "savings"
                else "transfer"
            )
            key = (f"acc:{out_tx['account_name']}", f"acc:{best_in['account_name']}", kind, True)
            edge_agg[key]["value_cents"] += -out_tx["amount_cents"]
            edge_agg[key]["tx_count"] += 1

    unpaired_transfers: list[dict[str, Any]] = []
    for tx in transfer_candidates:
        if tx["id"] in matched_outflow_ids or tx["id"] in matched_inflow_ids:
            continue

        unpaired_transfers.append(
            {
                "id": tx["id"],
                "booking_date": tx["booking_date"],
                "account_name": tx["account_name"],
                "amount_cents": tx["amount_cents"],
                "counterparty": tx.get("counterparty"),
                "purpose": tx.get("purpose"),
                "tx_type": tx["tx_type"],
            }
        )

        amount = tx["amount_cents"]
        acct = tx["account_name"]
        tx_type = tx["tx_type"]
        if amount < 0:
            target = "ext:savings_target" if tx_type == "savings" else "ext:unpaired"
            key = (f"acc:{acct}", target, tx_type, False)
            edge_agg[key]["value_cents"] += -amount
            edge_agg[key]["tx_count"] += 1
        elif amount > 0:
            key = ("ext:unpaired", f"acc:{acct}", tx_type, False)
            edge_agg[key]["value_cents"] += amount
            edge_agg[key]["tx_count"] += 1

    accounts = [
        {
            "account_name": acct,
            "inflow_cents": s["inflow_cents"],
            "outflow_cents": s["outflow_cents"],
            "net_cents": s["inflow_cents"] - s["outflow_cents"],
            "tx_count": s["tx_count"],
        }
        for acct, s in sorted(
            account_stats.items(),
            key=lambda item: (item[0].lower() != "girokonto", -item[1]["tx_count"], item[0].lower()),
        )
    ]

    edges = [
        {
            "source": src,
            "target": tgt,
            "value_cents": vals["value_cents"],
            "kind": kind,
            "paired": paired,
            "tx_count": vals["tx_count"],
        }
        for (src, tgt, kind, paired), vals in sorted(
            edge_agg.items(),
            key=lambda item: (-item[1]["value_cents"], item[0][0], item[0][1]),
        )
        if vals["value_cents"] > 0
    ]

    external_meta = {
        "ext:income": "Externe Einnahmen",
        "ext:expense": "Ausgaben",
        "ext:savings_target": "Depot / Sparziel",
        "ext:unpaired": "Gegenseite fehlt",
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
    for ext_id in ("ext:expense", "ext:savings_target", "ext:unpaired"):
        if ext_id in used_node_ids:
            nodes.append({"id": ext_id, "label": external_meta[ext_id], "node_type": "external"})

    return {
        "accounts": accounts,
        "nodes": nodes,
        "edges": edges,
        "unpaired_transfers": unpaired_transfers,
    }
