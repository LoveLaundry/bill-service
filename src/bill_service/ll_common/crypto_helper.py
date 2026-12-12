"""Canonical field-level envelope encryption for all LoveLaundry services.

Each service vendors this package (see ``system-manegment/scripts/
sync_ll_common.sh``) and its local ``crypto_helper`` module re-exports it
after calling :func:`configure_crypto` with that service's search-token
field map.

Key model
---------
``MASTER_KEY`` is the only secret. Two KEKs are derived from it:

- ``KEK_V1`` — legacy ``SHA-256(master + "-kek")``. Every envelope written
  before this module existed used it; decryption must keep supporting it.
- ``KEK_V2`` — ``HKDF-SHA256`` with a fixed salt/info (proper KDF). New
  writes can opt into it with ``LL_KEK_VERSION=v2``; the envelope records
  the ``keyId`` so decryption picks the right KEK and keys can be rotated
  by bumping the version again.

``HMAC_KEY`` stays on the legacy derivation: ``*_search`` tokens already
stored in the databases were computed with it, and rotating it would
silently break exact-match lookups until every document is re-indexed.
"""

import hashlib
import hmac
import json
import logging
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - dotenv is a service dependency
    pass

_master_key = os.getenv("MASTER_KEY")
if not _master_key:
    raise RuntimeError("FATAL: MASTER_KEY environment variable is not set. Refusing to start.")
MASTER_KEY_ENV = _master_key

# ---------------------------------------------------------------------------
# Key derivation
# ---------------------------------------------------------------------------

KEK_V1 = hashlib.sha256((MASTER_KEY_ENV + "-kek").encode()).digest()
HMAC_KEY = hashlib.sha256((MASTER_KEY_ENV + "-hmac").encode()).digest()

KEK_V2 = HKDF(
    algorithm=hashes.SHA256(),
    length=32,
    salt=b"ll-common-envelope-kek",
    info=b"aes-256-gcm/dek-wrap",
).derive(MASTER_KEY_ENV.encode())

# Backwards-compatible aliases: pre-ll_common modules exposed ``KEK``.
KEK = KEK_V1

# ---------------------------------------------------------------------------
# Per-service configuration (set by the shim module at import time)
# ---------------------------------------------------------------------------

#: sensitive field name -> derived ``*_search`` token field name.
#: Defaults match the hotel/client domain used by bill/user/quotation.
SEARCH_TOKEN_FIELDS = {
    "client_name": "client_name_search",
    "email": "email_search",
    "mobile_number": "mobile_number_search",
}

#: When False, documents without ``encryption_metadata`` are treated as
#: legacy plaintext and returned with ``*_search`` tokens stripped instead
#: of raising (laundry-management's historical behaviour).
REQUIRE_ENCRYPTION_METADATA = True


def configure_crypto(
    *,
    search_token_fields: dict | None = None,
    require_metadata: bool | None = None,
) -> None:
    """Apply per-service crypto policy. Called once by the shim module."""
    global SEARCH_TOKEN_FIELDS, REQUIRE_ENCRYPTION_METADATA
    if search_token_fields is not None:
        SEARCH_TOKEN_FIELDS = dict(search_token_fields)
    if require_metadata is not None:
        REQUIRE_ENCRYPTION_METADATA = bool(require_metadata)


# Envelope format this module understands. Anything else must fail loudly
# instead of being decrypted with the wrong scheme.
ENVELOPE_VERSION = 1
ENVELOPE_ALGORITHM = "AES-256-GCM"
ENVELOPE_KEY_ID_V1 = "master-key-v1"
ENVELOPE_KEY_ID_V2 = "master-key-v2"

#: Which KEK wraps newly generated DEKs. ``v1`` is the default so a rolling
#: deploy never produces envelopes older service builds cannot unwrap;
#: set ``LL_KEK_VERSION=v2`` to rotate onto the HKDF-derived key.
_ENVELOPE_KEY_ID = (
    ENVELOPE_KEY_ID_V2
    if os.getenv("LL_KEK_VERSION", "").strip().lower() == "v2"
    else ENVELOPE_KEY_ID_V1
)
ENVELOPE_KEY_ID = _ENVELOPE_KEY_ID

