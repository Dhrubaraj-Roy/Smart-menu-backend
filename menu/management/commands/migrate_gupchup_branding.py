import shutil
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from menu.models import Restaurant
from menu.services.cloudinary_service import (
    CloudinaryConfigurationError,
    destroy_asset,
    get_slot_config,
    upload_local_file_for_slot,
)

DEFAULT_SOURCE_DIR = (
    Path(settings.BASE_DIR).parent / "frontend" / "public" / "images" / "restaurants" / "gupchup"
)

SLOT_FILENAMES = {
    "logo": "logo.jpg",
    "banner_desktop": "banner-desktop.jpg",
    "banner_mobile": "banner-mobile.jpg",
}


class Command(BaseCommand):
    help = (
        "Upload static Gupchup branding images to Cloudinary and save their URLs on the "
        "matching Restaurant record."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--slug",
            default="",
            help="Explicit restaurant slug (defaults to matching 'gupchup' by slug or name).",
        )
        parser.add_argument(
            "--source-dir",
            default=str(DEFAULT_SOURCE_DIR),
            help="Directory containing logo.jpg, banner-desktop.jpg, and banner-mobile.jpg.",
        )
        parser.add_argument(
            "--delete-local",
            action="store_true",
            help="Delete the local source directory after uploading and saving to the database.",
        )

    def _find_restaurant(self, slug: str) -> Restaurant:
        if slug:
            restaurant = Restaurant.objects.filter(slug=slug).first()
            if not restaurant:
                raise CommandError(f"No restaurant found with slug '{slug}'.")
            return restaurant

        restaurant = Restaurant.objects.filter(
            Q(slug__icontains="gupchup") | Q(name__icontains="gupchup")
        ).first()
        if not restaurant:
            raise CommandError(
                "Could not locate a Gupchup restaurant record. Pass --slug explicitly."
            )
        return restaurant

    def handle(self, *args, **options):
        source_dir = Path(options["source_dir"]).resolve()
        if not source_dir.is_dir():
            raise CommandError(f"Source directory does not exist: {source_dir}")

        missing = [
            filename for filename in SLOT_FILENAMES.values() if not (source_dir / filename).is_file()
        ]
        if missing:
            raise CommandError(f"Missing expected files in {source_dir}: {', '.join(missing)}")

        restaurant = self._find_restaurant(options["slug"].strip())
        self.stdout.write(f"Migrating branding for '{restaurant.name}' ({restaurant.slug})...")

        uploaded = {}
        try:
            for slot, filename in SLOT_FILENAMES.items():
                url, public_id = upload_local_file_for_slot(
                    source_dir / filename, restaurant.id, slot
                )
                uploaded[slot] = (url, public_id)
                self.stdout.write(f"  Uploaded {slot}: {public_id}")
        except CloudinaryConfigurationError as exc:
            raise CommandError(str(exc)) from exc
        except Exception as exc:
            for _, public_id in uploaded.values():
                destroy_asset(public_id)
            raise CommandError(f"Cloudinary upload failed: {exc}") from exc

        with transaction.atomic():
            locked = Restaurant.objects.select_for_update().get(pk=restaurant.pk)
            old_public_ids = []
            update_fields = ["updated_at"]

            for slot, (url, public_id) in uploaded.items():
                slot_config = get_slot_config(slot)
                url_field = slot_config["url_field"]
                public_id_field = slot_config["public_id_field"]

                previous_pid = getattr(locked, public_id_field)
                if previous_pid and previous_pid != public_id:
                    old_public_ids.append(previous_pid)

                setattr(locked, url_field, url)
                setattr(locked, public_id_field, public_id)
                update_fields.extend([url_field, public_id_field])

            if not locked.banner_alt:
                locked.banner_alt = "Gupchup Cafe & Restaurant painted wall mural"
                update_fields.append("banner_alt")

            locked.save(update_fields=update_fields)
            for previous_pid in old_public_ids:
                transaction.on_commit(lambda pid=previous_pid: destroy_asset(pid))

        self.stdout.write(self.style.SUCCESS("Saved Cloudinary branding URLs to database."))

        if options["delete_local"]:
            shutil.rmtree(source_dir)
            self.stdout.write(self.style.SUCCESS(f"Deleted local folder: {source_dir}"))
