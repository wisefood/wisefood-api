"""
Image upload and retrieval service backed by MinIO.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import socket
import time
from io import BytesIO
from typing import Dict, Tuple
from urllib.parse import urldefrag, urlencode, urljoin, urlparse
from uuid import uuid4
import logging

import httpx
from fastapi import UploadFile
from minio.error import S3Error
from PIL import Image, ImageOps, UnidentifiedImageError

from backend.minio import MINIO_CLIENT
from backend.redis import IMAGE_CACHE
from exceptions import DataError, InternalError, NotFoundError
from main import config
from utils import is_valid_uuid


logger = logging.getLogger(__name__)

# Pillow's decompression-bomb guard, for every decode in this process (uploads
# included): it warns above this many pixels and refuses above twice as many.
# The default (~89 Mpx) let a 178 Mpx image decode with a warning.
Image.MAX_IMAGE_PIXELS = 40_000_000


class ImageStorageService:
    BUCKET_NAME = "images"
    MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024
    ALLOWED_FORMATS = {
        "PNG": "image/png",
        "JPEG": "image/jpeg",
    }

    def _ensure_bucket(self) -> None:
        client = MINIO_CLIENT()
        try:
            if not client.bucket_exists(self.BUCKET_NAME):
                client.make_bucket(self.BUCKET_NAME)
        except S3Error as exc:
            if exc.code in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                return
            logger.error("Failed ensuring image bucket %s: %s", self.BUCKET_NAME, exc)
            raise InternalError(detail="Failed to prepare image storage bucket") from exc

    def _read_upload_bytes(self, upload: UploadFile) -> bytes:
        raw_bytes = upload.file.read()
        if not raw_bytes:
            raise DataError(detail="Uploaded image is empty")
        if len(raw_bytes) > self.MAX_FILE_SIZE_BYTES:
            raise DataError(detail="Image exceeds the 5 MB limit")
        return raw_bytes

    def _optimize_image(self, raw_bytes: bytes) -> Tuple[bytes, str]:
        try:
            image = Image.open(BytesIO(raw_bytes))
            image.load()
        except UnidentifiedImageError as exc:
            raise DataError(
                detail="Unsupported image file. Only PNG and JPEG images are allowed"
            ) from exc
        except OSError as exc:
            raise DataError(detail="Invalid image upload") from exc

        image_format = (image.format or "").upper()
        content_type = self.ALLOWED_FORMATS.get(image_format)
        if content_type is None:
            raise DataError(
                detail="Unsupported image file. Only PNG and JPEG images are allowed"
            )

        save_kwargs = {
            "format": image_format,
        }

        icc_profile = image.info.get("icc_profile")
        if icc_profile is not None:
            save_kwargs["icc_profile"] = icc_profile

        exif = image.info.get("exif")
        if exif is not None:
            save_kwargs["exif"] = exif

        if image_format == "PNG":
            save_kwargs.update(
                optimize=True,
                compress_level=9,
            )
        else:
            if image.mode not in {"RGB", "L", "CMYK", "YCbCr"}:
                image = image.convert("RGB")
            save_kwargs.update(
                optimize=True,
                quality="keep",
                subsampling="keep",
                qtables="keep",
            )

        optimized_buffer = BytesIO()
        try:
            image.save(optimized_buffer, **save_kwargs)
        except OSError as exc:
            raise DataError(detail="Failed to process uploaded image") from exc

        optimized_bytes = optimized_buffer.getvalue()
        if len(optimized_bytes) < len(raw_bytes):
            return optimized_bytes, content_type
        return raw_bytes, content_type

    def upload_image(self, upload: UploadFile) -> Dict[str, object]:
        try:
            raw_bytes = self._read_upload_bytes(upload)
            stored_bytes, content_type = self._optimize_image(raw_bytes)
            image_id = str(uuid4())

            self._ensure_bucket()
            client = MINIO_CLIENT()

            try:
                client.put_object(
                    self.BUCKET_NAME,
                    image_id,
                    data=BytesIO(stored_bytes),
                    length=len(stored_bytes),
                    content_type=content_type,
                )
            except S3Error as exc:
                logger.error("Failed uploading image %s: %s", image_id, exc)
                raise InternalError(detail="Failed to store uploaded image") from exc

            return {
                "image_id": image_id,
                "bucket": self.BUCKET_NAME,
                "content_type": content_type,
                "original_size_bytes": len(raw_bytes),
                "stored_size_bytes": len(stored_bytes),
                "compressed": len(stored_bytes) < len(raw_bytes),
            }
        finally:
            upload.file.close()

    def get_image(self, image_id: str) -> Dict[str, object]:
        if not is_valid_uuid(image_id):
            raise DataError(detail="Invalid image id")

        cache_enabled = config.settings.get("CACHE_ENABLED", False)
        if cache_enabled:
            cached = IMAGE_CACHE.get(image_id)
            if cached is not None:
                data, content_type = cached
                return {
                    "image_id": image_id,
                    "data": data,
                    "content_type": content_type,
                }

        client = MINIO_CLIENT()
        try:
            response = client.get_object(self.BUCKET_NAME, image_id)
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
                raise NotFoundError(detail="Image not found") from exc
            logger.error("Failed retrieving image %s: %s", image_id, exc)
            raise InternalError(detail="Failed to retrieve image") from exc

        try:
            body = response.read()
            content_type = response.headers.get("Content-Type", "application/octet-stream")
        finally:
            response.close()
            response.release_conn()

        if cache_enabled:
            max_bytes = config.settings.get("IMAGE_CACHE_MAX_BYTES", 0)
            if max_bytes and len(body) <= max_bytes:
                IMAGE_CACHE.set(image_id, body, content_type)

        return {
            "image_id": image_id,
            "data": body,
            "content_type": content_type,
        }

    # ------------------------------------------------------------------
    # Downscaled previews of external recipe images (search-result cards)
    #
    # This fetches a URL a caller names, so it is an SSRF surface first and an
    # image feature second (GW-2). The rules, in the order they apply:
    #
    # * the host is resolved ONCE, every address it resolves to must be a
    #   public unicast address, and the connection goes to the address that
    #   was checked (the URL is rewritten to the IP; Host and TLS SNI carry the
    #   name). No second lookup, so DNS rebinding has nothing to rebind;
    # * redirects are never followed automatically. At most three are
    #   followed by hand, and each hop goes through the same check before
    #   anything is sent to it;
    # * the body is streamed with a hard byte cap and an overall deadline;
    # * the caller learns only "allowed / not allowed" (decided before any
    #   connection) or "preview unavailable": never an upstream status, so the
    #   endpoint is not a port or path scanner;
    # * only JPEG, PNG, WebP and GIF are decoded, and only up to a pixel
    #   budget checked from the header before any pixel is decoded.
    # ------------------------------------------------------------------

    PREVIEW_WIDTHS = (160, 320, 480, 640)
    PREVIEW_MAX_SOURCE_BYTES = 8 * 1024 * 1024
    PREVIEW_MAX_PIXELS = 40_000_000
    PREVIEW_MAX_REDIRECTS = 3
    PREVIEW_TOTAL_SECONDS = 15.0
    PREVIEW_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
    PREVIEW_PORTS = {80, 443, 8080, 8443}
    _REDIRECT_STATUSES = {301, 302, 303, 307, 308}
    _preview_http: httpx.Client | None = None

    @classmethod
    def _preview_client(cls) -> httpx.Client:
        if cls._preview_http is None:
            cls._preview_http = httpx.Client(
                timeout=httpx.Timeout(6.0, connect=4.0),
                follow_redirects=False,
                # No pooled connections: the pool is keyed by IP, and a TLS
                # connection set up for one name must never carry a request
                # for another name that happens to share the address.
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=0),
                headers={"User-Agent": "WiseFood-ImagePreview/1.1"},
                # A proxy from the environment would resolve the name itself.
                trust_env=False,
            )
        return cls._preview_http

    @staticmethod
    def _is_public_ip(ip) -> bool:
        """Public unicast only: no private, loopback, link-local, CGNAT,
        multicast, reserved or unspecified address, in either family, and no
        IPv6 address that embeds a non-public IPv4 one."""
        if isinstance(ip, ipaddress.IPv6Address):
            embedded = [ip.ipv4_mapped, ip.sixtofour]
            if ip.teredo:
                embedded.append(ip.teredo[1])
            for inner in embedded:
                if inner is not None and not ImageStorageService._is_public_ip(inner):
                    return False
        if (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        ):
            return False
        # `is_global` is what excludes 100.64.0.0/10 (CGNAT), which
        # `is_private` does not cover.
        return bool(ip.is_global)

    @classmethod
    def _vet_url(cls, src: str):
        """Parse and resolve once. Returns (parsed URL, vetted IP, port).

        Raises DataError("Image source not allowed") for anything that must
        not be fetched. Nothing has been sent anywhere when this raises.
        """
        parsed = urlparse(src)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DataError(detail="Invalid image source URL")
        if parsed.username or parsed.password:
            raise DataError(detail="Image source not allowed")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as exc:
            raise DataError(detail="Invalid image source URL") from exc
        if port not in cls.PREVIEW_PORTS:
            raise DataError(detail="Image source not allowed")
        try:
            infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise NotFoundError(detail="Image preview unavailable") from exc
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0].split("%", 1)[0]))
            except ValueError:
                raise DataError(detail="Image source not allowed")
        # Every answer must be public, not just the first: a name that mixes
        # public and internal answers is not one to connect to.
        if not addresses or not all(cls._is_public_ip(ip) for ip in addresses):
            raise DataError(detail="Image source not allowed")
        return parsed, addresses[0], port

    @staticmethod
    def _pinned(parsed, ip, port):
        """The request to send: to the vetted IP, with the name in Host/SNI."""
        host = f"[{ip}]" if ip.version == 6 else str(ip)
        default_port = 443 if parsed.scheme == "https" else 80
        netloc = host if port == default_port else f"{host}:{port}"
        path = parsed.path or "/"
        url = f"{parsed.scheme}://{netloc}{path}"
        if parsed.query:
            url += f"?{parsed.query}"
        name = parsed.hostname
        host_header = name if port == default_port else f"{name}:{port}"
        extensions = {"sni_hostname": name} if parsed.scheme == "https" else {}
        return url, {"Host": host_header, "Accept": "image/*"}, extensions

    def _fetch_source(self, src: str) -> Tuple[bytes, str]:
        """Download the source image within every limit above."""
        client = self._preview_client()
        deadline = time.monotonic() + self.PREVIEW_TOTAL_SECONDS
        url = src
        for hop in range(self.PREVIEW_MAX_REDIRECTS + 1):
            try:
                parsed, ip, port = self._vet_url(url)
            except DataError as exc:
                if hop == 0:
                    raise
                # A redirect into a refused target looks like any other
                # failure from outside; only the log says which.
                raise _PreviewUnavailable("redirect to a refused target") from exc
            request_url, headers, extensions = self._pinned(parsed, ip, port)
            try:
                with client.stream(
                    "GET", request_url, headers=headers, extensions=extensions
                ) as response:
                    if response.status_code in self._REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise _PreviewUnavailable("redirect without location")
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise _PreviewUnavailable(f"upstream status {response.status_code}")
                    content_type = (
                        (response.headers.get("content-type") or "").split(";")[0].strip()
                    )
                    if content_type and not content_type.startswith("image/"):
                        raise _PreviewUnavailable("not an image")
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > self.PREVIEW_MAX_SOURCE_BYTES:
                        raise _PreviewUnavailable("declared too large")
                    chunks = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > self.PREVIEW_MAX_SOURCE_BYTES:
                            raise _PreviewUnavailable("too large")
                        if time.monotonic() > deadline:
                            raise _PreviewUnavailable("too slow")
                        chunks.append(chunk)
                    return b"".join(chunks), content_type
            except httpx.HTTPError as exc:
                raise _PreviewUnavailable(type(exc).__name__) from exc
        raise _PreviewUnavailable("too many redirects")

    def _decode_preview(self, data: bytes, width: int) -> Tuple[bytes, str]:
        try:
            image = Image.open(BytesIO(data), formats=list(self.PREVIEW_FORMATS))
            # The header is read; no pixel is decoded yet. Refuse a bomb here.
            if image.width * image.height > self.PREVIEW_MAX_PIXELS:
                raise _PreviewUnavailable("too many pixels")
            # JPEG can decode straight at a fraction of the size.
            image.draft("RGB", (width * 2, width * 4))
            image.load()
            image = ImageOps.exif_transpose(image)
        except _PreviewUnavailable:
            raise
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise _PreviewUnavailable("undecodable") from exc

        if image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        image.thumbnail((width, width * 2), Image.LANCZOS)

        buffer = BytesIO()
        try:
            image.save(buffer, format="WEBP", quality=78, method=4)
            return buffer.getvalue(), "image/webp"
        except Exception:
            buffer = BytesIO()
            image.save(buffer, format="JPEG", quality=80, optimize=True)
            return buffer.getvalue(), "image/jpeg"

    @classmethod
    def _clamp_preview_width(cls, width: int) -> int:
        for allowed in cls.PREVIEW_WIDTHS:
            if width <= allowed:
                return allowed
        return cls.PREVIEW_WIDTHS[-1]

    @staticmethod
    def _normalise_source(src: str) -> str:
        """The URL that is fetched and cached: no fragment, no surrounding space."""
        return urldefrag((src or "").strip())[0]

    def get_preview(self, src: str, width: int) -> Dict[str, object]:
        """Fetch an external recipe image, downscale it, and cache the bytes.

        Cards render at a few hundred px while origin photos are often 1-2MB;
        the downscaled WebP is typically 10-30KB and, unlike the origin fetch,
        is served from OUR Redis LRU on every subsequent request.
        """
        width = self._clamp_preview_width(int(width))
        src = self._normalise_source(src)
        cache_key = f"prev-{hashlib.sha256(src.encode('utf-8')).hexdigest()[:40]}-{width}"

        cached = IMAGE_CACHE.get(cache_key)
        if cached is not None:
            data, content_type = cached
            return {"data": data, "content_type": content_type}

        try:
            raw, _content_type = self._fetch_source(src)
            data, out_content_type = self._decode_preview(raw, width)
        except _PreviewUnavailable as exc:
            # The reason goes to the log, never to the caller.
            logger.info("image.preview_unavailable", extra={"reason": str(exc)})
            raise NotFoundError(detail="Image preview unavailable") from exc

        IMAGE_CACHE.set(cache_key, data, out_content_type)
        return {"data": data, "content_type": out_content_type}

    # ------------------------------------------------------------------
    # Signed preview links
    #
    # A card's <img> cannot send a bearer token, so a signed-in caller asks
    # for signed links once per result page and the browser loads those. The
    # signature covers the source and the width; the expiry is rounded to the
    # day so a link stays the same (and browser-cacheable) for a day.
    # ------------------------------------------------------------------

    PREVIEW_LINK_DAYS = 2

    @staticmethod
    def _preview_signing_key() -> bytes:
        explicit = (os.getenv("IMAGE_PREVIEW_SIGNING_KEY") or "").strip()
        if explicit:
            return explicit.encode("utf-8")
        # Derived from a secret every replica already shares, so links signed
        # by one replica verify on another and survive a restart.
        base = str(config.settings.get("KEYCLOAK_CLIENT_SECRET") or "")
        return hmac.new(base.encode("utf-8"), b"wisefood-image-preview-v1", hashlib.sha256).digest()

    @classmethod
    def _preview_signature(cls, src: str, width: int, expires: int) -> str:
        message = f"{src}|{int(width)}|{int(expires)}".encode("utf-8")
        return hmac.new(cls._preview_signing_key(), message, hashlib.sha256).hexdigest()

    @classmethod
    def sign_preview(cls, src: str, width: int, *, now: float | None = None) -> Dict[str, object]:
        src = cls._normalise_source(src)
        day = 24 * 3600
        current = int(now if now is not None else time.time())
        expires = (current // day + cls.PREVIEW_LINK_DAYS) * day
        signature = cls._preview_signature(src, width, expires)
        query = urlencode({"src": src, "w": int(width), "exp": expires, "sig": signature})
        return {"src": src, "w": int(width), "exp": expires, "sig": signature, "query": query}

    @classmethod
    def verify_preview_signature(
        cls, src: str, width: int, expires, signature: str, *, now: float | None = None
    ) -> bool:
        try:
            expires = int(expires)
        except (TypeError, ValueError):
            return False
        current = now if now is not None else time.time()
        if expires < current or expires > current + (cls.PREVIEW_LINK_DAYS + 1) * 24 * 3600:
            return False
        expected = cls._preview_signature(cls._normalise_source(src), width, expires)
        return hmac.compare_digest(expected, str(signature or ""))


class _PreviewUnavailable(Exception):
    """A preview could not be produced. The message is for the log only."""


IMAGE_STORAGE = ImageStorageService()
