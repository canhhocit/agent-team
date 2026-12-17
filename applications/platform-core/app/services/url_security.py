import asyncio
import ipaddress
import socket
from urllib.parse import urlparse


class PublicURLValidationError(ValueError):
    """Raised when a remote URL can target a non-public network address."""


def validate_public_https_url(value: str | None) -> str:
    if not isinstance(value, str):
        raise PublicURLValidationError("Remote MCP endpoints must use a public HTTPS URL.")
    normalized = value.strip()
    try:
        parsed = urlparse(normalized)
    except ValueError as exc:
        raise PublicURLValidationError(
            "Remote MCP endpoints must use a public HTTPS URL."
        ) from exc
    try:
        port = parsed.port
    except ValueError as exc:
        raise PublicURLValidationError(
            "Remote MCP endpoints must use a public HTTPS URL."
        ) from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise PublicURLValidationError("Remote MCP endpoints must use a public HTTPS URL.")
    host = parsed.hostname.rstrip(".").casefold()
    if (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        raise PublicURLValidationError("Local and private URLs are not allowed.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise PublicURLValidationError("Local and private URLs are not allowed.")
    return normalized


async def assert_public_host(
    value: str,
    *,
    transport=None,
    timeout_seconds: float = 10,
) -> None:
    if transport is not None:
        return
    host = urlparse(value).hostname or ""
    try:
        addresses = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo,
                host,
                443,
                0,
                socket.SOCK_STREAM,
            ),
            timeout=timeout_seconds,
        )
    except (OSError, TimeoutError) as exc:
        raise PublicURLValidationError(
            f"Could not resolve public URL host: {host}"
        ) from exc
    if not addresses or any(
        not ipaddress.ip_address(item[4][0]).is_global for item in addresses
    ):
        raise PublicURLValidationError("Local and private URLs are not allowed.")
