"""Redis-backed cache service for high-concurrency public QR menu reads."""

from collections.abc import Callable, Iterable
import hashlib
import logging
import math
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

_CACHE_VERSION = "v1"
_LOCK_TTL_SECONDS = 5
_LOCK_WAIT_RETRIES = 3
_LOCK_WAIT_INTERVAL_SECONDS = 0.05
_INVALIDATION_MARKER_TTL_SECONDS = 60


def menu_data_cache_key(slug: str) -> str:
    """Return the cache key storing a restaurant's public menu snapshot."""
    return f"public_menu:{_CACHE_VERSION}:data:{slug}"


def _menu_lock_key(slug: str) -> str:
    return f"public_menu:{_CACHE_VERSION}:lock:{slug}"


def _menu_invalidation_key(slug: str) -> str:
    return f"public_menu:{_CACHE_VERSION}:inv:{slug}"


def _safe_get(key: str):
    """Fetch a value from cache, returning `(value, True)` or `(None, False)` on backend errors."""
    try:
        return cache.get(key), True
    except Exception as exc:
        logger.warning("Cache GET failed for key '%s': %s", key, exc)
        return None, False


def _safe_set(key: str, value, timeout: int) -> bool:
    """Write a value to cache, failing open if the cache backend is unavailable."""
    try:
        cache.set(key, value, timeout=timeout)
        return True
    except Exception as exc:
        logger.warning("Cache SET failed for key '%s': %s", key, exc)
        return False


def _safe_add(key: str, value, timeout: int) -> tuple[bool, bool]:
    """Acquire an atomic cache key, returning `(acquired, backend_ok)`."""
    try:
        return bool(cache.add(key, value, timeout=timeout)), True
    except Exception as exc:
        logger.warning("Cache ADD failed for key '%s': %s", key, exc)
        return False, False


def _safe_delete(key: str) -> None:
    """Delete a cache key without raising if the cache backend is unavailable."""
    try:
        cache.delete(key)
    except Exception as exc:
        logger.warning("Cache DELETE failed for key '%s': %s", key, exc)


def build_etag_base(restaurant) -> str:
    """Build the restaurant-level fingerprint used to derive filter-specific ETags."""
    cat_max = getattr(restaurant, "category_max_updated", None)
    cat_count = getattr(restaurant, "category_count", 0) or 0
    item_max = getattr(restaurant, "item_max_updated", None)
    item_count = getattr(restaurant, "item_count", 0) or 0
    avail_count = getattr(restaurant, "available_item_count", 0) or 0

    return "|".join(
        [
            str(restaurant.pk),
            restaurant.updated_at.isoformat() if restaurant.updated_at else "",
            str(int(restaurant.is_open)),
            str(int(restaurant.table_ordering_enabled)),
            restaurant.effective_tier,
            str(int(restaurant.should_show_branding)),
            str(cat_count),
            cat_max.isoformat() if cat_max else "",
            str(item_count),
            item_max.isoformat() if item_max else "",
            str(avail_count),
        ]
    )


