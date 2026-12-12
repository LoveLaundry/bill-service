"""Backward-compatible shim — implementation lives in ``ll_common``.

Canonical source: ``system-manegment/ll_common`` (synced by
``scripts/sync_ll_common.sh``). This module forwards attribute access to
the vendored implementation so existing imports keep working.
"""
from .ll_common import crypto_helper as _impl

__all__ = [
    "ENVELOPE_ALGORITHM",
    "ENVELOPE_KEY_ID",
    "ENVELOPE_KEY_ID_V1",
    "ENVELOPE_KEY_ID_V2",
    "ENVELOPE_VERSION",
    "HMAC_KEY",
    "KEK",
    "KEK_V1",
    "KEK_V2",
    "MASTER_KEY_ENV",
    "REQUIRE_ENCRYPTION_METADATA",
    "SEARCH_TOKEN_FIELDS",
    "configure_crypto",
    "decrypt_dict",
    "decrypt_field",
    "encrypt_dict",
    "encrypt_field",
    "encrypt_fields_for_update",
    "get_search_token",
]

ENVELOPE_ALGORITHM = _impl.ENVELOPE_ALGORITHM
ENVELOPE_KEY_ID = _impl.ENVELOPE_KEY_ID
ENVELOPE_KEY_ID_V1 = _impl.ENVELOPE_KEY_ID_V1
ENVELOPE_KEY_ID_V2 = _impl.ENVELOPE_KEY_ID_V2
ENVELOPE_VERSION = _impl.ENVELOPE_VERSION
HMAC_KEY = _impl.HMAC_KEY
KEK = _impl.KEK
KEK_V1 = _impl.KEK_V1
KEK_V2 = _impl.KEK_V2
MASTER_KEY_ENV = _impl.MASTER_KEY_ENV
REQUIRE_ENCRYPTION_METADATA = _impl.REQUIRE_ENCRYPTION_METADATA
SEARCH_TOKEN_FIELDS = _impl.SEARCH_TOKEN_FIELDS
configure_crypto = _impl.configure_crypto
decrypt_dict = _impl.decrypt_dict
decrypt_field = _impl.decrypt_field
encrypt_dict = _impl.encrypt_dict
encrypt_field = _impl.encrypt_field
encrypt_fields_for_update = _impl.encrypt_fields_for_update
get_search_token = _impl.get_search_token

def __getattr__(name: str):
    return getattr(_impl, name)