_KEKS = {
    ENVELOPE_KEY_ID_V1: KEK_V1,
    ENVELOPE_KEY_ID_V2: KEK_V2,
}


def _kek_for(key_id: str | None) -> bytes:
    """Resolve the KEK for an envelope ``keyId``; unknown ids fail loudly."""
    if not key_id or key_id == ENVELOPE_KEY_ID_V1:
        return KEK_V1
    if key_id == ENVELOPE_KEY_ID_V2:
        return KEK_V2
    raise ValueError(f"Unsupported encryption key id: {key_id!r}")


def _validate_metadata(meta: dict) -> None:
    """Reject envelopes this build cannot read, instead of guessing."""
    if not isinstance(meta, dict):
        raise ValueError("Encryption metadata is malformed")

    version = meta.get("version")
    if version is not None and int(version) != ENVELOPE_VERSION:
        raise ValueError(f"Unsupported encryption envelope version: {version!r}")

    algorithm = meta.get("algorithm")
    if algorithm is not None and str(algorithm).strip().upper() != ENVELOPE_ALGORITHM:
        raise ValueError(f"Unsupported encryption algorithm: {algorithm!r}")

    if not isinstance(meta.get("wrappedDek"), dict):
        raise ValueError("Encryption metadata is missing the wrapped data key")


def get_search_token(value: str) -> str:
    """Generate a deterministic, secure search token for exact match queries."""
    if not value:
        return ""
    normalized = value.strip().lower()
    return hmac.new(HMAC_KEY, normalized.encode(), hashlib.sha256).hexdigest()


def encrypt_field(plaintext: str, dek: bytes) -> dict:
    """Encrypt a single string field using AES-256-GCM with a DEK."""
    aesgcm = AESGCM(dek)
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
    return {"ciphertext": ciphertext.hex(), "nonce": nonce.hex()}


def decrypt_field(encrypted_data: dict, dek: bytes) -> str:
    """Decrypt a single string field using AES-256-GCM with a DEK.

    The raised message deliberately contains only the exception *type*: the
    default ``str(exc)`` of the underlying codecs can embed fragments of the
    ciphertext or of the decrypted plaintext, which would leak customer data
    into logs and API responses.
    """
    try:
        aesgcm = AESGCM(dek)
        nonce = bytes.fromhex(encrypted_data["nonce"])
        ciphertext = bytes.fromhex(encrypted_data["ciphertext"])
        decrypted_bytes = aesgcm.decrypt(nonce, ciphertext, None)
        return decrypted_bytes.decode("utf-8")
    except Exception as e:
        raise ValueError(f"Decryption failed ({type(e).__name__})") from e


def _search_token_field(key: str) -> str | None:
    return SEARCH_TOKEN_FIELDS.get(key)


def _wrap_dek(dek: bytes, key_id: str) -> dict:
    kek = _KEKS[key_id]
    aesgcm_kek = AESGCM(kek)
    dek_nonce = os.urandom(12)
    wrapped_dek_bytes = aesgcm_kek.encrypt(dek_nonce, dek, None)
    return {"ciphertext": wrapped_dek_bytes.hex(), "nonce": dek_nonce.hex()}


def _unwrap_dek(meta: dict) -> bytes:
    """Unwrap the document DEK, honouring the envelope's recorded keyId."""
    wrapped_dek = meta["wrappedDek"]
    kek = _kek_for(meta.get("keyId"))
    try:
        aesgcm_kek = AESGCM(kek)
        dek_nonce = bytes.fromhex(wrapped_dek["nonce"])
        wrapped_dek_bytes = bytes.fromhex(wrapped_dek["ciphertext"])
        return aesgcm_kek.decrypt(dek_nonce, wrapped_dek_bytes, None)
    except Exception as e:
        raise ValueError(f"Failed to unwrap DEK ({type(e).__name__})") from e


