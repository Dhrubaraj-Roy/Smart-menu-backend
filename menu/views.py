from datetime import timedelta
from decimal import Decimal
import hashlib

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, OuterRef, Prefetch, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import parse_etags
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from accounts.throttles import SafeScopedRateThrottle

from .models import (
    Category,
    DailyVisitorFingerprint,
    MenuItem,
    Restaurant,
    RestaurantDailyStats,
    TableBill,
    TableOrder,
    TableOrderItem,
    normalize_table_number,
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
    PublicTableOrderCreateSerializer,
    RestaurantStatusSerializer,
    StaffCategorySerializer,
    StaffMenuItemSerializer,
    StaffOrderStatusSerializer,
    StaffRestaurantSerializer,
    TableBillSerializer,
    TableBillSummarySerializer,
    TableOrderSerializer,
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
from .services.menu_cache import (
    build_etag_base,
    build_public_menu_etag,
    calculate_snapshot_ttl,
    filter_menu_payload,
    get_or_load_public_menu,
    invalidate_public_menu_cache_many,
)
from .services.realtime import publish_menu_updated, publish_table_order_event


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


def _apply_common_item_filters(queryset, params):
    """Apply shared optional dietary, special, and search filters to MenuItem querysets."""
    dietary_type, special, search = _extract_item_filter_values(params)
    if dietary_type:
        queryset = queryset.filter(dietary_type=dietary_type)
    if special is not None:
        queryset = queryset.filter(is_special=special)
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search) | Q(description__icontains=search)
        )
    return queryset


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


_DRF_IDENT_HELPER = BaseThrottle()


