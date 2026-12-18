"""Shop orders: a shop submits laundry, the laundry confirms receipt.

The object created is an ordinary gate pass in ``DRAFT`` — deliberately not a
new collection and not a new status. That gives shop orders the same journal,
sync, audit and verification chain as a gate pass raised at the counter, and it
means the laundry confirms receipt through the transition the workflow already
guards: ``DRAFT -> RECEIVED`` (see ``gatepasses.update_gate_pass_status``).

``received_qty`` starts at zero and is only filled when the laundry counts the
linen in. The shop's figure is ``client_qty``; the difference between the two
is the discrepancy the existing flows already know how to report.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from pydantic import BaseModel, Field

from ..auth_helper import get_current_client
from ..money import money
from ..crypto_helper import decrypt_dict
from ..database.main_db import gatepasses_collection, payments_collection, shop_bills_collection
from ..services import idempotency, quotation_links
from ..services.gate_pass_records import create_gate_pass_record
from ..models import GatePassCreate, GatePassItem
from ..tenancy import scoped_query
from .client_portal import (
    BILL_SENSITIVE,
    GP_SENSITIVE,
    _client_query,
    require_side,
    resolve_client_scope,
)
from .bills_common import QUOTATION_SENSITIVE_FIELDS

router = APIRouter(prefix="/client-portal", tags=["client-portal"])


def resolve_shop_scope(current_user: dict = Security(get_current_client)) -> Dict[str, str]:
    """Shop sessions only — a hotel must not raise a laundry order.

    Preserve the verified session metadata alongside the normalized scope;
    order creation needs the actor identity for its audit record.
    """
    scope = resolve_client_scope(current_user)
    require_side(scope, "SHOP")
    return {
        "auth_id": current_user.get("auth_id"),
        "user_id": current_user.get("user_id"),
        "user_name": current_user.get("user_name"),
        "role": current_user.get("role"),
        "client_scope": scope,
    }


class ShopOrderLine(BaseModel):
    item_name: str = Field(min_length=1, max_length=120)
    quantity: float = Field(gt=0)
    unit: Optional[str] = Field(default=None, max_length=24)
    specification: Optional[str] = Field(default=None, max_length=120)


class ShopOrderCreate(BaseModel):
    items: List[ShopOrderLine] = Field(min_length=1)
    quotation_id: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=500)
    requested_by: Optional[str] = Field(default=None, max_length=80)


def _number() -> str:
    """A request number the laundry can quote before it assigns its own."""
    return "REQ-%s-%s" % (
        datetime.now(timezone.utc).strftime("%y%m%d"),
        uuid4().hex[:5].upper(),
    )


def _order_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    # Tolerate an already-decrypted document: create_gate_pass_record returns a
    # serialized view, while list/detail endpoints hand over the stored row.
    try:
        clean = decrypt_dict(doc, GP_SENSITIVE)
    except Exception:
        clean = doc
    items = clean.get("items") or []
    pieces = 0.0
    for item in items:
        if isinstance(item, dict):
            pieces += float(item.get("client_qty") or 0)

    received = doc.get("receiving_date")
    return {
        "id": str(doc.get("_id")),
        "gate_pass_number": clean.get("gate_pass_number"),
        "status": clean.get("status"),
        "quotation_id": clean.get("quotation_id"),
        "receiving_date": received.isoformat() if hasattr(received, "isoformat") else received,
        "notes": clean.get("notes"),
        "pieces": round(pieces, 2),
        "line_count": len(items),
        "items": [
            {
                "item_name": item.get("item_name"),
                "quantity": item.get("client_qty"),
                "received_qty": item.get("received_qty"),
                "unit": item.get("unit"),
                "specification": item.get("specification"),
            }
            for item in items
            if isinstance(item, dict)
        ],
    }


@router.post("/shop/orders", status_code=201)
async def create_shop_order(
    payload: ShopOrderCreate,
    session: dict = Depends(resolve_shop_scope),
    request: Request = None,
):
    """Submit laundry to the laundry. Lands as a DRAFT gate pass awaiting the
    laundry's receipt confirmation."""
    scope = session["client_scope"]
    laundry_id = scope["laundry_id"]
    auth_id = session.get("auth_id") or "shop-client"

    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "shop_order", gatepasses_collection
    )
    if replay is not None:
        return _order_view(replay)

    quotation_id = None
    if payload.quotation_id:
        try:
            quotations = await quotation_links.shop_quotation_documents(
                scope.get("shop_id"),
                laundry_id,
                scope["client_name"],
            )
        except Exception:
            if owns_key:
                await idempotency.clear(request, auth_id, laundry_id, "shop_order")
            raise

        selected = next(
            (doc for doc in quotations if str(doc.get("_id")) == payload.quotation_id),
            None,
        )
        if (
            selected is None
            or str(selected.get("status") or "").strip().lower() == "cancelled"
        ):
            if owns_key:
                await idempotency.clear(request, auth_id, laundry_id, "shop_order")
            raise HTTPException(status_code=404, detail="Quotation not found")

        try:
            quotation = decrypt_dict(selected, QUOTATION_SENSITIVE_FIELDS)
        except Exception:
            if owns_key:
                await idempotency.clear(request, auth_id, laundry_id, "shop_order")
            raise
        allowed_items: dict[str, set[str]] = {}
        for item in quotation.get("line_items") or []:
            if not isinstance(item, dict):
                continue
            name = " ".join(str(item.get("item_name") or "").casefold().split())
            if not name:
                continue
            specifications = {
                " ".join(
                    str(specification.get("specification") or "").casefold().split()
                )
                for specification in (item.get("specifications") or [])
                if isinstance(specification, dict)
                and str(specification.get("specification") or "").strip()
            }
            allowed_items.setdefault(name, set()).update(specifications)

        for line in payload.items:
            name = " ".join(line.item_name.casefold().split())
            specification = " ".join((line.specification or "").casefold().split())
            permitted_specifications = allowed_items.get(name)
            if (
                permitted_specifications is None
                or (permitted_specifications and specification not in permitted_specifications)
                or (not permitted_specifications and specification)
            ):
                if owns_key:
                    await idempotency.clear(request, auth_id, laundry_id, "shop_order")
                raise HTTPException(
                    status_code=400,
                    detail="Order items must match the selected quotation.",
                )
        quotation_id = payload.quotation_id

    items = [
        GatePassItem(
            item_name=line.item_name.strip(),
            specification=(line.specification or None),
            unit=(line.unit or None),
            client_qty=float(line.quantity),
            # The shop is stating what it sent; the laundry counts what arrived.
            received_qty=0,
        )
        for line in payload.items
    ]

    order = GatePassCreate(
        gate_pass_number=_number(),
        client_name=scope["client_name"],
        shop_id=scope.get("shop_id"),
        receiving_date=datetime.now(timezone.utc),
        received_by=(payload.requested_by or session.get("user_name") or "Shop")[:80],
        items=items,
        notes=(payload.notes or None),
        status="DRAFT",
        quotation_id=quotation_id,
        origin={"kind": "shop_order"},
    )

    actor = {
        "auth_id": session.get("auth_id"),
        "user_name": session.get("user_name"),
        "role": session.get("role") or "SHOP_ADMIN",
        "laundry_id": laundry_id,
        "client_scope": scope,
    }

    try:
        created = await create_gate_pass_record(
            order,
            actor,
            status="DRAFT",
            origin={"kind": "shop_order"},
            laundry_id=laundry_id,
        )
    except ValueError as exc:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "shop_order")
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "shop_order")
        raise
    if owns_key:
        created_id = created.get("id") if isinstance(created, dict) else None
        if created_id:
            await idempotency.record_created(
                request, auth_id, "shop_order", str(created_id), laundry_id
            )

    # create_gate_pass_record returns a serialized (already decrypted) view.
    # The row it wrote is encrypted at rest, so re-read it and decrypt through
    # the same path every other portal endpoint uses. Falling back to the
    # serialized object keeps this working if the id is absent.
    raw = None
    created_id = created.get("id") if isinstance(created, dict) else None
    if created_id:
        try:
            raw = await gatepasses_collection.find_one({"_id": ObjectId(str(created_id))})
        except Exception:
            raw = None

    return _order_view(raw or created)


