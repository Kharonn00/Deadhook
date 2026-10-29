import hashlib
import logging
import os
from typing import Optional
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings

logger = logging.getLogger(__name__)

# Magic prefix to identify DeadHook AES-256-GCM v1 encrypted blobs
MAGIC_PREFIX = b"DHG1"
NONCE_LENGTH = 12
TAG_LENGTH = 16


def _derive_key() -> bytes:
    """
    Derives a 256-bit (32-byte) key for AES-GCM.
    Uses PAYLOAD_ENCRYPTION_KEY if provided, otherwise derives via SHA-256 from SECRET_KEY.
    """
    if settings.PAYLOAD_ENCRYPTION_KEY:
        custom_key = settings.PAYLOAD_ENCRYPTION_KEY.strip()
        if len(custom_key) == 64:  # Hex-encoded 32-byte key
            return bytes.fromhex(custom_key)
        key_bytes = custom_key.encode("utf-8")
        if len(key_bytes) == 32:
            return key_bytes
        return hashlib.sha256(key_bytes).digest()

    salt = b"deadhook_aes256_gcm_payload_v1:"
    return hashlib.sha256(salt + settings.SECRET_KEY.encode("utf-8")).digest()


_cached_cipher: Optional[AESGCM] = None


def _get_cipher() -> AESGCM:
    global _cached_cipher
    if _cached_cipher is None:
        _cached_cipher = AESGCM(_derive_key())
    return _cached_cipher


def encrypt_payload(payload: bytes) -> bytes:
    """
    Encrypts raw bytes using AES-256-GCM authenticated encryption.
    Returns format: MAGIC_PREFIX (4B) + Nonce (12B) + Ciphertext + Tag (16B).
    """
    if not settings.ENCRYPT_PAYLOADS_AT_REST:
        return payload

    if not payload:
        return payload

    # Avoid double encryption
    if payload.startswith(MAGIC_PREFIX) and len(payload) >= (len(MAGIC_PREFIX) + NONCE_LENGTH + TAG_LENGTH):
        return payload

    try:
        cipher = _get_cipher()
        nonce = os.urandom(NONCE_LENGTH)
        ciphertext = cipher.encrypt(nonce, payload, None)
        return MAGIC_PREFIX + nonce + ciphertext
    except Exception as exc:
        logger.error(f"Failed to encrypt payload at rest: {exc}")
        # In case of encryption failure, return raw payload so data is not lost
        return payload


def decrypt_payload(payload: bytes) -> bytes:
    """
    Decrypts an AES-256-GCM encrypted payload.
    If the payload is not encrypted (e.g. legacy row), returns it untouched.
    """
    if not payload:
        return b""

    # Check if this blob has the DeadHook GCM envelope
    min_length = len(MAGIC_PREFIX) + NONCE_LENGTH + TAG_LENGTH
    if not (payload.startswith(MAGIC_PREFIX) and len(payload) >= min_length):
        # Legacy or plaintext payload
        return payload

    try:
        cipher = _get_cipher()
        nonce = payload[len(MAGIC_PREFIX):len(MAGIC_PREFIX) + NONCE_LENGTH]
        ciphertext = payload[len(MAGIC_PREFIX) + NONCE_LENGTH:]
        return cipher.decrypt(nonce, ciphertext, None)
    except Exception as exc:
        logger.error(f"Failed to decrypt payload with current key: {exc}")
        # Return raw payload so downstream processes can attempt fallback
        return payload
