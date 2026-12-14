import logging
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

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
