from pydantic import AliasChoices
from datetime import datetime, timezone
from typing import Annotated, Dict, List, Optional
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

PyObjectId = Annotated[str, BeforeValidator(str)]


class Verification(BaseModel):
    """Replication-fidelity state for a record, attached by the sync service.

    Mirrors the payload returned by
    `services.verification_service.get_verification`.
    """

    status: str = "PENDING"
    verified: bool = False
    last_verified_at: Optional[datetime] = None
    main_version: Optional[int] = None
    secondary_version: Optional[int] = None
    error: Optional[str] = None


# --- Gate Pass / Receiving ---
class GatePassItem(BaseModel):
    item_name: str
    category: Optional[str] = None
    specification: Optional[str] = None
    client_qty: float = Field(ge=0)
    received_qty: float = Field(ge=0)
    difference: float = 0
    unit: Optional[str] = None
    piece_count: int = Field(default=0, ge=0)
    mismatch_reason: Optional[str] = None  # MISSING, EXTRA, COUNTING_ERROR, DAMAGED, OTHER
    mismatch_notes: Optional[str] = None
    rewashed: bool = Field(default=False, description="Tagged as a free re-wash; never billed")


class GatePassCreate(BaseModel):
    gate_pass_number: str
    manual_gate_pass_number: Optional[str] = None
    manual_bill_number: Optional[str] = None
    alrs_number: Optional[str] = None
    client_name: str
    receiving_date: datetime
    received_by: str
    items: List[GatePassItem] = Field(min_length=1)
    notes: Optional[str] = None
    quotation_id: Optional[str] = None
    # Additive link identity. When absent it is resolved from the quotation's
    # side-car link at creation time; the original client_name is left intact.
    hotel_id: Optional[str] = None
    shop_id: Optional[str] = None
    status: str = "RECEIVED"  # RECEIVED or DRAFT (monthly-generated passes start in DRAFT)
    origin: Optional[dict] = None  # {"kind": "monthly", "year": int, "month": int, "day": int, "quotation_id": str}


class GatePassAdjustment(BaseModel):
    """Legacy quick-adjust body (POST /gatepasses/{id}/adjust).

    Quantities are never mutated inline anymore — the endpoint stages a
    controlled adjustment request. ``specification`` is optional so a request
    always targets the correct variant of an item on the gate pass.
    """

    item_name: str
    specification: Optional[str] = None
    corrected_qty: float = Field(ge=0)
    reason: str = Field(min_length=1, description="Reason is mandatory")


class GatePassDateUpdate(BaseModel):
    receiving_date: datetime
    reason: Optional[str] = None


class GatePassUpdate(BaseModel):
    """Full edit of a gate pass that is not yet fully delivered."""

    client_name: Optional[str] = None
    received_by: Optional[str] = None
    notes: Optional[str] = None
    items: Optional[List[GatePassItem]] = Field(default=None, min_length=1)


class GatePassMarkDelivered(BaseModel):
    """DEPRECATED — legacy note-based closure endpoint.

    Kept only so old clients get a clear 400 directing them to the
    quantity-based catch-up delivery flow. A note can never close a gate
    pass anymore (see ``GatePassCatchUpDelivery``).
    """

    note: str = Field(min_length=1, description="Required note explaining the delivery")
    delivered_date: Optional[datetime] = None


class CatchUpDeliveryItem(BaseModel):
    item_name: str
    specification: Optional[str] = None
    quantity: float = Field(gt=0)


class GatePassCatchUpDelivery(BaseModel):
    """Quantity-based catch-up delivery.

    Replaces the old note-only mark-delivered. Creates a REAL delivery
    record with explicit item quantities plus the explanatory note.
    """

    note: str = Field(min_length=1, description="Required note explaining the catch-up")
    delivered_date: Optional[datetime] = None
    items: List[CatchUpDeliveryItem] = Field(min_length=1)


class AdjustmentItem(BaseModel):
    item_name: str
    specification: Optional[str] = None


class GatePassAdjustmentRequest(BaseModel):
    """Controlled adjustment request. Approved adjustments modify balances;
    the original recorded events are preserved in the journal."""

    gate_pass_id: str
    item_name: str
    specification: Optional[str] = None
    corrected_qty: float = Field(ge=0)
    reason: str = Field(min_length=1, description="Reason is mandatory")


class GatePassModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )

    verification: Optional[Verification] = None
    gate_pass_number: str
    manual_gate_pass_number: Optional[str] = None
    manual_bill_number: Optional[str] = None
    alrs_number: Optional[str] = None
    client_name: str
    receiving_date: datetime
    received_by: str
    items: List[GatePassItem]
    status: str  # RECEIVED, PROCESSING, READY_FOR_DELIVERY, PARTIALLY_DELIVERED, DELIVERED, CANCELLED
    notes: Optional[str] = None
    quotation_id: Optional[str] = None
    hotel_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    adjustments: Optional[List[dict]] = []
    marked_delivered: Optional[dict] = None

# --- Delivery ---
class DeliveryItem(BaseModel):
    item_name: str
    specification: Optional[str] = None
    # The gate pass THIS line was drawn from. A delivery may draw from several
    # gate passes, so traceability has to live on the line, not the document.
    # Optional for backwards compatibility: legacy lines without it fall back to
    # the delivery's `gate_pass_id`.
    gate_pass_id: Optional[str] = None
    quantity: float = Field(gt=0)
    # Quantity the client's own representative counted on taking delivery.
    # None means the client did not count (the common case). When present it is
    # reconciled against `quantity` into `discrepancy`, and a non-zero
    # discrepancy is a quantity balance owed to the client -- deliberately kept
    # out of the money ledger, so a disputed count never silently changes an
    # invoice.
    client_counted_qty: Optional[float] = Field(default=None, ge=0)
    # recorded - counted (>0 short-delivered, <0 over-delivered). Server-owned.
    discrepancy: float = 0
    mismatch_reason: Optional[str] = None  # MISSING, EXTRA, COUNTING_ERROR, DAMAGED, OTHER
    mismatch_notes: Optional[str] = None


class DeliveryCreate(BaseModel):
    """Record items delivered back to one hotel.

    ``gate_pass_id`` stays supported for the common single-pass case. When a
    delivery draws from several passes, put ``gate_pass_id`` on each item and
    omit the document-level one — the server then derives the full source list
    and validates every line against the pass it came from.
    """

    gate_pass_id: Optional[str] = None
    client_name: str
    delivery_date: datetime
    delivered_by: str
    received_by: str  # Customer representative signature name
    items: List[DeliveryItem] = Field(min_length=1)
    notes: Optional[str] = None
    status: str = "DELIVERED"  # DELIVERED or DRAFT (monthly-generated deliveries start in DRAFT)
    origin: Optional[dict] = None  # {"kind": "monthly", "year": int, "month": int, "day": int, "quotation_id": str}


class DeliveryDateUpdate(BaseModel):
    """Special-case correction of a recorded delivery's dispatch date."""

    delivery_date: datetime
    reason: Optional[str] = None


class DeliveryItemCorrection(BaseModel):
    """One line's corrected quantity. ``item_name`` + ``specification`` + the
    line's ``gate_pass_id`` identify exactly which line is being corrected."""

    item_name: str
    specification: Optional[str] = None
    gate_pass_id: Optional[str] = None
    quantity: float = Field(ge=0, description="Corrected delivered quantity. 0 removes the line.")


class DeliveryCorrection(BaseModel):
    """A safe, audited correction of an already-recorded delivery.

    The original quantities are never destroyed: they are copied into the
    delivery's ``corrections`` history and into the immutable event journal
    before the new values are applied.
    """

    items: List[DeliveryItemCorrection] = Field(min_length=1)
    reason: str = Field(min_length=1, description="Reason is mandatory for every correction")
    notes: Optional[str] = None


class DeliveryCancel(BaseModel):
    """Void a mis-recorded delivery.

    A cancellation releases real quantities back to the hotels' balances, so it
    carries the same mandatory reason a correction does — a blank "why" here
    would be the one hole in an otherwise complete audit trail.
    """

    reason: str = Field(min_length=1, description="Reason is mandatory for every cancellation")
    notes: Optional[str] = None


class DeliveryCorrectionRecord(BaseModel):
    """One applied correction, as stored on the delivery document."""

    corrected_at: datetime
    corrected_by: str
    corrected_by_id: Optional[str] = None
    reason: str
    changes: List[dict] = Field(default_factory=list)


class DeliveryModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )

    verification: Optional[Verification] = None
    # Primary / legacy single source. Always set for backwards compatibility;
    # use `source_gate_pass_ids` to know every pass a delivery draws from.
    gate_pass_id: str
    source_gate_pass_ids: List[str] = Field(default_factory=list)
    client_name: str
    delivery_date: datetime
    delivered_by: str
    received_by: str
    items: List[DeliveryItem]
    status: str  # DELIVERED, DRAFT, CANCELLED
    notes: Optional[str] = None
    corrections: List[DeliveryCorrectionRecord] = Field(default_factory=list)
    origin: Optional[dict] = None  # provenance of a monthly-generated record
    created_at: datetime
    updated_at: Optional[datetime] = None


# --- Dispatch (pickup / delivery scheduling) ---
class DispatchCreate(BaseModel):
    job_type: str = "delivery"  # "pickup" | "delivery"
    order_id: Optional[str] = None  # linked quotation/order id
    client_name: str
    address: Optional[str] = None
    contact_name: Optional[str] = None
    contact_phone: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    assigned_to: Optional[str] = None  # driver / field staff
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    notes: Optional[str] = None


class DispatchUpdate(BaseModel):
    status: Optional[str] = None  # SCHEDULED|ASSIGNED|EN_ROUTE|COMPLETED|CANCELLED
    assigned_to: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    notes: Optional[str] = None


class DispatchOptimize(BaseModel):
    assigned_to: str
    date: Optional[str] = None  # "YYYY-MM-DD"; optimize that day's jobs


class DispatchModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )

    verification: Optional[Verification] = None
    job_type: str
    order_id: Optional[str] = None
    client_name: str
    address: Optional[str] = None
    contact_name: Optional[str] = None
    contact_phone: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    status: str  # SCHEDULED|ASSIGNED|EN_ROUTE|COMPLETED|CANCELLED
    assigned_to: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime


# --- Billing ---
class BillItemIn(BaseModel):
    item_name: str
    category: Optional[str] = None
    unit_price: float = Field(ge=0)
    quantity: float = Field(gt=0)
    piece_count: int = Field(default=0, ge=0)
    unit: Optional[str] = None


class BillItemOut(BaseModel):
    item_name: str
    category: Optional[str] = None
    unit_price: float
    quantity: float
    line_total: float
    piece_count: int = 0
    unit: Optional[str] = None


class BillCreate(BaseModel):
    quotation_id: Optional[str] = None
    hotel_id: Optional[str] = None
    client_name: str
    quotation_title: Optional[str] = None
    items: Optional[List[BillItemIn]] = None
    delivery_ids: Optional[List[str]] = None
    gate_pass_id: Optional[str] = None
    instant: bool = False
    notes: Optional[str] = None
    discounts: Optional[float] = Field(default=0.0, ge=0)
    transport_fee: Optional[float] = Field(default=0.0, ge=0)
    taxes: Optional[float] = Field(default=0.0, ge=0)
    additional_charges: Optional[float] = Field(default=0.0, ge=0)

    @model_validator(mode="after")
    def _discount_within_subtotal(self):
        if self.discounts and self.items:
            subtotal = sum(i.unit_price * i.quantity for i in self.items)
            if self.discounts > subtotal + 1e-9:
                raise ValueError("discounts cannot exceed the bill subtotal")
        return self


class BillModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )

    verification: Optional[Verification] = None
    quotation_id: str
    hotel_id: Optional[str] = None
    client_name: str
    manual_bill_number: Optional[str] = None
    manual_gate_pass_number: Optional[str] = None
    alrs_number: Optional[str] = None
    quotation_title: Optional[str] = None
    items: List[BillItemOut]
    total_quantity: float
    total_amount: float  # Base amount before adjustments
    discounts: float = 0.0
    transport_fee: float = 0.0
    taxes: float = 0.0
    additional_charges: float = 0.0
    grand_total: float
    payment_status: str  # DRAFT, PENDING, ISSUED, PARTIALLY_PAID, PAID, CANCELLED
    paid_amount: float = 0.0
    outstanding_amount: float
    delivery_ids: Optional[List[str]] = []
    receiving_date: Optional[datetime] = None
    notes: Optional[str] = None
    # Set when this bill has been grouped into an invoice.
    invoice_id: Optional[str] = None
    invoice_no: Optional[str] = None
    invoice_payment_status: Optional[str] = None
    invoiced_at: Optional[datetime] = None
    has_open_dispute: Optional[bool] = None
    created_at: datetime
    updated_at: datetime


class BillListResponse(BaseModel):
    items: List[BillModel]
    total: int


