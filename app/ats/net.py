"""Outbound network for ATS providers.

Nothing here fetches a URL a user supplied. A job link is only ever parsed into
short tokens (see each adapter's detect), and the request URL is then built on a
fixed provider host. assert_allowed() is the second lock: https only, an exact host
from the allowlist for that provider, the default port, no credentials in the URL,
and no redirects followed (a 3xx is a failure, never a hop to another host)."""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

ALLOWED_HOSTS: dict[str, frozenset[str]] = {
    "greenhouse": frozenset({"boards-api.greenhouse.io"}),
    "lever": frozenset({"api.lever.co"}),
    "ashby": frozenset({"api.ashbyhq.com"}),
}
MAX_RESPONSE_BYTES = 2_000_000
CONNECT_TIMEOUT, READ_TIMEOUT = 5.0, 25.0


class BlockedHost(Exception):
    pass


class NotSent(Exception):
    """The request never left this machine (DNS, connect, TLS). Safe to try again."""


class MaybeSent(Exception):
    """The request may have reached the provider (read timeout, connection dropped
    mid response). The outcome is unknown; never retry blindly."""


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)
    text: str = ""

    def json(self):
        import json
        try:
            return json.loads(self.text)
        except ValueError:
            return None


def assert_allowed(provider: str, url: str) -> None:
    p = urlsplit(url)
    if p.scheme != "https" or p.username or p.password or (p.port not in (None, 443)):
        raise BlockedHost("scheme, port or credentials")
    if (p.hostname or "").lower() not in ALLOWED_HOSTS.get(provider, frozenset()):
        raise BlockedHost("host not allowed")


def _resolves_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


class HttpTransport:
    """The real transport. Tests replace it with a fake (set_transport)."""

    async def request(self, provider: str, method: str, url: str, *, headers=None, params=None, data=None,
                      files=None, json=None) -> Response:
        assert_allowed(provider, url)
        if not _resolves_public(urlsplit(url).hostname):
            raise BlockedHost("host does not resolve to a public address")
        timeout = httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT)
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                r = await client.request(method, url, headers=headers, params=params, data=data, files=files, json=json)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            raise NotSent(type(e).__name__) from None          # never include the URL: it can carry a key
        except httpx.HTTPError as e:
            raise MaybeSent(type(e).__name__) from None
        return Response(r.status_code, dict(r.headers), r.text[:MAX_RESPONSE_BYTES])


_transport = HttpTransport()


def set_transport(t) -> None:
    global _transport
    _transport = t


def transport():
    return _transport
