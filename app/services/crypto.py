"""AES-256-GCM encryption at rest for payloads, secrets, and stored values.

The envelope format is DHG1: a magic prefix, a 96-bit nonce, ciphertext, and
a 16-byte authentication tag. Every protected field fails closed. A decrypt
failure raises instead of returning cleartext, corrupted bytes, or ciphertext.
"""
import hashlib
import hmac
import logging
import os
from typing import Dict, Optional, Tuple, Union
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings

logger = logging.getLogger(__name__)

# Magic prefix to identify DeadHook AES-256-GCM v1 encrypted blobs
MAGIC_PREFIX = b"DHG1"
NONCE_LENGTH = 12
TAG_LENGTH = 16


class PayloadIntegrityError(ValueError):
    """Raised when an encrypted payload fails authentication or cannot be decrypted."""
    pass


def _derive_key(purpose: Optional[str] = None) -> bytes:
    """
    Derives a 256-bit (32-byte) key for AES-GCM.
    Uses PAYLOAD_ENCRYPTION_KEY if provided, otherwise derives via SHA-256 from SECRET_KEY.
    When `purpose` is given, derives a domain-separated subkey via HMAC-SHA256.
    """
    if settings.PAYLOAD_ENCRYPTION_KEY:
        custom_key = settings.PAYLOAD_ENCRYPTION_KEY.strip()
        if len(custom_key) == 64:  # Hex-encoded 32-byte key
            try:
                master_key = bytes.fromhex(custom_key)
            except ValueError:
                master_key = hashlib.sha256(custom_key.encode("utf-8")).digest()
        else:
            key_bytes = custom_key.encode("utf-8")
            master_key = (
                key_bytes
                if len(key_bytes) == 32
                else hashlib.sha256(key_bytes).digest()
            )
    else:
        salt = b"deadhook_aes256_gcm_payload_v1:"
        master_key = hashlib.sha256(salt + settings.SECRET_KEY.encode("utf-8")).digest()

    if not purpose:
        return master_key
    return hmac.new(
        master_key,
        b"deadhook-domain:" + purpose.encode("utf-8"),
        hashlib.sha256,
    ).digest()


_cached_ciphers: Dict[Tuple[bytes, Optional[str]], AESGCM] = {}


def _get_cipher(purpose: Optional[str] = None) -> AESGCM:
    key = _derive_key(purpose)
    cache_key = (key, purpose)
    cipher = _cached_ciphers.get(cache_key)
    if cipher is None:
        if len(_cached_ciphers) >= 32:
            _cached_ciphers.clear()
        cipher = AESGCM(key)
        _cached_ciphers[cache_key] = cipher
    return cipher


def _effective_plaintext_fallback(allow_plaintext_fallback: Optional[bool]) -> bool:
    """Resolve whether unprefixed plaintext blobs may be returned as-is.

    When encryption at rest is enabled in production (DEBUG=False), plaintext
    fallback is disabled by default so unauthenticated plaintext cannot be
    injected into encrypted columns.
    """
    if allow_plaintext_fallback is not None:
        return bool(allow_plaintext_fallback)
    if not settings.ENCRYPT_PAYLOADS_AT_REST:
        return True
    return bool(settings.DEBUG)


def _effective_legacy_purpose_fallback(
    allow_legacy_purpose_fallback: Optional[bool],
) -> bool:
    """Resolve whether decryption may retry with purpose=None when purpose is set."""
    if allow_legacy_purpose_fallback is not None:
        return bool(allow_legacy_purpose_fallback)
    return bool(settings.DEBUG)


def _candidate_purposes(
    purpose: Optional[str],
    allow_legacy_purpose_fallback: Optional[bool] = None,
) -> Tuple[Optional[str], ...]:
    if not purpose:
        return (None,)
    if _effective_legacy_purpose_fallback(allow_legacy_purpose_fallback):
        return (purpose, None)
    return (purpose,)


def _is_authentic_envelope(
    blob: bytes,
    purpose: Optional[str] = None,
    *,
    aad: Optional[bytes] = None,
    allow_legacy_purpose_fallback: Optional[bool] = None,
) -> bool:
    """Return True only when the blob is an authentic DHG1 envelope under the active key."""
    min_len = len(MAGIC_PREFIX) + NONCE_LENGTH + TAG_LENGTH
    if not blob or not blob.startswith(MAGIC_PREFIX) or len(blob) < min_len:
        return False
    nonce = blob[len(MAGIC_PREFIX):len(MAGIC_PREFIX) + NONCE_LENGTH]
    ct = blob[len(MAGIC_PREFIX) + NONCE_LENGTH:]
    for candidate_purpose in _candidate_purposes(purpose, allow_legacy_purpose_fallback):
        try:
            _get_cipher(candidate_purpose).decrypt(nonce, ct, aad)
            return True
        except Exception:
            continue
    return False


def encrypt_payload(
    payload: bytes,
    *,
    purpose: Optional[str] = None,
    aad: Optional[bytes] = None,
) -> bytes:
    """
    Encrypts raw bytes using AES-256-GCM authenticated encryption.
    Returns format: MAGIC_PREFIX (4B) + Nonce (12B) + Ciphertext + Tag (16B).
    """
    if not settings.ENCRYPT_PAYLOADS_AT_REST:
        return payload

    if not payload:
        return payload

    try:
        cipher = _get_cipher(purpose)
        # GCM loses its security guarantee when a nonce repeats under one
        # key. Each encryption must draw a fresh nonce from os.urandom().
        nonce = os.urandom(NONCE_LENGTH)
        ciphertext = cipher.encrypt(nonce, payload, aad)
        return MAGIC_PREFIX + nonce + ciphertext
    except Exception as exc:
        logger.critical(f"Failed to encrypt payload at rest: {exc}", exc_info=True)
        # Fail closed: never persist cleartext when encryption at rest is enabled
        raise RuntimeError("Payload encryption failed. Refusing to store cleartext data.") from exc


