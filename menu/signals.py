"""Signal handlers keeping the Redis public menu cache synchronized with DB writes."""

from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from .models import Category, MenuItem, Restaurant
from .services.menu_cache import invalidate_public_menu_cache, invalidate_public_menu_cache_many
from .services.realtime import publish_menu_updated


def _resolve_restaurant_slug(instance) -> str | None:
    """Return the related restaurant slug without extra queries when already cached."""
    if not getattr(instance, "restaurant_id", None):
        return None
    if instance._meta.get_field("restaurant").is_cached(instance):
        return instance.restaurant.slug
    return (
        Restaurant.objects.filter(pk=instance.restaurant_id)
        .values_list("slug", flat=True)
        .first()
    )


@receiver(pre_save, sender=Restaurant)
def capture_previous_restaurant_slug(sender, instance: Restaurant, update_fields=None, **kwargs):
    """Track previous slug before save so slug renames invalidate both old and new cache keys."""
    if not instance.pk or instance._state.adding:
        return
    if update_fields is not None and "slug" not in update_fields:
        return
    instance._previous_slug = (
        Restaurant.objects.filter(pk=instance.pk).values_list("slug", flat=True).first()
    )


@receiver(post_save, sender=Restaurant)
def invalidate_cache_on_restaurant_save(sender, instance: Restaurant, **kwargs):
    previous_slug = getattr(instance, "_previous_slug", None)
    invalidate_public_menu_cache_many((previous_slug, instance.slug))
    if previous_slug and previous_slug != instance.slug:
        publish_menu_updated(
            restaurant_id=instance.id,
            slug=previous_slug,
            reason="restaurant_updated",
        )
    publish_menu_updated(
        restaurant_id=instance.id,
        slug=instance.slug,
        reason="restaurant_updated",
    )


@receiver(post_delete, sender=Restaurant)
def invalidate_cache_on_restaurant_delete(sender, instance: Restaurant, **kwargs):
    invalidate_public_menu_cache(instance.slug)
    publish_menu_updated(
        restaurant_id=instance.id,
        slug=instance.slug,
        reason="restaurant_deleted",
    )


@receiver(post_save, sender=Category)
@receiver(post_delete, sender=Category)
def invalidate_cache_on_category_change(sender, instance: Category, **kwargs):
    slug = _resolve_restaurant_slug(instance)
    invalidate_public_menu_cache(slug)
    publish_menu_updated(
        restaurant_id=instance.restaurant_id,
        slug=slug,
        reason="category_updated",
    )


@receiver(post_save, sender=MenuItem)
@receiver(post_delete, sender=MenuItem)
def invalidate_cache_on_menu_item_change(sender, instance: MenuItem, **kwargs):
    slug = _resolve_restaurant_slug(instance)
    invalidate_public_menu_cache(slug)
    publish_menu_updated(
        restaurant_id=instance.restaurant_id,
        slug=slug,
        reason="menu_item_updated",
    )
