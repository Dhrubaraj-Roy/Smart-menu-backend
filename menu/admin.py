from datetime import timedelta

from django.contrib import admin
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    Category,
    DailyVisitorFingerprint,
    MenuItem,
    Restaurant,
    RestaurantDailyStats,
    TableBill,
    TableOrder,
    TableOrderItem,
)


def _summarize_stats_window(start_date, end_date) -> dict:
    """Return aggregated customer visit and restaurant activity counts for an inclusive date range."""
    return RestaurantDailyStats.objects.filter(
        date__gte=start_date,
        date__lte=end_date,
    ).aggregate(
        active_restaurants=Count("restaurant_id", distinct=True),
        unique_visitors=Coalesce(Sum("unique_visitors"), 0),
        total_visits=Coalesce(Sum("total_visits"), 0),
        qr_scans=Coalesce(Sum("qr_scans"), 0),
        nfc_taps=Coalesce(Sum("nfc_taps"), 0),
        home_visits=Coalesce(Sum("home_visits"), 0),
    )


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "subscription_tier",
        "trial_ends_at",
        "subscription_expires_at",
        "currency",
        "is_open",
        "is_active",
        "visitors_today",
        "visitors_30d",
        "last_staff_active_at",
    )
    list_filter = ("subscription_tier", "is_open", "is_active", "currency")
    list_editable = ("is_open",)
    readonly_fields = ("last_staff_active_at",)
    search_fields = ("name", "slug", "staff__username", "staff__email")
    filter_horizontal = ("staff",)
    prepopulated_fields = {"slug": ("name",)}
    actions = ("start_30_day_pro_trial",)
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "slug",
                    "description",
                    "currency",
                    "is_open",
                    "is_active",
                    "last_staff_active_at",
                    "staff",
                ),
            },
        ),
        (
            "Subscription & Plan",
            {
                "fields": (
                    "subscription_tier",
                    "trial_started_at",
                    "trial_ends_at",
                    "subscription_expires_at",
                    "branding_override",
                ),
            },
        ),
        (
            "Branding (Cloudinary)",
            {
                "fields": (
                    "logo_url",
                    "logo_public_id",
                    "banner_desktop_url",
                    "banner_desktop_public_id",
                    "banner_mobile_url",
                    "banner_mobile_public_id",
                    "banner_alt",
                ),
            },
        ),
    )

    @admin.action(description="Start 30-day Free Pro Trial")
    def start_30_day_pro_trial(self, request, queryset):
        for restaurant in queryset:
            restaurant.activate_pro_trial()
            restaurant.save(
                update_fields=["subscription_tier", "trial_started_at", "trial_ends_at", "updated_at"]
            )

    def get_queryset(self, request):
        today = timezone.localdate()
        thirty_days_ago = today - timedelta(days=29)
        return (
            super()
            .get_queryset(request)
            .annotate(
                _visitors_today=Coalesce(
                    Sum("daily_stats__unique_visitors", filter=Q(daily_stats__date=today)),
                    0,
                ),
                _visitors_30d=Coalesce(
                    Sum(
                        "daily_stats__unique_visitors",
                        filter=Q(daily_stats__date__gte=thirty_days_ago),
                    ),
                    0,
                ),
            )
        )

    @admin.display(ordering="_visitors_today", description="Visitors Today")
    def visitors_today(self, obj: Restaurant) -> int:
        return obj._visitors_today

    @admin.display(ordering="_visitors_30d", description="Visitors (30d)")
    def visitors_30d(self, obj: Restaurant) -> int:
        return obj._visitors_30d


@admin.register(RestaurantDailyStats)
class RestaurantDailyStatsAdmin(admin.ModelAdmin):
    list_display = (
        "restaurant",
        "date",
        "unique_visitors",
        "total_visits",
        "qr_scans",
        "nfc_taps",
        "home_visits",
    )
    list_filter = ("date", "restaurant")
    list_select_related = ("restaurant",)
    date_hierarchy = "date"
    search_fields = ("restaurant__name", "restaurant__slug")
    ordering = ("-date", "-unique_visitors", "restaurant__name")
    readonly_fields = (
        "restaurant",
        "date",
        "unique_visitors",
        "total_visits",
        "qr_scans",
        "nfc_taps",
        "home_visits",
        "created_at",
        "updated_at",
    )
    change_list_template = "admin/menu/restaurantdailystats/change_list.html"

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def changelist_view(self, request, extra_context=None):
        today = timezone.localdate()
        start_of_today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)

        # Keep ephemeral deduplication table lean without adding overhead to public visit requests.
        DailyVisitorFingerprint.objects.filter(date__lt=today - timedelta(days=2)).delete()

        today_stats = _summarize_stats_window(today, today)
        today_stats["staff_active_restaurants"] = Restaurant.objects.filter(
            is_active=True,
            last_staff_active_at__gte=start_of_today,
        ).count()
        today_stats["combined_active_restaurants"] = (
            Restaurant.objects.filter(
                Q(last_staff_active_at__gte=start_of_today) | Q(daily_stats__date=today),
                is_active=True,
            )
            .distinct()
            .count()
        )

        context = {
            **(extra_context or {}),
            "metrics_today": today_stats,
            "metrics_7d": _summarize_stats_window(today - timedelta(days=6), today),
            "metrics_30d": _summarize_stats_window(today - timedelta(days=29), today),
            "total_active_restaurants": Restaurant.objects.filter(is_active=True).count(),
            "metrics_date": today,
        }
        return super().changelist_view(request, extra_context=context)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "restaurant", "display_order", "is_active")
    list_filter = ("restaurant",)
    search_fields = ("name", "restaurant__name")
    ordering = ("restaurant", "display_order", "name")

    def get_queryset(self, request):
        return Category.with_active_status(super().get_queryset(request))

    @admin.display(boolean=True, description="Active")
    def is_active(self, obj: Category) -> bool:
        return obj.is_active


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "restaurant",
        "category",
        "price",
        "dietary_type",
        "is_available_today",
        "is_special",
        "is_active",
    )
    list_filter = ("restaurant", "category", "dietary_type", "is_available_today", "is_active")
    list_editable = ("is_available_today", "is_special", "is_active")
    search_fields = ("name", "description", "restaurant__name", "category__name")
    ordering = ("restaurant", "category", "display_order", "name")


class TableOrderItemInline(admin.TabularInline):
    model = TableOrderItem
    extra = 0
    readonly_fields = ("menu_item", "item_name", "dietary_type", "unit_price", "quantity")


@admin.register(TableOrder)
class TableOrderAdmin(admin.ModelAdmin):
    list_display = (
        "order_number",
        "restaurant",
        "table_number",
        "status",
        "total_amount",
        "currency",
        "session_closed",
        "created_at",
    )
    list_filter = ("status", "session_closed", "restaurant")
    search_fields = ("restaurant__name", "table_number", "customer_note")
    inlines = (TableOrderItemInline,)
    ordering = ("-created_at",)


@admin.register(TableBill)
class TableBillAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "restaurant",
        "table_number",
        "status",
        "total_amount",
        "currency",
        "paid_at",
        "created_at",
    )
    list_filter = ("status", "restaurant")
    search_fields = ("restaurant__name", "table_number")
    ordering = ("-updated_at",)
