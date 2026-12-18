"""
MAIN database — production source of truth.

All normal application reads and writes MUST go through these
collections. Never read or write the Secondary/Local databases
from business logic.
"""
import logging

from motor.motor_asyncio import AsyncIOMotorCollection

from .connection_manager import ROLE_MAIN, get_database

logger = logging.getLogger(__name__)

_db = get_database(ROLE_MAIN)

bills_collection: AsyncIOMotorCollection = _db.get_collection("bills")
gatepasses_collection: AsyncIOMotorCollection = _db.get_collection("gatepasses")
deliveries_collection: AsyncIOMotorCollection = _db.get_collection("deliveries")
dispatch_jobs_collection: AsyncIOMotorCollection = _db.get_collection("dispatch_jobs")
payments_collection: AsyncIOMotorCollection = _db.get_collection("payments")
loyalty_collection: AsyncIOMotorCollection = _db.get_collection("loyalty_accounts")
audit_collection: AsyncIOMotorCollection = _db.get_collection("audit_logs")
# Shared rate-limit/login-throttle counters (infra, not tenant data).
rate_limit_counters_collection: AsyncIOMotorCollection = _db.get_collection("rate_limit_counters")
linens_collection: AsyncIOMotorCollection = _db.get_collection("linens")
linen_events_collection: AsyncIOMotorCollection = _db.get_collection("linen_events")
live_clocks_collection: AsyncIOMotorCollection = _db.get_collection("live_clocks")
returns_collection: AsyncIOMotorCollection = _db.get_collection("returns")
adjustments_collection: AsyncIOMotorCollection = _db.get_collection("adjustments")
idempotency_collection: AsyncIOMotorCollection = _db.get_collection("idempotency_keys")
shop_bills_collection: AsyncIOMotorCollection = _db.get_collection("shop_bills")
bill_templates_collection: AsyncIOMotorCollection = _db.get_collection("bill_templates")
legacy_invoices_collection: AsyncIOMotorCollection = _db.get_collection("legacy_invoices")
rewashes_collection: AsyncIOMotorCollection = _db.get_collection("rewashes")
monthly_entries_collection: AsyncIOMotorCollection = _db.get_collection("monthly_entries")
invoices_collection: AsyncIOMotorCollection = _db.get_collection("invoices")
linen_category_mappings_collection: AsyncIOMotorCollection = _db.get_collection("linen_category_mappings")
linen_tag_sequences_collection: AsyncIOMotorCollection = _db.get_collection("linen_tag_sequences")
manual_references_collection: AsyncIOMotorCollection = _db.get_collection("manual_references")
hotel_codes_collection: AsyncIOMotorCollection = _db.get_collection("hotel_codes")
# Read-only client-account lookup; user-service owns all writes to this collection.
client_accounts_collection: AsyncIOMotorCollection = _db.get_collection("client_accounts")
# Owned by laundry-management, but shared through the same MAIN database. The
# scanner reads the admin-defined linen transition policy from here so the
# single source of truth stays in Company Settings.
company_settings_collection: AsyncIOMotorCollection = _db.get_collection("company_settings")
# Client-raised invoice disputes (client portal writes, staff reads).
invoice_disputes_collection: AsyncIOMotorCollection = _db.get_collection("invoice_disputes")
# Daily records workbook: per-day vehicle logs and free-text remarks.
vehicle_logs_collection: AsyncIOMotorCollection = _db.get_collection("vehicle_logs")
daily_records_collection: AsyncIOMotorCollection = _db.get_collection("daily_records")

# Sync infrastructure collections live alongside business data in MAIN.
sync_status_collection: AsyncIOMotorCollection = _db.get_collection("sync_status")
sync_queue_collection: AsyncIOMotorCollection = _db.get_collection("sync_queue")
sync_logs_collection: AsyncIOMotorCollection = _db.get_collection("sync_logs")


