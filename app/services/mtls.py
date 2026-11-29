"""mTLS client credentials for deliveries to targets that require them.

The module validates a certificate and key pair, builds an SSLContext, and
caches one context per target. OpenSSL needs file paths, so the build stages
the PEM data in temporary files and deletes them at once. A target server
that requests a client certificate receives the configured certificate.
"""
import asyncio
from collections import OrderedDict
import hashlib
import logging
import os
import ssl
import tempfile
from typing import Callable, Dict, Optional, Tuple

from app.services.i18n import DEFAULT_LOCALE, t

logger = logging.getLogger(__name__)

_default_ssl_context: Optional[ssl.SSLContext] = None


def get_default_ssl_context() -> ssl.SSLContext:
    """Return a cached SSLContext that enforces TLS 1.2 or higher.

    Returns:
        Shared `ssl.SSLContext` configured for server certificate verification.
    """
    global _default_ssl_context
    if _default_ssl_context is None:
        ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        _default_ssl_context = ctx
    return _default_ssl_context


def validate_mtls_credentials(
    cert_pem: str,
    key_pem: str,
    ca_pem: Optional[str] = None,
    *,
    locale: str = DEFAULT_LOCALE,
) -> Tuple[bool, Optional[str]]:
    """Validate that an X.509 certificate and private key match and compile.

    Returns a tuple of (is_valid, error_message) localized for the given locale.
    """
    if not cert_pem or not cert_pem.strip():
        return False, t(locale, "errors.api.mtls_cert_empty")
    if not key_pem or not key_pem.strip():
        return False, t(locale, "errors.api.mtls_key_empty")

    if "-----BEGIN CERTIFICATE-----" not in cert_pem:
        return False, t(locale, "errors.api.mtls_cert_header_missing")

    # The OpenSSL loader cannot supply a passphrase here, so an encrypted
    # key cannot load. Reject it early with a clear message.
    if "-----BEGIN ENCRYPTED PRIVATE KEY-----" in key_pem:
        return False, t(locale, "errors.api.mtls_encrypted_key_unsupported")

    has_valid_key_header = any(
        h in key_pem
        for h in [
            "-----BEGIN RSA PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----",
            "-----BEGIN EC PRIVATE KEY-----",
        ]
    )
    if not has_valid_key_header:
        return False, t(locale, "errors.api.mtls_key_header_invalid")

    try:
        build_ssl_context(cert_pem=cert_pem, key_pem=key_pem, ca_pem=ca_pem)
        return True, None
    except ssl.SSLError as ssl_err:
        err_code = getattr(ssl_err, "code", None)
        if isinstance(err_code, str):
            err_params = getattr(ssl_err, "params", {}) or {}
            inner_msg = t(locale, err_code, **err_params)
        else:
            inner_msg = str(ssl_err)
        return False, t(locale, "errors.api.mtls_ssl_error", error=inner_msg)
    except Exception as exc:
        return False, t(locale, "errors.api.mtls_invalid_credentials", error=str(exc))


def build_ssl_context(
    cert_pem: str,
    key_pem: str,
    ca_pem: Optional[str] = None,
) -> ssl.SSLContext:
    """
    Build and compile an in-memory ssl.SSLContext presenting client certificates.

    Temporary files used for OpenSSL loading are immediately deleted.
    """
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    # 1. Load custom CA bundle in memory if provided
    if ca_pem and ca_pem.strip():
        try:
            ctx.load_verify_locations(cadata=ca_pem.strip())
        except Exception as e:
            ca_err = ssl.SSLError(f"Failed to load custom CA certificate: {e}")
            ca_err.code = "errors.api.mtls_ca_load_failed"  # type: ignore[attr-defined]
            ca_err.params = {"error": str(e)}  # type: ignore[attr-defined]
            raise ca_err

    # 2. Safely stage certificate and private key to temporary files for OpenSSL loader
    cert_path = None
    key_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".pem", encoding="utf-8") as f_cert:
            cert_path = f_cert.name
            f_cert.write(cert_pem.strip())

        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".key", encoding="utf-8") as f_key:
            key_path = f_key.name
            f_key.write(key_pem.strip())

        # Restrict the staged files to the owner. The key bytes are
        # secrets at rest, even for this short window.
        if os.name != "nt":
            try:
                os.chmod(cert_path, 0o600)
                os.chmod(key_path, 0o600)
            except OSError:
                pass

        # The callback returns an empty passphrase for unencrypted keys.
        # It stops OpenSSL from reading a passphrase from the terminal.
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path, password=lambda: b"")
    finally:
        if cert_path and os.path.exists(cert_path):
            try:
                os.unlink(cert_path)
            except OSError:
                pass
        if key_path and os.path.exists(key_path):
            try:
                os.unlink(key_path)
            except OSError:
                pass

    return ctx