# --- Invoices ---
class InvoiceCreate(BaseModel):
    """Group bills into one invoice.

    Totals always come from the referenced bills; the client never sends money.
    """

    invoice_no: Optional[str] = Field(default=None, max_length=60)
    bill_ids: List[str] = Field(min_length=1)
    date_from: Optional[str] = Field(default=None, max_length=10)
    date_to: Optional[str] = Field(default=None, max_length=10)
    notes: Optional[str] = Field(default=None, max_length=2000)


class InvoicePaymentCreate(BaseModel):
    """A payment applied to an invoice and allocated across its bills."""

    amount: float = Field(gt=0)
    payment_method: str = "CASH"
    payment_date: datetime
    reference: Optional[str] = None
    notes: Optional[str] = None


class InvoiceModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    client_name: str
    hotel_id: Optional[str] = None
    invoice_no: str
    bill_ids: List[str]
    bill_count: int = 0
    total_amount: float
    total_paid: float
    total_outstanding: float
    status: str = "ISSUED"
    # Derived from the bills: ISSUED, PARTIALLY_PAID, PAID (or CANCELLED).
    payment_status: str = "ISSUED"
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class InvoiceListResponse(BaseModel):
    items: List[InvoiceModel]
    total: int


# --- Payments ---
class PaymentCreate(BaseModel):
    amount: float = Field(gt=0)
    payment_method: str  # CASH, CARD, BANK_TRANSFER, CHEQUE
    payment_date: datetime
    reference: Optional[str] = None
    notes: Optional[str] = None


# --- Loyalty ---
def loyalty_tier(points: int) -> str:
    if points >= 2000:
        return "PLATINUM"
    if points >= 500:
        return "GOLD"
    if points >= 100:
        return "SILVER"
    return "BRONZE"


class LoyaltyAdjust(BaseModel):
    client_name: str
    delta_points: int
    reason: Optional[str] = None


class LoyaltyAccount(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    client_name: str
    points: int
    tier: str
    visits: int
    created_at: datetime
    updated_at: datetime


class PaymentModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )

    verification: Optional[Verification] = None
    bill_id: str
    client_name: str
    amount: float
    payment_method: str
    payment_date: datetime
    reference: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime


# --- Linen Tracking ---
LINEN_STATUSES = [
    "IN_STOCK", "AT_CLIENT", "COLLECTED", "AT_LAUNDRY",
    "WASHING", "DRYING", "PRESSING", "READY",
    "DELIVERED", "MISSING", "DAMAGED", "RETIRED",
]

LINEN_CATEGORIES = [
    "BEDSHEET", "PILLOWCASE", "TOWEL", "DUVET_COVER",
    "BATH_MAT", "UNIFORM", "TABLECLOTH", "NAPKIN",
    "ROBE", "SLIPPER", "OTHER",
]


class LinenCreate(BaseModel):
    category: str
    item_type: str
    description: Optional[str] = None
    size: Optional[str] = None
    color: Optional[str] = None
    client_name: str
    department: Optional[str] = None
    notes: Optional[str] = None
    # Every created linen needs the owning registry record for its tag ID.
    hotel_id: str = Field(..., min_length=1)
    hotel_code: str = Field(..., min_length=1)
    start_number: int = Field(default=1, ge=1, le=259974)


class LinenBulkCreate(BaseModel):
    category: str
    item_type: str
    description: Optional[str] = None
    size: Optional[str] = None
    color: Optional[str] = None
    client_name: str
    department: Optional[str] = None
    quantity: int = Field(gt=0, le=10000)
    notes: Optional[str] = None
    # Every created linen needs the owning registry record for its tag ID.
    hotel_id: str = Field(..., min_length=1)
    hotel_code: str = Field(..., min_length=1)
    start_number: int = Field(default=1, ge=1, le=259974)


class LinenUpdate(BaseModel):
    category: Optional[str] = None
    item_type: Optional[str] = None
    description: Optional[str] = None
    size: Optional[str] = None
    color: Optional[str] = None
    client_name: Optional[str] = None
    department: Optional[str] = None
    status: Optional[str] = None
    condition: Optional[str] = None
    location: Optional[str] = None
    notes: Optional[str] = None


class LinenScanAction(BaseModel):
    action: str  # collect, linen_out, confirm_receipt, restock, receive, start_wash, complete_wash, press, ready, deliver, mark_missing, mark_damaged, retire
    location: Optional[str] = None
    user: Optional[str] = None
    related_order: Optional[str] = None
    notes: Optional[str] = None


