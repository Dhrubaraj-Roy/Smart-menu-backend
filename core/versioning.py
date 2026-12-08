"""Application release versioning, commit resolution, and response header middleware."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<buildmetadata>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

_COMMIT_ENV_VARS = ("APP_COMMIT", "RENDER_GIT_COMMIT", "GITHUB_SHA")


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse MAJOR.MINOR.PATCH from a Semantic Versioning 2.0.0 string."""
    normalized = validate_semver(version)
    match = SEMVER_RE.match(normalized)
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def validate_semver(version: str) -> str:
    """Validate and normalize a Semantic Versioning 2.0.0 string."""
    normalized = (version or "").strip()
    if not normalized or not SEMVER_RE.match(normalized):
        raise ImproperlyConfigured(
            f"Invalid application version {version!r}; expected SemVer MAJOR.MINOR.PATCH."
        )
    return normalized


def load_version(version_file: Path, *, env_var: str = "APP_VERSION") -> str:
    """Load and validate the app version from env override or the VERSION file."""
    env_override = os.getenv(env_var, "").strip()
    if env_override:
        return validate_semver(env_override)

    if not version_file.is_file():
        raise ImproperlyConfigured(f"Version file not found at {version_file}.")

    return validate_semver(version_file.read_text(encoding="utf-8"))


def resolve_commit_sha(length: int = 7) -> str | None:
    """Return a short Git commit SHA from standard deployment environment variables."""
    for env_name in _COMMIT_ENV_VARS:
        raw = os.getenv(env_name, "").strip()
        if raw:
            return raw[:length]
    return None


def get_version_info(*, include_environment: bool = True) -> dict[str, Any]:
    """Build the runtime version metadata payload for API responses."""
    payload: dict[str, Any] = {
        "version": settings.APP_VERSION,
        "commit": getattr(settings, "APP_COMMIT", None),
    }
    if include_environment:
        payload["environment"] = "development" if settings.DEBUG else "production"
    return payload


class AppVersionHeaderMiddleware:
    """Attach release version and commit headers to every HTTP response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-App-Version"] = settings.APP_VERSION
        commit = getattr(settings, "APP_COMMIT", None)
        if commit:
            response["X-App-Commit"] = commit
        return response
