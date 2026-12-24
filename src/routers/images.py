"""
Image upload and retrieval endpoints.
"""

import os
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field, field_validator

from api.v1.images import IMAGE_STORAGE
import auth as _auth
from auth import auth
from budget import guest_budget, ip_rate_limit
from exceptions import AuthenticationError
from routers.generic import render
from schemas import ImageUploadResponse


router = APIRouter(prefix="/api/v1/images", tags=["Image Storage Operations"])


@router.post(
    "",
    dependencies=[Depends(auth("admin,expert"))],
    summary="Upload an image",
    description=(
        "Uploads a PNG or JPEG image up to 5 MB into the images MinIO bucket. "
        "The bucket is created automatically if it does not already exist."
    ),
)
@render()
def upload_image(
    request: Request,
    file: UploadFile = File(..., description="PNG or JPEG image file up to 5 MB"),
):
    stored = IMAGE_STORAGE.upload_image(file)
    stored["id"] = stored["image_id"]
    stored["image_url"] = str(
        request.url_for("get_image", image_id=stored["image_id"])
    )
    return ImageUploadResponse(**stored)


# ---------------------------------------------------------------------------
# Previews of external recipe images
#
# Not open to the internet any more (GW-2). A card's <img> cannot send a bearer
# token, so a preview is allowed for any one of:
#
# * a signed link: `exp` and `sig` minted by POST /images/preview/sign for a
#   signed-in caller, covering exactly this `src` and `w`;
# * a bearer token on the request (API clients), budgeted like a search for
#   guests;
# * nothing at all, only while IMAGE_PREVIEW_ALLOW_ANONYMOUS=true: a
#   transition switch for a UI that does not sign links yet, rate limited per
#   client IP. Off by default; with it off such a UI falls back to the original
#   image URL by itself (RecipeCard's onerror), so nothing breaks.
# ---------------------------------------------------------------------------

_PREVIEW_ANON_LIMIT = ip_rate_limit("image_preview", limit=600, window_seconds=600)
_PREVIEW_GUEST_BUDGET = guest_budget("images")


def _anonymous_previews_allowed() -> bool:
    return (os.getenv("IMAGE_PREVIEW_ALLOW_ANONYMOUS", "false").strip().lower() == "true")


async def preview_access(
    request: Request,
    src: str = Query(..., min_length=8, max_length=2048),
    w: int = Query(480, ge=64, le=1024),
    exp: Optional[int] = Query(None),
    sig: Optional[str] = Query(None, max_length=128),
) -> None:
    if exp is not None or sig is not None:
        if IMAGE_STORAGE.verify_preview_signature(src, w, exp, sig or ""):
            return
        raise AuthenticationError(detail="This preview link is invalid or has expired")
    if request.headers.get("authorization"):
        token = _auth._get_token_from_request(request, request.headers.get("authorization"), None)
        payload = await _auth.api_verify_token(token)
        await _PREVIEW_GUEST_BUDGET(payload=payload)
        return
    if _anonymous_previews_allowed():
        await _PREVIEW_ANON_LIMIT(request)
        return
    raise AuthenticationError(detail="Bearer token is missing")


class PreviewSignRequest(BaseModel):
    sources: List[str] = Field(..., min_length=1, max_length=60)
    w: int = Field(480, ge=64, le=1024)

    @field_validator("sources")
    @classmethod
    def _bounded_urls(cls, value: List[str]) -> List[str]:
        for item in value:
            if not isinstance(item, str) or not (8 <= len(item) <= 2048):
                raise ValueError("each source must be an absolute URL of 8 to 2048 characters")
            if not item.lower().startswith(("http://", "https://")):
                raise ValueError("each source must be an http(s) URL")
        return value


@router.post(
    "/preview/sign",
    dependencies=[Depends(auth()), Depends(guest_budget("images"))],
    summary="Signed preview links for a page of recipe images",
    description=(
        "For each source URL, the query string of a preview link that works "
        "without a token for about a day: load "
        "`/api/v1/images/preview?<query>`. Up to 60 sources per call."
    ),
)
@render()
async def sign_image_previews(request: Request, body: PreviewSignRequest):
    return {"previews": [IMAGE_STORAGE.sign_preview(src, body.w) for src in body.sources]}


# NOTE: declared before /{image_id} so "preview" is not captured as an id.
@router.get(
    "/preview",
    name="get_image_preview",
    dependencies=[Depends(preview_access)],
    summary="Downscaled preview of an external recipe image",
    description=(
        "Fetches an external recipe image once, downscales it to the requested "
        "width (WebP), and serves it from the server-side image cache thereafter. "
        "Needs a signed link (`exp` + `sig` from POST /images/preview/sign) or a "
        "bearer token. Used by search-result cards; falls back client-side to "
        "the original URL when the preview cannot be produced."
    ),
)
@render()
def get_image_preview(
    request: Request,
    src: str = Query(..., min_length=8, max_length=2048, description="Absolute http(s) image URL"),
    w: int = Query(480, ge=64, le=1024, description="Target width in px (snapped to 160/320/480/640)"),
):
    stored = IMAGE_STORAGE.get_preview(src, w)
    return Response(
        content=stored["data"],
        media_type=stored["content_type"],
        headers={
            # Private: the link is a credential for this one image, and a
            # shared cache must not serve it to whoever asks next.
            "Cache-Control": "private, max-age=86400",
            "Content-Length": str(len(stored["data"])),
        },
    )


@router.get(
    "/{image_id}",
    name="get_image",
    summary="Get an uploaded image",
    description="Returns a previously uploaded image by UUID.",
)
@render()
def get_image(request: Request, image_id: str):
    stored = IMAGE_STORAGE.get_image(image_id)
    return Response(
        content=stored["data"],
        media_type=stored["content_type"],
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Length": str(len(stored["data"])),
        },
    )