class HotelLinenScanAction(LinenScanAction):
    """Hotel portal scan, optionally attached to the operational document.

    Outbound scans (sending linen to the laundry) can name the collection's
    gate pass; inbound scans (receiving a delivery) can name the delivery.
    Both stay optional: no reference means the plain custody event.
    """

    gate_pass_id: Optional[str] = None
    delivery_id: Optional[str] = None


class LinenEventModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)
    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    linen_id: str
    action: str
    from_status: Optional[str] = None
    to_status: str
    location: Optional[str] = None
    user: Optional[str] = None
    related_order: Optional[str] = None
    notes: Optional[str] = None
    timestamp: datetime


class LinenModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)
    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    linen_id: str
    category: str
    item_type: str
    description: Optional[str] = None
    size: Optional[str] = None
    color: Optional[str] = None
    client_name: str
    department: Optional[str] = None
    hotel_id: Optional[str] = None
    hotel_code: Optional[str] = None
    item_code: Optional[str] = None
    status: str  # IN_STOCK, AT_CLIENT, COLLECTED, AT_LAUNDRY, WASHING, DRYING, PRESSING, READY, DELIVERED, MISSING, DAMAGED, RETIRED
    condition: str  # NEW, GOOD, FAIR, WORN, DAMAGED
    location: Optional[str] = None
    wash_count: int = 0
    last_washed_date: Optional[datetime] = None
    last_scanned_date: Optional[datetime] = None
    retirement_date: Optional[datetime] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class LinenListResponse(BaseModel):
    items: List[LinenModel]
    total: int


class LinenEventListResponse(BaseModel):
    items: List[LinenEventModel]
    total: int


class LinenCustodyCounts(BaseModel):
    """How many pieces each side holds, aggregated from status.

    Mirrors `CUSTODY_STATUSES` in the linen router. `unknown` covers statuses
    outside that grouping, so the five counts always add up to the stats total.
    """

    hotel: int = 0
    laundry: int = 0
    exception: int = 0
    retired: int = 0
    unknown: int = 0


class LinenStats(BaseModel):
    total: int
    in_stock: int = 0
    at_client: int = 0
    collected: int = 0
    at_laundry: int = 0
    washing: int = 0
    drying: int = 0
    pressing: int = 0
    ready: int = 0
    delivered: int = 0
    missing: int = 0
    damaged: int = 0
    retired: int = 0
    total_wash_cycles: int = 0
    recently_scanned: int = 0
    custody: LinenCustodyCounts = Field(default_factory=LinenCustodyCounts)


class LinenTransition(BaseModel):
    """One scan action the operator can perform, as the server defines it.

    Clients render their state pickers from this instead of keeping their own
    copy of the status vocabulary — the vocabulary lives in `LINEN_STATUSES`
    and the mapping lives in the router that performs the transition.
    """

    action: str
    label: str
    to_status: str
    to_status_label: str
    custody: str  # hotel | laundry | exception
    terminal: bool = False


class LinenTransitionGroup(BaseModel):
    custody: str
    label: str
    description: str
    transitions: List[LinenTransition]


class LinenTransitionRule(BaseModel):
    """Admin-defined allowed target statuses from one previous status."""

    from_status: str
    to_statuses: List[str]


class LinenTransitionList(BaseModel):
    groups: List[LinenTransitionGroup]
    statuses: List[str]
    # Default empty so older cached clients/tests keep working. When the admin
    # has a matrix saved, these describe legal next states per current status.
    transition_rules: List[LinenTransitionRule] = Field(default_factory=list)
    violation_mode: str = "block"


class LinenTagGenerate(BaseModel):
    category: str
    item_type: str
    client_name: str
    quantity: int = Field(gt=0, le=10000)
    size: Optional[str] = None
    color: Optional[str] = None
    department: Optional[str] = None
    # The admin picks a hotel registry record; the UI copies these from that
    # record. Only checksummed tags are issued now, so a hotel is mandatory.
    hotel_id: str = Field(..., min_length=1)
    hotel_code: str = Field(..., min_length=1)
    start_number: int = Field(default=1, ge=1, le=259974)


class LinenListParams(BaseModel):
    search: Optional[str] = None
    category: Optional[str] = None
    status: Optional[str] = None
    client_name: Optional[str] = None
    condition: Optional[str] = None
    sort_by: str = "created_at"
    sort_order: str = "desc"
    skip: int = 0
    limit: int = 50


