"""OAuth 2.0 sign-in service for GitHub and Google.

Signs and verifies CSRF state tokens, builds provider authorization URLs, and
exchanges authorization codes for user profiles with verified email addresses.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Optional, Dict, Any
from urllib.parse import quote, urlparse

from app.config import settings
from app.services.auth import _derive_auth_key
from app.services.http_pool import get_saas_http_client

logger = logging.getLogger(__name__)


def is_oauth_configured(provider: str) -> bool:
    """Check if the given OAuth provider has client credentials configured."""
    p = provider.lower().strip()
    if p == "github":
        return bool(
            (settings.GITHUB_CLIENT_ID or "").strip()
            and (settings.GITHUB_CLIENT_SECRET or "").strip()
        )
    if p == "google":
        return bool(
            (settings.GOOGLE_CLIENT_ID or "").strip()
            and (settings.GOOGLE_CLIENT_SECRET or "").strip()
        )
    return False


def sanitize_redirect_path(target: Optional[str]) -> str:
    """Allow only same-origin relative paths starting with a single slash.

    Control characters, a backslash, a scheme, or a leading double slash can
    send a browser to another origin. Each check rejects one such trick.
    """
    if not target or not isinstance(target, str):
        return "/dashboard"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target) or "\\" in target:
        return "/dashboard"
    cleaned = target.strip()
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return "/dashboard"
    if ":" in cleaned.split("/", 2)[1]:
        return "/dashboard"
    parsed = urlparse(cleaned)
    if parsed.scheme or parsed.netloc:
        return "/dashboard"
    # Re-anchor to a constant root prefix. Accepted paths already have exactly
    # one leading slash, so this is identity for valid inputs. It also makes
    # the result always a single same-origin relative path.
    return "/" + cleaned.lstrip("/")


def create_oauth_state(
    provider: str,
    redirect_to: str = "/dashboard",
    nonce: Optional[str] = None,
    link_user_id: Optional[str] = None,
    plan: Optional[str] = None,
) -> str:
    """Create a signed HMAC state parameter to protect against CSRF attacks.

    The HMAC key comes from _derive_auth_key, so a leaked database alone cannot
    forge state. The expiry caps the replay window at 10 minutes. The optional
    link_user_id binds the state to an account link flow.
    """
    payload: Dict[str, Any] = {
        "provider": provider.lower().strip(),
        "redirect": sanitize_redirect_path(redirect_to),
        "nonce": nonce or secrets.token_hex(16),
        "exp": int(time.time()) + 600,  # 10 minute expiration
    }
    if link_user_id:
        payload["link_user_id"] = link_user_id
    if plan == "pro":
        payload["plan"] = "pro"
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")
    sig = hmac.new(
        key=_derive_auth_key("oauth_state"),
        msg=b64.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"{b64}.{sig}"


def verify_oauth_state(state: str, expected_provider: str) -> Optional[Dict[str, Any]]:
    """Verify state token signature and expiration.

    compare_digest keeps the signature check constant time. Any parse error or
    wrong provider returns None, so a forged state cannot reach the callback.
    """
    try:
        parts = state.split(".")
        if len(parts) != 2:
            return None
        b64, sig = parts
        expected_sig = hmac.new(
            key=_derive_auth_key("oauth_state"),
            msg=b64.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()
        if not secrets.compare_digest(sig, expected_sig):
            return None

        padding = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + padding).decode("utf-8"))
        if data.get("provider") != expected_provider.lower().strip():
            return None
        if data.get("exp", 0) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def get_oauth_authorization_url(provider: str, state: str, redirect_uri: str) -> str:
    """Construct the external provider authorization URL."""
    p = provider.lower().strip()
    encoded_redirect = quote(redirect_uri, safe="")
    encoded_state = quote(state, safe="")

    if p == "github":
        client_id = settings.GITHUB_CLIENT_ID or ""
        return (
            f"https://github.com/login/oauth/authorize"
            f"?client_id={client_id}&redirect_uri={encoded_redirect}&scope=user:email&state={encoded_state}"
        )
    elif p == "google":
        client_id = settings.GOOGLE_CLIENT_ID or ""
        return (
            f"https://accounts.google.com/o/oauth2/v2/auth"
            f"?client_id={client_id}&redirect_uri={encoded_redirect}"
            f"&response_type=code&scope=openid%20email%20profile&state={encoded_state}&access_type=online"
        )
    raise ValueError(f"Unsupported OAuth provider: {provider}")


async def exchange_github_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    """Exchange a GitHub authorization code for user profile and verified email."""
    token_url = "https://github.com/login/oauth/access_token"
    async with get_saas_http_client("oauth", timeout=10.0) as client:
        # 1. Exchange code for access token
        resp = await client.post(
            token_url,
            data={
                "client_id": settings.GITHUB_CLIENT_ID,
                "client_secret": settings.GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise ValueError(f"GitHub token exchange failed: HTTP {resp.status_code}")
        token_data = resp.json()
        # GitHub can answer HTTP 200 with an error body, so the token field is
        # the real success signal, not the status code alone.
        access_token = token_data.get("access_token")
        if not access_token:
            err_desc = token_data.get("error_description") or "Missing access token in GitHub response"
            raise ValueError(err_desc)

        # 2 & 3. Fetch user profile and verified emails concurrently
        auth_header = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        user_resp, email_resp = await asyncio.gather(
            client.get("https://api.github.com/user", headers=auth_header),
            client.get("https://api.github.com/user/emails", headers=auth_header),
        )
        if user_resp.status_code != 200:
            raise ValueError("Failed to retrieve user profile from GitHub")
        user_info = user_resp.json()
        github_user_id = str(user_info.get("id"))
        display_name = user_info.get("name") or user_info.get("login")

        verified_email = None
        if email_resp.status_code == 200:
            emails = email_resp.json()
            for e in emails:
                if e.get("verified") and e.get("primary"):
                    verified_email = e.get("email")
                    break
            if not verified_email:
                for e in emails:
                    if e.get("verified"):
                        verified_email = e.get("email")
                        break

        # Strict security: Only accept verified email addresses from the user/emails endpoint.
        # Never fall back to user_info.get("email"), which contains unverified profile text.
        # Sign-in matches on the email, so an unverified address could attach the
        # GitHub profile to another user's account.
        if not verified_email:
            raise ValueError("GitHub account has no verified email address.")

        return {
            "provider": "github",
            "provider_user_id": github_user_id,
            "email": verified_email.lower().strip(),
            "name": display_name,
        }


async def exchange_google_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    """Exchange a Google authorization code for verified user info."""
    token_url = "https://oauth2.googleapis.com/token"
    async with get_saas_http_client("oauth", timeout=10.0) as client:
        # 1. Exchange code for tokens
        resp = await client.post(
            token_url,
            data={
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if resp.status_code != 200:
            raise ValueError(f"Google token exchange failed: HTTP {resp.status_code}")
        token_data = resp.json()
        access_token = token_data.get("access_token")
        if not access_token:
            raise ValueError("Missing access token in Google response.")

        # 2. Fetch OIDC user info
        user_resp = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if user_resp.status_code != 200:
            raise ValueError("Failed to retrieve user info from Google.")
        user_info = user_resp.json()

        # Strict security requirement: email must be verified by Google
        if not user_info.get("email_verified"):
            raise ValueError("Google account email address is not verified.")

        return {
            "provider": "google",
            "provider_user_id": str(user_info.get("sub")),
            "email": user_info.get("email", "").lower().strip(),
            "name": user_info.get("name"),
        }
