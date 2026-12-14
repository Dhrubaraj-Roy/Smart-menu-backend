from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.handlers.asgi import ASGIRequest
from django.db import close_old_connections
from django.http import JsonResponse, StreamingHttpResponse
from django.views import View
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication

from .models import Restaurant, normalize_table_number
from .services.realtime import (
    public_menu_channel,
    staff_restaurant_channel,
    subscribe_sse_events,
    subscribe_sse_events_sync,
    table_order_channel,
)


def _build_sse_response(request, channels):
    # ASGI servers stream async generators natively; WSGI (e.g. plain runserver) needs a sync
    # iterator so Django does not consume the entire infinite generator into a list in memory.
    stream = (
        subscribe_sse_events(channels)
        if isinstance(request, ASGIRequest)
        else subscribe_sse_events_sync(channels)
    )
    response = StreamingHttpResponse(stream, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response


def _authenticate_staff_request(request):
    close_old_connections()
    authenticator = JWTAuthentication()
    try:
        auth_result = authenticator.authenticate(request)
    except AuthenticationFailed as exc:
        return None, str(getattr(exc, "detail", "Authentication credentials were invalid."))
    finally:
        close_old_connections()

    if auth_result is None:
        return None, "Authentication credentials were not provided."
    user, _ = auth_result
    if not user or not user.is_active:
        return None, "User account is disabled."
    return user, None


async def _resolve_staff_channels(user, raw_restaurant_id):
    if raw_restaurant_id is None or raw_restaurant_id == "":
        restaurant_ids = [
            rid async for rid in Restaurant.objects.filter(staff=user).values_list("id", flat=True)
        ]
        return [staff_restaurant_channel(rid) for rid in restaurant_ids], None

    try:
        restaurant_id = int(raw_restaurant_id)
    except (TypeError, ValueError):
        return None, JsonResponse(
            {"restaurant": "Invalid integer value for 'restaurant'."},
            status=400,
        )

    restaurant = await Restaurant.objects.filter(pk=restaurant_id).only("id").afirst()
    if restaurant is None:
        return None, JsonResponse({"detail": "Not found."}, status=404)

    is_member = await restaurant.staff.filter(pk=user.id).aexists()
    if not is_member:
        return None, JsonResponse(
            {"detail": "You do not have permission to access this restaurant's events."},
            status=403,
        )
    return [staff_restaurant_channel(restaurant.id)], None


async def _close_stale_connections():
    # Match Django's default async ORM executor (thread_sensitive=True) so old
    # connections are closed on the same thread that runs .afirst() / .aexists().
    await sync_to_async(close_old_connections)()


class PublicMenuEventsView(View):
    """Stream live public menu availability and store status events over SSE."""

    http_method_names = ["get", "head", "options"]

    async def get(self, request, slug):
        await _close_stale_connections()
        restaurant = (
            await Restaurant.objects.filter(slug=slug, is_active=True)
            .only("id", "slug")
            .afirst()
        )
        await _close_stale_connections()
        if restaurant is None:
            return JsonResponse({"detail": "Not found."}, status=404)

        return _build_sse_response(request, (public_menu_channel(restaurant.slug),))


class PublicTableEventsView(View):
    """Stream live menu updates and table order status events over SSE."""

    http_method_names = ["get", "head", "options"]

    async def get(self, request, slug, table_number):
        try:
            normalized_table = normalize_table_number(table_number)
        except DjangoValidationError as exc:
            return JsonResponse(
                {"table_number": exc.messages[0] if exc.messages else "Invalid table number."},
                status=400,
            )

        await _close_stale_connections()
        restaurant = (
            await Restaurant.objects.filter(slug=slug, is_active=True)
            .only("id", "slug")
            .afirst()
        )
        await _close_stale_connections()
        if restaurant is None:
            return JsonResponse({"detail": "Not found."}, status=404)

        return _build_sse_response(
            request,
            (
                public_menu_channel(restaurant.slug),
                table_order_channel(restaurant.slug, normalized_table),
            ),
        )


class StaffEventsView(View):
    """Stream live kitchen orders, table bills, and menu changes for authenticated staff."""

    http_method_names = ["get", "head", "options"]

    async def get(self, request):
        user, auth_error = await sync_to_async(
            _authenticate_staff_request, thread_sensitive=False
        )(request)
        if user is None:
            return JsonResponse({"detail": auth_error}, status=401)

        await _close_stale_connections()
        raw_restaurant_id = request.GET.get("restaurant")
        channels, error_response = await _resolve_staff_channels(user, raw_restaurant_id)
        await _close_stale_connections()
        if error_response is not None:
            return error_response

        return _build_sse_response(request, channels)
