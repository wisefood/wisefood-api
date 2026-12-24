"""`/images/preview` is not an open SSRF proxy any more (GW-2).

What used to be wrong, one test (or table) each: anyone could call it; DNS was
resolved twice (rebinding); redirects were followed before the check; CGNAT
was not blocked; the whole download was read before the size check; any image
format was decoded; and the error text told the caller the internal target's
HTTP status.
"""
import io
import socket
import sys
import time

import httpx
import pytest
from PIL import Image

sys.path.insert(0, "src")

from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402

PUBLIC = "93.184.216.34"


def _service():
    import main  # noqa: F401  (the service's import order)
    from api.v1.images import ImageStorageService

    return ImageStorageService


def _png(size=(32, 24), fmt="PNG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, format=fmt)
    return buffer.getvalue()


def _resolver(monkeypatch, table):
    """Answer getaddrinfo from `table` (name -> [ip, ...]) and count lookups."""
    lookups = []

    def fake(host, port, *args, **kwargs):
        lookups.append(host)
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in table[host]
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return lookups


def _transport(monkeypatch, handler):
    """Route the preview client through a mock transport, recording requests."""
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(record), follow_redirects=False)
    monkeypatch.setattr(_service(), "_preview_http", client)
    return seen


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    import main  # noqa: F401  (the service's import order)
    from api.v1 import images

    monkeypatch.setattr(images.IMAGE_CACHE, "get", lambda key: None)
    monkeypatch.setattr(images.IMAGE_CACHE, "set", lambda *a, **k: None)


@pytest.mark.parametrize("address,public", [
    ("127.0.0.1", False),
    ("10.244.1.7", False),
    ("172.16.0.1", False),
    ("192.168.1.1", False),
    ("100.64.0.1", False),          # CGNAT, which is_private does not cover
    ("169.254.169.254", False),     # cloud metadata
    ("224.0.0.1", False),           # multicast is_global says True for
    ("0.0.0.0", False),
    ("255.255.255.255", False),
    ("::1", False),
    ("fe80::1", False),
    ("fc00::1", False),
    ("::ffff:10.0.0.1", False),     # IPv4-mapped
    ("2002:a00:1::1", False),       # 6to4 around 10.0.0.1
    ("64:ff9b::a00:1", False),      # NAT64 around 10.0.0.1
    ("93.184.216.34", True),
    ("2606:4700::1111", True),
])
def test_only_public_unicast_addresses_pass(address, public):
    import ipaddress

    assert _service()._is_public_ip(ipaddress.ip_address(address)) is public


def test_a_name_with_any_internal_answer_is_refused(monkeypatch):
    from exceptions import DataError

    _resolver(monkeypatch, {"mixed.example": [PUBLIC, "10.0.0.9"]})
    with pytest.raises(DataError):
        _service()._vet_url("https://mixed.example/a.jpg")


@pytest.mark.parametrize("url", [
    "http://user:pw@img.example/a.jpg",
    "http://img.example:22/a.jpg",
    "ftp://img.example/a.jpg",
    "file:///etc/passwd",
])
def test_odd_urls_are_refused_before_any_lookup(monkeypatch, url):
    from exceptions import DataError

    lookups = _resolver(monkeypatch, {"img.example": [PUBLIC]})
    with pytest.raises(DataError):
        _service()._vet_url(url)
    assert lookups == []


def test_the_connection_goes_to_the_vetted_address_with_one_lookup(monkeypatch):
    lookups = _resolver(monkeypatch, {"img.example": [PUBLIC]})
    seen = _transport(monkeypatch, lambda r: httpx.Response(
        200, headers={"content-type": "image/png"}, content=_png()))

    out = _service()().get_preview("https://img.example/photos/a.png?x=1#frag", 160)

    assert out["content_type"] in {"image/webp", "image/jpeg"}
    assert lookups == ["img.example"]
    request = seen[0]
    assert request.url.host == PUBLIC
    assert request.url.path == "/photos/a.png" and request.url.query == b"x=1"
    assert request.headers["host"] == "img.example"
    assert request.extensions.get("sni_hostname") == "img.example"


def test_a_redirect_into_the_cluster_is_never_requested(monkeypatch):
    from exceptions import NotFoundError

    _resolver(monkeypatch, {"img.example": [PUBLIC], "internal.example": ["10.96.0.10"]})

    def handler(request):
        return httpx.Response(302, headers={"location": "http://internal.example/admin"})

    seen = _transport(monkeypatch, handler)
    with pytest.raises(NotFoundError) as raised:
        _service()().get_preview("https://img.example/a.png", 160)
    assert raised.value.detail == "Image preview unavailable"
    assert [r.url.host for r in seen] == [PUBLIC]


def test_redirects_stop_after_three_hops(monkeypatch):
    from exceptions import NotFoundError

    _resolver(monkeypatch, {"img.example": [PUBLIC]})
    seen = _transport(monkeypatch, lambda r: httpx.Response(
        302, headers={"location": "https://img.example/again"}))
    with pytest.raises(NotFoundError):
        _service()().get_preview("https://img.example/a.png", 160)
    assert len(seen) == 4


def test_the_upstream_status_never_reaches_the_caller(monkeypatch):
    from exceptions import NotFoundError

    _resolver(monkeypatch, {"img.example": [PUBLIC]})
    _transport(monkeypatch, lambda r: httpx.Response(404, text="nope"))
    with pytest.raises(NotFoundError) as raised:
        _service()().get_preview("https://img.example/a.png", 160)
    assert "404" not in raised.value.detail


