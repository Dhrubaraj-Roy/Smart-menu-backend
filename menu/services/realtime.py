import asyncio
from collections import defaultdict
import json
import logging
import queue as sync_queue
import threading
import time
import weakref

from django.conf import settings
from django.db import connection, transaction

try:
    import redis
    import redis.asyncio as aioredis
except ImportError:  # pragma: no cover - redis is installed via requirements.txt
    redis = None
    aioredis = None

logger = logging.getLogger(__name__)

SSE_HEARTBEAT_SECONDS = 25.0
MAX_QUEUE_SIZE = 128
REDIS_CONNECT_TIMEOUT = 2.0
REDIS_SOCKET_TIMEOUT = 5.0
REDIS_HEALTH_CHECK_INTERVAL = 30
REDIS_RECONNECT_BASE_SECONDS = 1.0
REDIS_RECONNECT_MAX_SECONDS = 15.0

_sync_redis_client = None
_sync_redis_lock = threading.Lock()


def _channel_prefix():
    prefix = (getattr(settings, "CACHE_KEY_PREFIX", "") or "").strip()
    return f"{prefix}:" if prefix else ""


def public_menu_channel(slug):
    return f"{_channel_prefix()}menu:public:{slug}"


def table_order_channel(slug, table_number):
    return f"{_channel_prefix()}menu:table:{slug}:{table_number}"


def staff_restaurant_channel(restaurant_id):
    return f"{_channel_prefix()}menu:staff:{restaurant_id}"


def format_sse_event(event_type, data=None, event_id=None):
    payload = json.dumps(data if data is not None else {}, separators=(",", ":"))
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    for line in payload.splitlines() or ["{}"]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def format_sse_comment(comment="keepalive"):
    return f": {comment}\n\n"


def _enqueue_drop_oldest_async(queue, channel, serialized_message):
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait((channel, serialized_message))
    except asyncio.QueueFull:  # pragma: no cover
        pass


def _enqueue_drop_oldest_sync(queue, channel, serialized_message):
    if queue.full():
        try:
            queue.get_nowait()
        except sync_queue.Empty:
            pass
    try:
        queue.put_nowait((channel, serialized_message))
    except sync_queue.Full:  # pragma: no cover
        pass


