"""Signal handlers keeping cached site configuration synchronized with DB commits."""

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import SiteSettings


@receiver(post_save, sender=SiteSettings)
@receiver(post_delete, sender=SiteSettings)
def invalidate_site_settings_on_change(sender, **kwargs):
    transaction.on_commit(SiteSettings.invalidate_cache)
