"""dashboard exports.py.

Split from `dashboard.py`; shares router(s) from
`dashboard_common`.
"""
import csv
import io
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, get_search_token
from ..database.main_db import bills_collection, deliveries_collection, gatepasses_collection
from ..tenancy import scoped_query
from fastapi import Depends
from fastapi.responses import StreamingResponse
from typing import Optional
from .dashboard_common import SENSITIVE_FIELDS_BILL, SENSITIVE_FIELDS_DEL, _decrypt_gp, _style_sheet, _tid, router


@router.get("/export/gatepasses")
async def export_gatepasses_csv(
    client_name: Optional[str] = None,
    status: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export gate passes as CSV for download."""
    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)
    if status:
        query["status"] = status

    cursor = gatepasses_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        dec = _decrypt_gp(doc)
        for item in dec.get("items", []):
            rows.append({
                "gate_pass_number": dec.get("gate_pass_number", ""),
                "client_name": dec.get("client_name", ""),
                "receiving_date": str(dec.get("receiving_date", ""))[:10],
                "status": dec.get("status", ""),
                "item_name": item.get("item_name", ""),
                "specification": item.get("specification", ""),
                "category": item.get("category", ""),
                "client_qty": item.get("client_qty", 0),
                "received_qty": item.get("received_qty", 0),
                "difference": item.get("difference", 0),
            })

    if not rows:
        rows.append({"gate_pass_number": "No data", "client_name": "", "receiving_date": "",
                       "status": "", "item_name": "", "specification": "", "category": "",
                       "client_qty": 0, "received_qty": 0, "difference": 0})

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=gate-passes.csv"},
    )


@router.get("/export/bills")
async def export_bills_csv(
    client_name: Optional[str] = None,
    status: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export bills as CSV for download."""
    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)
    if status:
        query["payment_status"] = status

    cursor = bills_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        try:
            dec = decrypt_dict(doc, SENSITIVE_FIELDS_BILL)
        except Exception:
            continue
        dec["id"] = str(dec["_id"])
        del dec["_id"]
        for item in dec.get("items", []):
            rows.append({
                "bill_number": dec.get("bill_number", ""),
                "client_name": dec.get("client_name", ""),
                "bill_date": str(dec.get("bill_date", ""))[:10],
                "status": dec.get("payment_status", ""),
                "item_name": item.get("item_name", ""),
                "quantity": item.get("quantity", 0),
                "unit_price": item.get("unit_price", 0),
                "total": item.get("total", 0),
                "grand_total": dec.get("grand_total", 0),
                "amount_paid": dec.get("amount_paid", 0),
                "balance": dec.get("balance", 0),
            })

    if not rows:
        rows.append({"bill_number": "No data", "client_name": "", "bill_date": "",
                       "status": "", "item_name": "", "quantity": 0, "unit_price": 0,
                       "total": 0, "grand_total": 0, "amount_paid": 0, "balance": 0})

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=bills.csv"},
    )


@router.get("/export/deliveries")
async def export_deliveries_csv(
    client_name: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export deliveries as CSV for download."""
    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)

    cursor = deliveries_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        try:
            dec = decrypt_dict(doc, SENSITIVE_FIELDS_DEL)
        except Exception:
            continue
        dec["id"] = str(dec["_id"])
        del dec["_id"]
        for item in dec.get("items", []):
            rows.append({
                "client_name": dec.get("client_name", ""),
                "delivery_date": str(dec.get("delivery_date", ""))[:10],
                "delivered_by": dec.get("delivered_by", ""),
                "received_by": dec.get("received_by", ""),
                "status": dec.get("status", ""),
                "item_name": item.get("item_name", ""),
                "specification": item.get("specification", ""),
                "quantity": item.get("quantity", 0),
            })

    if not rows:
        rows.append({"client_name": "No data", "delivery_date": "", "delivered_by": "",
                       "received_by": "", "status": "", "item_name": "", "specification": "",
                       "quantity": 0})

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=deliveries.csv"},
    )


@router.get("/export/gatepasses/xlsx")
async def export_gatepasses_xlsx(
    client_name: Optional[str] = None,
    status: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export gate passes as Excel."""
    from openpyxl import Workbook

    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)
    if status:
        query["status"] = status

    cursor = gatepasses_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        dec = _decrypt_gp(doc)
        for item in dec.get("items", []):
            rows.append([
                dec.get("gate_pass_number", ""),
                dec.get("client_name", ""),
                str(dec.get("receiving_date", ""))[:10],
                dec.get("status", ""),
                item.get("item_name", ""),
                item.get("specification", ""),
                item.get("category", ""),
                item.get("client_qty", 0),
                item.get("received_qty", 0),
                item.get("difference", 0),
            ])

    wb = Workbook()
    ws = wb.active
    ws.title = "Gate Passes"
    headers = ["Gate Pass #", "Client", "Date", "Status", "Item", "Specification", "Category", "Client Qty", "Received", "Difference"]
    if rows:
        _style_sheet(ws, headers, rows)
    else:
        ws.cell(row=1, column=1, value="No data")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=gate-passes.xlsx"},
    )


@router.get("/export/bills/xlsx")
async def export_bills_xlsx(
    client_name: Optional[str] = None,
    status: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export bills as Excel."""
    from openpyxl import Workbook

    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)
    if status:
        query["payment_status"] = status

    cursor = bills_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        try:
            dec = decrypt_dict(doc, SENSITIVE_FIELDS_BILL)
        except Exception:
            continue
        for item in dec.get("items", []):
            rows.append([
                dec.get("bill_number", ""),
                dec.get("client_name", ""),
                str(dec.get("bill_date", ""))[:10],
                dec.get("payment_status", ""),
                item.get("item_name", ""),
                item.get("quantity", 0),
                item.get("unit_price", 0),
                item.get("total", 0),
                dec.get("grand_total", 0),
                dec.get("amount_paid", 0),
                dec.get("balance", 0),
            ])

    wb = Workbook()
    ws = wb.active
    ws.title = "Bills"
    headers = ["Bill #", "Client", "Date", "Status", "Item", "Qty", "Unit Price", "Item Total", "Grand Total", "Paid", "Balance"]
    if rows:
        _style_sheet(ws, headers, rows)
    else:
        ws.cell(row=1, column=1, value="No data")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=bills.xlsx"},
    )


@router.get("/export/deliveries/xlsx")
async def export_deliveries_xlsx(
    client_name: Optional[str] = None,
    current_user: dict = Depends(require_capability("report:read")),
):
    """Export deliveries as Excel."""
    from openpyxl import Workbook

    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)

    cursor = deliveries_collection.find(scoped_query(query, _tid(current_user))).sort("created_at", -1)
    rows = []
    async for doc in cursor:
        try:
            dec = decrypt_dict(doc, SENSITIVE_FIELDS_DEL)
        except Exception:
            continue
        for item in dec.get("items", []):
            rows.append([
                dec.get("client_name", ""),
                str(dec.get("delivery_date", ""))[:10],
                dec.get("delivered_by", ""),
                dec.get("received_by", ""),
                dec.get("status", ""),
                item.get("item_name", ""),
                item.get("specification", ""),
                item.get("quantity", 0),
            ])

    wb = Workbook()
    ws = wb.active
    ws.title = "Deliveries"
    headers = ["Client", "Date", "Delivered By", "Received By", "Status", "Item", "Specification", "Qty"]
    if rows:
        _style_sheet(ws, headers, rows)
    else:
        ws.cell(row=1, column=1, value="No data")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=deliveries.xlsx"},
    )

