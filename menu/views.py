from datetime import timedelta
import hashlib

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Max, OuterRef, Prefetch, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import parse_etags
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    Category,
    DailyVisitorFingerprint,
    MenuItem,
    Restaurant,
    RestaurantDailyStats,
    select_visible_menu_groups,
)
from .permissions import IsRestaurantStaff
from .serializers import (
    BrandingAssetCommitSerializer,
    BrandingUploadSignatureSerializer,
    BulkAvailabilitySerializer,
    MenuItemAvailabilitySerializer,
    PublicMenuVisitSerializer,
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


def _extract_item_filter_values(params):
    """Validate and extract optional dietary, special, and search filters."""
    dietary_type = params.get("dietary_type") or ""
    if dietary_type and dietary_type not in MenuItem.DietaryType.values:
        raise ValidationError(
            {
                "dietary_type": (
                    f"Invalid choice '{dietary_type}'. "
                    f"Expected one of: {', '.join(MenuItem.DietaryType.values)}."
                )
            }
        )
    special = _parse_bool_param(params.get("is_special"))
    search = params.get("search") or ""
    return dietary_type, special, search


def _apply_extracted_item_filters(
    queryset, dietary_type: str, special: bool | None, search: str
):
    """Apply already-validated dietary, special, and search filters to a MenuItem queryset."""
    if dietary_type:
        queryset = queryset.filter(dietary_type=dietary_type)
    if special is not None:
        queryset = queryset.filter(is_special=special)
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search) | Q(description__icontains=search)
        )
    return queryset


def _apply_common_item_filters(queryset, params):
    """Apply shared optional dietary, special, and search filters to MenuItem querysets."""
    dietary_type, special, search = _extract_item_filter_values(params)
    return _apply_extracted_item_filters(queryset, dietary_type, special, search)


