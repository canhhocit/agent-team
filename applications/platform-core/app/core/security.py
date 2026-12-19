import secrets
from ipaddress import ip_address

from cryptography.fernet import Fernet
from fastapi import Header, HTTPException, Query, Request, status

from app.core.config import get_settings


def is_local_lite_browser_request(request: Request) -> bool:
    settings = get_settings()
    if not settings.database_url.startswith("sqlite") or settings.sandbox_mode != "local":
        return False

    client = request.client
    if client is None:
        return False
    try:
        if not ip_address(client.host).is_loopback:
            return False
    except ValueError:
        return False

    origin = request.headers.get("origin")
    if origin is not None:
        return origin.rstrip("/").lower() == str(request.base_url).rstrip("/").lower()
    return request.headers.get("sec-fetch-site") == "same-origin"


def verify_internal_token(
    request: Request,
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
    token: str | None = Query(default=None),
) -> None:
    """Ensure internal API calls come from trusted services or authenticated web sessions."""
    if is_local_lite_browser_request(request):
        return

    expected = get_settings().internal_api_token
    supplied = x_internal_token or token
    if not supplied or not secrets.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Internal-Token",
        )


def _get_fernet() -> Fernet:
    key = get_settings().fernet_secret_key
    if not key:
        raise RuntimeError("FERNET_SECRET_KEY is not configured")
    return Fernet(key.encode("utf-8"))


def encrypt_secret(plaintext: str) -> str:
    """Encrypt sensitive credentials (API keys, Git PAT) before storing in DB."""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt stored credentials for runtime use."""
    return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