class _LocalBroker:
    """Thread-safe in-process pub/sub fallback supporting async and sync subscribers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers = defaultdict(set)

    def subscribe(self, channels, loop):
        queue = asyncio.Queue(maxsize=MAX_QUEUE_SIZE) if loop is not None else sync_queue.Queue(maxsize=MAX_QUEUE_SIZE)
        entry = (loop, queue)
        with self._lock:
            for channel in channels:
                self._subscribers[channel].add(entry)
        return entry, queue

    def unsubscribe(self, channels, entry):
        with self._lock:
            for channel in channels:
                subscribers = self._subscribers.get(channel)
                if not subscribers:
                    continue
                subscribers.discard(entry)
                if not subscribers:
                    self._subscribers.pop(channel, None)

    def publish(self, channel, serialized_message):
        with self._lock:
            entries = list(self._subscribers.get(channel, ()))

        for loop, queue in entries:
            if loop is None:
                _enqueue_drop_oldest_sync(queue, channel, serialized_message)
                continue
            if loop.is_closed():
                continue
            loop.call_soon_threadsafe(_enqueue_drop_oldest_async, queue, channel, serialized_message)


_local_broker = _LocalBroker()


class _SharedAsyncRedisHub:
    """One shared Redis Pub/Sub connection per worker event loop with fan-out to local queues."""

    def __init__(self, loop, redis_url):
        self.loop = loop
        self.redis_url = redis_url
        self._subscribers = defaultdict(set)
        self._subscribed_channels = set()
        self._sync_event = asyncio.Event()
        self._reader_task = None

    def _ensure_reader(self):
        if (
            self._reader_task is None
            or self._reader_task.done()
            or (hasattr(self._reader_task, "cancelling") and self._reader_task.cancelling())
        ):
            self._reader_task = self.loop.create_task(self._reader_loop())

    async def subscribe(self, channels, queue, *, wait_timeout=2.0):
        added = False
        for channel in channels:
            subs = self._subscribers[channel]
            if not subs:
                added = True
            subs.add(queue)

        self._ensure_reader()
        if added and any(c not in self._subscribed_channels for c in channels):
            self._sync_event.clear()
            try:
                await asyncio.wait_for(self._sync_event.wait(), timeout=wait_timeout)
            except TimeoutError:
                # Degrade gracefully if Redis is still connecting/retrying
                pass

    def unsubscribe(self, channels, queue):
        for channel in channels:
            subs = self._subscribers.get(channel)
            if not subs:
                continue
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(channel, None)

    def _fanout(self, channel, raw_message):
        for queue in list(self._subscribers.get(channel, ())):
            _enqueue_drop_oldest_async(queue, channel, raw_message)

    async def _reconcile_subscriptions(self, pubsub):
        desired = set(self._subscribers.keys())
        to_subscribe = desired - self._subscribed_channels
        to_unsubscribe = self._subscribed_channels - desired

        if to_subscribe:
            await pubsub.subscribe(*sorted(to_subscribe))
            self._subscribed_channels.update(to_subscribe)
        if to_unsubscribe:
            await pubsub.unsubscribe(*sorted(to_unsubscribe))
            self._subscribed_channels.difference_update(to_unsubscribe)

        self._sync_event.set()

    async def _reader_loop(self):
        backoff = REDIS_RECONNECT_BASE_SECONDS
        cancelled = False
        try:
            while self._subscribers:
                client = None
                pubsub = None
                try:
                    client = aioredis.from_url(
                        self.redis_url,
                        decode_responses=True,
                        socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
                        socket_timeout=REDIS_SOCKET_TIMEOUT,
                        health_check_interval=REDIS_HEALTH_CHECK_INTERVAL,
                    )
                    pubsub = client.pubsub(ignore_subscribe_messages=True)
                    self._subscribed_channels.clear()
                    backoff = REDIS_RECONNECT_BASE_SECONDS

                    while self._subscribers:
                        await self._reconcile_subscriptions(pubsub)
                        if not self._subscribers:
                            break
                        message = await pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=0.75,
                        )
                        if message is not None and message.get("type") == "message":
                            channel = message.get("channel")
                            if channel:
                                self._fanout(channel, message.get("data", "{}"))
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except Exception:
                    logger.warning(
                        "Shared Redis Pub/Sub connection error; keeping SSE streams alive and retrying",
                        exc_info=True,
                    )
                    self._subscribed_channels.clear()
                    self._sync_event.set()
                    await asyncio.sleep(backoff)
                    backoff = min(REDIS_RECONNECT_MAX_SECONDS, backoff * 2)
                finally:
                    self._subscribed_channels.clear()
                    if pubsub is not None:
                        try:
                            await pubsub.aclose()
                        except Exception:
                            pass
                    if client is not None:
                        try:
                            await client.aclose()
                        except Exception:
                            pass
        finally:
            current_task = asyncio.current_task()
            if self._reader_task is current_task:
                self._reader_task = None
            if not cancelled and self._subscribers:
                self._ensure_reader()


_async_redis_hubs_lock = threading.Lock()
_async_redis_hubs = weakref.WeakKeyDictionary()


def _get_async_redis_hub(loop, redis_url):
    with _async_redis_hubs_lock:
        hubs_by_url = _async_redis_hubs.get(loop)
        if hubs_by_url is None:
            hubs_by_url = {}
            _async_redis_hubs[loop] = hubs_by_url
        hub = hubs_by_url.get(redis_url)
        if hub is None:
            hub = _SharedAsyncRedisHub(loop, redis_url)
            hubs_by_url[redis_url] = hub
        return hub


def _get_sync_redis_client():
    global _sync_redis_client
    redis_url = (getattr(settings, "REDIS_URL", "") or "").strip()
    if not redis_url or redis is None:
        return None
    if _sync_redis_client is not None:
        return _sync_redis_client
    with _sync_redis_lock:
        if _sync_redis_client is None:
            _sync_redis_client = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
                socket_timeout=2,
                health_check_interval=REDIS_HEALTH_CHECK_INTERVAL,
            )
    return _sync_redis_client


def _build_message(event_type, payload=None):
    data = dict(payload or {})
    data.setdefault("type", event_type)
    data.setdefault("timestamp", int(time.time() * 1000))
    return json.dumps({"event": event_type, "data": data}, separators=(",", ":"))


def publish_event(channel, event_type, payload=None):
    serialized = _build_message(event_type, payload)
    client = _get_sync_redis_client()
    if client is not None:
        try:
            client.publish(channel, serialized)
            return
        except Exception:
            logger.warning("Failed to publish realtime event to Redis channel %s", channel, exc_info=True)
    _local_broker.publish(channel, serialized)


def _should_defer_commit():
    in_testcase = any(getattr(block, "_from_testcase", False) for block in connection.atomic_blocks)
    return connection.in_atomic_block and not in_testcase


def schedule_event(channel, event_type, payload=None, *, defer_commit=True):
    if not defer_commit or not _should_defer_commit():
        publish_event(channel, event_type, payload)
        return
    transaction.on_commit(lambda: publish_event(channel, event_type, payload))


def publish_menu_updated(*, restaurant_id, slug, reason="menu_updated", defer_commit=True):
    payload = {
        "restaurant_id": restaurant_id,
        "slug": slug,
        "reason": reason,
    }
    if slug:
        schedule_event(
            public_menu_channel(slug),
            "menu_updated",
            payload,
            defer_commit=defer_commit,
        )
    if restaurant_id:
        schedule_event(
            staff_restaurant_channel(restaurant_id),
            "menu_updated",
            payload,
            defer_commit=defer_commit,
        )


def publish_table_order_event(
    *,
    restaurant_id,
    slug,
    table_number,
    event_type,
    order_id=None,
    status=None,
    bill_id=None,
    defer_commit=True,
):
    payload = {
        "restaurant_id": restaurant_id,
        "slug": slug,
        "table_number": table_number,
    }
    if order_id is not None:
        payload["order_id"] = order_id
    if status is not None:
        payload["status"] = status
    if bill_id is not None:
        payload["bill_id"] = bill_id

    if restaurant_id:
        schedule_event(
            staff_restaurant_channel(restaurant_id),
            event_type,
            payload,
            defer_commit=defer_commit,
        )
    if slug and table_number:
        schedule_event(
            table_order_channel(slug, table_number),
            event_type,
            payload,
            defer_commit=defer_commit,
        )


def _decode_message(raw_message):
    try:
        parsed = json.loads(raw_message)
        event_type = parsed.get("event") or "message"
        data = parsed.get("data") or {}
        return event_type, data
    except Exception:
        return "message", {}


async def subscribe_sse_events(channels, *, heartbeat_seconds=SSE_HEARTBEAT_SECONDS, max_events=None):
    """Yield SSE-formatted byte chunks via shared Redis Pub/Sub hub or local in-memory broker."""
    channels = tuple(dict.fromkeys(channel for channel in channels if channel))

    if not channels:
        yield format_sse_event("connected", {"channels": []}).encode("utf-8")
        while max_events is None or max_events > 0:
            await asyncio.sleep(heartbeat_seconds)
            yield format_sse_comment("keepalive").encode("utf-8")
        return

    redis_url = (getattr(settings, "REDIS_URL", "") or "").strip()
    emitted = 0

    if redis_url and aioredis is not None:
        loop = asyncio.get_running_loop()
        hub = _get_async_redis_hub(loop, redis_url)
        queue = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)
        await hub.subscribe(channels, queue)
        try:
            yield format_sse_event("connected", {"channels": list(channels)}).encode("utf-8")
            while True:
                if max_events is not None and emitted >= max_events:
                    break
                try:
                    _, raw_message = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
                except TimeoutError:
                    yield format_sse_comment("keepalive").encode("utf-8")
                    continue
                event_type, data = _decode_message(raw_message)
                emitted += 1
                yield format_sse_event(event_type, data).encode("utf-8")
        except asyncio.CancelledError:
            raise
        finally:
            hub.unsubscribe(channels, queue)
        return

    loop = asyncio.get_running_loop()
    entry, queue = _local_broker.subscribe(channels, loop)
    try:
        yield format_sse_event("connected", {"channels": list(channels)}).encode("utf-8")
        while True:
            if max_events is not None and emitted >= max_events:
                break
            try:
                _, raw_message = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                yield format_sse_comment("keepalive").encode("utf-8")
                continue
            event_type, data = _decode_message(raw_message)
            emitted += 1
            yield format_sse_event(event_type, data).encode("utf-8")
    except asyncio.CancelledError:
        raise
    finally:
        _local_broker.unsubscribe(channels, entry)


def subscribe_sse_events_sync(channels, *, heartbeat_seconds=SSE_HEARTBEAT_SECONDS, max_events=None):
    """Synchronous SSE iterator fallback so WSGI dev servers stream instead of list-buffering."""
    channels = tuple(dict.fromkeys(channel for channel in channels if channel))

    if not channels:
        yield format_sse_event("connected", {"channels": []}).encode("utf-8")
        while max_events is None or max_events > 0:
            time.sleep(heartbeat_seconds)
            yield format_sse_comment("keepalive").encode("utf-8")
        return

    redis_url = (getattr(settings, "REDIS_URL", "") or "").strip()
    emitted = 0

    if redis_url and redis is not None:
        client = None
        pubsub = None
        try:
            client = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
                socket_timeout=REDIS_SOCKET_TIMEOUT,
                health_check_interval=REDIS_HEALTH_CHECK_INTERVAL,
            )
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(*channels)
            yield format_sse_event("connected", {"channels": list(channels)}).encode("utf-8")
            while True:
                if max_events is not None and emitted >= max_events:
                    break
                message = pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=heartbeat_seconds,
                )
                if message is None:
                    yield format_sse_comment("keepalive").encode("utf-8")
                    continue
                if message.get("type") != "message":
                    continue
                event_type, data = _decode_message(message.get("data", "{}"))
                emitted += 1
                yield format_sse_event(event_type, data).encode("utf-8")
            return
        except Exception:
            logger.warning("WSGI SSE Redis subscriber error; returning cleanly", exc_info=True)
            return
        finally:
            if pubsub is not None:
                try:
                    pubsub.close()
                except Exception:
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    entry, queue = _local_broker.subscribe(channels, None)
    try:
        yield format_sse_event("connected", {"channels": list(channels)}).encode("utf-8")
        while True:
            if max_events is not None and emitted >= max_events:
                break
            try:
                _, raw_message = queue.get(timeout=heartbeat_seconds)
            except sync_queue.Empty:
                yield format_sse_comment("keepalive").encode("utf-8")
                continue
            event_type, data = _decode_message(raw_message)
            emitted += 1
            yield format_sse_event(event_type, data).encode("utf-8")
    finally:
        _local_broker.unsubscribe(channels, entry)