def encrypt_dict(data: dict, sensitive_fields: list) -> dict:
    """
    Perform envelope encryption on a flat/nested dict.
    Leaves non-sensitive fields intact, encrypts sensitive fields.
    Wraps a generated DEK using the configured KEK and appends encryption
    metadata (version, algorithm, keyId, wrappedDek).
    """
    dek = AESGCM.generate_key(bit_length=256)
    wrapped_dek = _wrap_dek(dek, _ENVELOPE_KEY_ID)

    encrypted_data = {}
    for key, val in data.items():
        if key in sensitive_fields and val is not None:
            if not isinstance(val, str):
                val_str = json.dumps(val)
                is_json = True
            else:
                val_str = val
                is_json = False

            enc_field = encrypt_field(val_str, dek)
            enc_field["is_json"] = is_json
            encrypted_data[key] = enc_field

            token_field = _search_token_field(key)
            if token_field:
                encrypted_data[token_field] = get_search_token(val_str)
        else:
            encrypted_data[key] = val

    encrypted_data["encryption_metadata"] = {
        "version": ENVELOPE_VERSION,
        "algorithm": ENVELOPE_ALGORITHM,
        "keyId": _ENVELOPE_KEY_ID,
        "wrappedDek": wrapped_dek,
    }
    return encrypted_data


def _decrypt_value(val: dict, dek: bytes) -> object:
    dec_val_str = decrypt_field(val, dek)
    if val.get("is_json"):
        return json.loads(dec_val_str)
    return dec_val_str


def decrypt_dict(encrypted_data: dict, sensitive_fields: list) -> dict:
    """Decrypt an envelope-encrypted dict."""
    if not encrypted_data:
        return encrypted_data

    if "encryption_metadata" not in encrypted_data:
        if not REQUIRE_ENCRYPTION_METADATA:
            # Legacy plaintext document: return it minus derived search
            # tokens, which must never leave the service.
            return {
                k: v
                for k, v in encrypted_data.items()
                if k != "encryption_metadata" and not k.endswith("_search")
            }
        raise ValueError("Encryption metadata missing: document is not secure.")

    meta = encrypted_data["encryption_metadata"]
    _validate_metadata(meta)
    dek = _unwrap_dek(meta)

    decrypted_data = {}
    for key, val in encrypted_data.items():
        if key == "encryption_metadata":
            continue
        elif (
            key in sensitive_fields
            and isinstance(val, dict)
            and "ciphertext" in val
            and "nonce" in val
        ):
            # Checked before the search-token rule below: a sensitive field
            # whose name happens to end in "_search" holds real (encrypted)
            # data and must be decrypted, not silently dropped.
            decrypted_data[key] = _decrypt_value(val, dek)
        elif key.endswith("_search"):
            # Derived search tokens never leave the service: they exist so the
            # database can match an exact value without decrypting.
            continue
        else:
            decrypted_data[key] = val

    return decrypted_data


def encrypt_fields_for_update(current_doc: dict, updates: dict, sensitive_fields: list) -> dict:
    """Encrypt sensitive fields in `updates` for a partial update, reusing the
    document's existing DEK and refreshing search tokens. Fields not in
    `sensitive_fields` pass through unchanged."""
    if not updates:
        return updates

    meta = current_doc.get("encryption_metadata")
    if not meta:
        return updates

    _validate_metadata(meta)
    dek = _unwrap_dek(meta)

    out = {}
    for key, val in updates.items():
        if key in sensitive_fields and val is not None:
            if not isinstance(val, str):
                val_str = json.dumps(val)
                is_json = True
            else:
                val_str = val
                is_json = False

            enc_field = encrypt_field(val_str, dek)
            enc_field["is_json"] = is_json
            out[key] = enc_field

            token_field = _search_token_field(key)
            if token_field:
                out[token_field] = get_search_token(val_str)
        else:
            out[key] = val

    return out
