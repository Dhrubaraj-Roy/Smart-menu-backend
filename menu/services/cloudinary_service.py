import logging
import re
import time
import uuid
from pathlib import Path

import cloudinary
import cloudinary.uploader
import cloudinary.utils
from django.conf import settings

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_FORMATS = ("jpg", "jpeg", "png", "webp", "avif")
MAX_BRANDING_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB

BRANDING_SLOTS = {
    "logo": {
        "url_field": "logo_url",
        "public_id_field": "logo_public_id",
        "transformations": {
            "width": 256,
            "height": 256,
            "crop": "fill",
            "gravity": "auto",
            "fetch_format": "auto",
            "quality": "auto",
        },
    },
    "banner_desktop": {
        "url_field": "banner_desktop_url",
        "public_id_field": "banner_desktop_public_id",
        "transformations": {
            "width": 1600,
            "crop": "limit",
            "fetch_format": "auto",
            "quality": "auto",
        },
    },
    "banner_mobile": {
        "url_field": "banner_mobile_url",
        "public_id_field": "banner_mobile_public_id",
        "transformations": {
            "width": 900,
            "crop": "limit",
            "fetch_format": "auto",
            "quality": "auto",
        },
    },
}

_SAFE_PUBLIC_ID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class CloudinaryConfigurationError(Exception):
    """Raised when Cloudinary credentials are missing from server configuration."""


class InvalidBrandingSlotError(ValueError):
    """Raised when an unsupported restaurant branding asset slot is requested."""


def get_slot_config(slot: str) -> dict:
    """Return metadata for a valid branding slot or raise InvalidBrandingSlotError."""
    if slot not in BRANDING_SLOTS:
        allowed = ", ".join(BRANDING_SLOTS.keys())
        raise InvalidBrandingSlotError(f"Invalid slot '{slot}'. Expected one of: {allowed}.")
    return BRANDING_SLOTS[slot]


def get_cloudinary_credentials() -> tuple[str, str, str]:
    """Resolve Cloudinary (cloud_name, api_key, api_secret) from Django settings or SDK config."""
    sdk_config = cloudinary.config()
    cloud_name = getattr(settings, "CLOUDINARY_CLOUD_NAME", "") or getattr(
        sdk_config, "cloud_name", ""
    )
    api_key = getattr(settings, "CLOUDINARY_API_KEY", "") or getattr(sdk_config, "api_key", "")
    api_secret = getattr(settings, "CLOUDINARY_API_SECRET", "") or getattr(
        sdk_config, "api_secret", ""
    )

    if not (cloud_name and api_key and api_secret):
        raise CloudinaryConfigurationError(
            "Cloudinary is not configured. Set CLOUDINARY_CLOUD_NAME, "
            "CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET."
        )

    return cloud_name, api_key, api_secret


def build_restaurant_folder(restaurant_id: int) -> str:
    """Return the scoped Cloudinary folder path for a restaurant's branding assets."""
    prefix = (getattr(settings, "CLOUDINARY_FOLDER_PREFIX", "smart-menu") or "smart-menu").strip(
        "/"
    )
    return f"{prefix}/restaurants/{restaurant_id}"


def create_branding_upload_signature(restaurant_id: int, slot: str) -> dict:
    """Generate a short-lived signed upload payload for direct browser-to-Cloudinary upload."""
    get_slot_config(slot)
    cloud_name, api_key, api_secret = get_cloudinary_credentials()

    folder = build_restaurant_folder(restaurant_id)
    asset_id = f"{slot}_{uuid.uuid4().hex[:12]}"
    timestamp = int(time.time())
    allowed_formats = ",".join(ALLOWED_IMAGE_FORMATS)

    params_to_sign = {
        "allowed_formats": allowed_formats,
        "folder": folder,
        "public_id": asset_id,
        "timestamp": timestamp,
    }
    signature = cloudinary.utils.api_sign_request(params_to_sign, api_secret)

    return {
        "slot": slot,
        "upload_url": f"https://api.cloudinary.com/v1_1/{cloud_name}/image/upload",
        "cloud_name": cloud_name,
        "api_key": api_key,
        "timestamp": timestamp,
        "signature": signature,
        "folder": folder,
        "public_id": asset_id,
        "allowed_formats": allowed_formats,
        "max_file_size": MAX_BRANDING_FILE_SIZE_BYTES,
    }


def validate_slot_public_id(restaurant_id: int, slot: str, public_id: str) -> str:
    """Verify `public_id` belongs strictly to `restaurant_id` and `slot`."""
    get_slot_config(slot)
    normalized = (public_id or "").strip().strip("/")
    expected_folder = build_restaurant_folder(restaurant_id)
    expected_prefix = f"{expected_folder}/{slot}_"

    if not normalized.startswith(expected_prefix):
        raise ValueError(
            f"public_id must reside in '{expected_folder}/' and match slot '{slot}'."
        )

    asset_segment = normalized[len(expected_folder) + 1 :]
    if not _SAFE_PUBLIC_ID_SEGMENT_RE.fullmatch(asset_segment):
        raise ValueError("public_id contains invalid characters.")

    return normalized


def build_delivery_url(public_id: str, slot: str, version: int | None = None) -> str:
    """Build a canonical HTTPS Cloudinary delivery URL with slot-specific optimization."""
    slot_config = get_slot_config(slot)
    cloud_name, _, _ = get_cloudinary_credentials()

    url_options = {
        "cloud_name": cloud_name,
        "secure": True,
        **slot_config["transformations"],
    }
    if version is not None:
        url_options["version"] = version

    url, _ = cloudinary.utils.cloudinary_url(public_id, **url_options)
    return url


def upload_local_file_for_slot(file_path: Path | str, restaurant_id: int, slot: str) -> tuple[str, str]:
    """Upload a local image file to Cloudinary for `restaurant_id` and return (url, public_id)."""
    get_slot_config(slot)
    cloud_name, api_key, api_secret = get_cloudinary_credentials()

    folder = build_restaurant_folder(restaurant_id)
    asset_id = f"{slot}_{uuid.uuid4().hex[:12]}"
    result = cloudinary.uploader.upload(
        str(file_path),
        cloud_name=cloud_name,
        api_key=api_key,
        api_secret=api_secret,
        folder=folder,
        public_id=asset_id,
        resource_type="image",
        allowed_formats=list(ALLOWED_IMAGE_FORMATS),
    )
    public_id = result["public_id"]
    version = result.get("version")
    delivery_url = build_delivery_url(public_id, slot, version=version)
    return delivery_url, public_id


def destroy_asset(public_id: str) -> bool:
    """Delete an obsolete Cloudinary image asset without interrupting caller writes on failure."""
    if not public_id:
        return False

    try:
        cloud_name, api_key, api_secret = get_cloudinary_credentials()
        result = cloudinary.uploader.destroy(
            public_id,
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
            resource_type="image",
            invalidate=True,
        )
        return result.get("result") in {"ok", "not found"}
    except CloudinaryConfigurationError:
        return False
    except Exception:
        logger.warning("Failed to destroy Cloudinary asset '%s'.", public_id, exc_info=True)
        return False
