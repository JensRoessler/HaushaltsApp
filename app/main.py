"""FastAPI-Anwendung, Static-Mount und REST-API-Endpunkte."""

import json
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.account_flow import compute_account_flow, normalize_iban_value
from app.db import BASE_DIR, DEFAULT_DB_PATH, get_connection, init_db
from app.normalizer import DEFAULT_PROFILES_PATH, import_csv_bytes
from app.rules_engine import apply_rules, preview_rule, validate_rule_spec

STATIC_DIR = BASE_DIR / "static"
CATEGORIES_PATH = BASE_DIR / "config" / "categories.json"


class AccountUpsert(BaseModel):
    id: Optional[int] = None
    name: str
    source_name: Optional[str] = None
    account_type: Literal["checking", "savings", "brokerage", "cash"] = "checking"
    iban: Optional[str] = None
    parent_account: Optional[str] = None
    is_external_tracked: int = Field(default=0, ge=0, le=1)
    notes: Optional[str] = None
    opening_balance_cents: Optional[int] = None


class TransactionCreate(BaseModel):
    booking_date: str
    account_name: str
    amount_cents: int
    counterparty: Optional[str] = None
    iban: Optional[str] = None
    purpose: Optional[str] = None
    category: Optional[str] = None
    tx_type: Literal["income", "expense", "transfer", "savings"] = "expense"


class TransactionPatch(BaseModel):
    category: Optional[str] = None
    tx_type: Optional[Literal["income", "expense", "transfer", "savings"]] = None


class RuleBase(BaseModel):
    name: Optional[str] = None
    priority: int = Field(default=100, ge=0)
    match_field: Literal["iban", "mandate_ref", "counterparty", "purpose"]
    match_type: Literal["exact", "contains", "regex"]
    pattern: str
    target_category: str
    target_tx_type: Literal["income", "expense", "transfer", "savings"]
    active: int = Field(default=1, ge=0, le=1)


class RuleCreate(RuleBase):
    apply_immediately: bool = True
    overwrite_manual: bool = False


class RuleUpdate(BaseModel):
    name: Optional[str] = None
    priority: Optional[int] = Field(default=None, ge=0)
    match_field: Optional[Literal["iban", "mandate_ref", "counterparty", "purpose"]] = None
    match_type: Optional[Literal["exact", "contains", "regex"]] = None
    pattern: Optional[str] = None
    target_category: Optional[str] = None
    target_tx_type: Optional[Literal["income", "expense", "transfer", "savings"]] = None
    active: Optional[int] = Field(default=None, ge=0, le=1)


class RulePreviewRequest(BaseModel):
    match_field: Literal["iban", "mandate_ref", "counterparty", "purpose"]
    match_type: Literal["exact", "contains", "regex"]
    pattern: str
    target_category: str = "Vorschau"
    target_tx_type: Literal["income", "expense", "transfer", "savings"] = "expense"


class RuleApplyRequest(BaseModel):
    only_uncategorized: bool = False
    overwrite_manual: bool = False


def _get_db_path(request: Request) -> Path:
    return Path(getattr(request.app.state, "db_path", DEFAULT_DB_PATH))


@asynccontextmanager
async def lifespan(application: FastAPI):
    db_path = Path(getattr(application.state, "db_path", DEFAULT_DB_PATH))
    init_db(db_path)
    yield


app = FastAPI(title="Lokales Haushaltsbuch", version="0.1.0", lifespan=lifespan)
app.state.db_path = DEFAULT_DB_PATH

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html nicht gefunden")
    return FileResponse(index_path)


@app.get("/api/profiles")
def list_profiles() -> Dict[str, Any]:
    if not DEFAULT_PROFILES_PATH.exists():
        return {"profiles": []}
    with DEFAULT_PROFILES_PATH.open("r", encoding="utf-8") as f:
        profiles = json.load(f)
    return {
        "profiles": [
            {"name": name, "description": cfg.get("description", name)}
            for name, cfg in profiles.items()
        ]
    }


