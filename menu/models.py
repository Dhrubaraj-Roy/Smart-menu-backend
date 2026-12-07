from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from core.models import TimeStampedModel


def _generate_unique_slug(model_cls, name: str, instance_pk=None) -> str:
    """Return a unique slug derived from `name` for `model_cls`."""
    base_slug = slugify(name) or "restaurant"
    candidate = base_slug
    counter = 2
    queryset = model_cls.objects.all()
    if instance_pk is not None:
        queryset = queryset.exclude(pk=instance_pk)

    while queryset.filter(slug=candidate).exists():
        candidate = f"{base_slug}-{counter}"
        counter += 1
    return candidate


class Restaurant(TimeStampedModel):
    """A restaurant whose daily menu is published via a unique QR slug."""

    staff = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="restaurants",
        blank=True,
    )
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=160, unique=True, blank=True)
    description = models.TextField(blank=True)
    currency = models.CharField(max_length=10, default="INR")
    is_active = models.BooleanField(default=True)
    is_open = models.BooleanField(default=True)
    last_staff_active_at = models.DateTimeField(null=True, blank=True)
    logo_url = models.URLField(max_length=500, blank=True)
    logo_public_id = models.CharField(max_length=255, blank=True)
    banner_desktop_url = models.URLField(max_length=500, blank=True)
    banner_desktop_public_id = models.CharField(max_length=255, blank=True)
    banner_mobile_url = models.URLField(max_length=500, blank=True)
    banner_mobile_public_id = models.CharField(max_length=255, blank=True)
    banner_alt = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _generate_unique_slug(Restaurant, self.name, self.pk)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Category(TimeStampedModel):
    """A menu section (e.g. Starters, Main Course) within a restaurant."""

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="categories",
    )
    name = models.CharField(max_length=100)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name_plural = "categories"
        ordering = ["display_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "name"],
                name="unique_category_per_restaurant",
            )
        ]

    @property
    def is_active(self) -> bool:
        """Return True automatically when at least one dish in this category is active."""
        if hasattr(self, "has_active_items"):
            return bool(self.has_active_items)
        return self.items.filter(is_active=True).exists()

    @classmethod
    def with_active_status(cls, queryset=None):
        """Annotate categories with whether any linked dish is active."""
        base_qs = queryset if queryset is not None else cls.objects.all()
        return base_qs.annotate(
            has_active_items=models.Exists(
                MenuItem.objects.filter(category=models.OuterRef("pk"), is_active=True)
            )
        )

    def __str__(self) -> str:
        return f"{self.restaurant.name} — {self.name}"


class MenuItem(TimeStampedModel):
    """An individual dish or beverage whose daily availability can be toggled."""

    class DietaryType(models.TextChoices):
        VEG = "VEG", "Veg"
        NON_VEG = "NON_VEG", "Non-Veg"
        VEGAN = "VEGAN", "Vegan"
        EGG = "EGG", "Contains Egg"

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="menu_items",
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name="items",
    )
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    dietary_type = models.CharField(
        max_length=10,
        choices=DietaryType.choices,
        default=DietaryType.VEG,
    )
    is_available_today = models.BooleanField(default=True)
    is_special = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["display_order", "name"]
        indexes = [
            models.Index(
                fields=["restaurant", "is_active", "is_available_today"],
                name="menu_item_public_idx",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["category", "name"],
                name="unique_item_per_category",
            )
        ]

    def clean(self):
        super().clean()
        if self.category_id and not self.restaurant_id:
            self.restaurant = self.category.restaurant
        if (
            self.category_id
            and self.restaurant_id
            and self.category.restaurant_id != self.restaurant_id
        ):
            raise ValidationError(
                {"category": "Category must belong to the selected restaurant."}
            )

    def save(self, *args, **kwargs):
        if self.category_id and not self.restaurant_id:
            self.restaurant = self.category.restaurant
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} ({self.restaurant.name})"


class RestaurantDailyStats(TimeStampedModel):
    """Per-restaurant daily rollup of customer menu visits and QR scans."""

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="daily_stats",
    )
    date = models.DateField(default=timezone.localdate)
    total_visits = models.PositiveIntegerField(default=0)
    unique_visitors = models.PositiveIntegerField(default=0)
    qr_scans = models.PositiveIntegerField(default=0)
    home_visits = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "restaurant daily stats"
        verbose_name_plural = "restaurant daily stats"
        ordering = ["-date", "-unique_visitors", "restaurant__name"]
        indexes = [
            models.Index(fields=["date", "restaurant"], name="daily_stats_date_rest_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "date"],
                name="unique_restaurant_daily_stats",
            )
        ]

    def __str__(self) -> str:
        return f"{self.restaurant.name} ({self.date})"


class DailyVisitorFingerprint(models.Model):
    """Ephemeral 24-48h anonymized daily hash for deduplicating unique menu visitors."""

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="visitor_fingerprints",
    )
    date = models.DateField(default=timezone.localdate)
    visitor_hash = models.CharField(max_length=32)

    class Meta:
        indexes = [
            models.Index(fields=["date"], name="visitor_fp_date_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "date", "visitor_hash"],
                name="unique_daily_visitor_fingerprint",
            )
        ]

    def __str__(self) -> str:
        return f"{self.restaurant_id}:{self.date}:{self.visitor_hash[:8]}"
