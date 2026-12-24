"""Reading a device off a request, without a dependency and without an address.

Two jobs, both small and both easy to get subtly wrong.

**The user agent.** Every parser library is a pile of regexes that goes stale;
this is a smaller pile that goes stale more slowly, because it only tries to
answer the three questions a console asks — which browser, which OS, is it a
phone — and gives up honestly on anything else rather than guessing. Order
matters throughout: Edge claims to be Chrome, Chrome claims to be Safari, and
almost everything claims to be Mozilla, so the checks run most-specific first.

**The address.** The full IP is never returned. IPv4 keeps three octets and
IPv6 keeps its first three groups, which is enough to see one broken office
network and not enough to identify a household. There is no flag to widen it:
the useful part of an address for this purpose is the network, and the part
that makes it personal data is the part being dropped.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

#: A user agent is attacker-controlled text that ends up in a database column
#: and, eventually, on a page. Length-capped here rather than at the column.
MAX_USER_AGENT = 512

# Checked in order. The first match wins, so a browser that impersonates
# another must appear before the one it impersonates.
_BROWSERS: Tuple[Tuple[str, str], ...] = (
    ("Edge", r"Edg(?:e|A|iOS)?/([\d.]+)"),
    ("Opera", r"OPR/([\d.]+)"),
    ("Samsung Internet", r"SamsungBrowser/([\d.]+)"),
    ("Vivaldi", r"Vivaldi/([\d.]+)"),
    ("Brave", r"Brave/([\d.]+)"),
    ("Firefox", r"(?:Firefox|FxiOS)/([\d.]+)"),
    # Chrome on iOS is CriOS and is really Safari's engine, but the person
    # chose Chrome and that is what a support conversation will call it.
    ("Chrome", r"(?:Chrome|CriOS|Chromium)/([\d.]+)"),
    ("Safari", r"Version/([\d.]+).*Safari"),
    ("Internet Explorer", r"(?:MSIE |rv:)([\d.]+).*Trident"),
)

_OPERATING_SYSTEMS: Tuple[Tuple[str, str], ...] = (
    # iPadOS reports as Macintosh from iPadOS 13, and is separated below by
    # touch support rather than by string, which is why iOS is checked first.
    ("iOS", r"(?:iPhone|iPad|iPod).*?OS ([\d_]+)"),
    ("Android", r"Android ([\d.]+)"),
    ("Windows", r"Windows NT ([\d.]+)"),
    ("macOS", r"Mac OS X ([\d_.]+)"),
    ("Chrome OS", r"CrOS \S+ ([\d.]+)"),
    ("Ubuntu", r"Ubuntu"),
    ("Linux", r"Linux"),
)

#: Windows reports a kernel version nobody recognises. The console shows what
#: the person would call it.
_WINDOWS_NAMES = {
    "10.0": "10/11",
    "6.3": "8.1",
    "6.2": "8",
    "6.1": "7",
}

_BOT = re.compile(
    r"bot|crawler|spider|crawling|slurp|curl/|wget/|python-requests|okhttp|"
    r"headless|lighthouse|pingdom|uptime|monitor|scrapy|axios/|go-http-client",
    re.I,
)
_MOBILE = re.compile(r"Mobile|iPhone|iPod|Android.*Mobile|Windows Phone", re.I)
_TABLET = re.compile(r"iPad|Tablet|PlayBook|Silk|Android(?!.*Mobile)", re.I)


def parse_user_agent(raw: Optional[str]) -> Dict[str, Optional[object]]:
    """Browser, OS and form factor from a user agent string.

    Never raises and never returns a partially-filled guess: a string it does
    not recognise comes back with None for every field, which a report can show
    as "unknown" honestly instead of filing under whatever matched loosest.
    """
    result: Dict[str, Optional[object]] = {
        "browser": None,
        "browser_version": None,
        "os": None,
        "os_version": None,
        "device_type": None,
        "is_bot": False,
    }
    if not raw:
        return result
    agent = str(raw)[:MAX_USER_AGENT]

    if _BOT.search(agent):
        # Named but not analysed. A crawler's "browser" is noise in every
        # report, and the useful fact is only that it was not a person.
        result["is_bot"] = True
        result["device_type"] = "bot"
        return result

    for name, pattern in _BROWSERS:
        match = re.search(pattern, agent)
        if match:
            result["browser"] = name
            result["browser_version"] = _major(match)
            break

    for name, pattern in _OPERATING_SYSTEMS:
        match = re.search(pattern, agent)
        if not match:
            continue
        version = _major(match)
        if name == "Windows" and version:
            # The captured group is the NT version, so the lookup uses the
            # full match rather than the major number alone.
            raw_version = match.group(1)
            version = _WINDOWS_NAMES.get(raw_version, raw_version)
        result["os"] = name
        result["os_version"] = (version or "").replace("_", ".") or None
        break

    if _MOBILE.search(agent):
        result["device_type"] = "mobile"
    elif _TABLET.search(agent):
        result["device_type"] = "tablet"
    elif result["os"]:
        result["device_type"] = "desktop"
    return result


def _major(match: "re.Match") -> Optional[str]:
    """The first two version components. A patch number is never asked about."""
    try:
        version = match.group(1)
    except IndexError:
        return None
    if not version:
        return None
    parts = re.split(r"[._]", version)
    return ".".join(parts[:2])[:24]


#: How much of an address is kept: `prefix` (default), `none` or `full`.
#:
#: An IP address identifies a household and is personal data under GDPR; a /24
#: (IPv4) or /48 (IPv6) prefix is enough to spot one broken office network and
#: not enough to name anybody. `none` keeps nothing at all.
#:
#: `full` keeps the whole address, and only for a visitor who agreed to
#: analytics: the device row that carries it is written for consenting people
#: alone (`ActivityRecorder._apply_consent` drops the rest). It is a deliberate
#: choice by the platform's controller and belongs in the DPIA. The older
#: `ANALYTICS_KEEP_FULL_IP=true` means `full`.
#:
#: It cannot be applied retroactively: rows written under `prefix` hold a
#: prefix, and the rest of the address is gone.
def ip_mode() -> str:
    raw = (os.getenv("ANALYTICS_IP_MODE", "") or "").strip().lower()
    if raw in ("prefix", "none", "full"):
        return raw
    if (os.getenv("ANALYTICS_KEEP_FULL_IP", "") or "").strip().lower() in ("1", "true", "yes"):
        return "full"
    return "prefix"


#: Kept for anything that still imports it; `ip_mode()` is what decides.
KEEP_FULL_IP = ip_mode() == "full"


def truncate_ip(raw: Optional[str], mode: Optional[str] = None) -> Optional[str]:
    """The network an address is on, nothing, or the address, per `ip_mode()`.

    By default IPv4 keeps its first three octets and IPv6 its first three
    groups, returned in a form that reads as deliberately incomplete
    (`81.4.127.0/24`) so nobody downstream mistakes it for an address.
    """
    mode = mode or ip_mode()
    if not raw or mode == "none":
        return None
    candidate = str(raw).strip()
    if not candidate:
        return None
    # An X-Forwarded-For carries the whole chain; the client is the first one.
    candidate = candidate.split(",")[0].strip()
    # A bracketed IPv6 with a port, or an IPv4 with a port.
    if candidate.startswith("["):
        candidate = candidate[1:].split("]", 1)[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if address.is_loopback or address.is_unspecified:
        return None
    if mode == "full":
        return str(address)
    try:
        if address.version == 4:
            return str(ipaddress.ip_network(f"{address}/24", strict=False))
        return str(ipaddress.ip_network(f"{address}/48", strict=False))
    except ValueError:
        return None


def country_from_headers(headers) -> Optional[str]:
    """A two-letter country from the header the ingress is trusted to set.

    Only one header, and only when the deployment names it in
    `ANALYTICS_TRUSTED_COUNTRY_HEADER` (e.g. `cf-ipcountry` behind Cloudflare).
    Reading every common geo header meant reading whatever the browser chose to
    send, because nothing in front of this platform sets or strips them. Unset
    means no header is believed; the local GeoIP database, if mounted, still
    answers from the address.
    """
    name = (os.getenv("ANALYTICS_TRUSTED_COUNTRY_HEADER", "") or "").strip().lower()
    if not name:
        return None
    value = headers.get(name)
    if not value:
        return None
    code = str(value).strip().upper()
    # "XX" and "T1" are what Cloudflare sends for unknown and for Tor.
    if len(code) == 2 and code.isalpha() and code not in ("XX", "T1"):
        return code
    return None


#: A local MaxMind GeoLite2 database, if one is mounted.
#:
#: Local on purpose. The obvious way to get a country is to call a free lookup
#: API, and that sends every visitor's IP address to a third party — which is a
#: transfer of personal data to another processor, needing a legal basis and a
#: line in the DPIA, to learn a two-letter code. A GeoLite2 file answers the
#: same question in-process, offline, for free.
#:
#: Falls back to nothing when the file is absent, so this is opt-in by mounting
#: it and setting GEOIP_DB_PATH.
GEOIP_DB_PATH = os.getenv("GEOIP_DB_PATH", "").strip()
_geoip_reader = None
_geoip_tried = False


def country_from_ip(raw: Optional[str]) -> Optional[str]:
    """A two-letter country for an address, from the local database.

    Returns None when no database is mounted, when the library is not
    installed, or when the address is not in it — all of which are ordinary,
    and none of which is worth failing a request over. The ingress header is
    always preferred; this is the fallback for a cluster whose ingress does not
    set one.
    """
    global _geoip_reader, _geoip_tried

    if not raw or not GEOIP_DB_PATH:
        return None
    if not _geoip_tried:
        _geoip_tried = True
        try:
            import geoip2.database

            _geoip_reader = geoip2.database.Reader(GEOIP_DB_PATH)
        except Exception:
            # Not installed, or the file is not where the variable says.
            logger.info("analytics.geoip_unavailable path=%s", GEOIP_DB_PATH)
            _geoip_reader = None
    if _geoip_reader is None:
        return None

    candidate = str(raw).split(",")[0].strip()
    if candidate.startswith("["):
        candidate = candidate[1:].split("]", 1)[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    try:
        code = _geoip_reader.country(candidate).country.iso_code
        return code.upper() if code else None
    except Exception:
        # A private address, or one the database does not cover.
        return None


def request_ip(request) -> Optional[str]:
    """The caller's address, before truncation, as far as it can be trusted.

    Never the first `X-Forwarded-For` entry: that is whatever the client wrote
    whenever a proxy appends rather than overwrites. The gateway's own
    `clientip.client_ip` (GW-9) decides — the socket peer, and the forwarded
    chain read from the right only through trusted proxies — so analytics and
    the IP rate limits agree on who is calling. Until that module is on this
    branch, `_resolve_client_ip` below is a copy of the same rule.
    """
    try:
        from clientip import client_ip as gateway_client_ip  # the gateway's (GW-9)
    except ImportError:
        gateway_client_ip = None
    try:
        if gateway_client_ip is not None:
            value = gateway_client_ip(request)
        else:
            peer = request.client.host if getattr(request, "client", None) else None
            value = _resolve_client_ip(peer, request.headers.get("x-forwarded-for"))
    except Exception:
        return None
    if not value or value == "unknown":
        return None
    return str(value)


# --- A copy of the gateway's `clientip.resolve` (branch fix/security-gateway-
# 2026-12-24, GW-9). Used only while that module is absent; delete this block
# once both branches are merged and `clientip` is importable everywhere.
_DEFAULT_TRUSTED_PROXIES = (
    "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128,fc00::/7"
)


def _trusted_networks():
    networks = []
    for part in os.getenv("TRUSTED_PROXY_CIDRS", _DEFAULT_TRUSTED_PROXIES).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return networks


def _parse_address(value: str):
    value = (value or "").strip().strip('"')
    if not value:
        return None
    if value.startswith("["):
        value = value[1:].split("]", 1)[0]
    elif value.count(":") == 1 and "." in value:
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted_proxy(address, networks) -> bool:
    return any(address in network for network in networks if address.version == network.version)


def _resolve_client_ip(peer: Optional[str], forwarded_for: Optional[str]) -> Optional[str]:
    """The client address: the peer, or through trusted proxies the right-most
    untrusted `X-Forwarded-For` hop (or exactly TRUSTED_PROXY_HOPS from the
    right, when the deployment sets it)."""
    peer_ip = _parse_address(peer or "")
    if peer_ip is None:
        return peer or None
    networks = _trusted_networks()
    if not _is_trusted_proxy(peer_ip, networks):
        return str(peer_ip)
    hops = [hop for hop in (_parse_address(p) for p in (forwarded_for or "").split(",")) if hop]
    if not hops:
        return str(peer_ip)
    raw_hops = (os.getenv("TRUSTED_PROXY_HOPS") or "").strip()
    if raw_hops.isdigit() and int(raw_hops) > 0:
        return str(hops[-min(int(raw_hops), len(hops))])
    for hop in reversed(hops):
        if not _is_trusted_proxy(hop, networks):
            return str(hop)
    return str(hops[0])
