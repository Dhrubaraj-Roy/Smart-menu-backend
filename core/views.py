import hashlib

from django.conf import settings
from django.db import connection
from django.utils.http import parse_etags
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .models import SiteSettings
from .versioning import get_version_info


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def health_check(request):
    """Lightweight health endpoint verifying API, database connectivity, and release version."""
    version_payload = get_version_info(include_environment=False)
    try:
        connection.ensure_connection()
    except Exception:
        return Response(
            {"status": "error", "database": "unavailable", **version_payload},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return Response(
        {"status": "ok", "database": "connected", **version_payload},
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def version_info(request):
    """Return runtime application version and deployment commit metadata."""
    return Response(
        get_version_info(),
        status=status.HTTP_200_OK,
        headers={"Cache-Control": "no-store"},
    )


def _build_site_config_etag(payload: dict) -> str:
    app_version = getattr(settings, "APP_VERSION", "dev")
    raw = "|".join(
        [
            app_version,
            payload["seasonal_theme"],
            ",".join(payload["available_themes"]),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f'"{digest}"'


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def site_config(request):
    """Return DB-backed platform configuration such as the active seasonal theme with ETag/304 support."""
    payload = SiteSettings.get_public_config()
    etag = _build_site_config_etag(payload)
    headers = {
        "ETag": etag,
        "Cache-Control": "public, max-age=0, must-revalidate",
    }

    if_none_match = request.META.get("HTTP_IF_NONE_MATCH", "")
    if if_none_match:
        client_etags = parse_etags(if_none_match)
        if "*" in client_etags or etag in client_etags or f"W/{etag}" in client_etags:
            return Response(status=status.HTTP_304_NOT_MODIFIED, headers=headers)

    return Response(payload, status=status.HTTP_200_OK, headers=headers)