def _shop_quotation_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    clean = decrypt_dict(doc, QUOTATION_SENSITIVE_FIELDS)
    return {
        "id": str(doc.get("_id")),
        "quotation_title": clean.get("quotation_title"),
        "status": clean.get("status"),
        "line_items": [
            {
                "item_name": item.get("item_name"),
                "category": item.get("category"),
                "unit_price": float(item.get("unit_price") or item.get("price") or 0),
                "specifications": [
                    {
                        "specification": specification.get("specification"),
                        "unit_price": float(
                            specification.get("unit_price")
                            or specification.get("price")
                            or 0
                        ),
                    }
                    for specification in (item.get("specifications") or [])
                    if isinstance(specification, dict)
                ],
            }
            for item in (clean.get("line_items") or [])
            if isinstance(item, dict)
        ],
    }


@router.get("/shop/quotation-catalog")
async def get_shop_quotation_catalog(session: dict = Depends(resolve_shop_scope)):
    """The authenticated shop's quotation items, never the public storefront."""
    scope = session["client_scope"]
    documents = await quotation_links.shop_quotation_documents(
        scope.get("shop_id"),
        scope["laundry_id"],
        scope["client_name"],
    )
    return {
        "items": [
            _shop_quotation_view(doc)
            for doc in documents
            if str(doc.get("status") or "").strip().lower() != "cancelled"
        ]
    }


