"""Production error tracking initialization (Sentry)."""

from __future__ import annotations

import sentry_sdk
from django.core.exceptions import ImproperlyConfigured
from sentry_sdk.consts import DEFAULT_OPTIONS
from sentry_sdk.integrations.django import DjangoIntegration


def parse_sample_rate(raw_value: str | None, *, default: float = 0.0) -> float:
    """Parse and validate a Sentry sample rate in the [0.0, 1.0] range."""
    if raw_value is None or not raw_value.strip():
        return default
    try:
        rate = float(raw_value.strip())
    except ValueError as exc:
        raise ImproperlyConfigured("SENTRY_TRACES_SAMPLE_RATE must be a valid float.") from exc
    if not 0.0 <= rate <= 1.0:
        raise ImproperlyConfigured("SENTRY_TRACES_SAMPLE_RATE must be between 0.0 and 1.0.")
    return rate


def init_sentry(
    *,
    dsn: str,
    environment: str,
    release: str,
    traces_sample_rate: float = 0.0,
) -> bool:
    """Initialize Sentry SDK when a DSN is configured; return whether it was enabled."""
    normalized_dsn = (dsn or "").strip()
    if not normalized_dsn:
        return False

    options: dict = {
        "dsn": normalized_dsn,
        "integrations": [DjangoIntegration()],
        "environment": environment,
        "release": release,
        "traces_sample_rate": traces_sample_rate,
    }
    if "data_collection" in DEFAULT_OPTIONS:
        options["data_collection"] = {
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": [],
        }
    elif "send_default_pii" in DEFAULT_OPTIONS:
        options["send_default_pii"] = False

    sentry_sdk.init(**options)
    return True
