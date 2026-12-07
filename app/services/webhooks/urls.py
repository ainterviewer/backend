"""Which webhook URLs we will send to.

A webhook URL is a request we make, from inside our network, to wherever a
folder admin says: without a check it is a way to reach the proxy, the
frontend or a cloud metadata service. So a URL must be https with a host that
resolves only to public addresses, and the check is made twice: when the URL
is saved, and again for every send, connecting to the very address that was
checked, because the name can be re-pointed in between.
"""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

from ...settings import app_settings


class UnsafeWebhookUrl(ValueError):
    """A URL we will not send to, with the reason as its message."""


def _allow_private() -> bool:
    return app_settings.services.webhooks.allow_private_urls


def is_public_address(address: str) -> bool:
    """Whether an IP address is on the public internet: not loopback,
    private, link-local, shared (CGNAT), multicast, reserved or unspecified,
    including those written as IPv4-mapped IPv6."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def parse_webhook_url(url: str) -> tuple[str, int]:
    """Check a URL's form and return its host and port; resolves nothing.

    Raises `UnsafeWebhookUrl`.
    """
    parts = urlsplit(url)
    allowed = ("https", "http") if _allow_private() else ("https",)
    if parts.scheme not in allowed:
        raise UnsafeWebhookUrl("A webhook URL must use https.")
    if parts.username or parts.password:
        raise UnsafeWebhookUrl("A webhook URL may not contain credentials.")
    try:
        host, port = parts.hostname, parts.port
    except ValueError as error:
        raise UnsafeWebhookUrl("The webhook URL's port is not valid.") from error
    if not host:
        raise UnsafeWebhookUrl("A webhook URL must name a host.")
    return host, port or (443 if parts.scheme == "https" else 80)


def _check_addresses(host: str, addresses: list[str]) -> list[str]:
    if not addresses:
        raise UnsafeWebhookUrl(f"{host} does not resolve.")
    if not _allow_private():
        for address in addresses:
            if not is_public_address(address):
                raise UnsafeWebhookUrl(
                    f"{host} resolves to {address}, which is not a public address."
                )
    return addresses


def _addresses(infos) -> list[str]:
    # In the resolver's order, without duplicates.
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def validate_webhook_url(url: str) -> str:
    """Check a URL before it is saved: its form, and that its host resolves
    to public addresses only. Returns it; raises `UnsafeWebhookUrl`."""
    host, port = parse_webhook_url(url)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise UnsafeWebhookUrl(f"{host} does not resolve.") from error
    _check_addresses(host, _addresses(infos))
    return url


async def resolve_for_send(url: str) -> tuple[str, list[str]]:
    """The host to send to and the addresses to connect to, in the
    resolver's order, all checked now.

    Raises `UnsafeWebhookUrl` for a URL that is no longer safe, and `OSError`
    when the name does not resolve at the moment, which is worth retrying.
    """
    host, port = parse_webhook_url(url)
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return host, _check_addresses(host, _addresses(infos))
