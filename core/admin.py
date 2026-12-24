from django.contrib import admin

from .models import SiteSettings


@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    """Singleton Django Admin view so platform seasonal themes can be switched in one place."""

    list_display = ("__str__", "seasonal_theme", "updated_at")
    list_editable = ("seasonal_theme",)
    fields = ("seasonal_theme", "updated_at")
    readonly_fields = ("updated_at",)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not SiteSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
