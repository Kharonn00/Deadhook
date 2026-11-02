import datetime
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.models import Endpoint, WebhookEvent, EventStatus, EndpointDestination
from app.services.mtls import (
    mtls_manager,
    validate_mtls_credentials,
    build_ssl_context,
)
from app.services.dispatcher import dispatch_event


@pytest.fixture(scope="module")
def mtls_test_credentials():
    """Generates an in-memory RSA keypair and self-signed certificate for testing."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    # Mismatched key
    key2 = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    mismatched_key_pem = key2.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DeadHook Test"),
        x509.NameAttribute(NameOID.COMMON_NAME, "client.deadhook.local"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")

    return cert_pem, key_pem, mismatched_key_pem


def test_validate_mtls_credentials_success(mtls_test_credentials):
    """Verify valid X.509 certificate and matching private key pass validation."""
    cert_pem, key_pem, _ = mtls_test_credentials
    valid, err = validate_mtls_credentials(cert_pem, key_pem)
    assert valid is True
    assert err is None


def test_validate_mtls_credentials_mismatched_key(mtls_test_credentials):
    """Verify cryptographic rejection when private key does not match public certificate."""
    cert_pem, _, mismatched_key_pem = mtls_test_credentials
    valid, err = validate_mtls_credentials(cert_pem, mismatched_key_pem)
    assert valid is False
    assert err is not None
    assert "mismatch" in err.lower() or "validation failed" in err.lower() or "ssl" in err.lower()


def test_validate_mtls_credentials_malformed_inputs():
    """Verify validation rejects empty or malformed PEM inputs."""
    valid, err = validate_mtls_credentials("", "")
    assert valid is False
    assert "empty" in err.lower()

    valid, err = validate_mtls_credentials("not a cert", "-----BEGIN PRIVATE KEY-----")
    assert valid is False
    assert "BEGIN CERTIFICATE" in err

    valid, err = validate_mtls_credentials("-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----", "not a key")
    assert valid is False
    assert "PEM header" in err


def test_build_ssl_context_compilation(mtls_test_credentials):
    """Verify build_ssl_context compiles a valid SSLContext with client certificate loaded."""
    cert_pem, key_pem, _ = mtls_test_credentials
    ctx = build_ssl_context(cert_pem, key_pem)
    assert ctx is not None


def test_mtls_manager_caching(mtls_test_credentials):
    """Verify MTLSManager caches compiled SSLContext instances across identical calls."""
    cert_pem, key_pem, _ = mtls_test_credentials
    target_key = "ep_test_cache_target"
    mtls_manager.invalidate(target_key)

    ctx1 = mtls_manager.get_ssl_context(target_key, cert_pem, key_pem)
    assert ctx1 is not None

    # Second call returns identical in-memory instance
    ctx2 = mtls_manager.get_ssl_context(target_key, cert_pem, key_pem)
    assert ctx1 is ctx2

    # Invalidation removes from cache
    mtls_manager.invalidate(target_key)
    ctx3 = mtls_manager.get_ssl_context(target_key, cert_pem, key_pem)
    assert ctx3 is not None
    assert ctx1 is not ctx3

    mtls_manager.invalidate(target_key)


@pytest.mark.asyncio
async def test_endpoint_mtls_encryption_at_rest(setup_test_db, mtls_test_credentials):
    """Verify endpoint client private keys are encrypted with AES-256-GCM at rest."""
    from app import database

    cert_pem, key_pem, _ = mtls_test_credentials

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="mTLS Banking Target",
            slug="banking-target",
            target_url="https://core-banking.internal.bank/webhook",
            mtls_enabled=True,
            mtls_certificate_pem=cert_pem,
        )
        ep.mtls_private_key = key_pem
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        # Raw column must be encrypted bytes, not plaintext PEM string
        assert ep.mtls_private_key_encrypted is not None
        assert isinstance(ep.mtls_private_key_encrypted, bytes)
        assert b"BEGIN RSA PRIVATE KEY" not in ep.mtls_private_key_encrypted
        assert b"BEGIN PRIVATE KEY" not in ep.mtls_private_key_encrypted

        # Getter transparently decrypts
        assert ep.mtls_private_key == key_pem


@pytest.mark.asyncio
async def test_mtls_api_validation_endpoint(auth_client, mtls_test_credentials):
    """Verify POST /api/mtls/validate route."""
    cert_pem, key_pem, mismatched_key_pem = mtls_test_credentials

    # 1. Valid pair
    res_valid = await auth_client.post(
        "/api/mtls/validate",
        json={"certificate_pem": cert_pem, "private_key_pem": key_pem},
    )
    assert res_valid.status_code == 200
    data_valid = res_valid.json()
    assert data_valid["valid"] is True
    assert data_valid["error"] is None

    # 2. Mismatched pair
    res_mismatch = await auth_client.post(
        "/api/mtls/validate",
        json={"certificate_pem": cert_pem, "private_key_pem": mismatched_key_pem},
    )
    assert res_mismatch.status_code == 200
    data_mismatch = res_mismatch.json()
    assert data_mismatch["valid"] is False
    assert data_mismatch["error"] is not None


@pytest.mark.asyncio
async def test_endpoint_crud_with_mtls(auth_client, setup_test_db, mtls_test_credentials):
    """Verify endpoint creation and response masking of mTLS private keys."""
    cert_pem, key_pem, _ = mtls_test_credentials

    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Enterprise mTLS Endpoint",
            "slug": "enterprise-mtls",
            "target_url": "https://api.enterprise.corp/events",
            "mtls_enabled": True,
            "mtls_certificate_pem": cert_pem,
            "mtls_private_key": key_pem,
        },
    )
    assert create_res.status_code == 201
    created_data = create_res.json()
    assert created_data["mtls_enabled"] is True
    assert created_data["has_mtls_certificate"] is True
    assert created_data["has_mtls_private_key"] is True
    # Private key must NEVER be exposed in JSON response!
    assert "mtls_private_key" not in created_data or created_data.get("mtls_private_key") is None

    # Read back endpoint
    ep_id = created_data["id"]
    get_res = await auth_client.get(f"/api/endpoints/{ep_id}")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert get_data["has_mtls_private_key"] is True
    assert "mtls_private_key" not in get_data or get_data.get("mtls_private_key") is None
