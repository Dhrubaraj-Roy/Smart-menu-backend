from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

User = get_user_model()


class CustomUserModelTests(TestCase):
    def test_create_user_with_phone_number(self):
        user = User.objects.create_user(
            username="staff1",
            email="staff1@example.com",
            password="strong-password-123",
            phone_number="+919876543210",
        )
        self.assertEqual(user.phone_number, "+919876543210")
        self.assertEqual(str(user), "staff1@example.com")

    def test_str_falls_back_to_username_without_email(self):
        user = User.objects.create_user(
            username="staff2",
            password="strong-password-123",
        )
        self.assertEqual(str(user), "staff2")


class StaffAuthAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.login_url = reverse("auth-login")
        self.refresh_url = reverse("auth-refresh")
        self.me_url = reverse("auth-me")
        self.change_password_url = reverse("auth-change-password")

    def test_login_supports_username_and_email_and_rejects_bad_password(self):
        User.objects.create_user(
            username="cafe_staff",
            email="cafe@example.com",
            password="StrongPassword!2026",
        )

        by_username = self.client.post(
            self.login_url,
            {"username": "cafe_staff", "password": "StrongPassword!2026"},
            format="json",
        )
        self.assertEqual(by_username.status_code, status.HTTP_200_OK)
        self.assertIn("access", by_username.data)

        by_email = self.client.post(
            self.login_url,
            {"username": "CAFE@example.com", "password": "StrongPassword!2026"},
            format="json",
        )
        self.assertEqual(by_email.status_code, status.HTTP_200_OK)
        self.assertEqual(by_email.data["user"]["username"], "cafe_staff")

        bad_login = self.client.post(
            self.login_url,
            {"username": "cafe_staff", "password": "wrong-password"},
            format="json",
        )
        self.assertEqual(bad_login.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_me_endpoint_requires_auth_and_updates_profile(self):
        unauth = self.client.get(self.me_url)
        self.assertEqual(unauth.status_code, status.HTTP_401_UNAUTHORIZED)

        user = User.objects.create_user(
            username="me_staff",
            email="me@example.com",
            password="StrongPassword!2026",
        )
        self.client.force_authenticate(user=user)

        get_res = self.client.get(self.me_url)
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertEqual(get_res.data["username"], "me_staff")

        patch_res = self.client.patch(
            self.me_url,
            {"first_name": "Rohan", "phone_number": "+911234567890", "username": "hacked"},
            format="json",
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertEqual(user.first_name, "Rohan")
        self.assertEqual(user.phone_number, "+911234567890")
        self.assertEqual(user.username, "me_staff")

    def test_refresh_and_change_password(self):
        User.objects.create_user(
            username="pw_staff",
            email="pw@example.com",
            password="OldStrongPassword!1",
        )
        login_res = self.client.post(
            self.login_url,
            {"username": "pw_staff", "password": "OldStrongPassword!1"},
            format="json",
        )
        refresh_token = login_res.data["refresh"]
        access_token = login_res.data["access"]

        refresh_res = self.client.post(
            self.refresh_url, {"refresh": refresh_token}, format="json"
        )
        self.assertEqual(refresh_res.status_code, status.HTTP_200_OK)
        self.assertIn("access", refresh_res.data)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
        wrong_old = self.client.post(
            self.change_password_url,
            {"old_password": "wrong", "new_password": "NewStrongPassword!2"},
            format="json",
        )
        self.assertEqual(wrong_old.status_code, status.HTTP_400_BAD_REQUEST)

        changed = self.client.post(
            self.change_password_url,
            {
                "old_password": "OldStrongPassword!1",
                "new_password": "NewStrongPassword!2",
            },
            format="json",
        )
        self.assertEqual(changed.status_code, status.HTTP_200_OK)

        self.client.credentials()
        relogin = self.client.post(
            self.login_url,
            {"username": "pw_staff", "password": "NewStrongPassword!2"},
            format="json",
        )
        self.assertEqual(relogin.status_code, status.HTTP_200_OK)

    def test_login_throttles_by_identifier_across_ips(self):
        with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}):
            for idx in range(5):
                response = self.client.post(
                    self.login_url,
                    {"username": "Target@example.com", "password": "wrong"},
                    format="json",
                    HTTP_X_FORWARDED_FOR=f"198.51.100.{idx + 1}",
                )
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

            blocked = self.client.post(
                self.login_url,
                {"username": "target@example.com", "password": "wrong"},
                format="json",
                HTTP_X_FORWARDED_FOR="198.51.100.99",
            )
            self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_login_throttles_by_ip_even_with_spoofed_forwarded_for(self):
        with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}):
            for idx in range(10):
                response = self.client.post(
                    self.login_url,
                    {"username": f"user_{idx}", "password": "wrong"},
                    format="json",
                    HTTP_X_FORWARDED_FOR=f"203.0.113.{idx + 1}, 192.0.2.50",
                )
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

            blocked = self.client.post(
                self.login_url,
                {"username": "user_extra", "password": "wrong"},
                format="json",
                HTTP_X_FORWARDED_FOR="203.0.113.250, 192.0.2.50",
            )
            self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_login_fails_open_if_throttle_cache_errors(self):
        with patch("django.core.cache.backends.locmem.LocMemCache.get", side_effect=RuntimeError("cache down")):
            response = self.client.post(
                self.login_url,
                {"username": "nobody", "password": "wrong"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