def _extract_client_ip(request) -> str:
    """Resolve client IP using DRF's trusted proxy configuration (NUM_PROXIES)."""
    ident = _DRF_IDENT_HELPER.get_ident(request)
    return ident.strip() if ident else ""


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
        if updated_count:
            invalidate_public_menu_cache_many(
                item.restaurant.slug for item in assigned_items
            )
            seen_restaurants = set()
            for item in assigned_items:
                rest_key = (item.restaurant_id, item.restaurant.slug)
                if rest_key in seen_restaurants:
                    continue
                seen_restaurants.add(rest_key)
                publish_menu_updated(
                    restaurant_id=item.restaurant_id,
                    slug=item.restaurant.slug,
                    reason="bulk_availability_updated",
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
    def _get_restaurant_with_etag_meta(slug: str) -> Restaurant | None:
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
        return (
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
            )
            .filter(slug=slug, is_active=True)
            .first()
        )

    @classmethod
    def _load_snapshot(cls, slug: str) -> tuple[dict, int] | None:
        restaurant = cls._get_restaurant_with_etag_meta(slug)
        if restaurant is None:
            return None

        etag_base = build_etag_base(restaurant)
        categories = _fetch_categories_with_active_items(restaurant)

        available_today = []
        all_dishes = []
        groups = select_visible_menu_groups(
            categories, restaurant.max_categories, restaurant.max_dishes
        )

        for category, visible_items in groups:
            all_dishes.append(cls._category_group(category, visible_items))
            today_items = [item for item in visible_items if item.is_available_today]
            if today_items:
                available_today.append(cls._category_group(category, today_items))

        restaurant.available_today = available_today
        restaurant.all_dishes = all_dishes

        snapshot = {
            "found": True,
            "etag_base": etag_base,
            "payload": PublicRestaurantMenuSerializer(restaurant).data,
        }
        return snapshot, calculate_snapshot_ttl(restaurant)

    def get(self, request, slug: str):
        dietary_type, special, search = _extract_item_filter_values(request.query_params)
        snapshot = get_or_load_public_menu(slug, lambda: self._load_snapshot(slug))
        if not snapshot.get("found"):
            raise Http404("No Restaurant matches the given query.")

        etag = build_public_menu_etag(
            snapshot["etag_base"], dietary_type, special, search
        )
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

        payload = filter_menu_payload(
            snapshot["payload"], dietary_type, special, search
        )
        return Response(
            payload,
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


def _validate_table_number_param(raw_table_number: str) -> str:
    try:
        return normalize_table_number(raw_table_number)
    except DjangoValidationError as exc:
        raise ValidationError({"table_number": exc.messages[0]}) from exc


def _fetch_categories_with_active_items(restaurant: Restaurant):
    """Fetch restaurant categories with active menu items prefetched onto `.active_items`."""
    active_items = MenuItem.objects.filter(
        restaurant=restaurant,
        is_active=True,
    ).order_by("display_order", "name")
    return (
        Category.objects.filter(restaurant=restaurant)
        .order_by("display_order", "name")
        .prefetch_related(Prefetch("items", queryset=active_items, to_attr="active_items"))
    )


def _load_orderable_items_by_id(restaurant: Restaurant) -> dict[int, MenuItem]:
    """Return active, available-today MenuItem objects visible on the public menu."""
    categories = _fetch_categories_with_active_items(restaurant)
    groups = select_visible_menu_groups(
        categories, restaurant.max_categories, restaurant.max_dishes
    )
    orderable: dict[int, MenuItem] = {}
    for _, visible_items in groups:
        for item in visible_items:
            if item.is_available_today:
                orderable[item.id] = item
    return orderable


ORDER_COOLDOWN_HOURS = 6
MAX_REJECTIONS_PER_TOKEN = 2
MAX_REJECTIONS_PER_TABLE_IP = 3
MAX_PENDING_ORDERS_PER_TOKEN = 2
MAX_PENDING_ORDERS_PER_TABLE = 5
DEFAULT_STAFF_HISTORY_HOURS = 48
MAX_STAFF_HISTORY_HOURS = 24 * 30
MAX_UNPAGINATED_STAFF_ITEMS = 100


def _get_idempotent_order_response(restaurant: Restaurant, idempotency_key: str):
    """Return a 200 OK response if an order with this idempotency key already exists."""
    if not idempotency_key:
        return None
    existing = (
        TableOrder.objects.filter(
            restaurant=restaurant,
            idempotency_key=idempotency_key,
        )
        .prefetch_related("items")
        .first()
    )
    if existing is None:
        return None
    return Response(TableOrderSerializer(existing).data, status=status.HTTP_200_OK)


def _hash_client_ip(request) -> str:
    """Return a short salted hash of the client IP for privacy-safe abuse cooldowns."""
    ip = _extract_client_ip(request)
    if not ip:
        return ""
    raw = f"{settings.SECRET_KEY}:order:{ip}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class PublicTableOrderView(APIView):
    """Customer table ordering & live order/bill status endpoint."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "public_order"

    def get_throttles(self):
        if self.request and self.request.method == "POST":
            return [SafeScopedRateThrottle()]
        return []

    def get(self, request, slug: str, table_number: str):
        restaurant = get_object_or_404(Restaurant, slug=slug, is_active=True)
        normalized_table = _validate_table_number_param(table_number)
        client_token = (request.query_params.get("client_token") or "").strip()

        if len(client_token) < 16:
            return Response(
                {
                    "table_number": normalized_table,
                    "active_bill": None,
                    "last_paid_bill": None,
                    "orders": [],
                },
                status=status.HTTP_200_OK,
            )

        cutoff = timezone.now() - timedelta(hours=12)
        recent_orders = list(
            TableOrder.objects.filter(
                restaurant=restaurant,
                table_number=normalized_table,
                client_token=client_token,
                created_at__gte=cutoff,
            )
            .select_related("bill")
            .prefetch_related("items")
            .order_by("-created_at")
        )

        active_orders = [order for order in recent_orders if not order.session_closed]
        active_bill = None
        last_paid_bill = None

        if active_orders:
            open_bill = TableBill.objects.filter(
                restaurant=restaurant,
                table_number=normalized_table,
                status=TableBill.Status.OPEN,
            ).first()
            if open_bill is not None:
                active_bill = open_bill
        else:
            for order in recent_orders:
                if order.session_closed and order.bill is not None:
                    last_paid_bill = order.bill
                    break

        return Response(
            {
                "table_number": normalized_table,
                "active_bill": TableBillSummarySerializer(active_bill).data if active_bill else None,
                "last_paid_bill": (
                    TableBillSummarySerializer(last_paid_bill).data if last_paid_bill else None
                ),
                "orders": TableOrderSerializer(active_orders, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request, slug: str, table_number: str):
        restaurant = get_object_or_404(Restaurant, slug=slug, is_active=True)
        normalized_table = _validate_table_number_param(table_number)

        if not restaurant.is_open:
            return Response(
                {
                    "detail": (
                        f"{restaurant.name} is currently closed and not accepting table orders."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )
        if not restaurant.table_ordering_enabled:
            return Response(
                {"detail": "Table ordering is currently disabled for this restaurant."},
                status=status.HTTP_409_CONFLICT,
            )

        serializer = PublicTableOrderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        client_token = serializer.validated_data.get("client_token", "")
        idempotency_key = serializer.validated_data.get("idempotency_key", "")
        customer_note = serializer.validated_data.get("customer_note", "")
        ip_hash = _hash_client_ip(request)

        if (existing_response := _get_idempotent_order_response(restaurant, idempotency_key)) is not None:
            return existing_response

        # Anti-disturbance protection: 6-hour cooldown after repeated kitchen rejections
        # Scoped to the browser token OR (IP + table) so guests on shared Wi-Fi are not blocked across tables
        cooldown_cutoff = timezone.now() - timedelta(hours=ORDER_COOLDOWN_HOURS)
        recent_rejections = TableOrder.objects.filter(
            restaurant=restaurant,
            status=TableOrder.Status.REJECTED,
            completed_at__gte=cooldown_cutoff,
        )
        token_rejected = (
            bool(client_token)
            and recent_rejections.filter(client_token=client_token).count() >= MAX_REJECTIONS_PER_TOKEN
        )
        table_ip_rejected = (
            bool(ip_hash)
            and recent_rejections.filter(
                client_ip_hash=ip_hash,
                table_number=normalized_table,
            ).count()
            >= MAX_REJECTIONS_PER_TABLE_IP
        )
        if token_rejected or table_ip_rejected:
            return Response(
                {
                    "detail": (
                        "Ordering from this device is paused for 6 hours after recent declined orders. "
                        "Please speak with our staff if you are at the table."
                    ),
                    "code": "order_cooldown",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Cap simultaneous unanswered orders so one sender cannot flood the kitchen queue
        pending_qs = TableOrder.objects.filter(
            restaurant=restaurant,
            status=TableOrder.Status.PENDING,
        )
        token_pending_count = (
            pending_qs.filter(client_token=client_token).count() if client_token else 0
        )
        table_pending_count = pending_qs.filter(table_number=normalized_table).count()
        if (
            token_pending_count >= MAX_PENDING_ORDERS_PER_TOKEN
            or table_pending_count >= MAX_PENDING_ORDERS_PER_TABLE
        ):
            return Response(
                {
                    "detail": (
                        "You already have orders waiting for kitchen confirmation. "
                        "Please wait a moment before sending another."
                    ),
                    "code": "pending_limit",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        merged_quantities: dict[int, int] = {}
        for entry in serializer.validated_data["items"]:
            item_id = entry["menu_item_id"]
            merged_quantities[item_id] = merged_quantities.get(item_id, 0) + entry["quantity"]

        orderable_items = _load_orderable_items_by_id(restaurant)
        missing_or_unavailable = [
            item_id for item_id in merged_quantities if item_id not in orderable_items
        ]
        if missing_or_unavailable:
            raise ValidationError(
                {"items": "One or more selected dishes are currently unavailable."}
            )

        total_amount = Decimal("0.00")
        line_specs = []
        for item_id, quantity in merged_quantities.items():
            menu_item = orderable_items[item_id]
            total_amount += menu_item.price * quantity
            line_specs.append((menu_item, quantity))

        try:
            with transaction.atomic():
                locked_restaurant = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
                if (existing_response := _get_idempotent_order_response(locked_restaurant, idempotency_key)) is not None:
                    return existing_response

                next_order_number = (
                    TableOrder.objects.filter(restaurant=locked_restaurant)
                    .aggregate(max_num=Max("order_number"))
                    .get("max_num")
                    or 0
                ) + 1

                order = TableOrder.objects.create(
                    restaurant=locked_restaurant,
                    order_number=next_order_number,
                    table_number=normalized_table,
                    status=TableOrder.Status.PENDING,
                    customer_note=customer_note,
                    client_token=client_token,
                    client_ip_hash=ip_hash,
                    idempotency_key=idempotency_key,
                    currency=locked_restaurant.currency,
                    total_amount=total_amount,
                )
                TableOrderItem.objects.bulk_create(
                    [
                        TableOrderItem(
                            order=order,
                            menu_item=menu_item,
                            item_name=menu_item.name,
                            dietary_type=menu_item.dietary_type,
                            unit_price=menu_item.price,
                            quantity=quantity,
                        )
                        for menu_item, quantity in line_specs
                    ]
                )
                publish_table_order_event(
                    restaurant_id=locked_restaurant.id,
                    slug=locked_restaurant.slug,
                    table_number=normalized_table,
                    event_type="order_created",
                    order_id=order.pk,
                    status=order.status,
                )
        except IntegrityError:
            if (existing_response := _get_idempotent_order_response(restaurant, idempotency_key)) is not None:
                return existing_response
            raise

        created_order = TableOrder.objects.prefetch_related("items").get(pk=order.pk)
        return Response(
            TableOrderSerializer(created_order).data,
            status=status.HTTP_201_CREATED,
        )


_VALID_ORDER_TRANSITIONS = {
    TableOrder.Status.PENDING: {TableOrder.Status.PREPARING, TableOrder.Status.REJECTED},
    TableOrder.Status.PREPARING: {
        TableOrder.Status.READY,
        TableOrder.Status.SERVED,
        TableOrder.Status.REJECTED,
    },
    TableOrder.Status.READY: {TableOrder.Status.SERVED, TableOrder.Status.REJECTED},
    TableOrder.Status.SERVED: set(),
    TableOrder.Status.REJECTED: set(),
}


class StaffKitchenPagination(PageNumberPagination):
    """Optional page-number pagination for kitchen order and table bill endpoints."""

    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


class _BoundedHistoryListMixin:
    """Apply recent time-window filtering on history tabs and optional `?page=` pagination."""

    pagination_class = StaffKitchenPagination

    def _history_cutoff(self):
        hours = _parse_int_param(self.request.query_params, "hours")
        if hours is None:
            hours = DEFAULT_STAFF_HISTORY_HOURS
        if hours <= 0 or hours > MAX_STAFF_HISTORY_HOURS:
            raise ValidationError(
                {"hours": f"'hours' must be between 1 and {MAX_STAFF_HISTORY_HOURS}."}
            )
        return timezone.now() - timedelta(hours=hours)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        if "page" in request.query_params:
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = self.get_serializer(page, many=True)
                return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset[:MAX_UNPAGINATED_STAFF_ITEMS], many=True)
        return Response(serializer.data)


class StaffOrderViewSet(
    _StaffActivityMixin,
    _BoundedHistoryListMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Kitchen order queue and status transition endpoints for assigned restaurant staff."""

    serializer_class = TableOrderSerializer
    permission_classes = [IsAuthenticated, IsRestaurantStaff]

    def get_queryset(self):
        queryset = (
            TableOrder.objects.filter(restaurant__staff=self.request.user)
            .select_related("restaurant", "bill")
            .prefetch_related("items")
            .distinct()
        )
        params = self.request.query_params
        if (restaurant_id := _parse_int_param(params, "restaurant")) is not None:
            queryset = queryset.filter(restaurant_id=restaurant_id)

        status_filter = (params.get("status") or "").strip().lower()
        is_history_query = False
        if status_filter == "active":
            queryset = queryset.filter(
                status__in=[
                    TableOrder.Status.PENDING,
                    TableOrder.Status.PREPARING,
                    TableOrder.Status.READY,
                ]
            )
        elif status_filter:
            if status_filter not in TableOrder.Status.values:
                raise ValidationError({"status": f"Invalid status '{status_filter}'."})
            queryset = queryset.filter(status=status_filter)
            if status_filter in {TableOrder.Status.SERVED, TableOrder.Status.REJECTED}:
                is_history_query = True
        else:
            is_history_query = True

        if is_history_query:
            queryset = queryset.filter(created_at__gte=self._history_cutoff())

        if table_filter := (params.get("table_number") or "").strip():
            queryset = queryset.filter(table_number=_validate_table_number_param(table_filter))

        return queryset

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """Lightweight counts + newest pending orders for global staff notifications."""
        base_orders = TableOrder.objects.filter(restaurant__staff=request.user).distinct()
        base_bills = TableBill.objects.filter(
            restaurant__staff=request.user,
            status=TableBill.Status.OPEN,
        ).distinct()

        if (restaurant_id := _parse_int_param(request.query_params, "restaurant")) is not None:
            base_orders = base_orders.filter(restaurant_id=restaurant_id)
            base_bills = base_bills.filter(restaurant_id=restaurant_id)

        counts = base_orders.aggregate(
            pending_count=Count("id", filter=Q(status=TableOrder.Status.PENDING)),
            preparing_count=Count("id", filter=Q(status=TableOrder.Status.PREPARING)),
            ready_count=Count("id", filter=Q(status=TableOrder.Status.READY)),
        )
        pending_count = counts["pending_count"] or 0
        preparing_count = counts["preparing_count"] or 0
        ready_count = counts["ready_count"] or 0
        open_bills_count = base_bills.filter(orders__isnull=False).distinct().count()

        latest_pending = list(
            base_orders.filter(status=TableOrder.Status.PENDING)
            .prefetch_related("items")
            .order_by("-created_at")[:5]
        )

        return Response(
            {
                "pending_count": pending_count,
                "preparing_count": preparing_count,
                "ready_count": ready_count,
                "active_count": pending_count + preparing_count + ready_count,
                "open_bills_count": open_bills_count,
                "latest_pending_orders": TableOrderSerializer(latest_pending, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["patch", "post"], url_path="status")
    def update_status(self, request, pk=None):
        """Accept, reject, or advance a kitchen order and keep its table bill synced."""
        order = self.get_object()
        serializer = StaffOrderStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        target_status = serializer.validated_data["status"]

        with transaction.atomic():
            locked_order = TableOrder.objects.select_for_update().get(pk=order.pk)
            if target_status == locked_order.status:
                refreshed = TableOrder.objects.prefetch_related("items").get(pk=locked_order.pk)
                return Response(TableOrderSerializer(refreshed).data, status=status.HTTP_200_OK)

            allowed_next = _VALID_ORDER_TRANSITIONS.get(locked_order.status, set())
            if target_status not in allowed_next:
                raise ValidationError(
                    {
                        "status": (
                            f"Cannot change order status from '{locked_order.status}' "
                            f"to '{target_status}'."
                        )
                    }
                )

            now = timezone.now()
            locked_order.status = target_status
            update_fields = ["status", "updated_at"]

            if target_status == TableOrder.Status.PREPARING:
                if locked_order.acknowledged_at is None:
                    locked_order.acknowledged_at = now
                    update_fields.append("acknowledged_at")
                open_bill = (
                    TableBill.objects.select_for_update()
                    .filter(
                        restaurant=locked_order.restaurant,
                        table_number=locked_order.table_number,
                        status=TableBill.Status.OPEN,
                    )
                    .first()
                )
                if open_bill is None:
                    try:
                        with transaction.atomic():
                            open_bill = TableBill.objects.create(
                                restaurant=locked_order.restaurant,
                                table_number=locked_order.table_number,
                                status=TableBill.Status.OPEN,
                                currency=locked_order.restaurant.currency,
                            )
                    except IntegrityError:
                        open_bill = TableBill.objects.select_for_update().get(
                            restaurant=locked_order.restaurant,
                            table_number=locked_order.table_number,
                            status=TableBill.Status.OPEN,
                        )
                locked_order.bill = open_bill
                update_fields.append("bill")
                locked_order.save(update_fields=update_fields)
                open_bill.recalculate_total()

            elif target_status == TableOrder.Status.READY:
                if locked_order.acknowledged_at is None:
                    locked_order.acknowledged_at = now
                    update_fields.append("acknowledged_at")
                locked_order.save(update_fields=update_fields)

            elif target_status == TableOrder.Status.SERVED:
                if locked_order.acknowledged_at is None:
                    locked_order.acknowledged_at = now
                    update_fields.append("acknowledged_at")
                locked_order.completed_at = now
                update_fields.append("completed_at")
                locked_order.save(update_fields=update_fields)

            elif target_status == TableOrder.Status.REJECTED:
                previous_bill_id = locked_order.bill_id
                locked_order.completed_at = now
                locked_order.bill = None
                update_fields.extend(["completed_at", "bill"])
                locked_order.save(update_fields=update_fields)
                if previous_bill_id is not None:
                    prev_bill = TableBill.objects.select_for_update().get(pk=previous_bill_id)
                    has_remaining_orders = prev_bill.orders.exclude(
                        status=TableOrder.Status.REJECTED
                    ).exists()
                    if not has_remaining_orders and prev_bill.status == TableBill.Status.OPEN:
                        prev_bill.delete()
                    else:
                        prev_bill.recalculate_total()

        refreshed = TableOrder.objects.prefetch_related("items").get(pk=locked_order.pk)
        publish_table_order_event(
            restaurant_id=locked_order.restaurant_id,
            slug=order.restaurant.slug,
            table_number=locked_order.table_number,
            event_type="order_updated",
            order_id=locked_order.pk,
            status=locked_order.status,
            bill_id=locked_order.bill_id,
        )
        return Response(TableOrderSerializer(refreshed).data, status=status.HTTP_200_OK)


class StaffTableBillViewSet(
    _StaffActivityMixin,
    _BoundedHistoryListMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Simple-sum table billing endpoints for staff to review and settle open tables."""

    serializer_class = TableBillSerializer
    permission_classes = [IsAuthenticated, IsRestaurantStaff]

    def get_queryset(self):
        queryset = (
            TableBill.objects.filter(restaurant__staff=self.request.user)
            .select_related("restaurant")
            .prefetch_related("orders__items")
            .distinct()
        )
        params = self.request.query_params
        if (restaurant_id := _parse_int_param(params, "restaurant")) is not None:
            queryset = queryset.filter(restaurant_id=restaurant_id)

        status_filter = (params.get("status") or "").strip().lower()
        if status_filter:
            if status_filter not in TableBill.Status.values:
                raise ValidationError({"status": f"Invalid bill status '{status_filter}'."})
            queryset = queryset.filter(status=status_filter)
            if status_filter == TableBill.Status.OPEN:
                queryset = queryset.filter(orders__isnull=False)
            elif status_filter == TableBill.Status.PAID:
                queryset = queryset.filter(updated_at__gte=self._history_cutoff())
        else:
            queryset = queryset.filter(
                Q(status=TableBill.Status.OPEN, orders__isnull=False)
                | Q(status=TableBill.Status.PAID, updated_at__gte=self._history_cutoff())
            )

        return queryset

    @action(detail=True, methods=["post"], url_path="mark-paid")
    def mark_paid(self, request, pk=None):
        """Settle an open table bill and close its guests' active ordering sessions."""
        bill = self.get_object()

        with transaction.atomic():
            locked_bill = TableBill.objects.select_for_update().get(pk=bill.pk)
            if locked_bill.status == TableBill.Status.PAID:
                return Response(
                    {"detail": "This table bill has already been marked as paid."},
                    status=status.HTTP_409_CONFLICT,
                )

            now = timezone.now()
            locked_bill.recalculate_total()
            locked_bill.status = TableBill.Status.PAID
            locked_bill.paid_at = now
            locked_bill.save(update_fields=["status", "paid_at", "updated_at"])

            linked_tokens = [
                tok
                for tok in locked_bill.orders.exclude(client_token="").values_list(
                    "client_token", flat=True
                )
            ]
            locked_bill.orders.filter(
                status__in=[TableOrder.Status.PREPARING, TableOrder.Status.READY]
            ).update(
                status=TableOrder.Status.SERVED,
                completed_at=now,
                updated_at=now,
            )
            locked_bill.orders.update(session_closed=True, updated_at=now)
            if linked_tokens:
                TableOrder.objects.filter(
                    restaurant=locked_bill.restaurant,
                    table_number=locked_bill.table_number,
                    client_token__in=linked_tokens,
                    bill__isnull=True,
                    status=TableOrder.Status.REJECTED,
                ).update(session_closed=True, updated_at=now)

        refreshed = TableBill.objects.prefetch_related("orders__items").get(pk=locked_bill.pk)
        publish_table_order_event(
            restaurant_id=locked_bill.restaurant_id,
            slug=bill.restaurant.slug,
            table_number=locked_bill.table_number,
            event_type="bill_paid",
            bill_id=locked_bill.pk,
            status=locked_bill.status,
        )
        return Response(TableBillSerializer(refreshed).data, status=status.HTTP_200_OK)
