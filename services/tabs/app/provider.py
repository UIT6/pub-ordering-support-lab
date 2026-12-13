"""Local simulated provider with durable operation-key deduplication.

Each new operation also queues a signed webhook (see webhooks.py).

No real card data or external credentials. Fault hooks are for the project demo.
"""

import os
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from .db import connect
from .webhooks import queue_webhook

router = APIRouter(prefix="/simulated-provider", tags=["simulated provider"])


class Operation(BaseModel):
    id: UUID
    amount: int = Field(ge=0, strict=True)
    reference: UUID | None = None
    simulate: Literal["success", "decline", "unavailable", "timeout_after_commit"] = (
        "success"
    )


@router.post("/{kind}")
def operate(kind: Literal["charges", "refunds"], body: Operation):
    with connect() as conn:
        # One durable effect per operation, including concurrent retries.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (str(body.id),)
        )
        existing = conn.execute(
            "SELECT * FROM provider_operations WHERE id=%s", (body.id,)
        ).fetchone()
        if existing:
            if (existing["amount"], existing["kind"], existing["reference"]) != (
                body.amount,
                kind,
                body.reference,
            ):
                raise HTTPException(409, "provider_key_conflict")
            return {"id": str(body.id), "status": existing["status"]}
        if body.simulate == "unavailable":
            raise HTTPException(503, "simulated_provider_unavailable")
        if kind == "refunds":
            charge = conn.execute(
                "SELECT * FROM provider_operations WHERE id=%s AND kind='charges' AND status='succeeded'",
                (body.reference,),
            ).fetchone()
            if charge is None:
                raise HTTPException(409, "charge_not_found")
            conn.execute(
                "SELECT id FROM provider_operations WHERE id=%s FOR UPDATE",
                (body.reference,),
            )
            refunded = conn.execute(
                "SELECT COALESCE(sum(amount),0) AS n FROM provider_operations WHERE reference=%s AND kind='refunds' AND status='succeeded'",
                (body.reference,),
            ).fetchone()["n"]
            if refunded + body.amount > charge["amount"]:
                raise HTTPException(409, "refund_exceeds_charge")
        status = "declined" if body.simulate == "decline" else "succeeded"
        conn.execute(
            """INSERT INTO provider_operations(id,kind,amount,reference,status)
            VALUES (%s,%s,%s,%s,%s)""",
            (body.id, kind, body.amount, body.reference, status),
        )
        # Same transaction: a committed operation always has a webhook to deliver.
        queue_webhook(conn, body.id, kind, body.amount, body.reference, status)
    # The operation committed before the connection times out. A replay returns it.
    if body.simulate == "timeout_after_commit":
        time.sleep(float(os.getenv("SIMULATED_PROVIDER_DELAY_S", "2")))
    return {"id": str(body.id), "status": status}
