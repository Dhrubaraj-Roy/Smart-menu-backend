from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Category, MenuItem, Restaurant
from .permissions import IsRestaurantStaff
from .serializers import (
    BrandingAssetCommitSerializer,
    BrandingUploadSignatureSerializer,
    BulkAvailabilitySerializer,
    MenuItemAvailabilitySerializer,
    PublicRestaurantMenuSerializer,
    RestaurantStatusSerializer,
    StaffCategorySerializer,
    StaffMenuItemSerializer,
    StaffRestaurantSerializer,
)
from .services.cloudinary_service import (
    CloudinaryConfigurationError,
    InvalidBrandingSlotError,
    build_delivery_url,
    create_branding_upload_signature,
    destroy_asset,
    get_slot_config,
    validate_slot_public_id,
)


def _parse_bool_param(value: str | None) -> bool | None:
    """Parse common query parameter boolean strings."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes"}:
        return True
    if normalized in {"0", "false", "no"}:
        return False
    return None


def _parse_int_param(params, key: str) -> int | None:
    """Parse an integer query parameter or raise a clean 400 validation error."""
    raw = params.get(key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError({key: f"'{key}' must be a valid integer."}) from exc


def _apply_common_item_filters(queryset, params):
    """Apply shared optional dietary, special, and search filters to MenuItem querysets."""
    if dietary_type := params.get("dietary_type"):
        if dietary_type not in MenuItem.DietaryType.values:
            raise ValidationError(
                {
                    "dietary_type": (
                        f"Invalid choice '{dietary_type}'. "
                        f"Expected one of: {', '.join(MenuItem.DietaryType.values)}."
                    )
                }
            )
        queryset = queryset.filter(dietary_type=dietary_type)
    if (special := _parse_bool_param(params.get("is_special"))) is not None:
        queryset = queryset.filter(is_special=special)
    if search := params.get("search"):
        queryset = queryset.filter(
            Q(name__icontains=search) | Q(description__icontains=search)
        )
    return queryset


class StaffRestaurantViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Profile and branding endpoints for restaurants assigned to the authenticated staff user."""

    serializer_class = StaffRestaurantSerializer
    permission_classes = [IsAuthenticated, IsRestaurantStaff]

    def get_queryset(self):
        return Restaurant.objects.filter(staff=self.request.user).distinct()

    @action(detail=True, methods=["patch", "post"], url_path="status")
    def toggle_status(self, request, pk=None):
        """Set or flip `is_open` so staff can open or close the restaurant in one click."""
        restaurant = self.get_object()
        serializer = RestaurantStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            locked_restaurant = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
            new_value = serializer.validated_data.get("is_open", not locked_restaurant.is_open)
            locked_restaurant.is_open = new_value
            locked_restaurant.save(update_fields=["is_open", "updated_at"])

        return Response(
            StaffRestaurantSerializer(
                locked_restaurant, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="branding/upload-signature")
    def branding_upload_signature(self, request, pk=None):
        """Return a short-lived signed Cloudinary upload payload for one branding slot."""
        restaurant = self.get_object()
        serializer = BrandingUploadSignatureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        slot = serializer.validated_data["slot"]
        try:
            payload = create_branding_upload_signature(restaurant.id, slot)
        except CloudinaryConfigurationError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(payload, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="branding")
    def update_branding(self, request, pk=None):
        """Verify and save an uploaded Cloudinary asset onto a restaurant branding slot."""
        restaurant = self.get_object()
        serializer = BrandingAssetCommitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        slot = serializer.validated_data["slot"]
        raw_public_id = serializer.validated_data["public_id"]
        version = serializer.validated_data.get("version")

        try:
            slot_config = get_slot_config(slot)
            validated_public_id = validate_slot_public_id(restaurant.id, slot, raw_public_id)
            delivery_url = build_delivery_url(validated_public_id, slot, version=version)
        except ValueError as exc:
            raise ValidationError({"public_id": str(exc)}) from exc
        except CloudinaryConfigurationError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        url_field = slot_config["url_field"]
        public_id_field = slot_config["public_id_field"]

        with transaction.atomic():
            locked_restaurant = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
            previous_public_id = getattr(locked_restaurant, public_id_field)

            setattr(locked_restaurant, url_field, delivery_url)
            setattr(locked_restaurant, public_id_field, validated_public_id)
            update_fields = [url_field, public_id_field, "updated_at"]

            if "banner_alt" in serializer.validated_data:
                locked_restaurant.banner_alt = serializer.validated_data["banner_alt"]
                update_fields.append("banner_alt")

            locked_restaurant.save(update_fields=update_fields)

            if previous_public_id and previous_public_id != validated_public_id:
                transaction.on_commit(lambda pid=previous_public_id: destroy_asset(pid))

        return Response(
            StaffRestaurantSerializer(
                locked_restaurant, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["delete"], url_path=r"branding/(?P<slot>[^/.]+)")
    def delete_branding_slot(self, request, pk=None, slot: str = ""):
        """Clear a restaurant branding slot and clean up the old Cloudinary asset."""
        restaurant = self.get_object()
        try:
            slot_config = get_slot_config(slot)
        except InvalidBrandingSlotError as exc:
            raise ValidationError({"slot": str(exc)}) from exc

        url_field = slot_config["url_field"]
        public_id_field = slot_config["public_id_field"]

        with transaction.atomic():
            locked_restaurant = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
            previous_public_id = getattr(locked_restaurant, public_id_field)

            setattr(locked_restaurant, url_field, "")
            setattr(locked_restaurant, public_id_field, "")
            locked_restaurant.save(update_fields=[url_field, public_id_field, "updated_at"])

            if previous_public_id:
                transaction.on_commit(lambda pid=previous_public_id: destroy_asset(pid))

        return Response(
            StaffRestaurantSerializer(
                locked_restaurant, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_200_OK,
        )


class StaffCategoryViewSet(viewsets.ModelViewSet):
    """CRUD endpoints for categories within the staff user's assigned restaurants."""

    serializer_class = StaffCategorySerializer
    permission_classes = [IsAuthenticated, IsRestaurantStaff]

    def get_queryset(self):
        queryset = Category.with_active_status(
            Category.objects.filter(restaurant__staff=self.request.user)
            .select_related("restaurant")
            .distinct()
        )
        if (restaurant_id := _parse_int_param(self.request.query_params, "restaurant")) is not None:
            queryset = queryset.filter(restaurant_id=restaurant_id)
        return queryset


class StaffMenuItemViewSet(viewsets.ModelViewSet):
    """CRUD and daily availability toggle endpoints for a restaurant's staff."""

    serializer_class = StaffMenuItemSerializer
    permission_classes = [IsAuthenticated, IsRestaurantStaff]

    def get_queryset(self):
        queryset = (
            MenuItem.objects.filter(restaurant__staff=self.request.user)
            .select_related("restaurant", "category")
            .distinct()
        )

        params = self.request.query_params
        if (restaurant_id := _parse_int_param(params, "restaurant")) is not None:
            queryset = queryset.filter(restaurant_id=restaurant_id)
        if (category_id := _parse_int_param(params, "category")) is not None:
            queryset = queryset.filter(category_id=category_id)
        if (available := _parse_bool_param(params.get("is_available_today"))) is not None:
            queryset = queryset.filter(is_available_today=available)
        if (active := _parse_bool_param(params.get("is_active"))) is not None:
            queryset = queryset.filter(is_active=active)
        return _apply_common_item_filters(queryset, params)

    @action(detail=True, methods=["patch", "post"], url_path="availability")
    def availability(self, request, pk=None):
        """Set or flip `is_available_today` on a single menu item."""
        item = self.get_object()
        serializer = MenuItemAvailabilitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        new_value = serializer.validated_data.get(
            "is_available_today", not item.is_available_today
        )
        item.is_available_today = new_value
        item.save(update_fields=["is_available_today", "updated_at"])

        return Response(
            StaffMenuItemSerializer(item, context=self.get_serializer_context()).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="bulk-availability")
    def bulk_availability(self, request):
        """Bulk update `is_available_today` for menu items in assigned restaurants."""
        serializer = BulkAvailabilitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        item_ids = serializer.validated_data["item_ids"]
        is_available_today = serializer.validated_data["is_available_today"]
        assigned_item_ids = list(
            MenuItem.objects.filter(
                restaurant__staff=request.user,
                id__in=item_ids,
            )
            .values_list("id", flat=True)
            .distinct()
        )
        updated_count = MenuItem.objects.filter(id__in=assigned_item_ids).update(
            is_available_today=is_available_today,
            updated_at=timezone.now(),
        )
        return Response(
            {
                "updated_count": updated_count,
                "is_available_today": is_available_today,
            },
            status=status.HTTP_200_OK,
        )


class PublicMenuDetailView(APIView):
    """Unauthenticated customer QR menu endpoint looked up by restaurant slug."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @staticmethod
    def _category_group(category: Category, items: list[MenuItem]) -> dict:
        return {
            "id": category.id,
            "name": category.name,
            "display_order": category.display_order,
            "items": items,
        }

    def get(self, request, slug: str):
        restaurant = get_object_or_404(Restaurant, slug=slug, is_active=True)

        active_items = MenuItem.objects.filter(
            restaurant=restaurant,
            is_active=True,
        ).order_by("display_order", "name")
        active_items = _apply_common_item_filters(active_items, request.query_params)

        categories = (
            Category.objects.filter(restaurant=restaurant)
            .order_by("display_order", "name")
            .prefetch_related(
                Prefetch("items", queryset=active_items, to_attr="active_items")
            )
        )

        available_today = []
        all_dishes = []
        for category in categories:
            if not category.active_items:
                continue
            all_dishes.append(self._category_group(category, category.active_items))
            today_items = [item for item in category.active_items if item.is_available_today]
            if today_items:
                available_today.append(self._category_group(category, today_items))

        restaurant.available_today = available_today
        restaurant.all_dishes = all_dishes

        return Response(
            PublicRestaurantMenuSerializer(restaurant).data,
            status=status.HTTP_200_OK,
        )