def test_the_download_is_capped_while_it_streams(monkeypatch):
    from exceptions import NotFoundError

    monkeypatch.setattr(_service(), "PREVIEW_MAX_SOURCE_BYTES", 1000)
    _resolver(monkeypatch, {"img.example": [PUBLIC]})

    def endless():
        for _ in range(100):
            yield b"\x00" * 500

    _transport(monkeypatch, lambda r: httpx.Response(
        200, headers={"content-type": "image/png"}, content=endless()))
    with pytest.raises(NotFoundError):
        _service()().get_preview("https://img.example/a.png", 160)


def test_a_pixel_bomb_is_refused_from_its_header(monkeypatch):
    from exceptions import NotFoundError

    monkeypatch.setattr(_service(), "PREVIEW_MAX_PIXELS", 100)
    _resolver(monkeypatch, {"img.example": [PUBLIC]})
    _transport(monkeypatch, lambda r: httpx.Response(
        200, headers={"content-type": "image/png"}, content=_png((20, 20))))
    with pytest.raises(NotFoundError):
        _service()().get_preview("https://img.example/a.png", 160)


def test_formats_outside_the_list_are_not_decoded(monkeypatch):
    from exceptions import NotFoundError

    _resolver(monkeypatch, {"img.example": [PUBLIC]})
    _transport(monkeypatch, lambda r: httpx.Response(
        200, headers={"content-type": "image/tiff"}, content=_png(fmt="TIFF")))
    with pytest.raises(NotFoundError):
        _service()().get_preview("https://img.example/a.tif", 160)


# --------------------------------------------------------------- access --

def _stub_preview(monkeypatch):
    from api.v1 import images

    monkeypatch.setattr(images.IMAGE_STORAGE, "get_preview",
                        lambda src, w: {"data": b"webp", "content_type": "image/webp"})


def test_an_anonymous_preview_is_refused(monkeypatch):
    _stub_preview(monkeypatch)
    monkeypatch.delenv("IMAGE_PREVIEW_ALLOW_ANONYMOUS", raising=False)
    response = call(main_app(), "GET", "/api/v1/images/preview",
                    params={"src": "https://img.example/a.png", "w": 480})
    assert response.status_code == 401


def test_a_signed_link_works_without_a_token(monkeypatch):
    from api.v1.images import IMAGE_STORAGE

    _stub_preview(monkeypatch)
    signed = IMAGE_STORAGE.sign_preview("https://img.example/a.png", 480)
    response = call(main_app(), "GET", f"/api/v1/images/preview?{signed['query']}")
    assert response.status_code == 200
    assert response.content == b"webp"


@pytest.mark.parametrize("tamper", ["src", "w", "sig", "expired"])
def test_a_tampered_or_expired_link_is_refused(monkeypatch, tamper):
    from api.v1.images import IMAGE_STORAGE

    _stub_preview(monkeypatch)
    now = time.time() - (10 * 86400 if tamper == "expired" else 0)
    signed = IMAGE_STORAGE.sign_preview("https://img.example/a.png", 480, now=now)
    params = {"src": signed["src"], "w": signed["w"], "exp": signed["exp"], "sig": signed["sig"]}
    if tamper == "src":
        params["src"] = "https://img.example/b.png"
    elif tamper == "w":
        params["w"] = 640
    elif tamper == "sig":
        params["sig"] = "0" * 64
    response = call(main_app(), "GET", "/api/v1/images/preview", params=params)
    assert response.status_code == 401


def test_a_bearer_token_is_enough(monkeypatch):
    _stub_preview(monkeypatch)
    stub_auth(monkeypatch)
    response = call(main_app(), "GET", "/api/v1/images/preview",
                    params={"src": "https://img.example/a.png"},
                    headers=bearer(token_for("u-1")))
    assert response.status_code == 200


def test_the_transition_switch_reopens_anonymous_previews(monkeypatch):
    from backend.redis import REDIS

    _stub_preview(monkeypatch)
    monkeypatch.setenv("IMAGE_PREVIEW_ALLOW_ANONYMOUS", "true")
    monkeypatch.setattr(REDIS, "incr_with_ttl", lambda key, ttl: 1)
    response = call(main_app(), "GET", "/api/v1/images/preview",
                    params={"src": "https://img.example/a.png"})
    assert response.status_code == 200


def test_signing_needs_a_signed_in_caller(monkeypatch):
    response = call(main_app(), "POST", "/api/v1/images/preview/sign",
                    json={"sources": ["https://img.example/a.png"], "w": 480})
    assert response.status_code == 401


def test_signing_returns_a_link_per_source(monkeypatch):
    from api.v1.images import IMAGE_STORAGE

    stub_auth(monkeypatch)
    response = call(main_app(), "POST", "/api/v1/images/preview/sign",
                    json={"sources": ["https://img.example/a.png", "https://img.example/b.png"], "w": 480},
                    headers=bearer(token_for("u-1")))
    assert response.status_code == 200
    previews = response.json()["result"]["previews"]
    assert [p["src"] for p in previews] == ["https://img.example/a.png", "https://img.example/b.png"]
    for preview in previews:
        assert IMAGE_STORAGE.verify_preview_signature(preview["src"], 480, preview["exp"], preview["sig"])
        assert "sig=" in preview["query"] and "exp=" in preview["query"]
