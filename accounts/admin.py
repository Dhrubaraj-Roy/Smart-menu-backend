from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Admin configuration for the custom User model."""

    list_display = ("username", "email", "first_name", "last_name", "is_staff", "is_active")
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Contact", {"fields": ("phone_number",)}),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        ("Contact", {"fields": ("phone_number",)}),
    )