class MTLSManager:
    """
    Manager for compiling and caching mTLS ssl.SSLContext instances.

    Caches compiled contexts in memory to eliminate per-request SSLContext instantiation overhead.

    The cache stores a hash of the PEM inputs next to each context. A hash
    mismatch means the endpoint rotated its certificate, so the manager
    rebuilds the context. Callers do not need an explicit invalidation step.
    """

    def __init__(self, max_entries: int = 256):
        self._max_entries = max(16, int(max_entries))
        self._cache: OrderedDict[str, Tuple[str, ssl.SSLContext]] = OrderedDict()

    def _get_cached(self, target_key: str, creds_hash: str) -> Optional[ssl.SSLContext]:
        cached = self._cache.get(target_key)
        if cached:
            cached_hash, cached_ctx = cached
            if cached_hash == creds_hash:
                self._cache.move_to_end(target_key)
                return cached_ctx
        return None

    def _put_cached(self, target_key: str, creds_hash: str, ctx: ssl.SSLContext) -> None:
        self._cache[target_key] = (creds_hash, ctx)
        self._cache.move_to_end(target_key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)

    def get_ssl_context(
        self,
        target_key: str,
        cert_pem: Optional[str],
        key_pem: Optional[str],
        ca_pem: Optional[str] = None,
    ) -> Optional[ssl.SSLContext]:
        """
        Get or build a cached ssl.SSLContext for a target.
        """
        if not cert_pem or not key_pem:
            return None

        # Compute hash of credentials to detect changes
        content = f"{cert_pem}:{key_pem}:{ca_pem or ''}"
        creds_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        cached_ctx = self._get_cached(target_key, creds_hash)
        if cached_ctx is not None:
            return cached_ctx

        # Compile new SSLContext and cache it
        try:
            ctx = build_ssl_context(cert_pem=cert_pem, key_pem=key_pem, ca_pem=ca_pem)
            self._put_cached(target_key, creds_hash, ctx)
            logger.info(f"Compiled and cached mTLS SSLContext for target {target_key}")
            return ctx
        except Exception as exc:
            logger.error(f"Failed to build mTLS SSLContext for {target_key}: {exc}")
            raise

    async def get_ssl_context_for_target(
        self,
        target_key: str,
        cert_pem: Optional[str],
        encrypted_key: Optional[bytes],
        ca_pem: Optional[str],
        decrypt_fn: Callable[[], Optional[str]],
    ) -> Optional[ssl.SSLContext]:
        """Get or build a cached SSLContext without decrypting the private key on cache hits.

        Includes a digest of PAYLOAD_ENCRYPTION_KEY and ENCRYPT_PAYLOADS_AT_REST so
        key-rotation or tampering still misses and fails closed via decrypt_fn().
        """
        if not cert_pem or not encrypted_key:
            return None

        from app.config import settings

        enc_key_digest = hashlib.sha256(
            f"{settings.PAYLOAD_ENCRYPTION_KEY}:{settings.ENCRYPT_PAYLOADS_AT_REST}".encode("utf-8")
        ).hexdigest()[:16]
        hasher = hashlib.sha256()
        hasher.update(cert_pem.encode("utf-8"))
        hasher.update(b":")
        hasher.update(encrypted_key)
        hasher.update(b":")
        hasher.update((ca_pem or "").encode("utf-8"))
        hasher.update(b":")
        hasher.update(enc_key_digest.encode("utf-8"))
        creds_hash = hasher.hexdigest()

        cached_ctx = self._get_cached(target_key, creds_hash)
        if cached_ctx is not None:
            return cached_ctx

        key_pem = decrypt_fn()
        if not key_pem:
            return None

        try:
            ctx = await asyncio.to_thread(
                build_ssl_context, cert_pem=cert_pem, key_pem=key_pem, ca_pem=ca_pem
            )
            self._put_cached(target_key, creds_hash, ctx)
            logger.info(f"Compiled and cached mTLS SSLContext for target {target_key}")
            return ctx
        except Exception as exc:
            logger.error(f"Failed to build mTLS SSLContext for {target_key}: {exc}")
            raise

    def invalidate(self, target_key: str) -> None:
        """Invalidate cached context when endpoint or destination credentials change."""
        self._cache.pop(target_key, None)

    def clear(self) -> None:
        """Clear all cached SSLContext objects."""
        self._cache.clear()


# Global singleton instance
mtls_manager = MTLSManager()
