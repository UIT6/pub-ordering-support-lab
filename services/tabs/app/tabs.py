"""Bill API, idempotent settlement and bounded refunds. Amounts are euro cents."""

import os
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from .db import connect
from .ledger import lock_table, open_tab, read_tab
from .payments import advance_payment, advance_refund

router = APIRouter(tags=["tabs"])
TABLE_COUNT = int(os.getenv("TABLE_COUNT", "40"))


class CreateTab(BaseModel):
    table_id: str

    @field_validator("table_id")
    @classmethod
    def validate_table_id(cls, value):
        if (
            not value.isascii()
            or not value.isdecimal()
            or not 1 <= int(value) <= TABLE_COUNT
        ):
            raise ValueError(
                f"table_id must be a decimal integer between 1 and {TABLE_COUNT}"
            )
        return str(int(value))


class Tab(BaseModel):
    id: UUID
    table_id: str
    status: str
    created_at: datetime
    closed_at: datetime | None
    currency: str
    total: int
    orders: list[dict]
    payments: list[dict]
    refunds: list[dict]


class ActiveTabSummary(BaseModel):
    id: UUID
    table_id: str
    status: Literal["open", "settling"]
    total: int


class ActiveTabsResponse(BaseModel):
    tabs: list[ActiveTabSummary]


class SettlementBody(BaseModel):
    simulate: Literal["success", "decline", "unavailable", "timeout_after_commit"] = (
        "success"
    )


class RefundBody(SettlementBody):
    amount: int = Field(gt=0, strict=True)
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value):
        if not value.strip():
            raise ValueError("reason must not be blank")
        return value.strip()


def public_payment(row):
    return {
        key: row[key]
        for key in (
            "id",
            "tab_id",
            "status",
            "amount",
            "last_error",
            "created_at",
            "updated_at",
        )
    } | {"currency": "EUR"}


@router.get("/tabs", response_model=ActiveTabsResponse)
def list_active_tabs():
    """One current bill per table, with its non-cancelled order total."""
    with connect() as conn:
        tabs = conn.execute(
            """
            SELECT t.id, t.table_id, t.status, COALESCE(SUM(o.amount), 0) AS total
            FROM tabs AS t
            LEFT JOIN tab_orders AS o ON o.tab_id = t.id AND NOT o.cancelled
            WHERE t.status IN ('open', 'settling')
            GROUP BY t.id
            ORDER BY length(t.table_id), t.table_id
            """
        ).fetchall()
    return {"tabs": tabs}


@router.post("/tabs", response_model=Tab, status_code=201)
def create_tab(body: CreateTab, response: Response):
    with connect() as conn:
        lock_table(conn, body.table_id)
        existing = conn.execute(
            "SELECT id FROM tabs WHERE table_id=%s AND status IN ('open','settling')",
            (body.table_id,),
        ).fetchone()
        tab = open_tab(conn, body.table_id)
        if tab["status"] == "settling":
            raise HTTPException(409, "tab_settling")
        result = read_tab(conn, tab["id"])
    if existing:
        response.status_code = 200
    response.headers["Location"] = f"/tabs/{tab['id']}"
    return result


@router.get("/tabs/{tab_id}", response_model=Tab)
def get_tab(tab_id: UUID):
    with connect() as conn:
        tab = read_tab(conn, tab_id)
    if tab is None:
        raise HTTPException(404, "tab_not_found")
    return tab


@router.get("/tables/{table_id}/tab", response_model=Tab)
def get_current_tab(table_id: str):
    try:
        table = CreateTab(table_id=table_id).table_id
    except ValueError as error:
        raise HTTPException(422, "invalid_table_id") from error
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM tabs WHERE table_id=%s AND status IN ('open','settling')",
            (table,),
        ).fetchone()
        tab = read_tab(conn, row["id"]) if row else None
    if tab is None:
        raise HTTPException(404, "tab_not_found")
    return tab