def build_public_menu_etag(
    etag_base: str,
    dietary_type: str,
    special: bool | None,
    search: str,
) -> str:
    """Build a strong ETag from a cached `etag_base` and validated query filters."""
    raw = "|".join(
        [
            etag_base,
            dietary_type,
            "" if special is None else str(int(special)),
            search,
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f'"{digest}"'


def calculate_snapshot_ttl(restaurant) -> int:
    """Clamp cache TTL so time-based trial or paid plan expirations take effect immediately."""
    ttl = getattr(settings, "PUBLIC_MENU_CACHE_TTL", 300)
    now = timezone.now()
    for expiry in (restaurant.trial_ends_at, restaurant.subscription_expires_at):
        if expiry is not None and expiry > now:
            seconds_left = math.ceil((expiry - now).total_seconds())
            ttl = min(ttl, max(1, seconds_left))
    return max(1, ttl)


def _item_dict_matches_filters(
    item: dict,
    dietary_type: str,
    special: bool | None,
    search_needle: str,
) -> bool:
    if dietary_type and item["dietary_type"] != dietary_type:
        return False
    if special is not None and item["is_special"] is not special:
        return False
    if search_needle:
        if (
            search_needle not in item["name"].lower()
            and search_needle not in (item.get("description") or "").lower()
        ):
            return False
    return True


def filter_menu_payload(
    base_payload: dict,
    dietary_type: str,
    special: bool | None,
    search: str,
) -> dict:
    """Return a public menu payload filtered by dietary, special, and search criteria."""
    if not dietary_type and special is None and not search:
        return base_payload

    search_needle = search.lower()
    available_today = []
    all_dishes = []

    for group in base_payload.get("all_dishes", []):
        matching_items = [
            item
            for item in group.get("items", [])
            if _item_dict_matches_filters(item, dietary_type, special, search_needle)
        ]
        if not matching_items:
            continue

        all_dishes.append(
            {
                "id": group["id"],
                "name": group["name"],
                "display_order": group["display_order"],
                "items": matching_items,
            }
        )
        today_items = [item for item in matching_items if item["is_available_today"]]
        if today_items:
            available_today.append(
                {
                    "id": group["id"],
                    "name": group["name"],
                    "display_order": group["display_order"],
                    "items": today_items,
                }
            )

    return {
        **base_payload,
        "available_today": available_today,
        "all_dishes": all_dishes,
    }


def get_or_load_public_menu(
    slug: str,
    loader: Callable[[], tuple[dict, int] | None],
) -> dict:
    """Return a cached public menu snapshot or populate it safely under high concurrency.

    Uses a short-lived singleflight lock to prevent dinner-rush cache stampedes, an
    invalidation timestamp check to prevent stale writes during concurrent staff edits,
    and fail-open fallback if Redis is temporarily unreachable.
    """
    data_key = menu_data_cache_key(slug)
    snapshot, cache_ok = _safe_get(data_key)
    if cache_ok and snapshot is not None:
        return snapshot

    if not cache_ok:
        loaded = loader()
        return {"found": False} if loaded is None else loaded[0]

    lock_key = _menu_lock_key(slug)
    acquired, lock_ok = _safe_add(lock_key, "1", timeout=_LOCK_TTL_SECONDS)
    if not lock_ok:
        loaded = loader()
        return {"found": False} if loaded is None else loaded[0]

    if acquired:
        try:
            inv_before, _ = _safe_get(_menu_invalidation_key(slug))
            loaded = loader()
            if loaded is None:
                snapshot = {"found": False}
                ttl = getattr(settings, "PUBLIC_MENU_NOT_FOUND_TTL", 60)
            else:
                snapshot, ttl = loaded

            inv_after, inv_ok = _safe_get(_menu_invalidation_key(slug))
            if inv_ok and inv_after == inv_before:
                _safe_set(data_key, snapshot, timeout=ttl)
            return snapshot
        finally:
            _safe_delete(lock_key)

    # Another worker is already rebuilding this menu; wait briefly to avoid duplicate DB load.
    for _ in range(_LOCK_WAIT_RETRIES):
        time.sleep(_LOCK_WAIT_INTERVAL_SECONDS)
        snapshot, cache_ok = _safe_get(data_key)
        if not cache_ok:
            break
        if snapshot is not None:
            return snapshot

    loaded = loader()
    return {"found": False} if loaded is None else loaded[0]


def invalidate_public_menu_cache_many(slugs: Iterable[str]) -> None:
    """Invalidate cached public menus for one or more restaurant slugs after commit."""
    unique_slugs = tuple(dict.fromkeys(s for s in slugs if s))
    if not unique_slugs:
        return

    def _perform_invalidation() -> None:
        invalidation_token = uuid.uuid4().hex
        for slug in unique_slugs:
            _safe_set(
                _menu_invalidation_key(slug),
                invalidation_token,
                timeout=_INVALIDATION_MARKER_TTL_SECONDS,
            )
            _safe_delete(menu_data_cache_key(slug))

    # Defer invalidation until DB commit in production so concurrent readers never re-cache
    # uncommitted data; execute immediately inside Django TestCase rollback transactions.
    in_testcase = any(getattr(block, "_from_testcase", False) for block in connection.atomic_blocks)
    if connection.in_atomic_block and not in_testcase:
        transaction.on_commit(_perform_invalidation)
    else:
        _perform_invalidation()


def invalidate_public_menu_cache(slug: str | None) -> None:
    """Invalidate the cached public menu for a single restaurant slug."""
    if slug:
        invalidate_public_menu_cache_many((slug,))
