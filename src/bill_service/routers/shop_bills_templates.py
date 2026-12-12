"""Shop-bill bill template endpoints.

Shop-bill bill template endpoints. Routes attach to the shared router
from ``shop_bill_common``; helpers live there too.
"""

from ..auth_helper import require_capability
from ..database.main_db import bill_templates_collection
from ..models import BillTemplateCreate
from ..repositories.main_repository import bump_version, enqueue_delete, enqueue_sync
from ..router_utils import log_audit
from ..tenancy import owned_filter, resolve_laundry_id, scoped_query
from datetime import datetime, timezone
from fastapi import Body, Depends, Query, status
from typing import Optional
from .shop_bill_common import _dec_template, _enc_template, _owned_template, _prepare_items, _search_pattern, router


@router.get("/templates/{template_id}/usage")
async def tpl_usage(template_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    _, raw = await _owned_template(template_id, current_user)
    doc = _dec_template(raw)
    return {"template_id": template_id, "name": doc.get("name"), "use_count": doc.get("use_count", 0)}


@router.post("/templates/{template_id}/duplicate", status_code=201)
async def dup_template(template_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    laundry_id, raw = await _owned_template(template_id, current_user)
    src = _dec_template(raw); now = datetime.now(timezone.utc)
    doc = {"laundry_id": laundry_id, "name": f"{src['name']} (Copy)", "client_name": src.get("client_name"), "items": [i.copy() for i in src.get("items", [])], "discounts": src.get("discounts", 0), "transport_fee": src.get("transport_fee", 0), "taxes": src.get("taxes", 0), "notes": src.get("notes"), "use_count": 0, "created_at": now, "updated_at": now}
    result = await bill_templates_collection.insert_one(_enc_template(doc)); doc["id"] = str(result.inserted_id)
    v = await bump_version("bill_template", result.inserted_id); await enqueue_sync("bill_template", result.inserted_id, v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_DUPLICATE", "bill_template", doc["id"], {"source_template_id": template_id})
    return _dec_template(doc)


@router.patch("/templates/{template_id}")
async def update_tpl(template_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    laundry_id, raw = await _owned_template(template_id, current_user)
    doc = _dec_template(raw); now = datetime.now(timezone.utc)
    merged = {k: v for k, v in doc.items() if k not in ("id", "_id")}
    for f in ("name", "client_name", "items", "discounts", "transport_fee", "taxes", "notes"):
        if f in body: merged[f] = body[f]
    merged["updated_at"] = now
    await bill_templates_collection.update_one({"_id": raw["_id"]}, {"$set": _enc_template(merged)})
    v = await bump_version("bill_template", raw["_id"]); await enqueue_sync("bill_template", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_UPDATE", "bill_template", template_id)
    return _dec_template(await bill_templates_collection.find_one({"_id": raw["_id"]}))


# ══════════════════════════════════════════════════════════════════════════════
# Templates, lifecycle, and derived reports
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/templates")
async def list_templates(
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query: dict = {}
    if search:
        query["name"] = {"$regex": _search_pattern(search), "$options": "i"}
    query = scoped_query(query, resolve_laundry_id(current_user))
    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await bill_templates_collection.count_documents(query)
    items = []
    async for doc in bill_templates_collection.find(query).sort("created_at", -1).skip(skip).limit(limit):
        items.append(_dec_template(doc))
    return {"items": items, "total": total}


@router.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    _, raw = await _owned_template(template_id, current_user)
    return _dec_template(raw)


@router.post("/templates", status_code=status.HTTP_201_CREATED)
async def create_template(
    payload: BillTemplateCreate,
    current_user: dict = Depends(require_capability("bill:write")),
):
    now = datetime.now(timezone.utc)
    items = [i.model_dump() for i in payload.items]
    _prepare_items(items)
    doc = {
        "laundry_id": resolve_laundry_id(current_user),
        "name": payload.name,
        "client_name": payload.client_name,
        "items": items,
        "discounts": payload.discounts or 0,
        "transport_fee": payload.transport_fee or 0,
        "taxes": payload.taxes or 0,
        "notes": payload.notes,
        "use_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    result = await bill_templates_collection.insert_one(_enc_template(doc))
    doc["id"] = str(result.inserted_id)
    new_version = await bump_version("bill_template", result.inserted_id)
    await enqueue_sync("bill_template", result.inserted_id, new_version)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_CREATE", "bill_template", doc["id"])
    return _dec_template(doc)


@router.delete("/templates/{template_id}")
async def delete_template(
    template_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    _, raw = await _owned_template(template_id, current_user)
    v = await bump_version("bill_template", raw["_id"])
    await bill_templates_collection.delete_one(owned_filter(raw["_id"], raw.get("laundry_id") or resolve_laundry_id(current_user)))
    await enqueue_delete("bill_template", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_DELETE", "bill_template", str(raw["_id"]))
    return {"message": "Template deleted"}