# --- Garment Returns ---

RETURN_REASONS = ["WRONG_ITEM", "DAMAGED", "MISSING", "OTHER"]
RETURN_CONDITIONS = ["GOOD", "DAMAGED", "STAINED", "LOST"]
RETURN_ACTIONS = ["RECEIVE_BACK", "RE_WASH", "DISCARD", "COMPENSATE"]
RETURN_ADJUSTMENT_TYPES = ["NONE", "QUANTITY_REDUCE", "AMOUNT_REDUCE", "COMPENSATE"]
RETURN_STATUSES = ["PENDING", "RECEIVED", "PROCESSED"]


class ReturnItem(BaseModel):
    item_name: str
    specification: Optional[str] = None
    returned_qty: float = Field(gt=0)
    reason: str  # WRONG_ITEM, DAMAGED, MISSING, OTHER
    condition: str = "GOOD"  # GOOD, DAMAGED, STAINED, LOST
    action: str = "RECEIVE_BACK"  # RECEIVE_BACK, RE_WASH, DISCARD, COMPENSATE
    notes: Optional[str] = None
    resend_status: Optional[str] = None  # PENDING, SENT (for RECEIVE_BACK/RE_WASH items)
    resent_at: Optional[datetime] = None


class BillAdjustment(BaseModel):
    adjustment_type: str = "NONE"  # NONE, QUANTITY_REDUCE, AMOUNT_REDUCE, COMPENSATE
    amount: float = Field(default=0.0, ge=0)
    notes: Optional[str] = None


class ReturnCreate(BaseModel):
    gate_pass_id: str
    delivery_id: Optional[str] = None
    client_name: str
    items: List[ReturnItem] = Field(min_length=1)
    bill_adjustment: Optional[BillAdjustment] = None
    notes: Optional[str] = None


class ReturnUpdate(BaseModel):
    status: Optional[str] = None
    items: Optional[List[ReturnItem]] = None
    bill_adjustment: Optional[BillAdjustment] = None
    notes: Optional[str] = None


class ReturnModel(BaseModel):
    id: Optional[PyObjectId] = Field(alias="_id", default=None)
    return_id: str
    gate_pass_id: str
    delivery_id: Optional[str] = None
    client_name: str
    client_name_search: Optional[str] = None
    items: List[ReturnItem]
    bill_adjustment: Optional[BillAdjustment] = None
    status: str = "PENDING"
    recorded_by: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    model_config = ConfigDict(populate_by_name=True)


# --- Shop Bills ---

SHOP_BILL_STATUSES = ["PENDING", "PROCESSING", "DELIVERED", "COMPLETED", "CANCELLED"]
SHOP_PAYMENT_STATUSES = ["DRAFT", "PENDING", "PARTIALLY_PAID", "PAID", "CANCELLED"]


class ShopBillItem(BaseModel):
    item_name: str
    specification: Optional[str] = None
    category: Optional[str] = None
    unit_price: float = Field(ge=0)
    quantity: int = Field(gt=0)
    discount: float = Field(default=0.0, ge=0)
    discount_type: str = "FIXED"  # FIXED or PERCENT
    line_total: float = 0.0

    @model_validator(mode="after")
    def _discount_within_line(self):
        line_raw = self.unit_price * self.quantity
        if self.discount_type == "PERCENT":
            if self.discount > 100:
                raise ValueError("percentage discount cannot exceed 100")
        elif self.discount > line_raw + 1e-9:
            raise ValueError("discount cannot exceed the line subtotal")
        return self


class ShopBillCreate(BaseModel):
    bill_number: Optional[str] = None  # auto-generated if not provided
    client_name: str
    quotation_id: Optional[str] = None
    items: List[ShopBillItem] = Field(min_length=1)
    notes: Optional[str] = None
    delivery_date: Optional[datetime] = None
    discounts: Optional[float] = Field(default=0.0, ge=0)
    transport_fee: Optional[float] = Field(default=0.0, ge=0)
    taxes: Optional[float] = Field(default=0.0, ge=0)
    tags: Optional[List[str]] = []
    is_recurring: Optional[bool] = False
    recurring_interval: Optional[str] = None  # DAILY, WEEKLY, BIWEEKLY, MONTHLY
    recurring_end_date: Optional[datetime] = None
    locked: Optional[bool] = False

    @model_validator(mode="after")
    def _discount_within_subtotal(self):
        if self.discounts:
            subtotal = sum(i.unit_price * i.quantity for i in self.items)
            if self.discounts > subtotal + 1e-9:
                raise ValueError("discounts cannot exceed the bill subtotal")
        return self


