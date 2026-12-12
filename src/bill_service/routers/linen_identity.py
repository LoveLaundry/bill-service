"""Public linen identity and QR endpoints.

Physical tags carry ``/api/i/{linen_id}`` links. The payload is deliberately
minimal — tag id, item type, owning hotel and lifecycle status — because the
link is scannable by anyone holding the tag. No client names, quantities or
prices are exposed here.
"""
from __future__ import annotations

import io
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..database.main_db import linens_collection

router = APIRouter(prefix="/api", tags=["linen-identity"])

IDENTITY_FIELDS = ("linen_id", "item_type", "category", "hotel_id", "status", "laundry_id")


def _public_base(request: Request) -> str:
    configured = os.getenv("PUBLIC_IDENTITY_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def _identity_url(request: Request, linen_id: str) -> str:
    return f"{_public_base(request)}/api/i/{linen_id}"


async def _find_linen(linen_id: str) -> dict:
    doc = await linens_collection.find_one({"linen_id": linen_id})
    if not doc:
        # Older tags may store the code under a different key.
        doc = await linens_collection.find_one({"code": linen_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Linen tag not found")
    return doc


@router.get("/i/{linen_id}")
async def linen_identity(linen_id: str) -> dict:
    doc = await _find_linen(linen_id.strip().upper())
    payload = {k: doc.get(k) for k in IDENTITY_FIELDS if doc.get(k) is not None}
    payload["linen_id"] = doc.get("linen_id") or linen_id.strip().upper()
    return payload


@router.get("/i/{linen_id}/qr.svg")
async def linen_identity_qr(linen_id: str, request: Request) -> Response:
    """SVG QR encoding the public identity URL for this tag."""
    import qrcode
    import qrcode.image.svg

    doc = await _find_linen(linen_id.strip().upper())
    target = _identity_url(request, doc.get("linen_id") or linen_id.strip().upper())

    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(target)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return Response(content=buf.getvalue(), media_type="image/svg+xml")
