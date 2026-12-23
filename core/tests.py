import logging
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.admin import SiteSettingsAdmin
from core.models import SiteSettings
from core.observability import init_sentry, parse_sample_rate
from core.versioning import load_version, parse_semver, resolve_commit_sha, validate_semver
from scripts.bump_version import bump_semver, detect_bump_level


class VersioningHelpersTests(SimpleTestCase):
    def test_validate_semver_accepts_valid_versions(self):
        self.assertEqual(validate_semver("1.1.0"), "1.1.0")
        self.assertEqual(validate_semver("  2.0.0-rc.1+build.42 \n"), "2.0.0-rc.1+build.42")

    def test_validate_semver_rejects_invalid_versions(self):
        for invalid in ("", "1", "1.1", "v1.1.0", "01.1.0", "1.1.0.1"):
            with self.assertRaises(ImproperlyConfigured):
                validate_semver(invalid)

    def test_load_version_reads_file_and_supports_env_override(self):
        with TemporaryDirectory() as tmpdir:
            version_path = Path(tmpdir) / "VERSION"
            version_path.write_text("1.1.0\n", encoding="utf-8")

            with patch.dict("os.environ", {}, clear=False):
                self.assertEqual(load_version(version_path), "1.1.0")

            with patch.dict("os.environ", {"APP_VERSION": "2.0.0"}, clear=False):
                self.assertEqual(load_version(version_path), "2.0.0")

    def test_load_version_raises_when_file_missing(self):
        with TemporaryDirectory() as tmpdir:
            with self.assertRaises(ImproperlyConfigured):
                load_version(Path(tmpdir) / "MISSING_VERSION")

    def test_resolve_commit_sha_prefers_app_commit_then_render_then_github(self):
        with patch.dict(
            "os.environ",
            {
                "APP_COMMIT": "",
                "RENDER_GIT_COMMIT": "abcdef1234567890",
                "GITHUB_SHA": "9999999888888",
            },
            clear=False,
        ):
            self.assertEqual(resolve_commit_sha(), "abcdef1")

        with patch.dict(
            "os.environ",
            {"APP_COMMIT": "1234567890", "RENDER_GIT_COMMIT": "abcdef1234567890"},
            clear=False,
        ):
            self.assertEqual(resolve_commit_sha(), "1234567")


