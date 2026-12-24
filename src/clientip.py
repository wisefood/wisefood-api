"""The client's IP address, as far as it can be trusted (GW-9).

Rate limits on anonymous routes (guest creation, unsubscribe) and the consent
ledger's audit IP used the FIRST `X-Forwarded-For` entry. That entry is
whatever the client put there whenever a proxy appends rather than
overwrites, so a client could pick a fresh IP per request and walk straight
through every per-IP limit.

The rule here is the standard one: start from the socket peer. Only if the
peer is a trusted proxy is `X-Forwarded-For` read at all, and then from the
right: each hop a trusted proxy appended is skipped, and the first address that
is not a trusted proxy is the client. Entries left of it were written by
someone we do not trust and are ignored.

Trusted proxies are TRUSTED_PROXY_CIDRS (default: the private ranges, which is
where the cluster's ingress controller and pods live). TRUSTED_PROXY_HOPS, if
set, instead takes the address exactly that many hops from the right, for a
deployment that knows its proxy chain length.
"""

from __future__ import annotations

import ipaddress
import os
from functools import lru_cache
from typing import List, Optional, Tuple

_DEFAULT_TRUSTED = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128,fc00::/7"


@lru_cache(maxsize=8)
def _networks(raw: str) -> Tuple[ipaddress._BaseNetwork, ...]:
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def trusted_networks() -> Tuple[ipaddress._BaseNetwork, ...]:
    return _networks(os.getenv("TRUSTED_PROXY_CIDRS", _DEFAULT_TRUSTED))


def _parse(value: str) -> Optional[ipaddress._BaseAddress]:
    value = (value or "").strip().strip('"')
    if not value:
        return None
    # "[2001:db8::1]:443" or "203.0.113.7:51234"
    if value.startswith("["):
        value = value[1:].split("]", 1)[0]
    elif value.count(":") == 1 and "." in value:
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _trusted(ip: ipaddress._BaseAddress) -> bool:
    return any(ip in network for network in trusted_networks() if ip.version == network.version)


def resolve(peer: Optional[str], forwarded_for: Optional[str]) -> Optional[str]:
    """The client address from the socket peer and the XFF header value."""
    peer_ip = _parse(peer or "")
    if peer_ip is None:
        return peer or None
    if not _trusted(peer_ip):
        return str(peer_ip)

    hops: List[ipaddress._BaseAddress] = []
    for part in (forwarded_for or "").split(","):
        parsed = _parse(part)
        if parsed is not None:
            hops.append(parsed)
    if not hops:
        return str(peer_ip)

    raw_hops = (os.getenv("TRUSTED_PROXY_HOPS") or "").strip()
    if raw_hops.isdigit() and int(raw_hops) > 0:
        index = min(int(raw_hops), len(hops))
        return str(hops[-index])

    for hop in reversed(hops):
        if not _trusted(hop):
            return str(hop)
    # Every hop is a trusted (internal) address: an in-cluster caller.
    return str(hops[0])


def client_ip(request) -> Optional[str]:
    """`resolve` for a Starlette request."""
    peer = request.client.host if getattr(request, "client", None) else None
    return resolve(peer, request.headers.get("x-forwarded-for"))