@router.get("/shop/orders")
async def list_shop_orders(
    session: dict = Depends(resolve_shop_scope),
    limit: int = Query(50, ge=1, le=200),
    skip: int = Query(0, ge=0),
):
    """This shop's orders at the currently selected laundry, newest first."""
    scope = session["client_scope"]
    query = await _client_query(scope)

    total = await gatepasses_collection.count_documents(query)
    cursor = (
        gatepasses_collection.find(query)
        .sort("receiving_date", -1)
        .skip(skip)
        .limit(limit)
    )
    docs = await cursor.to_list(length=limit)
    return {"total": total, "items": [_order_view(doc) for doc in docs]}


@router.get("/shop/orders/{order_id}")
async def get_shop_order(order_id: str, session: dict = Depends(resolve_shop_scope)):
    scope = session["client_scope"]
    try:
        oid = ObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Order not found")

    query = await _client_query(scope)
    query["_id"] = oid
    doc = await gatepasses_collection.find_one(query)
    if not doc:
        # 404 rather than 403: another shop's order must not be distinguishable
        # from one that does not exist.
        raise HTTPException(status_code=404, detail="Order not found")
    return _order_view(doc)


@router.get("/shop/bills/{bill_id}")
async def get_shop_bill(bill_id: str, session: dict = Depends(resolve_shop_scope)):
    """One bill in full, plus its payments — the shop's own bill only."""
    scope = session["client_scope"]
    try:
        oid = ObjectId(bill_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Bill not found")

    query = await _client_query(scope)
    query["_id"] = oid
    doc = await shop_bills_collection.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="Bill not found")

    clean = decrypt_dict(doc, BILL_SENSITIVE)
    created = clean.get("created_at")
    paid = float(clean.get("paid_amount") or 0)
    total = float(clean.get("grand_total") or 0)

    payment_docs = await payments_collection.find(
        scoped_query({"shop_bill_id": str(doc.get("_id"))}, scope["laundry_id"])
    ).to_list(length=200)

    return {
        "id": str(doc.get("_id")),
        "bill_number": clean.get("bill_number"),
        "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
        "grand_total": money(total),
        "paid_amount": money(paid),
        "balance": money(total - paid),
        "payment_status": clean.get("payment_status"),
        "status": clean.get("status"),
        "items": clean.get("items") or [],
        "notes": clean.get("notes"),
        "payments": [
            {
                "id": str(p.get("_id")),
                "amount": float(p.get("amount") or 0),
                "method": p.get("method"),
                "paid_at": (
                    p.get("paid_at").isoformat() if hasattr(p.get("paid_at"), "isoformat")
                    else p.get("paid_at")
                ),
            }
            for p in payment_docs
        ],
    }