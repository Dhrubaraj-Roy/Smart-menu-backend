import hashlib
import logging

from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle

logger = logging.getLogger(__name__)


class SafeThrottleMixin:
    """Fail open with a warning if the cache backend is temporarily unavailable."""

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except Exception:
            logger.warning(
                "Throttle check failed for %s; failing open.",
                self.__class__.__name__,
                exc_info=True,
            )
            return True


class SafeScopedRateThrottle(SafeThrottleMixin, ScopedRateThrottle):
    """Scoped DRF throttle that stays resilient if Redis/cache errors occur."""


class LoginIdentifierThrottle(SafeThrottleMixin, SimpleRateThrottle):
    """Limit login attempts per normalized username/email across rotating IPs."""

    scope = "login_identifier"

    def get_cache_key(self, request, view):
        data = request.data
        raw_identifier = data.get("username", "") if isinstance(data, dict) else ""
        identifier = str(raw_identifier).strip().lower() if raw_identifier is not None else ""
        if not identifier:
            return None

        digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:32]
        return self.cache_format % {"scope": self.scope, "ident": digest}
