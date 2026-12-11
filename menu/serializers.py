import re

from rest_framework import serializers

from .models import Category, MenuItem, Restaurant
from .services.cloudinary_service import BRANDING_SLOTS

_CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")
MAX_RESTAURANT_DESCRIPTION_LENGTH = 500
MAX_RESTAURANT_DESCRIPTION_LINES = 5


class _AssignedChoicesMixin:
    """Restrict relational field querysets to restaurants assigned to the staff user."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request and request.user and request.user.is_authenticated:
            if "restaurant" in self.fields:
                self.fields["restaurant"].queryset = Restaurant.objects.filter(
                    staff=request.user
                ).distinct()
            if "category" in self.fields:
                self.fields["category"].queryset = (
                    Category.objects.filter(restaurant__staff=request.user)
                    .select_related("restaurant")
                    .distinct()
                )


class StaffRestaurantSerializer(serializers.ModelSerializer):
    """Serializer for staff-managed restaurant profile (description, currency, status, branding)."""

    subscription_tier = serializers.CharField(source="effective_tier", read_only=True)
    plan_status = serializers.CharField(read_only=True)
    plan_ended = serializers.BooleanField(read_only=True)
    is_paid = serializers.BooleanField(source="is_paid_active", read_only=True)
    has_active_subscription = serializers.BooleanField(source="has_pro_access", read_only=True)
    is_on_trial = serializers.BooleanField(source="is_trial_active", read_only=True)
    can_customize_branding = serializers.BooleanField(source="has_pro_access", read_only=True)
    show_branding = serializers.BooleanField(source="should_show_branding", read_only=True)
    max_categories = serializers.IntegerField(read_only=True, allow_null=True)
    max_dishes = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = Restaurant
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "currency",
            "is_active",
            "is_open",
            "subscription_tier",
            "plan_status",
            "plan_ended",
            "is_paid",
            "has_active_subscription",
            "is_on_trial",
            "can_customize_branding",
            "show_branding",
            "max_categories",
            "max_dishes",
            "trial_started_at",
            "trial_ends_at",
            "subscription_expires_at",
            "logo_url",
            "banner_desktop_url",
            "banner_mobile_url",
            "banner_alt",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "name",
            "slug",
            "is_active",
            "subscription_tier",
            "plan_status",
            "plan_ended",
            "is_paid",
            "has_active_subscription",
            "is_on_trial",
            "can_customize_branding",
            "show_branding",
            "max_categories",
            "max_dishes",
            "trial_started_at",
            "trial_ends_at",
            "subscription_expires_at",
            "logo_url",
            "banner_desktop_url",
            "banner_mobile_url",
            "created_at",
            "updated_at",
        )

    def validate_description(self, value: str) -> str:
        normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(normalized) > MAX_RESTAURANT_DESCRIPTION_LENGTH:
            raise serializers.ValidationError(
                f"Description must be {MAX_RESTAURANT_DESCRIPTION_LENGTH} characters or fewer."
            )
        if normalized and len(normalized.split("\n")) > MAX_RESTAURANT_DESCRIPTION_LINES:
            raise serializers.ValidationError(
                f"Description can have at most {MAX_RESTAURANT_DESCRIPTION_LINES} lines."
            )
        return normalized

    def validate_banner_alt(self, value: str) -> str:
        return value.strip()

    def validate_currency(self, value: str) -> str:
        normalized = value.strip().upper()
        if not _CURRENCY_CODE_RE.fullmatch(normalized):
            raise serializers.ValidationError(
                "Currency must be a 3-letter ISO code (for example: INR, USD, EUR)."
            )
        return normalized


class RestaurantStatusSerializer(serializers.Serializer):
    """Optional explicit boolean payload for toggling restaurant open/closed status."""

    is_open = serializers.BooleanField(required=False)


class BrandingUploadSignatureSerializer(serializers.Serializer):
    """Request payload for generating a signed Cloudinary upload signature."""

    slot = serializers.ChoiceField(choices=tuple(BRANDING_SLOTS.keys()))


class BrandingAssetCommitSerializer(serializers.Serializer):
    """Request payload for saving a Cloudinary asset onto a restaurant branding slot."""

    slot = serializers.ChoiceField(choices=tuple(BRANDING_SLOTS.keys()))
    public_id = serializers.CharField(max_length=255)
    version = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    banner_alt = serializers.CharField(max_length=200, required=False, allow_blank=True)

    def validate_banner_alt(self, value: str) -> str:
        return value.strip()


class StaffCategorySerializer(_AssignedChoicesMixin, serializers.ModelSerializer):
    """Serializer for managing categories within assigned restaurants."""

    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = Category
        fields = (
            "id",
            "restaurant",
            "name",
            "display_order",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "is_active", "created_at", "updated_at")

    def validate(self, attrs):
        restaurant = attrs.get("restaurant") or (
            self.instance.restaurant if self.instance else None
        )
        name = attrs.get("name") or (self.instance.name if self.instance else None)
        if restaurant is not None and name is not None:
            queryset = Category.objects.filter(restaurant=restaurant, name=name)
            if self.instance is not None:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError(
                    {"name": "This restaurant already has a category with this name."}
                )

        if self.instance is None and restaurant is not None:
            limit = restaurant.max_categories
            if limit is not None and restaurant.categories.count() >= limit:
                raise serializers.ValidationError(
                    {"non_field_errors": [restaurant.build_limit_message("categories")]}
                )
        return attrs


class StaffMenuItemSerializer(_AssignedChoicesMixin, serializers.ModelSerializer):
    """Serializer for managing menu items and daily availability."""

    restaurant = serializers.PrimaryKeyRelatedField(
        queryset=Restaurant.objects.all(),
        required=False,
    )

    class Meta:
        model = MenuItem
        fields = (
            "id",
            "restaurant",
            "category",
            "name",
            "description",
            "price",
            "dietary_type",
            "is_available_today",
            "is_special",
            "is_active",
            "display_order",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def validate(self, attrs):
        category = attrs.get("category") or (self.instance.category if self.instance else None)
        restaurant = attrs.get("restaurant") or (
            self.instance.restaurant if self.instance else None
        )
        name = attrs.get("name") or (self.instance.name if self.instance else None)

        if category is not None and restaurant is None:
            restaurant = category.restaurant
            attrs["restaurant"] = restaurant

        if (
            category is not None
            and restaurant is not None
            and category.restaurant_id != restaurant.id
        ):
            raise serializers.ValidationError(
                {"category": "Category must belong to the selected restaurant."}
            )

        if category is not None and name is not None:
            queryset = MenuItem.objects.filter(category=category, name=name)
            if self.instance is not None:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError(
                    {"name": "This category already has a menu item with this name."}
                )

        if self.instance is None and restaurant is not None:
            limit = restaurant.max_dishes
            if limit is not None and restaurant.menu_items.count() >= limit:
                raise serializers.ValidationError(
                    {"non_field_errors": [restaurant.build_limit_message("dishes")]}
                )

        return attrs


class MenuItemAvailabilitySerializer(serializers.Serializer):
    """Optional explicit boolean payload for toggling dish availability."""

    is_available_today = serializers.BooleanField(required=False)


class BulkAvailabilitySerializer(serializers.Serializer):
    """Payload for toggling availability across multiple menu items at once."""

    item_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )
    is_available_today = serializers.BooleanField()


class PublicMenuItemSerializer(serializers.ModelSerializer):
    """Read-only dish representation exposed on the customer QR menu."""

    class Meta:
        model = MenuItem
        fields = (
            "id",
            "name",
            "description",
            "price",
            "dietary_type",
            "is_available_today",
            "is_special",
            "display_order",
        )
        read_only_fields = fields


class PublicCategorySerializer(serializers.Serializer):
    """Read-only category grouping dishes for a customer menu section."""

    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    display_order = serializers.IntegerField(read_only=True)
    items = PublicMenuItemSerializer(many=True, read_only=True)


class PublicMenuVisitSerializer(serializers.Serializer):
    """Payload for recording a customer menu visit, QR scan, or NFC tap."""

    source = serializers.ChoiceField(
        choices=("qr", "nfc", "direct"),
        default="direct",
        required=False,
    )
    client_token = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        default="",
    )

    def validate_client_token(self, value: str) -> str:
        return value.strip()


class PublicRestaurantMenuSerializer(serializers.ModelSerializer):
    """Top-level customer QR menu with today's available dishes and full menu."""

    subscription_tier = serializers.CharField(source="effective_tier", read_only=True)
    is_paid = serializers.BooleanField(source="is_paid_active", read_only=True)
    show_branding = serializers.BooleanField(source="should_show_branding", read_only=True)
    available_today = PublicCategorySerializer(many=True, read_only=True)
    all_dishes = PublicCategorySerializer(many=True, read_only=True)

    class Meta:
        model = Restaurant
        fields = (
            "name",
            "slug",
            "description",
            "currency",
            "is_open",
            "subscription_tier",
            "is_paid",
            "show_branding",
            "updated_at",
            "logo_url",
            "banner_desktop_url",
            "banner_mobile_url",
            "banner_alt",
            "available_today",
            "all_dishes",
        )
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.has_pro_access:
            for field in ("logo_url", "banner_desktop_url", "banner_mobile_url", "banner_alt"):
                data[field] = ""
        return data