def decrypt_payload(
    payload: bytes,
    *,
    purpose: Optional[str] = None,
    aad: Optional[bytes] = None,
    allow_plaintext_fallback: Optional[bool] = None,
    allow_legacy_purpose_fallback: Optional[bool] = None,
) -> bytes:
    """
    Decrypts an AES-256-GCM encrypted payload.
    Raises PayloadIntegrityError (a ValueError subclass) if authentication fails
    or if an unprefixed plaintext blob is encountered when plaintext fallback is disallowed.
    """
    if not payload:
        return b""

    # Check if this blob has the DeadHook GCM envelope
    min_length = len(MAGIC_PREFIX) + NONCE_LENGTH + TAG_LENGTH
    if payload.startswith(MAGIC_PREFIX):
        if not settings.ENCRYPT_PAYLOADS_AT_REST and not _is_authentic_envelope(
            payload,
            purpose=purpose,
            aad=aad,
            allow_legacy_purpose_fallback=allow_legacy_purpose_fallback,
        ):
            # Encryption disabled: a DHG1-looking plaintext body is not an envelope.
            return payload
        if len(payload) < min_length:
            raise PayloadIntegrityError("Payload integrity check failed (truncated ciphertext envelope)")
        nonce = payload[len(MAGIC_PREFIX):len(MAGIC_PREFIX) + NONCE_LENGTH]
        ciphertext = payload[len(MAGIC_PREFIX) + NONCE_LENGTH:]
        last_exc: Optional[Exception] = None
        for candidate_purpose in _candidate_purposes(purpose, allow_legacy_purpose_fallback):
            try:
                return _get_cipher(candidate_purpose).decrypt(nonce, ciphertext, aad)
            except Exception as exc:
                last_exc = exc
        logger.critical(f"Integrity check failed for stored encrypted payload: {last_exc}")
        # Fail closed: never return corrupted or raw ciphertext downstream
        raise PayloadIntegrityError("Payload integrity check failed (corrupted or tampered ciphertext)") from last_exc

    # Unprefixed non-DHG1 blob: fail closed unless plaintext fallback is explicitly permitted.
    if not _effective_plaintext_fallback(allow_plaintext_fallback):
        raise PayloadIntegrityError(
            "Payload integrity check failed (missing DHG1 encryption envelope)"
        )
    return payload


def encrypt_value(
    value: Optional[str],
    *,
    purpose: Optional[str] = None,
    aad: Optional[bytes] = None,
) -> Optional[str]:
    """
    Encrypts a plaintext string value using AES-256-GCM.
    Returns hex-encoded encrypted payload envelope, or None if value is None/empty.
    """
    if value is None:
        return None
    val_str = value.strip()
    if not val_str:
        return None
    if not settings.ENCRYPT_PAYLOADS_AT_REST:
        # Stored as plaintext; decrypt_value returns non-envelope strings unchanged.
        return val_str
    encrypted_bytes = encrypt_payload(val_str.encode("utf-8"), purpose=purpose, aad=aad)
    return encrypted_bytes.hex()


def decrypt_value(
    value: Optional[Union[str, bytes]],
    *,
    purpose: Optional[str] = None,
    aad: Optional[bytes] = None,
    allow_plaintext_fallback: Optional[bool] = None,
    allow_legacy_purpose_fallback: Optional[bool] = None,
) -> Optional[str]:
    """
    Decrypts an AES-256-GCM encrypted value (hex-encoded string or raw bytes).
    Returns the decrypted UTF-8 plaintext string.
    Raises PayloadIntegrityError (a ValueError subclass) if decryption fails or
    authentication tag is invalid (fail-closed).
    Returns None if value is None.
    """
    if value is None:
        return None

    if isinstance(value, bytes):
        raw_bytes = value
    elif isinstance(value, str):
        val_str = value.strip()
        if not val_str:
            return None
        hex_magic = MAGIC_PREFIX.hex()
        if val_str.startswith(hex_magic):
            try:
                raw_bytes = bytes.fromhex(val_str)
            except ValueError as exc:
                raise PayloadIntegrityError(f"Corrupted hex encoding in encrypted envelope: {exc}") from exc
        else:
            if not _effective_plaintext_fallback(allow_plaintext_fallback):
                raise PayloadIntegrityError(
                    "Value integrity check failed (missing DHG1 encryption envelope)"
                )
            # Legacy plaintext (even if it happens to look like hex): unchanged.
            return val_str
    else:
        raise PayloadIntegrityError(f"Unsupported value type for decryption: {type(value)}")

    if not raw_bytes:
        return ""

    try:
        decrypted_bytes = decrypt_payload(
            raw_bytes,
            purpose=purpose,
            aad=aad,
            allow_plaintext_fallback=allow_plaintext_fallback,
            allow_legacy_purpose_fallback=allow_legacy_purpose_fallback,
        )
        return decrypted_bytes.decode("utf-8")
    except PayloadIntegrityError:
        raise
    except Exception as exc:
        logger.critical(f"Failed to decrypt value: {exc}", exc_info=True)
        raise PayloadIntegrityError(f"Failed to decrypt value: {exc}") from exc