async def ensure_indexes():
    """Create all required indexes on the MAIN database."""
    # Bills indexes
    await bills_collection.create_index("created_at")
    await bills_collection.create_index("laundry_id")
    await bills_collection.create_index([("laundry_id", 1), ("created_at", -1)])
    await bills_collection.create_index("client_name_search")
    await bills_collection.create_index("quotation_id")

    # Gatepasses indexes
    await gatepasses_collection.create_index("gate_pass_number", unique=True)
    await gatepasses_collection.create_index("client_name_search")
    await gatepasses_collection.create_index(
        [("laundry_id", 1), ("shop_id", 1), ("receiving_date", -1)],
    )
    await gatepasses_collection.create_index("status")
    await gatepasses_collection.create_index("created_at")
    await gatepasses_collection.create_index([("receiving_date", 1), ("status", 1)])
    await gatepasses_collection.create_index("laundry_id")
    await gatepasses_collection.create_index([("laundry_id", 1), ("receiving_date", -1)])
    # scope_key is the uniqueness key for manual references.
    # For hotel-scoped fields (bill_number) it is ``{normalized}|hotel:{token}``;
    # for globally-unique fields it equals ``normalized``.
    await manual_references_collection.create_index("scope_key", unique=True)
    # Keep normalized as a non-unique secondary index for look-ups.
    await manual_references_collection.create_index("normalized")
    await manual_references_collection.create_index("client_name_search")

    # Deliveries indexes
    await deliveries_collection.create_index("gate_pass_id")
    await deliveries_collection.create_index("client_name_search")
    await deliveries_collection.create_index("created_at")
    await deliveries_collection.create_index("laundry_id")
    await deliveries_collection.create_index([("laundry_id", 1), ("delivery_date", -1)])
    # A delivery can draw items from several gate passes, so every per-pass
    # balance, listing and availability query matches on this denormalised list
    # rather than on the document-level gate_pass_id. Sparse so legacy rows
    # (written before the field existed) are simply absent from the index and
    # keep matching through their own gate_pass_id.
    await deliveries_collection.create_index("source_gate_pass_ids", sparse=True)
    # Gate-pass detail screens list a pass's deliveries newest-first, so the
    # source list and the dispatch date are queried together.
    await deliveries_collection.create_index(
        [("source_gate_pass_ids", 1), ("delivery_date", -1)],
        sparse=True,
    )

    # Dispatch jobs indexes
    await dispatch_jobs_collection.create_index("client_name_search")
    await dispatch_jobs_collection.create_index("status")
    await dispatch_jobs_collection.create_index("assigned_to")
    await dispatch_jobs_collection.create_index("scheduled_at")
    await dispatch_jobs_collection.create_index("laundry_id")

    # Payments indexes
    await payments_collection.create_index("bill_id")
    await payments_collection.create_index("client_name_search")
    await payments_collection.create_index("created_at")
    await payments_collection.create_index("laundry_id")
    await payments_collection.create_index([("laundry_id", 1), ("payment_date", -1)])

    # Loyalty indexes
    await loyalty_collection.create_index("client_name_search", unique=True)
    await loyalty_collection.create_index("laundry_id")
    # Loyalty accounts are per hotel per laundry: migrate the legacy global
    # unique index to the tenant-compound one. The old index is dropped only
    # after the new one exists, so uniqueness is never unenforced.
    await loyalty_collection.create_index(
        [("client_name_search", 1), ("laundry_id", 1)], unique=True
    )
    try:
        await loyalty_collection.drop_index("client_name_search_1")
    except Exception:
        logger.warning("non-fatal error suppressed", exc_info=True)

    # Invoice disputes indexes
    await invoice_disputes_collection.create_index("bill_id")
    await invoice_disputes_collection.create_index("laundry_id")
    await invoice_disputes_collection.create_index("client_name_search")
    await invoice_disputes_collection.create_index("status")
    await invoice_disputes_collection.create_index("created_at")

    # Audit logs indexes
    await audit_collection.create_index("timestamp")
    await audit_collection.create_index("user_id")
    await audit_collection.create_index("entity_id")
    await audit_collection.create_index("laundry_id")

    # Daily records indexes
    await vehicle_logs_collection.create_index([("laundry_id", 1), ("log_date", 1)])
    await daily_records_collection.create_index(
        [("laundry_id", 1), ("date", 1)], unique=True
    )
    # TTL: counter docs carry expire_at; Mongo reaps them automatically.
    await rate_limit_counters_collection.create_index("expire_at", expireAfterSeconds=0)

    # Linens indexes
    await linens_collection.create_index("linen_id", unique=True)
    await linens_collection.create_index("laundry_id")
    await linens_collection.create_index("category")
    await linens_collection.create_index("status")
    await linens_collection.create_index("client_name")
    await linens_collection.create_index("condition")
    await linens_collection.create_index("created_at")
    await linens_collection.create_index("last_scanned_date")
    # One counter per (laundry, item code, owning hotel). The scope key is built
    # in the tag generator so a start number cannot collide with another hotel's
    # or another linen category's sequence.
    await linen_tag_sequences_collection.create_index("scope_key", unique=True)

    await live_clocks_collection.create_index("laundry_id", unique=True)

    # Linen events indexes
    await linen_events_collection.create_index("linen_id")
    await linen_events_collection.create_index("laundry_id")
    await linen_events_collection.create_index("timestamp")
    await linen_events_collection.create_index([("linen_id", 1), ("timestamp", -1)])
    await linen_events_collection.create_index(
        [("laundry_id", 1), ("linen_id", 1), ("actor_id", 1), ("idempotency_key", 1)]
    )
    await linens_collection.create_index("_pending_scan_event", sparse=True)
    # Transaction/entity journal indexes
    await linen_events_collection.create_index([("entity_type", 1), ("entity_id", 1), ("occurred_at", -1)])
    await linen_events_collection.create_index("gate_pass_id")
    await linen_events_collection.create_index("delivery_id")

    # Returns indexes
    await returns_collection.create_index("return_id", unique=True)
    await returns_collection.create_index("gate_pass_id")
    await returns_collection.create_index("client_name_search")
    await returns_collection.create_index("status")
    await returns_collection.create_index("created_at")
    await returns_collection.create_index("laundry_id")

    # Adjustments indexes
    await adjustments_collection.create_index("gate_pass_id")
    await adjustments_collection.create_index("status")
    await adjustments_collection.create_index("laundry_id")
    await adjustments_collection.create_index("created_at")

    # Idempotency keys (unique per user:key)
    await idempotency_collection.create_index("key", unique=True)
    await idempotency_collection.create_index("created_at")

    # Shop Bills indexes
    # bill_number is unique per hotel: the stored value includes the hotel-code
    # prefix (e.g. "RH-1001") so the same suffix can appear for multiple hotels.
    # A compound index on (client_name_search, bill_number) enforces uniqueness
    # within each hotel; the plain bill_number index is non-unique for lookups.
    await shop_bills_collection.create_index(
        [("client_name_search", 1), ("bill_number", 1)], unique=True
    )
    await shop_bills_collection.create_index("bill_number")
    await shop_bills_collection.create_index("client_name_search")
    await shop_bills_collection.create_index("status")
    await shop_bills_collection.create_index("payment_status")
    await shop_bills_collection.create_index("laundry_id")
    await shop_bills_collection.create_index("created_at")
    await shop_bills_collection.create_index("is_recurring")
    await shop_bills_collection.create_index("locked")

    # Bill Templates indexes
    await bill_templates_collection.create_index("name")
    await bill_templates_collection.create_index("client_name_search")
    await bill_templates_collection.create_index("laundry_id")

    # Legacy invoices indexes
    await legacy_invoices_collection.create_index("invoice_number", unique=True)
    await legacy_invoices_collection.create_index("shop_name_search")
    await legacy_invoices_collection.create_index("created_at")

    # Rewash indexes
    await rewashes_collection.create_index("rewash_number", unique=True)
    await rewashes_collection.create_index("client_name_search")
    await rewashes_collection.create_index("date")
    await rewashes_collection.create_index("status")
    await rewashes_collection.create_index("laundry_id")

    # Monthly entries: one doc per (client_name, kind, year, month).
    # The unique index prevents duplicate month docs; day-level uniqueness is
    # enforced inside the single day map (no cross-document race possible).
    await monthly_entries_collection.create_index(
        [("client_name", 1), ("kind", 1), ("year", 1), ("month", 1)], unique=True
    )
    await linen_category_mappings_collection.create_index("normalized_item", unique=True)
    await monthly_entries_collection.create_index("client_name_search")
    await monthly_entries_collection.create_index("laundry_id")
    await monthly_entries_collection.create_index([("year", 1), ("month", 1)])

    # Sync infrastructure indexes
    await sync_status_collection.create_index([("entity", 1), ("record_id", 1)], unique=True)
    await sync_queue_collection.create_index([("status", 1), ("next_attempt_at", 1)])
    await sync_queue_collection.create_index([("status", 1), ("lease_until", 1)])
    await sync_queue_collection.create_index([("entity", 1), ("record_id", 1)], unique=True)
    await sync_logs_collection.create_index([("operation", 1), ("started_at", -1)])
