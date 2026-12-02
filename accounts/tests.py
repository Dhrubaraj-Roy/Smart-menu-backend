from django.contrib.auth import get_user_model
from django.test import TestCase

User = get_user_model()


class CustomUserModelTests(TestCase):
    def test_create_user_with_phone_number(self):
        user = User.objects.create_user(
            username="owner1",
            email="owner1@example.com",
            password="strong-password-123",
            phone_number="+919876543210",
        )
        self.assertEqual(user.phone_number, "+919876543210")
        self.assertEqual(str(user), "owner1@example.com")

    def test_str_falls_back_to_username_without_email(self):
        user = User.objects.create_user(
            username="owner2",
            password="strong-password-123",
        )
        self.assertEqual(str(user), "owner2")
