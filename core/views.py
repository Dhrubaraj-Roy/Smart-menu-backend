from django.db import connection
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .versioning import get_version_info


@api_view(["GET"])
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
@permission_classes([AllowAny])
def version_info(request):
    """Return runtime application version and deployment commit metadata."""
    return Response(
        get_version_info(),
        status=status.HTTP_200_OK,
        headers={"Cache-Control": "no-store"},
    )