class ShopBillUpdate(BaseModel):
    status: Optional[str] = None
    payment_status: Optional[str] = None
    notes: Optional[str] = None
    delivery_date: Optional[datetime] = None
    items: Optional[List[ShopBillItem]] = None
    discounts: Optional[float] = Field(default=None, ge=0)
    transport_fee: Optional[float] = Field(default=None, ge=0)
    taxes: Optional[float] = Field(default=None, ge=0)
    tags: Optional[List[str]] = None
    locked: Optional[bool] = None


class ShopBillPayment(BaseModel):
    amount: float = Field(gt=0)
    payment_method: str  # CASH, CARD, BANK_TRANSFER, CHEQUE
    payment_date: datetime
    reference: Optional[str] = None
    notes: Optional[str] = None


class LegacyInvoiceEntry(BaseModel):
    """One old paper bill aggregated into a legacy invoice."""
    date: Optional[str] = None  # ISO date (YYYY-MM-DD) as entered
    bill_number: Optional[str] = None
    amount: float = Field(default=0, ge=0)


class LegacyInvoiceCreate(BaseModel):
    """Request to persist a manual legacy invoice."""
    shop_name: str
    description: Optional[str] = None
    entries: List[LegacyInvoiceEntry] = Field(min_length=1)


class ShopBillModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    bill_number: str
    client_name: str
    quotation_id: Optional[str] = None
    items: List[ShopBillItem]
    total_quantity: int
    total_amount: float
    discounts: float = 0.0
    transport_fee: float = 0.0
    taxes: float = 0.0
    grand_total: float
    status: str  # PENDING, PROCESSING, DELIVERED, COMPLETED, CANCELLED
    payment_status: str  # DRAFT, PENDING, PARTIALLY_PAID, PAID, CANCELLED
    paid_amount: float = 0.0
    outstanding_amount: float
    notes: Optional[str] = None
    notes_history: Optional[List[dict]] = []
    delivery_date: Optional[datetime] = None
    tags: Optional[List[str]] = []
    locked: bool = False
    is_recurring: bool = False
    recurring_interval: Optional[str] = None
    recurring_end_date: Optional[datetime] = None
    parent_bill_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class ShopBillListResponse(BaseModel):
    items: List[ShopBillModel]
    total: int


class ShopBillBulkStatus(BaseModel):
    bill_ids: List[str] = Field(min_length=1)
    status: str


class ShopBillSplit(BaseModel):
    item_indices: List[int]  # indices of items to move to new bill


class ShopBillMerge(BaseModel):
    bill_ids: List[str]  # IDs of bills to merge (first bill becomes base)


class BillTemplateCreate(BaseModel):
    name: str
    client_name: Optional[str] = None
    items: List[ShopBillItem] = Field(min_length=1)
    discounts: float = Field(default=0.0, ge=0)
    transport_fee: float = Field(default=0.0, ge=0)
    taxes: float = Field(default=0.0, ge=0)
    notes: Optional[str] = None

    @model_validator(mode="after")
    def _discount_within_subtotal(self):
        if self.discounts:
            subtotal = sum(i.unit_price * i.quantity for i in self.items)
            if self.discounts > subtotal + 1e-9:
                raise ValueError("discounts cannot exceed the bill subtotal")
        return self


class BillTemplateModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    name: str
    client_name: Optional[str] = None
    items: List[ShopBillItem]
    discounts: float = 0.0
    transport_fee: float = 0.0
    taxes: float = 0.0
    notes: Optional[str] = None
    use_count: int = 0
    created_at: datetime
    updated_at: datetime


# --- Rewash (operational record, separate from the legacy GatePassItem flag) ---
class RewashItem(BaseModel):
    item_name: str
    specification: Optional[str] = None
    category: Optional[str] = None
    quantity: float = Field(gt=0)
    reason: Optional[str] = None
    source_gate_pass_id: Optional[str] = None
    source_delivery_id: Optional[str] = None
    unit_price: Optional[float] = Field(default=None, ge=0)  # snapshot when chargeable