@router.post("/tabs/{tab_id}/settlements")
def settle(
    tab_id: UUID,
    response: Response,
    body: SettlementBody = SettlementBody(),
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
):
    with connect() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (str(idempotency_key),),
        )
        existing = conn.execute(
            "SELECT * FROM payments WHERE idempotency_key=%s", (idempotency_key,)
        ).fetchone()
        if existing:
            if existing["tab_id"] != tab_id or existing["simulate"] != body.simulate:
                raise HTTPException(409, "idempotency_key_conflict")
            payment_id = existing["id"]
        else:
            tab = conn.execute("SELECT * FROM tabs WHERE id=%s", (tab_id,)).fetchone()
            if not tab:
                raise HTTPException(404, "tab_not_found")
            lock_table(conn, tab["table_id"])
            tab = conn.execute(
                "SELECT * FROM tabs WHERE id=%s FOR UPDATE", (tab_id,)
            ).fetchone()
            if tab["status"] != "open":
                raise HTTPException(409, "tab_not_open")
            payment_id = uuid4()
            conn.execute(
                """INSERT INTO payments(id,tab_id,idempotency_key,status,simulate)
                VALUES (%s,%s,%s,'preparing',%s)""",
                (payment_id, tab_id, idempotency_key, body.simulate),
            )
            conn.execute("UPDATE tabs SET status='settling' WHERE id=%s", (tab_id,))
    advance_payment(payment_id)
    with connect() as conn:
        payment = conn.execute(
            "SELECT * FROM payments WHERE id=%s", (payment_id,)
        ).fetchone()
    response.headers["Location"] = f"/payments/{payment_id}"
    response.status_code = (
        202
        if payment["status"] not in ("succeeded", "failed")
        else (402 if payment["status"] == "failed" else 200)
    )
    if payment["status"] == "failed" and payment["last_error"]:
        response.status_code = 409
    return public_payment(payment)


@router.get("/payments/{payment_id}")
def get_payment(payment_id: UUID):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM payments WHERE id=%s", (payment_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "payment_not_found")
    return public_payment(row)


@router.post("/payments/{payment_id}/refunds")
def refund(
    payment_id: UUID,
    body: RefundBody,
    response: Response,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
):
    with connect() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (str(idempotency_key),),
        )
        existing = conn.execute(
            "SELECT * FROM refunds WHERE idempotency_key=%s", (idempotency_key,)
        ).fetchone()
        if existing:
            if (
                existing["payment_id"],
                existing["amount"],
                existing["reason"],
                existing["simulate"],
            ) != (payment_id, body.amount, body.reason, body.simulate):
                raise HTTPException(409, "idempotency_key_conflict")
            refund_id = existing["id"]
        else:
            payment = conn.execute(
                "SELECT * FROM payments WHERE id=%s FOR UPDATE", (payment_id,)
            ).fetchone()
            if payment is None:
                raise HTTPException(404, "payment_not_found")
            if payment["status"] != "succeeded":
                raise HTTPException(409, "payment_not_settled")
            reserved = conn.execute(
                "SELECT COALESCE(sum(amount),0) AS n FROM refunds WHERE payment_id=%s AND status IN ('pending','succeeded')",
                (payment_id,),
            ).fetchone()["n"]
            if reserved + body.amount > payment["amount"]:
                raise HTTPException(409, "refund_exceeds_payment")
            refund_id = uuid4()
            conn.execute(
                """INSERT INTO refunds(id,payment_id,idempotency_key,amount,reason,status,simulate)
                VALUES (%s,%s,%s,%s,%s,'pending',%s)""",
                (
                    refund_id,
                    payment_id,
                    idempotency_key,
                    body.amount,
                    body.reason,
                    body.simulate,
                ),
            )
    advance_refund(refund_id)
    with connect() as conn:
        result = conn.execute(
            "SELECT * FROM refunds WHERE id=%s", (refund_id,)
        ).fetchone()
    response.status_code = (
        202
        if result["status"] == "pending"
        else (402 if result["status"] == "failed" else 200)
    )
    response.headers["Location"] = f"/refunds/{refund_id}"
    return result


@router.get("/refunds/{refund_id}")
def get_refund(refund_id: UUID):
    with connect() as conn:
        row = conn.execute("SELECT * FROM refunds WHERE id=%s", (refund_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "refund_not_found")
    return row
