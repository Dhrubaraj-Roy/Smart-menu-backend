from django.contrib import admin

from .models import Category, MenuItem, Restaurant


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "currency", "is_open", "is_active", "created_at")
    list_filter = ("is_open", "is_active", "currency")
    list_editable = ("is_open",)
    search_fields = ("name", "slug", "staff__username", "staff__email")
    filter_horizontal = ("staff",)
    prepopulated_fields = {"slug": ("name",)}
    fieldsets = (
        (
            None,
            {
                "fields": ("name", "slug", "description", "currency", "is_open", "is_active", "staff"),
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