def _build_public_menu_etag(
    restaurant: Restaurant,
    dietary_type: str,
    special: bool | None,
    search: str,
) -> str:
    """Build a strong ETag reflecting restaurant, category, item, and filter state."""
    cat_max = getattr(restaurant, "category_max_updated", None)
    cat_count = getattr(restaurant, "category_count", 0) or 0
    item_max = getattr(restaurant, "item_max_updated", None)
    item_count = getattr(restaurant, "item_count", 0) or 0
    avail_count = getattr(restaurant, "available_item_count", 0) or 0

    raw = "|".join(
        [
            str(restaurant.pk),
            restaurant.updated_at.isoformat() if restaurant.updated_at else "",
            str(int(restaurant.is_open)),
            restaurant.effective_tier,
            str(int(restaurant.should_show_branding)),
            str(cat_count),
            cat_max.isoformat() if cat_max else "",
            str(item_count),
            item_max.isoformat() if item_max else "",
            str(avail_count),
            dietary_type,
            "" if special is None else str(int(special)),
            search,
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f'"{digest}"'


def _item_matches_filters(item: MenuItem, dietary_type: str, special: bool | None, search: str) -> bool:
    """Apply public menu item filters in memory after enforcing plan visibility caps."""
    if dietary_type and item.dietary_type != dietary_type:
        return False
    if special is not None and item.is_special != special:
        return False
    if search:
        needle = search.lower()
        if needle not in item.name.lower() and needle not in (item.description or "").lower():
            return False
    return True


_BOT_UA_MARKERS = (
    "bot",
    "crawler",
    "spider",
    "slurp",
    "whatsapp",
    "telegram",
    "facebookexternalhit",
    "preview",
    "headless",
    "lighthouse",
    "curl/",
    "python-requests",
    "wget/",
)


def _is_bot_user_agent(user_agent: str) -> bool:
    normalized = user_agent.strip().lower()
    if not normalized:
        return True
    return any(marker in normalized for marker in _BOT_UA_MARKERS)


def _extract_client_ip(request) -> str:
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "").strip()


def _require_pro_branding(restaurant: Restaurant):
    """Return a 403 response when a Free-plan restaurant tries to upload custom branding."""
    if not restaurant.has_pro_access:
        return Response(
            {"detail": restaurant.build_limit_message("branding")},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


class _StaffActivityMixin:
    """Lazily record staff engagement on assigned restaurants (at most once per hour)."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.user and request.user.is_authenticated:
            now = timezone.now()
            cutoff = now - timedelta(hours=1)
            Restaurant.objects.filter(
                Q(last_staff_active_at__isnull=True) | Q(last_staff_active_at__lt=cutoff),
                staff=request.user,
            ).update(last_staff_active_at=now)


class StaffRestaurantViewSet(
    _StaffActivityMixin,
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
        if denied := _require_pro_branding(restaurant):
            return denied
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
        if denied := _require_pro_branding(restaurant):
            return denied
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


class StaffCategoryViewSet(_StaffActivityMixin, viewsets.ModelViewSet):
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


class StaffMenuItemViewSet(_StaffActivityMixin, viewsets.ModelViewSet):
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
        if new_value and item.restaurant.would_exceed_free_availability_caps([item.id]):
            return Response(
                {"detail": item.restaurant.build_limit_message("availability")},
                status=status.HTTP_403_FORBIDDEN,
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
        assigned_items = list(
            MenuItem.objects.filter(
                restaurant__staff=request.user,
                id__in=item_ids,
            )
            .select_related("restaurant")
            .distinct()
        )
        if is_available_today:
            items_by_restaurant: dict[int, tuple[Restaurant, list[int]]] = {}
            for item in assigned_items:
                rest_id = item.restaurant_id
                if rest_id not in items_by_restaurant:
                    items_by_restaurant[rest_id] = (item.restaurant, [])
                items_by_restaurant[rest_id][1].append(item.id)
            for restaurant_obj, rest_item_ids in items_by_restaurant.values():
                if restaurant_obj.would_exceed_free_availability_caps(rest_item_ids):
                    return Response(
                        {"detail": restaurant_obj.build_limit_message("availability")},
                        status=status.HTTP_403_FORBIDDEN,
                    )

        assigned_item_ids = [item.id for item in assigned_items]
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

    @staticmethod
    def _get_restaurant_with_etag_meta(slug: str) -> Restaurant:
        category_agg = (
            Category.objects.filter(restaurant_id=OuterRef("pk"))
            .order_by()
            .values("restaurant_id")
        )
        item_agg = (
            MenuItem.objects.filter(restaurant_id=OuterRef("pk"))
            .order_by()
            .values("restaurant_id")
        )
        active_available_agg = (
            MenuItem.objects.filter(
                restaurant_id=OuterRef("pk"),
                is_active=True,
                is_available_today=True,
            )
            .order_by()
            .values("restaurant_id")
        )
        return get_object_or_404(
            Restaurant.objects.annotate(
                category_count=Subquery(category_agg.annotate(c=Count("id")).values("c")[:1]),
                category_max_updated=Subquery(
                    category_agg.annotate(m=Max("updated_at")).values("m")[:1]
                ),
                item_count=Subquery(item_agg.annotate(c=Count("id")).values("c")[:1]),
                item_max_updated=Subquery(item_agg.annotate(m=Max("updated_at")).values("m")[:1]),
                available_item_count=Subquery(
                    active_available_agg.annotate(c=Count("id")).values("c")[:1]
                ),
            ),
            slug=slug,
            is_active=True,
        )

    def get(self, request, slug: str):
        dietary_type, special, search = _extract_item_filter_values(request.query_params)
        restaurant = self._get_restaurant_with_etag_meta(slug)
        etag = _build_public_menu_etag(restaurant, dietary_type, special, search)
        response_headers = {
            "ETag": etag,
            "Cache-Control": "no-cache",
        }

        if_none_match = request.META.get("HTTP_IF_NONE_MATCH", "")
        if if_none_match:
            client_etags = parse_etags(if_none_match)
            if "*" in client_etags or etag in client_etags or f"W/{etag}" in client_etags:
                return Response(
                    status=status.HTTP_304_NOT_MODIFIED,
                    headers=response_headers,
                )

        max_categories = restaurant.max_categories
        max_dishes = restaurant.max_dishes
        has_plan_caps = max_categories is not None or max_dishes is not None

        active_items = MenuItem.objects.filter(
            restaurant=restaurant,
            is_active=True,
        ).order_by("display_order", "name")

        if not has_plan_caps:
            active_items = _apply_extracted_item_filters(
                active_items, dietary_type, special, search
            )

        categories = (
            Category.objects.filter(restaurant=restaurant)
            .order_by("display_order", "name")
            .prefetch_related(
                Prefetch("items", queryset=active_items, to_attr="active_items")
            )
        )

        available_today = []
        all_dishes = []
        groups = select_visible_menu_groups(categories, max_categories, max_dishes)

        for category, visible_items in groups:
            if has_plan_caps and (dietary_type or special is not None or search):
                visible_items = [
                    item
                    for item in visible_items
                    if _item_matches_filters(item, dietary_type, special, search)
                ]
            if not visible_items:
                continue

            all_dishes.append(self._category_group(category, visible_items))
            today_items = [item for item in visible_items if item.is_available_today]
            if today_items:
                available_today.append(self._category_group(category, today_items))

        restaurant.available_today = available_today
        restaurant.all_dishes = all_dishes

        return Response(
            PublicRestaurantMenuSerializer(restaurant).data,
            status=status.HTTP_200_OK,
            headers=response_headers,
        )


class PublicMenuVisitView(APIView):
    """Lightweight privacy-safe visit/QR-scan counter for public customer menus."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, slug: str):
        restaurant = get_object_or_404(Restaurant, slug=slug, is_active=True)
        serializer = PublicMenuVisitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_agent = request.META.get("HTTP_USER_AGENT", "")
        if _is_bot_user_agent(user_agent):
            return Response(status=status.HTTP_204_NO_CONTENT)

        source = serializer.validated_data.get("source", "direct")
        client_token = serializer.validated_data.get("client_token", "")
        client_ip = _extract_client_ip(request)
        today = timezone.localdate()

        raw_identity = f"{settings.SECRET_KEY}:{today.isoformat()}:{client_ip}:{user_agent}:{client_token}"
        visitor_hash = hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()[:32]

        with transaction.atomic():
            _, is_new_visitor = DailyVisitorFingerprint.objects.get_or_create(
                restaurant=restaurant,
                date=today,
                visitor_hash=visitor_hash,
            )
            RestaurantDailyStats.objects.get_or_create(restaurant=restaurant, date=today)

            update_fields = {"total_visits": F("total_visits") + 1}
            if is_new_visitor:
                update_fields["unique_visitors"] = F("unique_visitors") + 1
            if source == "qr":
                update_fields["qr_scans"] = F("qr_scans") + 1
            elif source == "nfc":
                update_fields["nfc_taps"] = F("nfc_taps") + 1
            else:
                update_fields["home_visits"] = F("home_visits") + 1

            RestaurantDailyStats.objects.filter(restaurant=restaurant, date=today).update(
                **update_fields
            )

        return Response(status=status.HTTP_204_NO_CONTENT)