class HealthAndVersionEndpointsTests(TestCase):
    def test_health_check_returns_ok_with_version_metadata_and_headers(self):
        response = self.client.get(reverse("health-check"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "ok",
                "database": "connected",
                "version": settings.APP_VERSION,
                "commit": settings.APP_COMMIT,
            },
        )
        self.assertEqual(response["X-App-Version"], settings.APP_VERSION)

    @override_settings(APP_VERSION="1.1.0", APP_COMMIT="abc1234", DEBUG=False)
    def test_version_info_endpoint_returns_metadata_and_no_store_cache_header(self):
        response = self.client.get(reverse("version-info"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-App-Version"], "1.1.0")
        self.assertEqual(response["X-App-Commit"], "abc1234")
        self.assertEqual(
            response.json(),
            {
                "version": "1.1.0",
                "commit": "abc1234",
                "environment": "production",
            },
        )


class ReleaseBumpScriptTests(SimpleTestCase):
    def test_detect_bump_level_from_conventional_commits(self):
        self.assertEqual(detect_bump_level(["fix: handle missing slug"]), "patch")
        self.assertEqual(detect_bump_level(["Sync", "fix: minor tweak"]), "patch")
        self.assertEqual(detect_bump_level(["fix: bug", "feat(menu): add filter"]), "minor")
        self.assertEqual(
            detect_bump_level(["feat: new endpoint", "refactor!: drop legacy field"]),
            "major",
        )
        self.assertEqual(
            detect_bump_level(["feat: api\n\nBREAKING CHANGE: auth header changed"]),
            "major",
        )

    def test_bump_semver_increments_and_resets_lower_segments(self):
        self.assertEqual(parse_semver("1.2.3-rc.1"), (1, 2, 3))
        self.assertEqual(bump_semver("1.1.0", "patch"), "1.1.1")
        self.assertEqual(bump_semver("1.1.5", "minor"), "1.2.0")
        self.assertEqual(bump_semver("1.2.5", "major"), "2.0.0")

    def test_bump_version_cli_dry_run_executes_standalone(self):
        script_path = Path(settings.BASE_DIR) / "scripts" / "bump_version.py"
        result = subprocess.run(
            [sys.executable, str(script_path), "--dry-run"],
            cwd=settings.BASE_DIR,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("version=", result.stdout)
        self.assertIn("tag=v", result.stdout)


class ProductionLoggingTests(SimpleTestCase):
    @override_settings(DEBUG=False)
    def test_django_request_errors_log_to_console_when_debug_is_false(self):
        request_logger = logging.getLogger("django.request")
        self.assertTrue(request_logger.isEnabledFor(logging.ERROR))
        console_handlers = [
            handler
            for handler in request_logger.handlers
            if isinstance(handler, logging.StreamHandler)
        ]
        self.assertTrue(console_handlers)

        record = request_logger.makeRecord(
            name="django.request",
            level=logging.ERROR,
            fn=__file__,
            lno=1,
            msg="Internal Server Error: /api/staff/items/",
            args=(),
            exc_info=None,
        )
        self.assertTrue(all(handler.filter(record) for handler in console_handlers))


class SentryObservabilityTests(SimpleTestCase):
    def test_parse_sample_rate_validates_range_and_format(self):
        self.assertEqual(parse_sample_rate(None, default=0.0), 0.0)
        self.assertEqual(parse_sample_rate("  ", default=0.25), 0.25)
        self.assertEqual(parse_sample_rate("0.2"), 0.2)
        for bad in ("abc", "-0.1", "1.5"):
            with self.assertRaises(ImproperlyConfigured):
                parse_sample_rate(bad)

    def test_init_sentry_noop_without_dsn_and_configures_with_dsn(self):
        with patch("core.observability.sentry_sdk.init") as mock_init:
            enabled = init_sentry(
                dsn="   ",
                environment="production",
                release="smart-menu@1.1.0",
            )
            self.assertFalse(enabled)
            mock_init.assert_not_called()

            enabled = init_sentry(
                dsn="https://public@example.ingest.sentry.io/123",
                environment="production",
                release="smart-menu@1.1.0+abc1234",
                traces_sample_rate=0.1,
            )
            self.assertTrue(enabled)
            mock_init.assert_called_once()
            kwargs = mock_init.call_args.kwargs
            self.assertEqual(kwargs["dsn"], "https://public@example.ingest.sentry.io/123")
            self.assertEqual(kwargs["environment"], "production")
            self.assertEqual(kwargs["release"], "smart-menu@1.1.0+abc1234")
            self.assertEqual(kwargs["traces_sample_rate"], 0.1)
            self.assertEqual(
                kwargs.get("data_collection"),
                {
                    "user_info": False,
                    "cookies": {"mode": "off"},
                    "http_bodies": [],
                },
            )
            self.assertEqual(len(kwargs["integrations"]), 1)


class SiteSettingsAndConfigTests(TestCase):
    def setUp(self):
        SiteSettings.invalidate_cache()

    def tearDown(self):
        SiteSettings.invalidate_cache()

    def test_site_config_defaults_to_none_without_writing_to_db_and_supports_etag_304(self):
        self.assertEqual(SiteSettings.objects.count(), 0)

        response = self.client.get(reverse("site-config"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(SiteSettings.objects.count(), 0)
        self.assertEqual(response["Cache-Control"], "public, max-age=0, must-revalidate")
        self.assertIn("ETag", response)
        self.assertEqual(
            response.json(),
            {
                "seasonal_theme": "none",
                "available_themes": ["none", "winter", "diwali"],
            },
        )

        not_modified = self.client.get(
            reverse("site-config"),
            HTTP_IF_NONE_MATCH=response["ETag"],
        )
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified["ETag"], response["ETag"])

        with self.captureOnCommitCallbacks(execute=True):
            diwali = SiteSettings.get_solo()
            diwali.seasonal_theme = SiteSettings.SeasonalTheme.DIWALI
            diwali.save()

        updated = self.client.get(
            reverse("site-config"),
            HTTP_IF_NONE_MATCH=response["ETag"],
        )
        self.assertEqual(updated.status_code, 200)
        self.assertNotEqual(updated["ETag"], response["ETag"])
        self.assertEqual(updated.json()["seasonal_theme"], "diwali")

    def test_site_settings_singleton_supports_create_when_row_exists_and_update_fields_when_empty(self):
        # Calling save(update_fields=...) before row 1 exists should cleanly insert pk=1
        with self.captureOnCommitCallbacks(execute=True):
            first = SiteSettings(seasonal_theme=SiteSettings.SeasonalTheme.WINTER)
            first.save(update_fields=["seasonal_theme"])
        self.assertEqual(first.pk, 1)
        self.assertEqual(SiteSettings.objects.count(), 1)

        # Calling .objects.create(...) inside an outer atomic block when row 1 exists
        # must upsert cleanly without IntegrityError or poisoning the transaction.
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                second = SiteSettings.objects.create(seasonal_theme=SiteSettings.SeasonalTheme.DIWALI)
        self.assertEqual(second.pk, 1)
        self.assertEqual(SiteSettings.objects.count(), 1)
        self.assertEqual(
            self.client.get(reverse("site-config")).json()["seasonal_theme"],
            "diwali",
        )

        # Saving an already-loaded singleton issues only an UPDATE (no redundant SELECT)
        loaded = SiteSettings.get_solo()
        loaded.seasonal_theme = SiteSettings.SeasonalTheme.WINTER
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertNumQueries(1):
                loaded.save(update_fields=["seasonal_theme", "updated_at"])

        # Bulk queryset updates and deletes must invalidate cache on commit
        with self.captureOnCommitCallbacks(execute=True):
            SiteSettings.objects.filter(pk=1).update(seasonal_theme=SiteSettings.SeasonalTheme.NONE)
        self.assertEqual(
            self.client.get(reverse("site-config")).json()["seasonal_theme"],
            "none",
        )

        with self.captureOnCommitCallbacks(execute=True):
            SiteSettings.objects.all().delete()
        self.assertEqual(SiteSettings.objects.count(), 0)
        self.assertEqual(
            self.client.get(reverse("site-config")).json()["seasonal_theme"],
            "none",
        )

    @override_settings(APP_VERSION="9.9.9")
    def test_cache_key_is_scoped_to_app_version_and_choices(self):
        self.assertIn("9.9.9", SiteSettings.cache_key())

    def test_site_settings_admin_permissions_and_save_invalidate_cache_without_get_writes(self):
        User = get_user_model()
        view_only_staff = User.objects.create_user(
            username="viewer",
            password="Password123!",
            is_staff=True,
        )
        view_perm = Permission.objects.get(codename="view_sitesettings")
        view_only_staff.user_permissions.add(view_perm)

        self.client.force_login(view_only_staff)
        admin_list_url = reverse("admin:core_sitesettings_changelist")
        list_response = self.client.get(admin_list_url)
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(SiteSettings.objects.count(), 0)

        factory = RequestFactory()
        superuser = User.objects.create_superuser(
            username="boss",
            email="boss@example.com",
            password="Password123!",
        )
        model_admin = SiteSettingsAdmin(SiteSettings, AdminSite())

        req = factory.get(admin_list_url)
        req.user = superuser
        self.assertTrue(model_admin.has_add_permission(req))
        self.assertFalse(model_admin.has_delete_permission(req))

        # Populate cache with default 'none'
        self.assertEqual(self.client.get(reverse("site-config")).json()["seasonal_theme"], "none")

        self.client.force_login(superuser)
        add_url = reverse("admin:core_sitesettings_add")
        with self.captureOnCommitCallbacks(execute=True):
            post_response = self.client.post(
                add_url,
                {"seasonal_theme": SiteSettings.SeasonalTheme.DIWALI},
            )
        self.assertEqual(post_response.status_code, 302)
        self.assertFalse(model_admin.has_add_permission(req))
        self.assertEqual(
            self.client.get(reverse("site-config")).json()["seasonal_theme"],
            "diwali",
        )