@app.get("/api/categories")
def list_categories(request: Request) -> Dict[str, List[str]]:
    db_path = _get_db_path(request)
    init_db(db_path)

    ordered: List[str] = []
    seen: set[str] = set()

    if CATEGORIES_PATH.exists():
        with CATEGORIES_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        for cat in data.get("categories", []):
            cat_clean = str(cat).strip()
            if cat_clean and cat_clean not in seen:
                seen.add(cat_clean)
                ordered.append(cat_clean)

    with get_connection(db_path) as conn:
        tx_cats = conn.execute(
            "SELECT DISTINCT category FROM transactions WHERE category IS NOT NULL AND category != ''"
        ).fetchall()
        rule_cats = conn.execute(
            "SELECT DISTINCT target_category FROM rules WHERE target_category IS NOT NULL AND target_category != ''"
        ).fetchall()

    extra: List[str] = []
    for row in list(tx_cats) + list(rule_cats):
        cat_clean = str(row[0]).strip()
        if cat_clean and cat_clean not in seen:
            seen.add(cat_clean)
            extra.append(cat_clean)

    return {"categories": ordered + sorted(extra, key=str.lower)}


@app.post("/api/import")
async def import_csv(
    request: Request,
    file: UploadFile = File(...),
    account_name: str = Form("Girokonto"),
    profile_name: str = Form("default_de"),
) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    raw_bytes = await file.read()
    try:
        import_stats = import_csv_bytes(
            raw_bytes=raw_bytes,
            account_name=account_name,
            profile_name=profile_name,
            db_path=db_path,
            profiles_path=DEFAULT_PROFILES_PATH,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rules_stats = apply_rules(db_path=db_path, only_uncategorized=True, overwrite_manual=False)
    return {
        **import_stats,
        "rules_applied": rules_stats,
    }


@app.get("/api/transactions")
def list_transactions(
    request: Request,
    month: Optional[str] = None,
    category: Optional[str] = None,
    tx_type: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    clauses: List[str] = []
    params: List[Any] = []

    if month:
        clauses.append("booking_date LIKE ?")
        params.append(f"{month.strip()}%")
    if category:
        clauses.append("category = ?")
        params.append(category.strip())
    if tx_type:
        clauses.append("tx_type = ?")
        params.append(tx_type.strip())
    if status == "uncategorized":
        clauses.append("category_source = 'uncategorized'")
    if search:
        term = f"%{search.strip()}%"
        clauses.append(
            "(COALESCE(counterparty, '') LIKE ? OR COALESCE(purpose, '') LIKE ? "
            "OR COALESCE(iban, '') LIKE ? OR COALESCE(category, '') LIKE ? "
            "OR COALESCE(account_name, '') LIKE ?)"
        )
        params.extend([term, term, term, term, term])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        SELECT id, dedup_hash, account_name, booking_date, amount_cents,
               counterparty, iban, mandate_ref, purpose, category,
               tx_type, category_source, matched_rule_id, created_at
        FROM transactions
        {where_sql}
        ORDER BY booking_date DESC, id DESC
    """
    with get_connection(db_path) as conn:
        rows = [dict(r) for r in conn.execute(query, params).fetchall()]

    return {"transactions": rows, "count": len(rows)}


@app.post("/api/transactions", status_code=201)
def create_transaction(payload: TransactionCreate, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    booking_date = payload.booking_date.strip()
    try:
        datetime.strptime(booking_date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ungültiges Datum (YYYY-MM-DD erwartet).") from exc

    account_name = payload.account_name.strip()
    if not account_name:
        raise HTTPException(status_code=400, detail="Kontoname darf nicht leer sein.")

    if payload.amount_cents == 0:
        raise HTTPException(status_code=400, detail="Betrag darf nicht 0 sein.")

    counterparty = (payload.counterparty or "").strip() or None
    iban = normalize_iban_value(payload.iban)
    purpose = (payload.purpose or "").strip() or None
    category = (payload.category or "").strip() or None
    if payload.tx_type == "transfer" and not category:
        category = "Umbuchung"
    category_source = "manual" if category else "uncategorized"
    dedup_hash = f"manual:{uuid.uuid4()}"

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO transactions (
                dedup_hash, account_name, booking_date, amount_cents,
                counterparty, iban, mandate_ref, purpose,
                category, tx_type, category_source, matched_rule_id, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, ?)
            """,
            (
                dedup_hash,
                account_name,
                booking_date,
                payload.amount_cents,
                counterparty,
                iban,
                purpose,
                category,
                payload.tx_type,
                category_source,
                json.dumps({"source": "manual"}),
            ),
        )
        conn.commit()
        created = conn.execute(
            "SELECT * FROM transactions WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()

    return {"transaction": dict(created)}


@app.patch("/api/transactions/{tx_id}")
def patch_transaction(tx_id: int, payload: TransactionPatch, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        existing = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Buchung nicht gefunden")

        new_category = (
            payload.category.strip() if payload.category is not None else existing["category"]
        )
        if new_category == "":
            new_category = None
        new_tx_type = payload.tx_type if payload.tx_type is not None else existing["tx_type"]

        conn.execute(
            """
            UPDATE transactions
            SET category = ?, tx_type = ?, category_source = 'manual', matched_rule_id = NULL
            WHERE id = ?
            """,
            (new_category, new_tx_type, tx_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()

    return {"transaction": dict(updated)}


@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Buchung nicht gefunden")

    return {"deleted": True, "id": tx_id}


@app.get("/api/rules")
def list_rules(request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM rules ORDER BY priority ASC, id ASC").fetchall()
        ]
    return {"rules": rows}


@app.post("/api/rules", status_code=201)
def create_rule(payload: RuleCreate, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    rule_data = payload.model_dump()
    try:
        validate_rule_spec(rule_data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO rules (
                name, priority, match_field, match_type, pattern,
                target_category, target_tx_type, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (payload.name or "").strip() or None,
                payload.priority,
                payload.match_field,
                payload.match_type,
                payload.pattern.strip(),
                payload.target_category.strip(),
                payload.target_tx_type,
                payload.active,
            ),
        )
        conn.commit()
        rule_id = cursor.lastrowid
        created = dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone())

    apply_stats = None
    if payload.apply_immediately and payload.active == 1:
        apply_stats = apply_rules(
            db_path=db_path,
            only_uncategorized=False,
            overwrite_manual=payload.overwrite_manual,
        )

    return {"rule": created, "apply_stats": apply_stats}


@app.patch("/api/rules/{rule_id}")
def update_rule(rule_id: int, payload: RuleUpdate, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        existing = conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Regel nicht gefunden")

        merged = dict(existing)
        for key, value in payload.model_dump(exclude_unset=True).items():
            merged[key] = value

        try:
            validate_rule_spec(merged)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        conn.execute(
            """
            UPDATE rules
            SET name = ?, priority = ?, match_field = ?, match_type = ?, pattern = ?,
                target_category = ?, target_tx_type = ?, active = ?
            WHERE id = ?
            """,
            (
                (merged["name"] or "").strip() or None,
                merged["priority"],
                merged["match_field"],
                merged["match_type"],
                merged["pattern"].strip(),
                merged["target_category"].strip(),
                merged["target_tx_type"],
                merged["active"],
                rule_id,
            ),
        )
        conn.commit()
        updated = dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone())

    return {"rule": updated}


@app.delete("/api/rules/{rule_id}")
def delete_rule(rule_id: int, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Regel nicht gefunden")

    return {"deleted": True, "id": rule_id}


@app.post("/api/rules/preview")
def preview_rule_endpoint(payload: RulePreviewRequest, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    try:
        return preview_rule(payload.model_dump(), db_path=db_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rules/apply")
def apply_rules_endpoint(
    request: Request,
    payload: Optional[RuleApplyRequest] = None,
) -> Dict[str, int]:
    db_path = _get_db_path(request)
    opts = payload or RuleApplyRequest()
    return apply_rules(
        db_path=db_path,
        only_uncategorized=opts.only_uncategorized,
        overwrite_manual=opts.overwrite_manual,
    )


@app.get("/api/analytics")
def get_analytics(
    request: Request,
    date_from: Optional[str] = Query(default=None, alias="from"),
    date_to: Optional[str] = Query(default=None, alias="to"),
) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    clauses: List[str] = [
        "tx_type != 'transfer'",
        "LOWER(COALESCE(category, '')) != 'umbuchung'",
    ]
    params: List[Any] = []
    if date_from:
        clauses.append("booking_date >= ?")
        params.append(date_from.strip())
    if date_to:
        clauses.append("booking_date <= ?")
        params.append(date_to.strip())

    where_sql = f"WHERE {' AND '.join(clauses)}"
    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id, booking_date, account_name, amount_cents,
                   counterparty, iban, purpose, category, tx_type, category_source
            FROM transactions
            {where_sql}
            ORDER BY booking_date ASC, id ASC
            """,
            params,
        ).fetchall()

    def _tx_summary(r: Any) -> Dict[str, Any]:
        return {
            "id": r["id"],
            "booking_date": r["booking_date"],
            "account_name": r["account_name"],
            "amount_cents": int(r["amount_cents"]),
            "counterparty": r["counterparty"],
            "iban": r["iban"],
            "purpose": r["purpose"],
            "category": r["category"],
            "tx_type": r["tx_type"],
        }

    income_by_cat: Dict[str, int] = defaultdict(int)
    expense_by_cat: Dict[str, int] = defaultdict(int)
    savings_by_cat: Dict[str, int] = defaultdict(int)
    income_txs_by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    expense_txs_by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    savings_txs_by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    stock_income_txs: List[Dict[str, Any]] = []
    all_savings_txs: List[Dict[str, Any]] = []
    all_budget_txs: List[Dict[str, Any]] = []
    total_income_cents = 0
    total_stock_income_cents = 0
    total_expense_cents = 0
    total_savings_cents = 0
    uncategorized_count = 0

    for row in rows:
        amount_cents = int(row["amount_cents"])
        tx_type = row["tx_type"]
        cat = row["category"] or "Unkategorisiert"
        summary = _tx_summary(row)

        if row["category_source"] == "uncategorized":
            uncategorized_count += 1

        if tx_type == "income":
            total_income_cents += amount_cents
            all_budget_txs.append(summary)
            cat_lower = cat.lower()
            acct_lower = (row["account_name"] or "").strip().lower()
            if "aktien" in cat_lower or "rsu" in cat_lower or acct_lower == "aktien_gehalt":
                total_stock_income_cents += amount_cents
                stock_income_txs.append(summary)
            else:
                income_by_cat[cat] += amount_cents
                income_txs_by_cat[cat].append(summary)
        elif tx_type == "expense":
            expense_val = -amount_cents
            total_expense_cents += expense_val
            expense_by_cat[cat] += expense_val
            expense_txs_by_cat[cat].append(summary)
            all_budget_txs.append(summary)
        elif tx_type == "savings":
            savings_val = -amount_cents
            total_savings_cents += savings_val
            savings_by_cat[cat] += savings_val
            savings_txs_by_cat[cat].append(summary)
            all_savings_txs.append(summary)
            all_budget_txs.append(summary)

    pie_expenses = [
        {"name": cat, "value_cents": val, "transactions": expense_txs_by_cat[cat]}
        for cat, val in sorted(expense_by_cat.items(), key=lambda x: x[1], reverse=True)
        if val > 0
    ]

    # Sankey-Daten mit Präfix-Schutz gegen Zyklen bei gleichnamigen Kategorien
    sankey_nodes: List[Dict[str, Any]] = []
    sankey_links: List[Dict[str, Any]] = []
    seen_node_ids: set[str] = set()

    def _add_sankey_node(
        node_id: str,
        display_name: str,
        txs: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        if node_id not in seen_node_ids:
            seen_node_ids.add(node_id)
            sankey_nodes.append(
                {
                    "name": node_id,
                    "display_name": display_name,
                    "transactions": txs if txs is not None else [],
                }
            )

    positive_incomes = [(cat, val) for cat, val in income_by_cat.items() if val > 0]
    positive_expenses = [(cat, val) for cat, val in expense_by_cat.items() if val > 0]
    positive_savings = [(cat, val) for cat, val in savings_by_cat.items() if val > 0]
    positive_stock_income = total_stock_income_cents if total_stock_income_cents > 0 else 0

    total_in = positive_stock_income + sum(val for _, val in positive_incomes)
    total_out = (
        sum(val for _, val in positive_expenses)
        + positive_stock_income
        + sum(val for _, val in positive_savings)
    )

    if total_in > 0 or total_out > 0:
        _add_sankey_node("budget", "Gesamtbudget", all_budget_txs)

        if positive_stock_income > 0:
            _add_sankey_node("in:Aktien Arbeitgeber", "Aktien Arbeitgeber", stock_income_txs)
            sankey_links.append(
                {
                    "source": "in:Aktien Arbeitgeber",
                    "target": "budget",
                    "value_cents": positive_stock_income,
                    "transactions": stock_income_txs,
                }
            )

        for cat, val in sorted(positive_incomes, key=lambda x: x[1], reverse=True):
            node_id = f"in:{cat}"
            txs = income_txs_by_cat[cat]
            _add_sankey_node(node_id, cat, txs)
            sankey_links.append(
                {"source": node_id, "target": "budget", "value_cents": val, "transactions": txs}
            )

        for cat, val in sorted(positive_expenses, key=lambda x: x[1], reverse=True):
            node_id = f"out:{cat}"
            txs = expense_txs_by_cat[cat]
            _add_sankey_node(node_id, cat, txs)
            sankey_links.append(
                {"source": "budget", "target": node_id, "value_cents": val, "transactions": txs}
            )

        total_saved_positive = positive_stock_income + sum(val for _, val in positive_savings)
        if total_saved_positive > 0:
            combined_savings_txs = sorted(
                stock_income_txs + all_savings_txs,
                key=lambda t: (t["booking_date"], t["id"]),
            )
            _add_sankey_node("sav_group:Sparen", "Sparen", combined_savings_txs)
            sankey_links.append(
                {
                    "source": "budget",
                    "target": "sav_group:Sparen",
                    "value_cents": total_saved_positive,
                    "transactions": combined_savings_txs,
                }
            )

            if positive_stock_income > 0:
                _add_sankey_node("sav:Aktien Arbeitgeber", "Aktien Arbeitgeber (Sparen)", stock_income_txs)
                sankey_links.append(
                    {
                        "source": "sav_group:Sparen",
                        "target": "sav:Aktien Arbeitgeber",
                        "value_cents": positive_stock_income,
                        "transactions": stock_income_txs,
                    }
                )

            for cat, val in sorted(positive_savings, key=lambda x: x[1], reverse=True):
                node_id = f"sav:{cat}"
                txs = savings_txs_by_cat[cat]
                _add_sankey_node(node_id, f"{cat} (Sparen)", txs)
                sankey_links.append(
                    {
                        "source": "sav_group:Sparen",
                        "target": node_id,
                        "value_cents": val,
                        "transactions": txs,
                    }
                )

        unallocated = total_in - total_out
        if unallocated > 0:
            _add_sankey_node("out:Rest / Puffer", "Rest / Puffer", [])
            sankey_links.append(
                {
                    "source": "budget",
                    "target": "out:Rest / Puffer",
                    "value_cents": unallocated,
                    "transactions": [],
                }
            )
        elif unallocated < 0:
            _add_sankey_node("in:Defizit", "Defizit", [])
            sankey_links.append(
                {
                    "source": "in:Defizit",
                    "target": "budget",
                    "value_cents": -unallocated,
                    "transactions": [],
                }
            )

    total_saved_cents = total_stock_income_cents + total_savings_cents

    # --- Monatsvergleich (Trend) & Kontostandsverlauf ---
    multi_month_filter = bool(date_from and date_to and date_from.strip()[:7] != date_to.strip()[:7])
    trend_clauses: List[str] = [
        "tx_type != 'transfer'",
        "LOWER(COALESCE(category, '')) != 'umbuchung'",
    ]
    trend_params: List[Any] = []
    if multi_month_filter:
        trend_clauses.append("booking_date >= ?")
        trend_params.append(date_from.strip())
        trend_clauses.append("booking_date <= ?")
        trend_params.append(date_to.strip())

    with get_connection(db_path) as conn:
        trend_rows = conn.execute(
            f"""
            SELECT SUBSTR(booking_date, 1, 7) AS ym, amount_cents, account_name, category, tx_type
            FROM transactions
            WHERE {' AND '.join(trend_clauses)}
            ORDER BY booking_date ASC, id ASC
            """,
            trend_params,
        ).fetchall()

        acc_rows = conn.execute(
            "SELECT name, iban, parent_account, opening_balance_cents FROM accounts"
        ).fetchall()
        all_tx_bal_rows = conn.execute(
            """
            SELECT id, booking_date, SUBSTR(booking_date, 1, 7) AS ym,
                   account_name, amount_cents, iban, tx_type
            FROM transactions
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

    monthly_agg: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"income_cents": 0, "expense_cents": 0, "savings_cents": 0}
    )
    for r in trend_rows:
        ym = r["ym"]
        if not ym:
            continue
        amt = int(r["amount_cents"])
        t_type = r["tx_type"]
        if t_type == "income":
            monthly_agg[ym]["income_cents"] += amt
            cat_l = (r["category"] or "").lower()
            acct_l = (r["account_name"] or "").strip().lower()
            if "aktien" in cat_l or "rsu" in cat_l or acct_l == "aktien_gehalt":
                monthly_agg[ym]["savings_cents"] += amt
        elif t_type == "expense":
            monthly_agg[ym]["expense_cents"] += -amt
        elif t_type == "savings":
            monthly_agg[ym]["savings_cents"] += -amt

    sorted_trend_months = sorted(monthly_agg.keys())
    if not multi_month_filter and len(sorted_trend_months) > 12:
        sorted_trend_months = sorted_trend_months[-12:]

    monthly_trend = [
        {
            "month": ym,
            "income_cents": monthly_agg[ym]["income_cents"],
            "expense_cents": monthly_agg[ym]["expense_cents"],
            "savings_cents": monthly_agg[ym]["savings_cents"],
            "balance_cents": monthly_agg[ym]["income_cents"] - monthly_agg[ym]["expense_cents"],
        }
        for ym in sorted_trend_months
    ]

    # Kontostands- & Vermögensverlauf über alle Transaktionen inkl. Startsaldo
    parent_by_lower: Dict[str, str] = {}
    display_by_lower: Dict[str, str] = {}
    opening_by_account: Dict[str, int] = defaultdict(int)
    iban_to_resolved_acc: Dict[str, str] = {}
    known_accounts: set[str] = set()

    for acc in acc_rows:
        name = (acc["name"] or "").strip()
        if not name:
            continue
        display_by_lower[name.lower()] = name
        p_raw = (acc["parent_account"] or "").strip()
        if p_raw:
            parent_by_lower[name.lower()] = p_raw

    def _resolve_acc(raw_name: str) -> str:
        cur = raw_name
        visited: set[str] = set()
        while cur.lower() in parent_by_lower and cur.lower() not in visited:
            visited.add(cur.lower())
            cur = parent_by_lower[cur.lower()]
        return display_by_lower.get(cur.lower(), cur)

    for acc in acc_rows:
        name = (acc["name"] or "").strip()
        if not name:
            continue
        resolved = _resolve_acc(name)
        known_accounts.add(resolved)
        if acc["opening_balance_cents"] is not None:
            opening_by_account[resolved] += int(acc["opening_balance_cents"])
        norm_iban = normalize_iban_value(acc["iban"])
        if norm_iban:
            iban_to_resolved_acc[norm_iban] = resolved

    tx_delta_by_month_acc: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    bal_months_set: set[str] = set()
    bal_transfer_candidates: List[Dict[str, Any]] = []
    for r in all_tx_bal_rows:
        ym = r["ym"]
        if not ym:
            continue
        raw_acc = (r["account_name"] or "").strip() or "Unbekanntes Konto"
        resolved = _resolve_acc(raw_acc)
        amt = int(r["amount_cents"])
        known_accounts.add(resolved)
        bal_months_set.add(ym)
        tx_delta_by_month_acc[ym][resolved] += amt
        if r["tx_type"] in ("transfer", "savings"):
            bal_transfer_candidates.append(
                {
                    "id": r["id"],
                    "booking_date": r["booking_date"],
                    "ym": ym,
                    "account_name": resolved,
                    "amount_cents": amt,
                    "iban": normalize_iban_value(r["iban"]),
                }
            )

    # Gegenbuchungen für Konten ohne eigenen CSV-Import über IBAN-Mapping gutschreiben
    bal_resolved_ids: set[int] = set()
    for tx in bal_transfer_candidates:
        if tx["id"] in bal_resolved_ids:
            continue
        tx_iban = tx["iban"]
        if not tx_iban or tx_iban not in iban_to_resolved_acc:
            continue
        target_name = iban_to_resolved_acc[tx_iban]
        src_name = tx["account_name"]
        if target_name == src_name:
            continue

        bal_resolved_ids.add(tx["id"])
        tx_date = datetime.strptime(tx["booking_date"][:10], "%Y-%m-%d").date()
        amount = tx["amount_cents"]
        eligible: List[tuple[int, str, int, Dict[str, Any]]] = []
        for other in bal_transfer_candidates:
            if other["id"] in bal_resolved_ids:
                continue
            if other["account_name"] != target_name or other["amount_cents"] != -amount:
                continue
            other_date = datetime.strptime(other["booking_date"][:10], "%Y-%m-%d").date()
            day_diff = abs((tx_date - other_date).days)
            if day_diff <= 2:
                eligible.append((day_diff, other["booking_date"], other["id"], other))
        if eligible:
            eligible.sort(key=lambda x: (x[0], x[1], x[2]))
            bal_resolved_ids.add(eligible[0][3]["id"])
        else:
            known_accounts.add(target_name)
            tx_delta_by_month_acc[tx["ym"]][target_name] += -amount

    all_bal_months = sorted(bal_months_set)
    running_balances: Dict[str, int] = {acc: opening_by_account.get(acc, 0) for acc in known_accounts}
    month_snapshots: Dict[str, Dict[str, int]] = {}
    for ym in all_bal_months:
        for acc, delta in tx_delta_by_month_acc[ym].items():
            running_balances[acc] = running_balances.get(acc, 0) + delta
        month_snapshots[ym] = dict(running_balances)

    visible_bal_months = all_bal_months
    if multi_month_filter:
        m_from = date_from.strip()[:7]
        m_to = date_to.strip()[:7]
        visible_bal_months = [m for m in all_bal_months if m_from <= m <= m_to]
    elif len(visible_bal_months) > 12:
        visible_bal_months = visible_bal_months[-12:]

    sorted_acc_names = sorted(known_accounts, key=lambda n: (n.lower() != "girokonto", n.lower()))
    balance_history = {
        "months": visible_bal_months,
        "total_cents": [
            sum(month_snapshots[ym].get(acc, 0) for acc in sorted_acc_names)
            for ym in visible_bal_months
        ],
        "accounts": [
            {
                "account_name": acc,
                "opening_balance_cents": opening_by_account.get(acc, 0),
                "balances_cents": [month_snapshots[ym].get(acc, 0) for ym in visible_bal_months],
            }
            for acc in sorted_acc_names
        ],
    }

    return {
        "kpis": {
            "income_cents": total_income_cents,
            "stock_income_cents": total_stock_income_cents,
            "expense_cents": total_expense_cents,
            "savings_cents": total_savings_cents,
            "total_saved_cents": total_saved_cents,
            "total_wealth_savings_cents": total_saved_cents,
            # Freier Überschuss nach Abzug von Konsumausgaben und Sparraten
            "balance_cents": total_income_cents - total_expense_cents,
            "uncategorized_count": uncategorized_count,
        },
        "pie_expenses": pie_expenses,
        "sankey": {
            "nodes": sankey_nodes,
            "links": sankey_links,
        },
        "monthly_trend": monthly_trend,
        "balance_history": balance_history,
    }


@app.get("/api/accounts")
def list_accounts(request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        reg_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, name, account_type, iban, parent_account, is_external_tracked,
                       notes, opening_balance_cents, created_at
                FROM accounts
                ORDER BY LOWER(name) ASC
                """
            ).fetchall()
        ]
        tx_names = [
            r[0].strip()
            for r in conn.execute(
                "SELECT DISTINCT account_name FROM transactions WHERE account_name IS NOT NULL AND TRIM(account_name) != ''"
            ).fetchall()
        ]

    seen_names = {r["name"].lower() for r in reg_rows}
    accounts: List[Dict[str, Any]] = [{**r, "registered": True} for r in reg_rows]
    for name in sorted(tx_names, key=str.lower):
        if name.lower() not in seen_names:
            seen_names.add(name.lower())
            accounts.append(
                {
                    "id": None,
                    "name": name,
                    "account_type": "checking",
                    "iban": None,
                    "parent_account": None,
                    "is_external_tracked": 0,
                    "notes": None,
                    "opening_balance_cents": None,
                    "created_at": None,
                    "registered": False,
                }
            )

    return {"accounts": accounts}


@app.post("/api/accounts")
def upsert_account(payload: AccountUpsert, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Kontoname darf nicht leer sein.")

    iban = normalize_iban_value(payload.iban)
    parent_account = (payload.parent_account or "").strip() or None
    notes = (payload.notes or "").strip() or None

    if parent_account and parent_account.lower() == name.lower():
        raise HTTPException(status_code=400, detail="Ein Konto kann nicht auf sich selbst verweisen.")

    with get_connection(db_path) as conn:
        existing = None
        if payload.id is not None:
            existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (payload.id,)).fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="Konto nicht gefunden")
        else:
            existing = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()

        if parent_account:
            all_parents = {
                r["name"].strip().lower(): (r["parent_account"] or "").strip() or None
                for r in conn.execute("SELECT name, parent_account FROM accounts").fetchall()
            }
            all_parents[name.lower()] = parent_account
            visited = {name.lower()}
            cur = parent_account.lower()
            while cur:
                if cur in visited:
                    raise HTTPException(
                        status_code=400,
                        detail="Zyklische Konto-Verknüpfung (Alias-Kette) ist nicht erlaubt.",
                    )
                visited.add(cur)
                nxt = all_parents.get(cur)
                cur = nxt.lower() if nxt else None

        exclude_id = existing["id"] if existing is not None else -1
        dup_name = conn.execute(
            "SELECT id FROM accounts WHERE name = ? AND id != ?",
            (name, exclude_id),
        ).fetchone()
        if dup_name is not None:
            raise HTTPException(
                status_code=400,
                detail=f"Ein Konto mit dem Namen '{name}' existiert bereits.",
            )

        if iban:
            dup = conn.execute(
                "SELECT id, name FROM accounts WHERE iban = ? AND id != ?",
                (iban, exclude_id),
            ).fetchone()
            if dup is not None:
                raise HTTPException(
                    status_code=400,
                    detail=f"IBAN {iban} ist bereits dem Konto '{dup['name']}' zugeordnet.",
                )

        source_name = (payload.source_name or "").strip() or None
        old_name: Optional[str] = None
        if existing is not None:
            if existing["name"] != name:
                old_name = existing["name"]
            elif payload.id is None and source_name and source_name != name:
                old_name = source_name
            conn.execute(
                """
                UPDATE accounts
                SET name = ?, account_type = ?, iban = ?, parent_account = ?, is_external_tracked = ?,
                    notes = ?, opening_balance_cents = ?
                WHERE id = ?
                """,
                (
                    name,
                    payload.account_type,
                    iban,
                    parent_account,
                    payload.is_external_tracked,
                    notes,
                    payload.opening_balance_cents,
                    existing["id"],
                ),
            )
            account_id = existing["id"]
        else:
            if source_name and source_name != name:
                old_name = source_name
            cursor = conn.execute(
                """
                INSERT INTO accounts (
                    name, account_type, iban, parent_account, is_external_tracked, notes, opening_balance_cents
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    payload.account_type,
                    iban,
                    parent_account,
                    payload.is_external_tracked,
                    notes,
                    payload.opening_balance_cents,
                ),
            )
            account_id = cursor.lastrowid

        if old_name and old_name != name:
            conn.execute(
                "UPDATE transactions SET account_name = ? WHERE account_name = ?",
                (name, old_name),
            )
            conn.execute(
                "UPDATE accounts SET parent_account = ? WHERE LOWER(parent_account) = LOWER(?)",
                (name, old_name),
            )

        conn.commit()
        saved = dict(conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone())
        saved["registered"] = True

    return {"account": saved}


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, request: Request) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    init_db(db_path)

    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Konto nicht gefunden")

    return {"deleted": True, "id": account_id}


@app.get("/api/accounts/flow")
def get_account_flow(
    request: Request,
    date_from: Optional[str] = Query(default=None, alias="from"),
    date_to: Optional[str] = Query(default=None, alias="to"),
) -> Dict[str, Any]:
    db_path = _get_db_path(request)
    return compute_account_flow(db_path=db_path, date_from=date_from, date_to=date_to)
