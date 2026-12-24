import hashlib
import logging

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, models, transaction

logger = logging.getLogger(__name__)

SITE_SETTINGS_CACHE_TTL_SECONDS = 300


class TimeStampedModel(models.Model):
    """Abstract base model adding creation and update timestamps."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SiteSettingsQuerySet(models.QuerySet):
    """QuerySet ensuring bulk updates also invalidate the cached config after commit."""

    def update(self, **kwargs):
        updated = super().update(**kwargs)
        transaction.on_commit(SiteSettings.invalidate_cache)
        return updated


class SiteSettingsManager(models.Manager.from_queryset(SiteSettingsQuerySet)):
    """Manager bound to SiteSettingsQuerySet."""


class SiteSettings(models.Model):
    """Singleton DB configuration controlling platform-wide seasonal themes."""

    class SeasonalTheme(models.TextChoices):
        NONE = "none", "None (Default)"
        WINTER = "winter", "Winter Snowfall"
        DIWALI = "diwali", "Diwali Lights"

    seasonal_theme = models.CharField(
        max_length=20,
        choices=SeasonalTheme.choices,
        default=SeasonalTheme.NONE,
        help_text="Active seasonal backdrop and accent theme displayed across Smart Menu.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    objects = SiteSettingsManager()

    class Meta:
        verbose_name = "Site Settings"
        verbose_name_plural = "Site Settings"

    def __str__(self) -> str:
        return f"Site Settings ({self.get_seasonal_theme_display()})"

    @classmethod
    def cache_key(cls) -> str:
        """Scope cache key to release version and theme registry so deploys never serve stale choices."""
        themes_sig = hashlib.sha256("|".join(cls.SeasonalTheme.values).encode("utf-8")).hexdigest()[:8]
        app_version = getattr(settings, "APP_VERSION", "dev")
        return f"core:site_settings:v2:{app_version}:{themes_sig}"

    @classmethod
    def invalidate_cache(cls) -> None:
        """Clear cached site config so admin updates propagate immediately."""
        try:
            cache.delete(cls.cache_key())
        except Exception as exc:
            logger.warning("Failed to invalidate site settings cache: %s", exc)

    def save(self, *args, **kwargs):
        self.pk = 1
        if not self._state.adding:
            super().save(*args, **kwargs)
            return

        # New unpersisted instance: never pass update_fields to an INSERT
        kwargs.pop("update_fields", None)
        kwargs["force_update"] = False

        if kwargs.get("force_insert"):
            # Guard .objects.create() with a savepoint so concurrent/repeated inserts
            # fall back to UPDATE cleanly without poisoning an outer atomic block.
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError:
                kwargs["force_insert"] = False
                kwargs["force_update"] = True

        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> "SiteSettings":
        """Return the singleton SiteSettings row, creating it if missing."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def get_public_config(cls) -> dict:
        """Return cached public site configuration via read-only lookup (never writes on GET)."""
        cache_key = cls.cache_key()
        resolved_theme = None

        try:
            cached_theme = cache.get(cache_key)
            if isinstance(cached_theme, str) and cached_theme in cls.SeasonalTheme.values:
                resolved_theme = cached_theme
        except Exception as exc:
            logger.warning("Failed to read site settings cache: %s", exc)

        if resolved_theme is None:
            db_theme = (
                cls.objects.filter(pk=1).values_list("seasonal_theme", flat=True).first()
                or cls.SeasonalTheme.NONE
            )
            resolved_theme = (
                db_theme if db_theme in cls.SeasonalTheme.values else cls.SeasonalTheme.NONE
            )
            try:
                cache.set(cache_key, resolved_theme, timeout=SITE_SETTINGS_CACHE_TTL_SECONDS)
            except Exception as exc:
                logger.warning("Failed to write site settings cache: %s", exc)

        return {
            "seasonal_theme": resolved_theme,
            "available_themes": list(cls.SeasonalTheme.values),
        }
