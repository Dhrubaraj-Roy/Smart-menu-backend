from datetime import timedelta
from decimal import Decimal
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Sum
from django.utils import timezone
from django.utils.text import slugify

from core.models import TimeStampedModel


def select_visible_menu_groups(categories, max_categories: int | None, max_dishes: int | None):
    """Select active category/item slices respecting Free Plan 3-category and 15-dish caps.

    Categories and items marked `is_available_today=True` are prioritized so staff can pick up
    to 15 available dishes across 3 categories even when unavailable items remain stored.
    """
    non_empty = [
        (category, list(getattr(category, "active_items", [])))
        for category in categories
        if getattr(category, "active_items", [])
    ]
    if max_categories is None and max_dishes is None:
        return non_empty

    if max_categories is not None:
        order_index = {cat.id: idx for idx, (cat, _) in enumerate(non_empty)}
        with_avail = [pair for pair in non_empty if any(i.is_available_today for i in pair[1])]
        only_unavail = [pair for pair in non_empty if not any(i.is_available_today for i in pair[1])]
        chosen = (with_avail + only_unavail)[:max_categories]
        chosen.sort(key=lambda pair: order_index[pair[0].id])
    else:
        chosen = non_empty

    if max_dishes is None:
        return chosen

    picked_ids_by_cat: dict[int, set[int]] = {cat.id: set() for cat, _ in chosen}
    remaining = max_dishes

    # Allocate budget to currently available dishes first, then fill with unavailable dishes
    for avail_flag in (True, False):
        if remaining <= 0:
            break
        for cat, items in chosen:
            if remaining <= 0:
                break
            matching = [item for item in items if item.is_available_today is avail_flag]
            take = matching[:remaining]
            picked_ids_by_cat[cat.id].update(item.id for item in take)
            remaining -= len(take)

    selected = []
    for cat, items in chosen:
        picked_ids = picked_ids_by_cat[cat.id]
        if not picked_ids:
            continue
        selected.append((cat, [item for item in items if item.id in picked_ids]))

    return selected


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

    FREE_CATEGORY_LIMIT = 3
    FREE_DISH_LIMIT = 15
    TRIAL_DURATION_DAYS = 30

    class SubscriptionTier(models.TextChoices):
        FREE = "free", "Free Plan"
        TRIAL = "trial", "30-Day Pro Trial"
        MONTHLY = "monthly", "Monthly Pro Plan"
        YEARLY = "yearly", "Yearly Pro Plan"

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
    table_ordering_enabled = models.BooleanField(default=True)
    subscription_tier = models.CharField(
        max_length=20,
        choices=SubscriptionTier.choices,
        default=SubscriptionTier.FREE,
    )
    trial_started_at = models.DateTimeField(null=True, blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    subscription_expires_at = models.DateTimeField(null=True, blank=True)
    branding_override = models.BooleanField(
        null=True,
        blank=True,
        help_text='Optional manual override for the "Made by Dhruba" attribution tag.',
    )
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

    @property
    def is_trial_active(self) -> bool:
        """Return True while on an unexpired 30-day free Pro trial."""
        if self.subscription_tier != self.SubscriptionTier.TRIAL:
            return False
        if self.trial_ends_at is None:
            return True
        return self.trial_ends_at > timezone.now()

    @property
    def is_paid_active(self) -> bool:
        """Return True while on an active paid Monthly or Yearly Pro plan."""
        if self.subscription_tier not in (
            self.SubscriptionTier.MONTHLY,
            self.SubscriptionTier.YEARLY,
        ):
            return False
        if self.subscription_expires_at is None:
            return True
        return self.subscription_expires_at > timezone.now()

    @property
    def has_pro_access(self) -> bool:
        """Return True when unlimited Pro menu & branding features are active."""
        return self.is_paid_active or self.is_trial_active

    @property
    def effective_tier(self) -> str:
        """Return active tier, falling back to 'free' once a trial or paid plan expires."""
        if self.is_paid_active or self.is_trial_active:
            return self.subscription_tier
        return self.SubscriptionTier.FREE

    @property
    def should_show_branding(self) -> bool:
        """Keep attribution visible on Free and 30-day Free Pro Trial; hide on paid Pro."""
        if self.branding_override is not None:
            return self.branding_override
        return not self.is_paid_active

    @property
    def max_categories(self) -> int | None:
        return None if self.has_pro_access else self.FREE_CATEGORY_LIMIT

    @property
    def max_dishes(self) -> int | None:
        return None if self.has_pro_access else self.FREE_DISH_LIMIT

    @property
    def plan_ended(self) -> bool:
        """Return True when a prior 30-day trial or Pro plan has expired or been downgraded."""
        return self.plan_status in ("trial_ended", "subscription_ended")

    @property
    def plan_status(self) -> str:
        """Return descriptive status ('free', 'trial', 'trial_ended', 'monthly', 'yearly', 'subscription_ended')."""
        if self.is_trial_active:
            return self.SubscriptionTier.TRIAL
        if self.is_paid_active:
            return self.subscription_tier
        if self.subscription_tier == self.SubscriptionTier.TRIAL or (
            self.trial_started_at is not None or self.trial_ends_at is not None
        ):
            return "trial_ended"
        if self.subscription_tier in (
            self.SubscriptionTier.MONTHLY,
            self.SubscriptionTier.YEARLY,
        ) or self.subscription_expires_at is not None:
            return "subscription_ended"
        if self.categories.count() > self.FREE_CATEGORY_LIMIT or self.menu_items.count() > self.FREE_DISH_LIMIT:
            return "subscription_ended"
        return self.SubscriptionTier.FREE

    def would_exceed_free_availability_caps(self, target_item_ids: list[int]) -> bool:
        """Return True if marking `target_item_ids` available exceeds Free 3-category or 15-dish caps."""
        if self.has_pro_access:
            return False
        resulting_qs = MenuItem.objects.filter(
            restaurant=self,
            is_active=True,
        ).filter(models.Q(is_available_today=True) | models.Q(id__in=target_item_ids))

        if self.max_dishes is not None and resulting_qs.count() > self.max_dishes:
            return True
        if (
            self.max_categories is not None
            and resulting_qs.values("category_id").distinct().count() > self.max_categories
        ):
            return True
        return False

    def build_limit_message(self, resource: str = "dishes") -> str:
        """Return contextual Free-limit or ended-plan message for staff actions."""
        if resource == "categories":
            action_phrase = "add more categories"
        elif resource == "availability":
            action_phrase = "make more dishes available"
        elif resource == "branding":
            action_phrase = "upload custom logos or banners"
        else:
            action_phrase = "add more available dishes"

        if self.plan_ended:
            return (
                f"Your Pro plan or 30-day free trial has ended. Subscribe to a Pro Plan to {action_phrase}."
            )
        return (
            f"You're on the Free Plan (up to {self.FREE_CATEGORY_LIMIT} categories & "
            f"{self.FREE_DISH_LIMIT} dishes). Subscribe to a Pro Plan to {action_phrase}."
        )

    def activate_pro_trial(self, days: int = TRIAL_DURATION_DAYS) -> None:
        """Configure a 30-day free Pro trial starting now."""
        now = timezone.now()
        self.subscription_tier = self.SubscriptionTier.TRIAL
        self.trial_started_at = now
        self.trial_ends_at = now + timedelta(days=days)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _generate_unique_slug(Restaurant, self.name, self.pk)
        if self.subscription_tier == self.SubscriptionTier.TRIAL:
            if self.trial_started_at is None:
                self.trial_started_at = timezone.now()
            if self.trial_ends_at is None:
                self.trial_ends_at = self.trial_started_at + timedelta(
                    days=self.TRIAL_DURATION_DAYS
                )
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
    nfc_taps = models.PositiveIntegerField(default=0)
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


_TABLE_NUMBER_RE = re.compile(r"^[A-Za-z0-9-]+$")
MAX_TABLE_NUMBER_LENGTH = 20


def normalize_table_number(raw_value: str | None) -> str:
    """Normalize and validate a table identifier (1-20 alphanumeric/dash chars)."""
    normalized = (raw_value or "").strip().upper()
    if not normalized or len(normalized) > MAX_TABLE_NUMBER_LENGTH:
        raise ValidationError(
            f"Table number must be between 1 and {MAX_TABLE_NUMBER_LENGTH} characters."
        )
    if not _TABLE_NUMBER_RE.fullmatch(normalized):
        raise ValidationError("Table number may only contain letters, numbers, and hyphens.")
    return normalized


class TableBill(TimeStampedModel):
    """Open or paid running bill aggregating accepted orders for one restaurant table."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        PAID = "paid", "Paid"

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="table_bills",
    )
    table_number = models.CharField(max_length=MAX_TABLE_NUMBER_LENGTH)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
    )
    currency = models.CharField(max_length=10, default="INR")
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        indexes = [
            models.Index(
                fields=["restaurant", "table_number", "status"],
                name="table_bill_lookup_idx",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "table_number"],
                condition=models.Q(status="open"),
                name="unique_open_bill_per_table",
            )
        ]

    def recalculate_total(self) -> Decimal:
        """Recompute simple-sum bill total from non-rejected linked orders."""
        aggregated = (
            self.orders.exclude(status=TableOrder.Status.REJECTED)
            .aggregate(total=Sum("total_amount"))
            .get("total")
        )
        self.total_amount = aggregated if aggregated is not None else Decimal("0.00")
        self.save(update_fields=["total_amount", "updated_at"])
        return self.total_amount

    def __str__(self) -> str:
        return f"{self.restaurant.name} · Table {self.table_number} ({self.get_status_display()})"


class TableOrder(TimeStampedModel):
    """Customer order submitted from a table QR link and routed to the kitchen."""

    class Status(models.TextChoices):
        PENDING = "pending", "New"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        SERVED = "served", "Served"
        REJECTED = "rejected", "Rejected"

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="table_orders",
    )
    bill = models.ForeignKey(
        TableBill,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )
    order_number = models.PositiveIntegerField()
    table_number = models.CharField(max_length=MAX_TABLE_NUMBER_LENGTH)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    customer_note = models.TextField(blank=True)
    client_token = models.CharField(max_length=64, blank=True, db_index=True)
    client_ip_hash = models.CharField(max_length=32, blank=True, db_index=True)
    session_closed = models.BooleanField(default=False)
    idempotency_key = models.CharField(max_length=64, blank=True)
    currency = models.CharField(max_length=10, default="INR")
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["restaurant", "status", "created_at"],
                name="order_rest_status_idx",
            ),
            models.Index(
                fields=["restaurant", "table_number", "created_at"],
                name="order_rest_table_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "order_number"],
                name="unique_order_number_per_restaurant",
            ),
            models.UniqueConstraint(
                fields=["restaurant", "idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="unique_order_idempotency_per_restaurant",
            ),
        ]

    def __str__(self) -> str:
        return f"#{self.order_number} · Table {self.table_number} ({self.restaurant.name})"


class TableOrderItem(TimeStampedModel):
    """Line-item snapshot of a dish ordered in a TableOrder."""

    order = models.ForeignKey(
        TableOrder,
        on_delete=models.CASCADE,
        related_name="items",
    )
    menu_item = models.ForeignKey(
        MenuItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="table_order_items",
    )
    item_name = models.CharField(max_length=150)
    dietary_type = models.CharField(
        max_length=10,
        choices=MenuItem.DietaryType.choices,
        default=MenuItem.DietaryType.VEG,
    )
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(50)]
    )

    class Meta:
        ordering = ["id"]

    @property
    def line_total(self) -> Decimal:
        return self.unit_price * self.quantity

    def __str__(self) -> str:
        return f"{self.quantity}x {self.item_name}"