class RewashCreate(BaseModel):
    rewash_number: str
    client_name: str
    date: datetime
    items: List[RewashItem] = Field(min_length=1)
    chargeable: bool = False
    notes: Optional[str] = None
    origin: Optional[dict] = None  # {"kind": "monthly", "year": int, "month": int, "day": int, "quotation_id": str}


class RewashModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: PyObjectId = Field(
        validation_alias=AliasChoices("_id", "id"),
        serialization_alias="id",
    )
    rewash_number: str
    client_name: str
    date: datetime
    items: List[RewashItem]
    chargeable: bool = False
    status: str  # DRAFT, RECORDED, CANCELLED
    notes: Optional[str] = None
    origin: Optional[dict] = None
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


# --- Monthly Operations (Receiving / Deliveries / Rewash grids) ---
MONTHLY_KINDS = ("receiving", "delivery", "rewash")
MONTHLY_DAY_STATUSES = ("DRAFT", "CONFIRMED", "CANCELLED")


class MonthlyQuantitiesUpdate(BaseModel):
    """Persist edited cells on a DRAFT monthly day. Keys are ``name||spec``."""

    quantities: Dict[str, float]
    piece_quantities: Dict[str, int] = {}
    bill_number: Optional[str] = None
    gate_pass_number: Optional[str] = None
    alrs_number: Optional[str] = None


class MonthlyDeliverySource(BaseModel):
    """One manual delivery-day source: a gate pass plus its line quantities."""

    gate_pass_id: str
    items: List[DeliveryItem] = Field(min_length=1)


class MonthlyDayConfirm(BaseModel):
    """Confirm one monthly day. Creates real records (starting in DRAFT).

    ``source_mode`` only applies to kind=delivery:
      same_day  reference the same day's receiving gate pass (default)
      auto      FIFO across the client's pending gate passes
      manual    use ``sources`` exactly as supplied
    """

    quotation_id: Optional[str] = None
    source_mode: Optional[str] = None  # same_day | auto | manual
    sources: Optional[List[MonthlyDeliverySource]] = None
    received_by: Optional[str] = None
    delivered_by: Optional[str] = None
    chargeable: Optional[bool] = None  # rewash billing flag
    notes: Optional[str] = None


class MonthlyDayState(BaseModel):
    """Serialized view of one monthly day."""

    day: int
    date: str  # YYYY-MM-DD
    status: str  # EMPTY (not created), DRAFT, CONFIRMED, CANCELLED
    total_qty: float
    quantities: Dict[str, float] = {}
    piece_quantities: Dict[str, int] = {}
    bill_number: Optional[str] = None
    gate_pass_number: Optional[str] = None
    alrs_number: Optional[str] = None
    gate_pass_ids: List[str] = []
    delivery_ids: List[str] = []
    rewash_ids: List[str] = []
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    notes: Optional[str] = None


class MonthlyItemRow(BaseModel):
    """One row of the monthly matrix (item + price resolution)."""

    item_name: str
    specification: str = ""
    category: Optional[str] = None
    unit_price: float = Field(default=0.0, ge=0)
    has_price: bool = False
    unit: str = "pcs"
    usage_qty: float = Field(default=0, ge=0)


class MonthlyUnitQuantities(BaseModel):
    pcs: float = Field(default=0, ge=0)
    kg: float = Field(default=0, ge=0)


class MonthlyOperationsTotals(BaseModel):
    received_qty: MonthlyUnitQuantities = Field(default_factory=MonthlyUnitQuantities)
    delivered_qty: MonthlyUnitQuantities = Field(default_factory=MonthlyUnitQuantities)
    returned_back_qty: MonthlyUnitQuantities = Field(default_factory=MonthlyUnitQuantities)
    outstanding_delivery_qty: MonthlyUnitQuantities = Field(default_factory=MonthlyUnitQuantities)


class MonthlyOperationsSummary(BaseModel):
    gate_pass_count: int = 0
    draft_gate_pass_count: int = 0
    totals: MonthlyOperationsTotals = Field(default_factory=MonthlyOperationsTotals)


class MonthlyMatrixResponse(BaseModel):
    """Full monthly grid payload."""

    client_name: str
    kind: str
    year: int
    month: int
    month_length: int
    quotation_id: Optional[str] = None
    rows: List[MonthlyItemRow]
    days: List[MonthlyDayState]
    cells: Dict[str, Dict[str, float]] = {}  # item_key -> { day: quantity }
    operations_summary: MonthlyOperationsSummary = Field(default_factory=MonthlyOperationsSummary)