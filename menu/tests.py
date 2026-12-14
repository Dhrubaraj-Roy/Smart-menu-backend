import asyncio
from datetime import timedelta
from decimal import Decimal
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from .models import (
    Category,
    DailyVisitorFingerprint,
    MenuItem,
    Restaurant,
    RestaurantDailyStats,
    TableBill,
    TableOrder,
    TableOrderItem,
)

User = get_user_model()


class MenuSchemaTests(TestCase):
    def setUp(self):
        self.staff1 = User.objects.create_user(
            username="staff1",
            email="staff1@example.com",
            password="strong-password-123",
        )
        self.staff2 = User.objects.create_user(
            username="staff2",
            email="staff2@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(name="Spice Garden")
        self.restaurant.staff.add(self.staff1, self.staff2)
        self.starters = Category.objects.create(
            restaurant=self.restaurant,
            name="Starters",
            display_order=1,
        )

    def test_multiple_staff_can_belong_to_one_restaurant(self):
        self.assertEqual(self.restaurant.staff.count(), 2)
        self.assertIn(self.staff1, self.restaurant.staff.all())
        self.assertIn(self.staff2, self.restaurant.staff.all())

    def test_restaurant_auto_generates_unique_slugs(self):
        self.assertEqual(self.restaurant.slug, "spice-garden")

        second = Restaurant.objects.create(name="Spice Garden")
        self.assertEqual(second.slug, "spice-garden-2")

    def test_category_name_unique_per_restaurant_only(self):
        other_restaurant = Restaurant.objects.create(name="Cafe Blue")
        other_starters = Category.objects.create(
            restaurant=other_restaurant,
            name="Starters",
        )
        self.assertEqual(other_starters.name, "Starters")

        with self.assertRaises(IntegrityError):
            Category.objects.create(
                restaurant=self.restaurant,
                name="Starters",
            )

    def test_menu_item_defaults_and_restaurant_inference(self):
        item = MenuItem.objects.create(
            category=self.starters,
            name="Paneer Tikka",
            price=Decimal("240.00"),
        )
        self.assertEqual(item.restaurant, self.restaurant)
        self.assertEqual(item.dietary_type, MenuItem.DietaryType.VEG)
        self.assertTrue(item.is_available_today)
        self.assertTrue(item.is_active)
        self.assertFalse(item.is_special)

    def test_menu_item_rejects_mismatched_restaurant_category(self):
        other_restaurant = Restaurant.objects.create(name="Bistro Nine")
        item = MenuItem(
            restaurant=other_restaurant,
            category=self.starters,
            name="Veg Pakora",
            price=Decimal("120.00"),
        )
        with self.assertRaises(ValidationError):
            item.full_clean()

    def test_menu_item_rejects_negative_price(self):
        item = MenuItem(
            restaurant=self.restaurant,
            category=self.starters,
            name="Invalid Dish",
            price=Decimal("-10.00"),
        )
        with self.assertRaises(ValidationError):
            item.full_clean()

    def test_menu_item_name_unique_per_category(self):
        MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Crispy Corn",
            price=Decimal("180.00"),
        )
        with self.assertRaises(IntegrityError):
            MenuItem.objects.create(
                restaurant=self.restaurant,
                category=self.starters,
                name="Crispy Corn",
                price=Decimal("190.00"),
            )

    def test_category_is_active_follows_active_dishes(self):
        self.assertFalse(self.starters.is_active)

        dish = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Spring Roll",
            price=Decimal("150.00"),
            is_active=False,
        )
        self.assertFalse(self.starters.is_active)

        dish.is_active = True
        dish.save(update_fields=["is_active", "updated_at"])
        self.assertTrue(self.starters.is_active)


class StaffMenuAPITests(APITestCase):
    def setUp(self):
        self.staff1a = User.objects.create_user(
            username="staff1a",
            email="staff1a@example.com",
            password="StrongPassword!1",
        )
        self.staff1b = User.objects.create_user(
            username="staff1b",
            email="staff1b@example.com",
            password="StrongPassword!1",
        )
        self.staff2 = User.objects.create_user(
            username="staff2",
            email="staff2@example.com",
            password="StrongPassword!2",
        )
        self.r1 = Restaurant.objects.create(name="Spice Garden")
        self.r1.staff.add(self.staff1a, self.staff1b)

        self.r2 = Restaurant.objects.create(name="Ocean Grill")
        self.r2.staff.add(self.staff2)

        self.c1 = Category.objects.create(restaurant=self.r1, name="Starters", display_order=1)
        self.c2 = Category.objects.create(restaurant=self.r2, name="Seafood", display_order=1)
        self.item1 = MenuItem.objects.create(
            restaurant=self.r1,
            category=self.c1,
            name="Paneer Tikka",
            price=Decimal("240.00"),
            dietary_type=MenuItem.DietaryType.VEG,
        )
        self.item2 = MenuItem.objects.create(
            restaurant=self.r2,
            category=self.c2,
            name="Grilled Prawns",
            price=Decimal("420.00"),
            dietary_type=MenuItem.DietaryType.NON_VEG,
        )

    def test_unauthenticated_staff_endpoints_return_401(self):
        for name in ["staff-restaurant-list", "staff-category-list", "staff-item-list"]:
            res = self.client.get(reverse(name))
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_staff_restaurants_are_read_only_and_scoped_to_assigned_staff(self):
        self.client.force_authenticate(user=self.staff1a)
        list_res = self.client.get(reverse("staff-restaurant-list"))
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual([r["id"] for r in list_res.data], [self.r1.id])

        # Restaurants are created by superuser in Django Admin, not via staff API
        post_res = self.client.post(
            reverse("staff-restaurant-list"),
            {"name": "Unauthorized New Place"},
            format="json",
        )
        self.assertEqual(post_res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        # Unassigned restaurant returns 404
        other_detail = self.client.get(
            reverse("staff-restaurant-detail", args=[self.r2.id])
        )
        self.assertEqual(other_detail.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_category_crud_and_validation(self):
        self.client.force_authenticate(user=self.staff1a)

        forbidden_create = self.client.post(
            reverse("staff-category-list"),
            {"restaurant": self.r2.id, "name": "Desserts"},
            format="json",
        )
        self.assertEqual(forbidden_create.status_code, status.HTTP_400_BAD_REQUEST)

        dup_cat = self.client.post(
            reverse("staff-category-list"),
            {"restaurant": self.r1.id, "name": "Starters"},
            format="json",
        )
        self.assertEqual(dup_cat.status_code, status.HTTP_400_BAD_REQUEST)

        bad_filter = self.client.get(
            reverse("staff-category-list"), {"restaurant": "not-an-int"}
        )
        self.assertEqual(bad_filter.status_code, status.HTTP_400_BAD_REQUEST)

        created = self.client.post(
            reverse("staff-category-list"),
            {"restaurant": self.r1.id, "name": "Main Course", "display_order": 2},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertFalse(created.data["is_active"])

        listed = self.client.get(reverse("staff-category-list"), {"restaurant": self.r1.id})
        by_name = {c["name"]: c["is_active"] for c in listed.data}
        self.assertTrue(by_name["Starters"])
        self.assertFalse(by_name["Main Course"])

    def test_multiple_staff_in_same_restaurant_collaborate_while_others_blocked(self):
        # staff1a adds a menu item
        self.client.force_authenticate(user=self.staff1a)
        created = self.client.post(
            reverse("staff-item-list"),
            {
                "category": self.c1.id,
                "name": "Veg Pakora",
                "price": "120.00",
                "dietary_type": "VEG",
            },
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["restaurant"], self.r1.id)
        created_id = created.data["id"]

        # staff1b (different user, same restaurant) sees it and toggles availability
        self.client.force_authenticate(user=self.staff1b)
        search_res = self.client.get(
            reverse("staff-item-list"), {"search": "pakora", "is_available_today": "true"}
        )
        self.assertEqual(search_res.status_code, status.HTTP_200_OK)
        self.assertEqual([item["name"] for item in search_res.data], ["Veg Pakora"])

        toggle_res = self.client.patch(
            reverse("staff-item-availability", args=[created_id]), {}, format="json"
        )
        self.assertEqual(toggle_res.status_code, status.HTTP_200_OK)
        self.assertFalse(toggle_res.data["is_available_today"])

        # staff1b cannot access staff2's item or create inside staff2's restaurant
        other_item = self.client.get(reverse("staff-item-detail", args=[self.item2.id]))
        self.assertEqual(other_item.status_code, status.HTTP_404_NOT_FOUND)

        cross_create = self.client.post(
            reverse("staff-item-list"),
            {"category": self.c2.id, "name": "Sneaky Dish", "price": "100.00"},
            format="json",
        )
        self.assertEqual(cross_create.status_code, status.HTTP_400_BAD_REQUEST)

    def test_daily_availability_toggle_and_bulk_update(self):
        self.client.force_authenticate(user=self.staff1a)
        toggle_url = reverse("staff-item-availability", args=[self.item1.id])

        # Flip from True -> False with empty payload
        res1 = self.client.patch(toggle_url, {}, format="json")
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertFalse(res1.data["is_available_today"])

        # Explicit True
        res2 = self.client.patch(toggle_url, {"is_available_today": True}, format="json")
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertTrue(res2.data["is_available_today"])

        # Cannot toggle another restaurant's item
        other_toggle = self.client.patch(
            reverse("staff-item-availability", args=[self.item2.id]), {}, format="json"
        )
        self.assertEqual(other_toggle.status_code, status.HTTP_404_NOT_FOUND)

        # Bulk availability only updates assigned restaurant items
        bulk_res = self.client.post(
            reverse("staff-item-bulk-availability"),
            {"item_ids": [self.item1.id, self.item2.id], "is_available_today": False},
            format="json",
        )
        self.assertEqual(bulk_res.status_code, status.HTTP_200_OK)
        self.assertEqual(bulk_res.data["updated_count"], 1)

        self.item1.refresh_from_db()
        self.item2.refresh_from_db()
        self.assertFalse(self.item1.is_available_today)
        self.assertTrue(self.item2.is_available_today)


class PublicMenuAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.staff = User.objects.create_user(
            username="kitchen_staff",
            email="kitchen@example.com",
            password="StrongPassword!1",
        )
        self.restaurant = Restaurant.objects.create(
            name="Spice Garden",
            description="Fresh homestyle Indian food",
            currency="INR",
        )
        self.restaurant.staff.add(self.staff)

        self.starters = Category.objects.create(
            restaurant=self.restaurant,
            name="Starters",
            display_order=1,
        )
        self.mains = Category.objects.create(
            restaurant=self.restaurant,
            name="Main Course",
            display_order=2,
        )
        self.sold_out_cat = Category.objects.create(
            restaurant=self.restaurant,
            name="Desserts",
            display_order=3,
        )
        self.archived_cat = Category.objects.create(
            restaurant=self.restaurant,
            name="Archived Drinks",
            display_order=4,
        )

        self.veg_starter = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Paneer Tikka",
            price=Decimal("240.00"),
            dietary_type=MenuItem.DietaryType.VEG,
            is_special=True,
            is_available_today=True,
        )
        self.sold_out_starter = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Crispy Corn",
            price=Decimal("180.00"),
            dietary_type=MenuItem.DietaryType.VEG,
            is_available_today=False,
        )
        self.archived_starter = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Old Soup",
            price=Decimal("120.00"),
            is_active=False,
            is_available_today=True,
        )
        self.nonveg_main = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.mains,
            name="Butter Chicken",
            price=Decimal("320.00"),
            dietary_type=MenuItem.DietaryType.NON_VEG,
            is_available_today=True,
        )
        MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.sold_out_cat,
            name="Gulab Jamun",
            price=Decimal("90.00"),
            is_available_today=False,
        )
        MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.archived_cat,
            name="Old Lassi",
            price=Decimal("80.00"),
            is_active=False,
            is_available_today=True,
        )

        self.url = reverse("public-menu-detail", args=[self.restaurant.slug])

    def test_public_menu_returns_available_today_and_all_active_dishes(self):
        with self.assertNumQueries(3):
            res = self.client.get(self.url)

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["name"], "Spice Garden")
        self.assertEqual(res.data["slug"], "spice-garden")
        self.assertEqual(res.data["currency"], "INR")
        self.assertTrue(res.data["is_open"])

        # Top section: only today's available dishes (excludes sold-out & archived)
        today_categories = [c["name"] for c in res.data["available_today"]]
        self.assertEqual(today_categories, ["Starters", "Main Course"])
        self.assertEqual(
            [i["name"] for i in res.data["available_today"][0]["items"]],
            ["Paneer Tikka"],
        )
        self.assertEqual(
            [i["name"] for i in res.data["available_today"][1]["items"]],
            ["Butter Chicken"],
        )

        # Bottom section: all active dishes with availability flag (excludes archived)
        all_categories = [c["name"] for c in res.data["all_dishes"]]
        self.assertEqual(all_categories, ["Starters", "Main Course", "Desserts"])
        starters_all = {
            i["name"]: i["is_available_today"]
            for i in res.data["all_dishes"][0]["items"]
        }
        self.assertEqual(
            starters_all,
            {"Crispy Corn": False, "Paneer Tikka": True},
        )
        self.assertEqual(
            [i["name"] for i in res.data["all_dishes"][2]["items"]],
            ["Gulab Jamun"],
        )
        self.assertFalse(res.data["all_dishes"][2]["items"][0]["is_available_today"])

    def test_public_menu_returns_404_for_unknown_or_inactive_restaurant(self):
        missing = self.client.get(reverse("public-menu-detail", args=["does-not-exist"]))
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

        self.restaurant.is_active = False
        self.restaurant.save(update_fields=["is_active", "updated_at"])
        inactive = self.client.get(self.url)
        self.assertEqual(inactive.status_code, status.HTTP_404_NOT_FOUND)

    def test_public_menu_supports_dietary_special_and_search_filters(self):
        veg_res = self.client.get(self.url, {"dietary_type": "VEG"})
        self.assertEqual(veg_res.status_code, status.HTTP_200_OK)
        self.assertEqual([c["name"] for c in veg_res.data["available_today"]], ["Starters"])
        self.assertEqual([c["name"] for c in veg_res.data["all_dishes"]], ["Starters", "Desserts"])

        special_res = self.client.get(self.url, {"is_special": "true"})
        self.assertEqual(special_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [i["name"] for i in special_res.data["available_today"][0]["items"]],
            ["Paneer Tikka"],
        )

        search_res = self.client.get(self.url, {"search": "butter"})
        self.assertEqual(search_res.status_code, status.HTTP_200_OK)
        self.assertEqual([c["name"] for c in search_res.data["available_today"]], ["Main Course"])
        self.assertEqual([c["name"] for c in search_res.data["all_dishes"]], ["Main Course"])

        bad_dietary = self.client.get(self.url, {"dietary_type": "INVALID"})
        self.assertEqual(bad_dietary.status_code, status.HTTP_400_BAD_REQUEST)

    def test_staff_availability_toggle_updates_public_menu_immediately(self):
        self.client.force_authenticate(user=self.staff)
        toggle_url = reverse("staff-item-availability", args=[self.veg_starter.id])

        # Mark Paneer Tikka unavailable: leaves available_today, stays in all_dishes
        self.client.patch(toggle_url, {"is_available_today": False}, format="json")
        self.client.force_authenticate(user=None)

        after_off = self.client.get(self.url)
        self.assertEqual(
            [c["name"] for c in after_off.data["available_today"]],
            ["Main Course"],
        )
        starters_all = {
            i["name"]: i["is_available_today"]
            for i in after_off.data["all_dishes"][0]["items"]
        }
        self.assertFalse(starters_all["Paneer Tikka"])

        # Mark Paneer Tikka available again
        self.client.force_authenticate(user=self.staff)
        self.client.patch(toggle_url, {"is_available_today": True}, format="json")
        self.client.force_authenticate(user=None)

        after_on = self.client.get(self.url)
        self.assertEqual(
            [c["name"] for c in after_on.data["available_today"]],
            ["Starters", "Main Course"],
        )

    def test_public_menu_etag_returns_304_when_unchanged_and_200_after_mutation(self):
        first = self.client.get(self.url)
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        etag = first.headers.get("ETag")
        self.assertTrue(etag)
        self.assertEqual(first.headers.get("Cache-Control"), "no-cache")

        # Unchanged poll returns 304 Not Modified from cache with 0 DB queries
        with self.assertNumQueries(0):
            not_modified = self.client.get(self.url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(not_modified.status_code, status.HTTP_304_NOT_MODIFIED)
        self.assertEqual(not_modified.headers.get("ETag"), etag)
        self.assertEqual(not_modified.headers.get("Cache-Control"), "no-cache")

        # Filter variations have distinct ETags
        filtered = self.client.get(self.url, {"dietary_type": "VEG"}, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertNotEqual(filtered.headers.get("ETag"), etag)

        # Invalid query parameters still fail fast with 400 even with If-None-Match
        invalid = self.client.get(self.url, {"dietary_type": "INVALID"}, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

        # Staff availability toggle changes ETag so stale client gets fresh 200 payload
        self.client.force_authenticate(user=self.staff)
        toggle_url = reverse("staff-item-availability", args=[self.veg_starter.id])
        self.client.patch(toggle_url, {"is_available_today": False}, format="json")
        self.client.force_authenticate(user=None)

        refreshed = self.client.get(self.url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(refreshed.status_code, status.HTTP_200_OK)
        self.assertNotEqual(refreshed.headers.get("ETag"), etag)
        self.assertEqual([c["name"] for c in refreshed.data["available_today"]], ["Main Course"])


class StaffRestaurantProfileAPITests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="owner",
            email="owner@example.com",
            password="strong-password-123",
        )
        self.other_staff = User.objects.create_user(
            username="other_owner",
            email="other@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(
            name="Gupchup Cafe & Restaurant",
            description="Original description",
            currency="INR",
            subscription_tier=Restaurant.SubscriptionTier.MONTHLY,
        )
        self.restaurant.staff.add(self.staff)

        self.other_restaurant = Restaurant.objects.create(name="Other Kitchen")
        self.other_restaurant.staff.add(self.other_staff)

        self.detail_url = reverse("staff-restaurant-detail", args=[self.restaurant.id])
        self.status_url = reverse("staff-restaurant-toggle-status", args=[self.restaurant.id])
        self.signature_url = reverse(
            "staff-restaurant-branding-upload-signature", args=[self.restaurant.id]
        )
        self.commit_branding_url = reverse(
            "staff-restaurant-update-branding", args=[self.restaurant.id]
        )
        self.public_url = reverse("public-menu-detail", args=[self.restaurant.slug])

    def test_staff_can_edit_description_currency_and_banner_alt_but_not_name_or_slug(self):
        self.client.force_authenticate(user=self.staff)
        res = self.client.patch(
            self.detail_url,
            {
                "name": "Hacked Name",
                "slug": "hacked-slug",
                "description": "  Fresh Himalayan momos and street snacks.  ",
                "currency": "usd",
                "banner_alt": "  Cafe wall mural  ",
            },
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.restaurant.refresh_from_db()
        self.assertEqual(self.restaurant.name, "Gupchup Cafe & Restaurant")
        self.assertEqual(self.restaurant.slug, "gupchup-cafe-restaurant")
        self.assertEqual(self.restaurant.description, "Fresh Himalayan momos and street snacks.")
        self.assertEqual(self.restaurant.currency, "USD")
        self.assertEqual(self.restaurant.banner_alt, "Cafe wall mural")

        bad_currency = self.client.patch(self.detail_url, {"currency": "RUPEE"}, format="json")
        self.assertEqual(bad_currency.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("currency", bad_currency.data)

    def test_staff_restaurant_description_rejects_excessive_length_and_lines(self):
        self.client.force_authenticate(user=self.staff)

        too_long = self.client.patch(
            self.detail_url,
            {"description": "a" * 501},
            format="json",
        )
        self.assertEqual(too_long.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", too_long.data)

        too_many_lines = self.client.patch(
            self.detail_url,
            {"description": "\n".join(f"Line {i}" for i in range(1, 7))},
            format="json",
        )
        self.assertEqual(too_many_lines.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", too_many_lines.data)

        valid_boundary = self.client.patch(
            self.detail_url,
            {"description": "  Line 1\r\nLine 2\r\nLine 3\r\nLine 4\r\nLine 5  "},
            format="json",
        )
        self.assertEqual(valid_boundary.status_code, status.HTTP_200_OK)
        self.restaurant.refresh_from_db()
        self.assertEqual(self.restaurant.description, "Line 1\nLine 2\nLine 3\nLine 4\nLine 5")

        exact_max = self.client.patch(
            self.detail_url,
            {"description": "x" * 500},
            format="json",
        )
        self.assertEqual(exact_max.status_code, status.HTTP_200_OK)
        self.restaurant.refresh_from_db()
        self.assertEqual(len(self.restaurant.description), 500)

    def test_staff_cannot_create_or_delete_restaurant_or_access_unassigned_restaurant(self):
        self.client.force_authenticate(user=self.staff)
        create_res = self.client.post(
            reverse("staff-restaurant-list"), {"name": "New Place"}, format="json"
        )
        self.assertEqual(create_res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        delete_res = self.client.delete(self.detail_url)
        self.assertEqual(delete_res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        self.client.force_authenticate(user=self.other_staff)
        self.assertEqual(
            self.client.patch(self.detail_url, {"description": "Nope"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.post(self.signature_url, {"slot": "logo"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_staff_can_toggle_restaurant_open_and_closed_in_one_click(self):
        self.assertTrue(self.restaurant.is_open)

        # Unauthenticated request rejected
        self.assertEqual(
            self.client.patch(self.status_url, {}, format="json").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Unassigned staff cannot toggle another restaurant's open/closed status
        self.client.force_authenticate(user=self.other_staff)
        self.assertEqual(
            self.client.patch(self.status_url, {}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Assigned staff flips True -> False with empty payload
        self.client.force_authenticate(user=self.staff)
        close_res = self.client.patch(self.status_url, {}, format="json")
        self.assertEqual(close_res.status_code, status.HTTP_200_OK)
        self.assertFalse(close_res.data["is_open"])

        self.restaurant.refresh_from_db()
        self.assertFalse(self.restaurant.is_open)

        # Public menu remains accessible (200 OK) and exposes is_open=False for customers
        self.client.force_authenticate(user=None)
        public_closed = self.client.get(self.public_url)
        self.assertEqual(public_closed.status_code, status.HTTP_200_OK)
        self.assertFalse(public_closed.data["is_open"])

        # Assigned staff explicitly re-opens the restaurant
        self.client.force_authenticate(user=self.staff)
        open_res = self.client.post(self.status_url, {"is_open": True}, format="json")
        self.assertEqual(open_res.status_code, status.HTTP_200_OK)
        self.assertTrue(open_res.data["is_open"])

        self.client.force_authenticate(user=None)
        public_open = self.client.get(self.public_url)
        self.assertEqual(public_open.status_code, status.HTTP_200_OK)
        self.assertTrue(public_open.data["is_open"])

    @override_settings(
        CLOUDINARY_CLOUD_NAME="",
        CLOUDINARY_API_KEY="",
        CLOUDINARY_API_SECRET="",
    )
    @patch("menu.services.cloudinary_service.cloudinary.config")
    def test_upload_signature_returns_503_when_cloudinary_unconfigured(self, mock_sdk_config):
        mock_sdk_config.return_value = type("Cfg", (), {"cloud_name": "", "api_key": "", "api_secret": ""})()
        self.client.force_authenticate(user=self.staff)
        res = self.client.post(self.signature_url, {"slot": "logo"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @override_settings(
        CLOUDINARY_CLOUD_NAME="demo-cloud",
        CLOUDINARY_API_KEY="demo-key",
        CLOUDINARY_API_SECRET="demo-secret",
        CLOUDINARY_FOLDER_PREFIX="smart-menu",
    )
    def test_signed_upload_commit_replacement_cleanup_and_delete_flow(self):
        self.client.force_authenticate(user=self.staff)

        sig_res = self.client.post(self.signature_url, {"slot": "logo"}, format="json")
        self.assertEqual(sig_res.status_code, status.HTTP_200_OK)
        self.assertEqual(sig_res.data["cloud_name"], "demo-cloud")
        self.assertEqual(sig_res.data["api_key"], "demo-key")
        self.assertEqual(sig_res.data["folder"], f"smart-menu/restaurants/{self.restaurant.id}")
        self.assertTrue(sig_res.data["public_id"].startswith("logo_"))
        self.assertIn("signature", sig_res.data)

        # Reject tampered public_id from another restaurant or wrong slot
        tampered = self.client.patch(
            self.commit_branding_url,
            {
                "slot": "logo",
                "public_id": f"smart-menu/restaurants/{self.other_restaurant.id}/logo_abc123",
            },
            format="json",
        )
        self.assertEqual(tampered.status_code, status.HTTP_400_BAD_REQUEST)

        wrong_slot = self.client.patch(
            self.commit_branding_url,
            {
                "slot": "logo",
                "public_id": f"smart-menu/restaurants/{self.restaurant.id}/banner_desktop_abc123",
            },
            format="json",
        )
        self.assertEqual(wrong_slot.status_code, status.HTTP_400_BAD_REQUEST)

        first_public_id = f"smart-menu/restaurants/{self.restaurant.id}/logo_first123"
        second_public_id = f"smart-menu/restaurants/{self.restaurant.id}/logo_second456"

        with self.captureOnCommitCallbacks(execute=True):
            commit_one = self.client.patch(
                self.commit_branding_url,
                {"slot": "logo", "public_id": first_public_id, "version": 100},
                format="json",
            )
        self.assertEqual(commit_one.status_code, status.HTTP_200_OK)
        self.assertIn("res.cloudinary.com/demo-cloud/image/upload/", commit_one.data["logo_url"])
        self.assertIn(first_public_id, commit_one.data["logo_url"])

        # Public menu immediately exposes Cloudinary branding URLs
        public_res = self.client.get(self.public_url)
        self.assertEqual(public_res.status_code, status.HTTP_200_OK)
        self.assertEqual(public_res.data["logo_url"], commit_one.data["logo_url"])

        # Replacing asset destroys previous asset on commit
        with (
            patch("menu.services.cloudinary_service.cloudinary.uploader.destroy") as mock_destroy,
            self.captureOnCommitCallbacks(execute=True),
        ):
            mock_destroy.return_value = {"result": "ok"}
            commit_two = self.client.patch(
                self.commit_branding_url,
                {"slot": "logo", "public_id": second_public_id, "version": 101},
                format="json",
            )
        self.assertEqual(commit_two.status_code, status.HTTP_200_OK)
        mock_destroy.assert_called_once()
        self.assertEqual(mock_destroy.call_args.args[0], first_public_id)

        # Removing slot clears DB fields and destroys asset
        delete_slot_url = reverse(
            "staff-restaurant-delete-branding-slot",
            args=[self.restaurant.id, "logo"],
        )
        with (
            patch("menu.services.cloudinary_service.cloudinary.uploader.destroy") as mock_destroy,
            self.captureOnCommitCallbacks(execute=True),
        ):
            mock_destroy.return_value = {"result": "ok"}
            del_res = self.client.delete(delete_slot_url)
        self.assertEqual(del_res.status_code, status.HTTP_200_OK)
        self.assertEqual(del_res.data["logo_url"], "")
        mock_destroy.assert_called_once()
        self.assertEqual(mock_destroy.call_args.args[0], second_public_id)

        bad_slot_url = reverse(
            "staff-restaurant-delete-branding-slot",
            args=[self.restaurant.id, "invalid_slot"],
        )
        self.assertEqual(self.client.delete(bad_slot_url).status_code, status.HTTP_400_BAD_REQUEST)


class MigrateGupchupBrandingCommandTests(TestCase):
    def test_migrate_command_uploads_three_assets_and_optionally_deletes_local_folder(self):
        gupchup = Restaurant.objects.create(name="Gupchup Cafe & Restaurant")

        with tempfile.TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir) / "gupchup"
            source_dir.mkdir()
            for filename in ("logo.jpg", "banner-desktop.jpg", "banner-mobile.jpg"):
                (source_dir / filename).write_bytes(b"fake-image-bytes")

            def fake_upload(_path, restaurant_id, slot):
                pid = f"smart-menu/restaurants/{restaurant_id}/{slot}_migrated"
                return f"https://res.cloudinary.com/demo/image/upload/{pid}", pid

            with patch(
                "menu.management.commands.migrate_gupchup_branding.upload_local_file_for_slot",
                side_effect=fake_upload,
            ):
                call_command(
                    "migrate_gupchup_branding",
                    slug=gupchup.slug,
                    source_dir=str(source_dir),
                    delete_local=True,
                )

            gupchup.refresh_from_db()
            self.assertIn("logo_migrated", gupchup.logo_url)
            self.assertIn("banner_desktop_migrated", gupchup.banner_desktop_url)
            self.assertIn("banner_mobile_migrated", gupchup.banner_mobile_url)
            self.assertFalse(source_dir.exists())


class MenuAnalyticsTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="analytics_staff",
            email="analytics@example.com",
            password="strong-password-123",
        )
        self.superuser = User.objects.create_superuser(
            username="founder_admin",
            email="founder@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(name="Spice Garden")
        self.restaurant.staff.add(self.staff)
        self.other_restaurant = Restaurant.objects.create(name="Quiet Bistro")

        self.visit_url = reverse("public-menu-visit", args=[self.restaurant.slug])
        self.browser_ua = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"
        )

    def test_visit_endpoint_tracks_unique_visitors_qr_vs_home_and_ignores_bots(self):
        # 1. First QR scan from customer 1
        res1 = self.client.post(
            self.visit_url,
            {"source": "qr", "client_token": "tab-1"},
            format="json",
            HTTP_USER_AGENT=self.browser_ua,
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(res1.status_code, status.HTTP_204_NO_CONTENT)

        # 2. Repeat visit from same customer/token increments total & qr_scans, not unique_visitors
        res2 = self.client.post(
            self.visit_url,
            {"source": "qr", "client_token": "tab-1"},
            format="json",
            HTTP_USER_AGENT=self.browser_ua,
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(res2.status_code, status.HTTP_204_NO_CONTENT)

        # 3. NFC tap from customer 3 increments total & nfc_taps
        nfc_res = self.client.post(
            self.visit_url,
            {"source": "nfc", "client_token": "tab-nfc-1"},
            format="json",
            HTTP_USER_AGENT=self.browser_ua,
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(nfc_res.status_code, status.HTTP_204_NO_CONTENT)

        # 4. Second customer on same restaurant Wi-Fi IP with distinct client_token checking from home
        res3 = self.client.post(
            self.visit_url,
            {"source": "direct", "client_token": "tab-2"},
            format="json",
            HTTP_USER_AGENT=self.browser_ua,
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(res3.status_code, status.HTTP_204_NO_CONTENT)

        # 5. Bots and empty User-Agents are ignored cleanly without inflating counts
        for bot_ua in ("", "WhatsApp/2.24.1 N", "Mozilla/5.0 (compatible; Googlebot/2.1)"):
            bot_res = self.client.post(
                self.visit_url,
                {"source": "direct", "client_token": "bot-tok"},
                format="json",
                HTTP_USER_AGENT=bot_ua,
            )
            self.assertEqual(bot_res.status_code, status.HTTP_204_NO_CONTENT)

        stats = RestaurantDailyStats.objects.get(
            restaurant=self.restaurant,
            date=timezone.localdate(),
        )
        self.assertEqual(stats.total_visits, 4)
        self.assertEqual(stats.unique_visitors, 3)
        self.assertEqual(stats.qr_scans, 2)
        self.assertEqual(stats.nfc_taps, 1)
        self.assertEqual(stats.home_visits, 1)

        # Inactive restaurant returns 404
        self.restaurant.is_active = False
        self.restaurant.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(
            self.client.post(
                self.visit_url,
                {"source": "direct"},
                format="json",
                HTTP_USER_AGENT=self.browser_ua,
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_staff_activity_timestamp_updates_for_assigned_restaurants_only(self):
        self.assertIsNone(self.restaurant.last_staff_active_at)
        self.assertIsNone(self.other_restaurant.last_staff_active_at)

        self.client.force_authenticate(user=self.staff)
        res = self.client.get(reverse("staff-restaurant-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.restaurant.refresh_from_db()
        self.other_restaurant.refresh_from_db()
        self.assertIsNotNone(self.restaurant.last_staff_active_at)
        self.assertIsNone(self.other_restaurant.last_staff_active_at)

    def test_cleanup_command_and_django_admin_metrics_dashboard(self):
        today = timezone.localdate()
        old_date = today - timedelta(days=5)

        DailyVisitorFingerprint.objects.create(
            restaurant=self.restaurant,
            date=old_date,
            visitor_hash="oldhash123",
        )
        DailyVisitorFingerprint.objects.create(
            restaurant=self.restaurant,
            date=today,
            visitor_hash="todayhash123",
        )
        RestaurantDailyStats.objects.create(
            restaurant=self.restaurant,
            date=today,
            total_visits=17,
            unique_visitors=13,
            qr_scans=8,
            nfc_taps=5,
            home_visits=4,
        )

        # Admin dashboard renders summary metrics and prunes >2-day fingerprints
        self.client.force_login(self.superuser)
        stats_admin_res = self.client.get(reverse("admin:menu_restaurantdailystats_changelist"))
        self.assertEqual(stats_admin_res.status_code, status.HTTP_200_OK)
        self.assertContains(stats_admin_res, "13 unique visitors")
        self.assertContains(stats_admin_res, "8 QR")
        self.assertContains(stats_admin_res, "5 NFC")
        self.assertContains(stats_admin_res, "4 home")
        self.assertFalse(DailyVisitorFingerprint.objects.filter(visitor_hash="oldhash123").exists())
        self.assertTrue(DailyVisitorFingerprint.objects.filter(visitor_hash="todayhash123").exists())

        restaurant_admin_res = self.client.get(reverse("admin:menu_restaurant_changelist"))
        self.assertEqual(restaurant_admin_res.status_code, status.HTTP_200_OK)
        self.assertContains(restaurant_admin_res, "Spice Garden")

        # Management command also cleans older fingerprints cleanly
        DailyVisitorFingerprint.objects.create(
            restaurant=self.restaurant,
            date=old_date,
            visitor_hash="stalehash456",
        )
        call_command("cleanup_visitor_fingerprints", days=2)
        self.assertFalse(
            DailyVisitorFingerprint.objects.filter(visitor_hash="stalehash456").exists()
        )


class SubscriptionPlanAndTrialTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="plan_owner",
            email="plan@example.com",
            password="StrongPassword!1",
        )
        self.restaurant = Restaurant.objects.create(name="Trial Bistro")
        self.restaurant.staff.add(self.staff)
        self.detail_url = reverse("staff-restaurant-detail", args=[self.restaurant.id])
        self.public_url = reverse("public-menu-detail", args=[self.restaurant.slug])
        self.signature_url = reverse(
            "staff-restaurant-branding-upload-signature", args=[self.restaurant.id]
        )
        self.commit_branding_url = reverse(
            "staff-restaurant-update-branding", args=[self.restaurant.id]
        )

    def test_free_plan_enforces_3_category_and_15_dish_limits_and_blocks_branding(self):
        self.client.force_authenticate(user=self.staff)

        detail_res = self.client.get(self.detail_url)
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["subscription_tier"], "free")
        self.assertFalse(detail_res.data["is_paid"])
        self.assertFalse(detail_res.data["has_active_subscription"])
        self.assertFalse(detail_res.data["can_customize_branding"])
        self.assertTrue(detail_res.data["show_branding"])
        self.assertEqual(detail_res.data["max_categories"], 3)
        self.assertEqual(detail_res.data["max_dishes"], 15)

        public_res = self.client.get(self.public_url)
        self.assertTrue(public_res.data["show_branding"])
        self.assertFalse(public_res.data["is_paid"])

        # Free plan allows 3 categories, rejects 4th
        categories = []
        for idx in range(3):
            res = self.client.post(
                reverse("staff-category-list"),
                {"restaurant": self.restaurant.id, "name": f"Section {idx + 1}"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)
            categories.append(res.data["id"])

        fourth_cat = self.client.post(
            reverse("staff-category-list"),
            {"restaurant": self.restaurant.id, "name": "Section 4"},
            format="json",
        )
        self.assertEqual(fourth_cat.status_code, status.HTTP_400_BAD_REQUEST)

        # Free plan allows 15 dishes, rejects 16th
        for idx in range(15):
            res = self.client.post(
                reverse("staff-item-list"),
                {
                    "category": categories[0],
                    "name": f"Dish {idx + 1}",
                    "price": "100.00",
                },
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        sixteenth_dish = self.client.post(
            reverse("staff-item-list"),
            {"category": categories[0], "name": "Dish 16", "price": "100.00"},
            format="json",
        )
        self.assertEqual(sixteenth_dish.status_code, status.HTTP_400_BAD_REQUEST)

        # Free plan blocks branding uploads
        sig_res = self.client.post(self.signature_url, {"slot": "logo"}, format="json")
        self.assertEqual(sig_res.status_code, status.HTTP_403_FORBIDDEN)
        commit_res = self.client.patch(
            self.commit_branding_url,
            {"slot": "logo", "public_id": f"smart-menu/restaurants/{self.restaurant.id}/logo_x"},
            format="json",
        )
        self.assertEqual(commit_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_30_day_pro_trial_unlocks_limits_and_branding_while_keeping_attribution_tag(self):
        self.restaurant.activate_pro_trial()
        self.restaurant.save()

        self.client.force_authenticate(user=self.staff)
        detail_res = self.client.get(self.detail_url)
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["subscription_tier"], "trial")
        self.assertTrue(detail_res.data["is_on_trial"])
        self.assertTrue(detail_res.data["has_active_subscription"])
        self.assertFalse(detail_res.data["is_paid"])
        self.assertTrue(detail_res.data["can_customize_branding"])
        self.assertTrue(detail_res.data["show_branding"])
        self.assertIsNone(detail_res.data["max_categories"])
        self.assertIsNone(detail_res.data["max_dishes"])

        public_res = self.client.get(self.public_url)
        self.assertEqual(public_res.data["subscription_tier"], "trial")
        self.assertFalse(public_res.data["is_paid"])
        self.assertTrue(public_res.data["show_branding"])

        # Trial unlocks creating 4+ categories and 16+ dishes
        cat_ids = []
        for idx in range(4):
            res = self.client.post(
                reverse("staff-category-list"),
                {"restaurant": self.restaurant.id, "name": f"Pro Cat {idx + 1}"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)
            cat_ids.append(res.data["id"])

        for idx in range(16):
            res = self.client.post(
                reverse("staff-item-list"),
                {"category": cat_ids[0], "name": f"Pro Dish {idx + 1}", "price": "150.00"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        # Once trial expires, effective tier reverts to free and blocks 17th dish / branding upload
        self.restaurant.trial_ends_at = timezone.now() - timedelta(minutes=1)
        self.restaurant.save(update_fields=["trial_ends_at", "updated_at"])

        expired_detail = self.client.get(self.detail_url)
        self.assertEqual(expired_detail.data["subscription_tier"], "free")
        self.assertFalse(expired_detail.data["has_active_subscription"])
        self.assertFalse(expired_detail.data["can_customize_branding"])
        self.assertTrue(expired_detail.data["show_branding"])
        self.assertEqual(expired_detail.data["max_categories"], 3)
        self.assertEqual(expired_detail.data["max_dishes"], 15)

        blocked_dish = self.client.post(
            reverse("staff-item-list"),
            {"category": cat_ids[0], "name": "Expired Trial Dish", "price": "150.00"},
            format="json",
        )
        self.assertEqual(blocked_dish.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.post(self.signature_url, {"slot": "logo"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_paid_pro_removes_attribution_tag_unless_overridden(self):
        self.restaurant.subscription_tier = Restaurant.SubscriptionTier.YEARLY
        self.restaurant.subscription_expires_at = timezone.now() + timedelta(days=365)
        self.restaurant.save()

        self.client.force_authenticate(user=self.staff)
        detail_res = self.client.get(self.detail_url)
        self.assertEqual(detail_res.data["subscription_tier"], "yearly")
        self.assertTrue(detail_res.data["is_paid"])
        self.assertTrue(detail_res.data["has_active_subscription"])
        self.assertFalse(detail_res.data["show_branding"])

        public_res = self.client.get(self.public_url)
        self.assertFalse(public_res.data["show_branding"])
        self.assertTrue(public_res.data["is_paid"])

        # Manual override can force attribution back on
        self.restaurant.branding_override = True
        self.restaurant.save(update_fields=["branding_override", "updated_at"])
        self.assertTrue(self.client.get(self.public_url).data["show_branding"])

    def test_downgrading_to_free_caps_public_menu_to_3_categories_15_dishes_and_hides_custom_branding(self):
        # Start on Pro with 4 active categories, 20 active dishes, and custom branding
        self.restaurant.subscription_tier = Restaurant.SubscriptionTier.MONTHLY
        self.restaurant.logo_url = "https://res.cloudinary.com/demo/image/upload/logo.png"
        self.restaurant.banner_desktop_url = "https://res.cloudinary.com/demo/image/upload/banner.jpg"
        self.restaurant.banner_alt = "Warm dining room"
        self.restaurant.save()

        categories = [
            Category.objects.create(
                restaurant=self.restaurant,
                name=f"Category {idx + 1}",
                display_order=idx + 1,
            )
            for idx in range(4)
        ]
        for cat_idx, category in enumerate(categories):
            for dish_idx in range(5):
                MenuItem.objects.create(
                    restaurant=self.restaurant,
                    category=category,
                    name=f"Cat{cat_idx + 1} Dish {dish_idx + 1}",
                    price=Decimal("120.00"),
                    display_order=dish_idx + 1,
                    is_available_today=True,
                )

        # On Pro, all 4 categories, 20 dishes, and custom logo/banner appear
        pro_public = self.client.get(self.public_url)
        self.assertEqual(len(pro_public.data["all_dishes"]), 4)
        self.assertEqual(sum(len(c["items"]) for c in pro_public.data["all_dishes"]), 20)
        self.assertEqual(pro_public.data["logo_url"], self.restaurant.logo_url)

        # Downgrade restaurant to Free Plan
        self.restaurant.subscription_tier = Restaurant.SubscriptionTier.FREE
        self.restaurant.save(update_fields=["subscription_tier", "updated_at"])

        free_public = self.client.get(self.public_url)
        self.assertEqual(free_public.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [c["name"] for c in free_public.data["all_dishes"]],
            ["Category 1", "Category 2", "Category 3"],
        )
        self.assertEqual(
            [c["name"] for c in free_public.data["available_today"]],
            ["Category 1", "Category 2", "Category 3"],
        )
        self.assertEqual(sum(len(c["items"]) for c in free_public.data["all_dishes"]), 15)
        self.assertEqual(free_public.data["logo_url"], "")
        self.assertEqual(free_public.data["banner_desktop_url"], "")
        self.assertEqual(free_public.data["banner_alt"], "")

        # Searching specifically for a 4th-category dish must not expose it on Free Plan
        hidden_search = self.client.get(self.public_url, {"search": "Cat4 Dish 1"})
        self.assertEqual(hidden_search.data["all_dishes"], [])

        # If category 1-3 have 6 items each (18 total), Free Plan also caps at 15 dishes total
        MenuItem.objects.create(
            restaurant=self.restaurant,
            category=categories[0],
            name="Extra Cat1 Dish",
            price=Decimal("130.00"),
            display_order=99,
            is_available_today=True,
        )
        capped_public = self.client.get(self.public_url)
        self.assertEqual(len(capped_public.data["all_dishes"]), 3)
        self.assertEqual(sum(len(c["items"]) for c in capped_public.data["all_dishes"]), 15)

        # Staff cannot mark a hidden 4th-category dish available once downgraded
        self.client.force_authenticate(user=self.staff)
        staff_detail = self.client.get(self.detail_url)
        self.assertTrue(staff_detail.data["plan_ended"])
        self.assertEqual(staff_detail.data["plan_status"], "subscription_ended")

        hidden_cat4_item = MenuItem.objects.filter(category=categories[3]).first()
        hidden_toggle_res = self.client.patch(
            reverse("staff-item-availability", args=[hidden_cat4_item.id]),
            {"is_available_today": True},
            format="json",
        )
        self.assertEqual(hidden_toggle_res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("ended", hidden_toggle_res.data["detail"].lower())

        # Turning a hidden item OFF (unavailable) still succeeds cleanly
        hide_res = self.client.patch(
            reverse("staff-item-availability", args=[hidden_cat4_item.id]),
            {"is_available_today": False},
            format="json",
        )
        self.assertEqual(hide_res.status_code, status.HTTP_200_OK)

        # Bulk mark-available including a hidden item returns 403 with plan-ended message
        bulk_blocked = self.client.post(
            reverse("staff-item-bulk-availability"),
            {"item_ids": [hidden_cat4_item.id], "is_available_today": True},
            format="json",
        )
        self.assertEqual(bulk_blocked.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("subscribe to a pro plan", bulk_blocked.data["detail"].lower())

    def test_free_plan_allows_5_plus_5_plus_5_available_dishes_even_with_unavailable_dishes_stored(self):
        # Downgraded restaurant has 4 categories with 10 saved dishes each (40 total)
        categories = [
            Category.objects.create(
                restaurant=self.restaurant,
                name=name,
                display_order=idx + 1,
            )
            for idx, name in enumerate(("Tea", "Mocktails", "Momo", "Noodles"))
        ]
        items_by_cat = {}
        for cat in categories:
            items_by_cat[cat.name] = [
                MenuItem.objects.create(
                    restaurant=self.restaurant,
                    category=cat,
                    name=f"{cat.name} {idx + 1}",
                    price=Decimal("100.00"),
                    display_order=idx + 1,
                    is_available_today=(cat.name in ("Tea", "Mocktails") and idx < 5),
                )
                for idx in range(10)
            ]

        # Currently 5 Available in Tea + 5 in Mocktails = 10 Available across 2 categories
        # Turning 5 Momo dishes Available (5 + 5 + 5 = 15 across 3 categories) MUST succeed
        self.client.force_authenticate(user=self.staff)
        momo_five_ids = [item.id for item in items_by_cat["Momo"][:5]]
        momo_bulk = self.client.post(
            reverse("staff-item-bulk-availability"),
            {"item_ids": momo_five_ids, "is_available_today": True},
            format="json",
        )
        self.assertEqual(momo_bulk.status_code, status.HTTP_200_OK)
        self.assertEqual(momo_bulk.data["updated_count"], 5)

        # Public menu shows Tea (5), Mocktails (5), and Momo (5) = 15 Available dishes
        public_res = self.client.get(self.public_url)
        self.assertEqual(public_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [c["name"] for c in public_res.data["available_today"]],
            ["Tea", "Mocktails", "Momo"],
        )
        self.assertEqual(
            [len(c["items"]) for c in public_res.data["available_today"]],
            [5, 5, 5],
        )

        # Enabling a 6th Momo dish (16 > 15) returns 403
        sixth_momo = self.client.patch(
            reverse("staff-item-availability", args=[items_by_cat["Momo"][5].id]),
            {"is_available_today": True},
            format="json",
        )
        self.assertEqual(sixth_momo.status_code, status.HTTP_403_FORBIDDEN)

        # Even if only 14 dishes are available (turn 1 Momo off), enabling a 4th category fails
        self.client.patch(
            reverse("staff-item-availability", args=[items_by_cat["Momo"][4].id]),
            {"is_available_today": False},
            format="json",
        )
        fourth_cat = self.client.patch(
            reverse("staff-item-availability", args=[items_by_cat["Noodles"][0].id]),
            {"is_available_today": True},
            format="json",
        )
        self.assertEqual(fourth_cat.status_code, status.HTTP_403_FORBIDDEN)


class PublicMenuCacheTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.staff = User.objects.create_user(
            username="cache_staff",
            email="cache_staff@example.com",
            password="StrongPassword!1",
        )
        self.restaurant = Restaurant.objects.create(
            name="Rush Bistro",
            currency="INR",
            subscription_tier=Restaurant.SubscriptionTier.MONTHLY,
        )
        self.restaurant.staff.add(self.staff)
        self.starters = Category.objects.create(
            restaurant=self.restaurant,
            name="Starters",
            display_order=1,
        )
        self.paneer = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Paneer Tikka",
            description="Chargrilled cottage cheese",
            price=Decimal("240.00"),
            dietary_type=MenuItem.DietaryType.VEG,
            is_special=True,
            is_available_today=True,
        )
        self.wings = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.starters,
            name="Spicy Wings",
            description="Crispy chicken wings",
            price=Decimal("280.00"),
            dietary_type=MenuItem.DietaryType.NON_VEG,
            is_special=False,
            is_available_today=True,
        )
        self.url = reverse("public-menu-detail", args=[self.restaurant.slug])

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def test_warm_cache_serves_unfiltered_and_filtered_scans_with_zero_db_queries(self):
        # Cold request populates cache in 3 queries
        with self.assertNumQueries(3):
            cold = self.client.get(self.url)
        self.assertEqual(cold.status_code, status.HTTP_200_OK)

        # Warm QR scans (unfiltered and filtered) hit cache with 0 DB queries
        with self.assertNumQueries(0):
            warm = self.client.get(self.url)
            warm_veg = self.client.get(self.url, {"dietary_type": "VEG"})
            warm_special = self.client.get(self.url, {"is_special": "true"})
            warm_search = self.client.get(self.url, {"search": "wings"})

        self.assertEqual(warm.status_code, status.HTTP_200_OK)
        self.assertEqual(len(warm.data["all_dishes"][0]["items"]), 2)
        self.assertEqual([i["name"] for i in warm_veg.data["all_dishes"][0]["items"]], ["Paneer Tikka"])
        self.assertEqual(
            [i["name"] for i in warm_special.data["all_dishes"][0]["items"]],
            ["Paneer Tikka"],
        )
        self.assertEqual(
            [i["name"] for i in warm_search.data["all_dishes"][0]["items"]],
            ["Spicy Wings"],
        )

    def test_negative_cache_for_missing_slug_and_invalidation_when_created(self):
        missing_url = reverse("public-menu-detail", args=["late-opening-cafe"])
        with self.assertNumQueries(1):
            first = self.client.get(missing_url)
        self.assertEqual(first.status_code, status.HTTP_404_NOT_FOUND)

        with self.assertNumQueries(0):
            second = self.client.get(missing_url)
        self.assertEqual(second.status_code, status.HTTP_404_NOT_FOUND)

        # Creating a restaurant with that slug invalidates the negative cache
        Restaurant.objects.create(name="Late Opening Cafe")
        created_res = self.client.get(missing_url)
        self.assertEqual(created_res.status_code, status.HTTP_200_OK)
        self.assertEqual(created_res.data["name"], "Late Opening Cafe")

    def test_bulk_availability_category_and_slug_rename_invalidate_cache(self):
        # Warm the cache
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_200_OK)

        # Bulk availability uses queryset.update() and must invalidate cache explicitly
        self.client.force_authenticate(user=self.staff)
        bulk_res = self.client.post(
            reverse("staff-item-bulk-availability"),
            {"item_ids": [self.paneer.id, self.wings.id], "is_available_today": False},
            format="json",
        )
        self.assertEqual(bulk_res.status_code, status.HTTP_200_OK)
        self.client.force_authenticate(user=None)

        after_bulk = self.client.get(self.url)
        self.assertEqual(after_bulk.data["available_today"], [])

        # Category rename invalidates cache via signal
        self.starters.name = "Appetizers"
        self.starters.save(update_fields=["name", "updated_at"])
        after_cat = self.client.get(self.url)
        self.assertEqual(after_cat.data["all_dishes"][0]["name"], "Appetizers")

        # Restaurant slug rename invalidates both old and new slugs
        old_url = self.url
        self.restaurant.slug = "rush-bistro-new"
        self.restaurant.save(update_fields=["slug", "updated_at"])
        self.assertEqual(self.client.get(old_url).status_code, status.HTTP_404_NOT_FOUND)
        new_res = self.client.get(reverse("public-menu-detail", args=["rush-bistro-new"]))
        self.assertEqual(new_res.status_code, status.HTTP_200_OK)

    def test_fail_open_when_cache_backend_is_unavailable(self):
        with (
            patch("menu.services.menu_cache.cache.get", side_effect=ConnectionError("Redis down")),
            patch("menu.services.menu_cache.cache.set", side_effect=ConnectionError("Redis down")),
            patch("menu.services.menu_cache.cache.add", side_effect=ConnectionError("Redis down")),
        ):
            res = self.client.get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["name"], "Rush Bistro")

    def test_singleflight_lock_waits_for_leader_instead_of_hitting_db_again(self):
        from menu.services.menu_cache import get_or_load_public_menu, menu_data_cache_key

        loader_calls = 0

        def fake_loader():
            nonlocal loader_calls
            loader_calls += 1
            return {"found": True, "etag_base": "x", "payload": {"name": "Rush Bistro"}}, 300

        # Simulate another worker holding the lock and populating the cache during poll sleep
        def populate_during_sleep(_seconds):
            cache.set(
                menu_data_cache_key(self.restaurant.slug),
                {"found": True, "etag_base": "leader", "payload": {"name": "From Leader"}},
                timeout=300,
            )

        with (
            patch("menu.services.menu_cache.cache.add", return_value=False),
            patch("menu.services.menu_cache.time.sleep", side_effect=populate_during_sleep),
        ):
            result = get_or_load_public_menu(self.restaurant.slug, fake_loader)

        self.assertEqual(loader_calls, 0)
        self.assertEqual(result["payload"]["name"], "From Leader")

    def test_concurrent_invalidation_marker_prevents_stale_cache_write(self):
        from menu.services.menu_cache import (
            get_or_load_public_menu,
            invalidate_public_menu_cache,
            menu_data_cache_key,
        )

        def stale_loader():
            # Simulate a staff mutation committing while this DB read was in flight
            invalidate_public_menu_cache(self.restaurant.slug)
            return {"found": True, "etag_base": "stale", "payload": {"name": "Stale"}}, 300

        result = get_or_load_public_menu(self.restaurant.slug, stale_loader)
        self.assertEqual(result["payload"]["name"], "Stale")
        # Stale snapshot must NOT have been persisted into the cache
        self.assertIsNone(cache.get(menu_data_cache_key(self.restaurant.slug)))

    def test_snapshot_ttl_clamps_to_upcoming_trial_expiry(self):
        from menu.services.menu_cache import calculate_snapshot_ttl

        self.restaurant.subscription_tier = Restaurant.SubscriptionTier.TRIAL
        self.restaurant.trial_ends_at = timezone.now() + timedelta(seconds=12)
        ttl = calculate_snapshot_ttl(self.restaurant)
        self.assertGreaterEqual(ttl, 1)
        self.assertLessEqual(ttl, 12)


class TableOrderingAndBillingTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.staff_a = User.objects.create_user(
            username="chef_a",
            email="chefa@example.com",
            password="strong-password-123",
        )
        self.staff_b = User.objects.create_user(
            username="chef_b",
            email="chefb@example.com",
            password="strong-password-123",
        )
        self.restaurant_a = Restaurant.objects.create(
            name="Noodle House",
            slug="noodle-house",
            currency="INR",
            subscription_tier=Restaurant.SubscriptionTier.MONTHLY,
        )
        self.restaurant_a.staff.add(self.staff_a)

        self.restaurant_b = Restaurant.objects.create(
            name="Other Bistro",
            slug="other-bistro",
            currency="USD",
        )
        self.restaurant_b.staff.add(self.staff_b)

        self.cat_a = Category.objects.create(
            restaurant=self.restaurant_a,
            name="Noodles",
            display_order=1,
        )
        self.chow_mein = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.cat_a,
            name="Veg Chow Mein",
            price=Decimal("160.00"),
            is_available_today=True,
            is_active=True,
        )
        self.momos = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.cat_a,
            name="Steamed Momos",
            price=Decimal("120.00"),
            is_available_today=True,
            is_active=True,
        )
        self.sold_out = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.cat_a,
            name="Sold Out Soup",
            price=Decimal("90.00"),
            is_available_today=False,
            is_active=True,
        )

        self.cat_b = Category.objects.create(
            restaurant=self.restaurant_b,
            name="Sides",
            display_order=1,
        )
        self.other_item = MenuItem.objects.create(
            restaurant=self.restaurant_b,
            category=self.cat_b,
            name="Garlic Bread",
            price=Decimal("5.00"),
            is_available_today=True,
            is_active=True,
        )

    def _orders_url(self, slug="noodle-house", table="5"):
        return reverse("public-table-orders", kwargs={"slug": slug, "table_number": table})

    def test_customer_can_place_table_order_and_prices_are_computed_server_side(self):
        response = self.client.post(
            self._orders_url(),
            {
                "items": [
                    {"menu_item_id": self.chow_mein.id, "quantity": 2, "unit_price": "0.01"},
                    {"menu_item_id": self.momos.id, "quantity": 1},
                ],
                "customer_note": "Less spicy please",
                "client_token": "guest-session-token-1234",
                "idempotency_key": "idem-order-1",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["order_number"], 1)
        self.assertEqual(data["table_number"], "5")
        self.assertEqual(data["status"], TableOrder.Status.PENDING)
        self.assertEqual(data["total_amount"], "440.00")
        self.assertEqual(data["customer_note"], "Less spicy please")
        self.assertEqual(len(data["items"]), 2)

        # Idempotent retry returns the same order instead of creating a duplicate
        retry = self.client.post(
            self._orders_url(),
            {
                "items": [{"menu_item_id": self.chow_mein.id, "quantity": 2}],
                "client_token": "guest-session-token-1234",
                "idempotency_key": "idem-order-1",
            },
            format="json",
        )
        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        self.assertEqual(retry.json()["id"], data["id"])
        self.assertEqual(TableOrder.objects.count(), 1)

    def test_rejects_unavailable_cross_restaurant_free_hidden_and_closed_orders(self):
        # Unavailable dish
        resp = self.client.post(
            self._orders_url(),
            {"items": [{"menu_item_id": self.sold_out.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Cross-restaurant dish
        resp = self.client.post(
            self._orders_url(),
            {"items": [{"menu_item_id": self.other_item.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid table number
        resp = self.client.post(
            self._orders_url(table="table 5!"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Free-plan hidden category/dish cannot be ordered
        self.restaurant_a.subscription_tier = Restaurant.SubscriptionTier.FREE
        self.restaurant_a.save(update_fields=["subscription_tier"])
        for idx in range(3):
            extra_cat = Category.objects.create(
                restaurant=self.restaurant_a,
                name=f"Extra Cat {idx}",
                display_order=idx + 2,
            )
            MenuItem.objects.create(
                restaurant=self.restaurant_a,
                category=extra_cat,
                name=f"Extra Dish {idx}",
                price=Decimal("50.00"),
                is_available_today=True,
                is_active=True,
            )
        hidden_item = MenuItem.objects.get(name="Extra Dish 2")
        resp = self.client.post(
            self._orders_url(),
            {"items": [{"menu_item_id": hidden_item.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Closed restaurant
        self.restaurant_a.is_open = False
        self.restaurant_a.save(update_fields=["is_open"])
        resp = self.client.post(
            self._orders_url(),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)

    def test_kitchen_accept_reject_billing_and_mark_paid_closes_session(self):
        token = "table-5-session-abc123"
        # Round 1
        r1 = self.client.post(
            self._orders_url(table="5"),
            {
                "items": [{"menu_item_id": self.chow_mein.id, "quantity": 2}],
                "client_token": token,
            },
            format="json",
        ).json()
        # Round 2
        r2 = self.client.post(
            self._orders_url(table="5"),
            {
                "items": [{"menu_item_id": self.momos.id, "quantity": 1}],
                "client_token": token,
            },
            format="json",
        ).json()
        # Unwanted/fake order
        r3 = self.client.post(
            self._orders_url(table="5"),
            {
                "items": [{"menu_item_id": self.chow_mein.id, "quantity": 5}],
                "client_token": "fake-remote-token-9999",
            },
            format="json",
        ).json()

        # Staff B cannot access Restaurant A's orders
        self.client.force_authenticate(user=self.staff_b)
        b_list = self.client.get("/api/staff/orders/").json()
        self.assertEqual(len(b_list), 0)
        b_transition = self.client.patch(
            f"/api/staff/orders/{r1['id']}/status/",
            {"status": "preparing"},
            format="json",
        )
        self.assertEqual(b_transition.status_code, status.HTTP_404_NOT_FOUND)

        # Staff A checks summary
        self.client.force_authenticate(user=self.staff_a)
        summary = self.client.get(
            f"/api/staff/orders/summary/?restaurant={self.restaurant_a.id}"
        ).json()
        self.assertEqual(summary["pending_count"], 3)
        self.assertEqual(summary["open_bills_count"], 0)

        # Reject fake order r3 -> never enters bill
        reject_resp = self.client.patch(
            f"/api/staff/orders/{r3['id']}/status/",
            {"status": "rejected"},
            format="json",
        )
        self.assertEqual(reject_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(reject_resp.json()["status"], "rejected")
        self.assertIsNone(reject_resp.json()["bill"])

        # Accept r1 & r2 -> aggregate into one simple-sum TableBill (320 + 120 = 440)
        self.client.patch(
            f"/api/staff/orders/{r1['id']}/status/",
            {"status": "preparing"},
            format="json",
        )
        self.client.patch(
            f"/api/staff/orders/{r2['id']}/status/",
            {"status": "preparing"},
            format="json",
        )

        bills = self.client.get(
            f"/api/staff/bills/?restaurant={self.restaurant_a.id}&status=open"
        ).json()
        self.assertEqual(len(bills), 1)
        bill_id = bills[0]["id"]
        self.assertEqual(bills[0]["table_number"], "5")
        self.assertEqual(bills[0]["total_amount"], "440.00")
        self.assertEqual(len(bills[0]["orders"]), 2)

        # Advance r1 -> ready -> served
        self.client.patch(
            f"/api/staff/orders/{r1['id']}/status/",
            {"status": "ready"},
            format="json",
        )
        served = self.client.patch(
            f"/api/staff/orders/{r1['id']}/status/",
            {"status": "served"},
            format="json",
        )
        self.assertEqual(served.json()["status"], "served")

        # Customer tracks own orders & bill total (r3 is not shown to this client_token)
        self.client.force_authenticate(user=None)
        guest_track = self.client.get(
            f"{self._orders_url(table='5')}?client_token={token}"
        ).json()
        self.assertIsNone(guest_track["last_paid_bill"])
        self.assertEqual(guest_track["active_bill"]["total_amount"], "440.00")
        self.assertEqual(len(guest_track["orders"]), 2)

        # Staff marks bill as paid -> settles lunch bill & auto-serves active accepted orders
        self.client.force_authenticate(user=self.staff_a)
        paid_resp = self.client.post(f"/api/staff/bills/{bill_id}/mark-paid/")
        self.assertEqual(paid_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(paid_resp.json()["status"], "paid")
        self.assertEqual(TableOrder.objects.get(pk=r2["id"]).status, TableOrder.Status.SERVED)

        # Customer sees paid bill notice and empty active orders (lunch doesn't mix with dinner)
        self.client.force_authenticate(user=None)
        after_pay_track = self.client.get(
            f"{self._orders_url(table='5')}?client_token={token}"
        ).json()
        self.assertIsNone(after_pay_track["active_bill"])
        self.assertEqual(after_pay_track["last_paid_bill"]["total_amount"], "440.00")
        self.assertEqual(after_pay_track["orders"], [])

        # Returning customer at dinner using the same phone CAN order onto a fresh dinner bill
        dinner_order = self.client.post(
            self._orders_url(table="5"),
            {
                "items": [{"menu_item_id": self.momos.id, "quantity": 2}],
                "client_token": token,
            },
            format="json",
        )
        self.assertEqual(dinner_order.status_code, status.HTTP_201_CREATED)
        self.assertEqual(dinner_order.json()["order_number"], 4)

    def test_anti_disturbance_pending_cap_and_six_hour_rejection_cooldown(self):
        spam_token = "spam-device-token-1111"

        # Max 2 simultaneous pending orders per device token
        o1 = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": spam_token},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        o2 = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.momos.id, "quantity": 1}], "client_token": spam_token},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(o1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(o2.status_code, status.HTTP_201_CREATED)

        o3_blocked = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": spam_token},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(o3_blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(o3_blocked.json()["code"], "pending_limit")

        # Kitchen rejects both orders -> triggers 6-hour cooldown on that device token
        self.client.force_authenticate(user=self.staff_a)
        self.client.patch(
            f"/api/staff/orders/{o1.json()['id']}/status/",
            {"status": "rejected"},
            format="json",
        )
        self.client.patch(
            f"/api/staff/orders/{o2.json()['id']}/status/",
            {"status": "rejected"},
            format="json",
        )

        self.client.force_authenticate(user=None)
        cooldown_blocked = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": spam_token},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(cooldown_blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(cooldown_blocked.json()["code"], "order_cooldown")

        # Switching to a 3rd incognito token from the same IP on the SAME table after a 3rd rejection
        # triggers the (IP + table) cooldown
        incognito_1 = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": "incognito-token-3333"},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(incognito_1.status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(user=self.staff_a)
        self.client.patch(
            f"/api/staff/orders/{incognito_1.json()['id']}/status/",
            {"status": "rejected"},
            format="json",
        )

        self.client.force_authenticate(user=None)
        table_ip_cooldown_blocked = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": "incognito-token-4444"},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(table_ip_cooldown_blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(table_ip_cooldown_blocked.json()["code"], "order_cooldown")

        # Other tables on the exact same restaurant Wi-Fi IP are NOT blocked, and X-Forwarded-For spoofing does not bypass it
        other_table_wifi_guest = self.client.post(
            self._orders_url(table="7"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": "innocent-wifi-guest-7"},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(other_table_wifi_guest.status_code, status.HTTP_201_CREATED)

        spoofed_header_attempt = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": "incognito-token-5555"},
            format="json",
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        self.assertEqual(spoofed_header_attempt.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        # After 6 hours pass, device can order again
        TableOrder.objects.filter(restaurant=self.restaurant_a, status=TableOrder.Status.REJECTED).update(
            completed_at=timezone.now() - timedelta(hours=6, minutes=1)
        )
        after_cooldown = self.client.post(
            self._orders_url(table="2"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": spam_token},
            format="json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(after_cooldown.status_code, status.HTTP_201_CREATED)

    def test_cancelling_last_accepted_order_removes_empty_bill_and_mark_paid_preserves_pending_orders(self):
        token = "table-8-guest-token"
        first_order = self.client.post(
            self._orders_url(table="8"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": token},
            format="json",
        ).json()

        self.client.force_authenticate(user=self.staff_a)
        self.client.patch(
            f"/api/staff/orders/{first_order['id']}/status/",
            {"status": "preparing"},
            format="json",
        )
        self.assertEqual(TableBill.objects.filter(restaurant=self.restaurant_a, table_number="8", status="open").count(), 1)

        # Cancelling the only accepted order deletes the empty ₹0.00 open bill
        cancel_resp = self.client.patch(
            f"/api/staff/orders/{first_order['id']}/status/",
            {"status": "rejected"},
            format="json",
        )
        self.assertEqual(cancel_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(cancel_resp.json()["bill"])
        self.assertEqual(TableBill.objects.filter(restaurant=self.restaurant_a, table_number="8", status="open").count(), 0)
        self.assertEqual(
            self.client.get(f"/api/staff/bills/?restaurant={self.restaurant_a.id}&status=open").json(),
            [],
        )

        # Place two orders: accept Order A onto a bill while Order B remains pending
        self.client.force_authenticate(user=None)
        order_a = self.client.post(
            self._orders_url(table="8"),
            {"items": [{"menu_item_id": self.momos.id, "quantity": 1}], "client_token": token},
            format="json",
        ).json()
        order_b = self.client.post(
            self._orders_url(table="8"),
            {"items": [{"menu_item_id": self.chow_mein.id, "quantity": 1}], "client_token": token},
            format="json",
        ).json()

        self.client.force_authenticate(user=self.staff_a)
        self.client.patch(
            f"/api/staff/orders/{order_a['id']}/status/",
            {"status": "preparing"},
            format="json",
        )
        open_bills = self.client.get(
            f"/api/staff/bills/?restaurant={self.restaurant_a.id}&status=open"
        ).json()
        self.assertEqual(len(open_bills), 1)

        self.client.post(f"/api/staff/bills/{open_bills[0]['id']}/mark-paid/")

        # Order A is closed, while Order B (still pending) remains visible to both guest and kitchen
        self.assertTrue(TableOrder.objects.get(pk=order_a["id"]).session_closed)
        self.assertFalse(TableOrder.objects.get(pk=order_b["id"]).session_closed)

        self.client.force_authenticate(user=None)
        guest_orders = self.client.get(
            f"{self._orders_url(table='8')}?client_token={token}"
        ).json()["orders"]
        self.assertEqual([o["id"] for o in guest_orders], [order_b["id"]])

    def test_staff_history_supports_pagination_and_recent_window(self):
        for idx in range(3):
            TableOrder.objects.create(
                restaurant=self.restaurant_a,
                order_number=idx + 1,
                table_number="4",
                status=TableOrder.Status.SERVED,
                currency="INR",
                total_amount=Decimal("100.00"),
                completed_at=timezone.now(),
            )
        old_order = TableOrder.objects.create(
            restaurant=self.restaurant_a,
            order_number=99,
            table_number="4",
            status=TableOrder.Status.SERVED,
            currency="INR",
            total_amount=Decimal("100.00"),
        )
        TableOrder.objects.filter(pk=old_order.pk).update(
            created_at=timezone.now() - timedelta(days=5)
        )

        self.client.force_authenticate(user=self.staff_a)
        recent_only = self.client.get(
            f"/api/staff/orders/?restaurant={self.restaurant_a.id}&status=served"
        ).json()
        self.assertEqual(len(recent_only), 3)

        paged = self.client.get(
            f"/api/staff/orders/?restaurant={self.restaurant_a.id}&status=served&page=1&page_size=2"
        ).json()
        self.assertEqual(paged["count"], 3)
        self.assertEqual(len(paged["results"]), 2)


class RealtimeSSETests(APITestCase):
    def setUp(self):
        cache.clear()
        self.staff_a = User.objects.create_user(
            username="sse_staff_a",
            email="sse_a@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(
            name="Stream Bistro",
            slug="stream-bistro",
            table_ordering_enabled=True,
        )
        self.restaurant.staff.add(self.staff_a)
        self.category = Category.objects.create(
            restaurant=self.restaurant,
            name="Mains",
            display_order=1,
        )
        self.dish = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name="Noodles",
            price=Decimal("180.00"),
            is_available_today=True,
        )

    def test_local_pubsub_and_sse_stream_formatting(self):
        from .services.realtime import (
            public_menu_channel,
            publish_table_order_event,
            subscribe_sse_events,
            table_order_channel,
        )

        async def _collect():
            stream = subscribe_sse_events(
                (
                    public_menu_channel("stream-bistro"),
                    table_order_channel("stream-bistro", "5"),
                ),
                heartbeat_seconds=1.0,
                max_events=1,
            )
            first = await anext(stream)

            async def _publish():
                publish_table_order_event(
                    restaurant_id=self.restaurant.id,
                    slug="stream-bistro",
                    table_number="5",
                    event_type="order_created",
                    order_id=42,
                    status="pending",
                    defer_commit=False,
                )

            await _publish()
            second = await anext(stream)
            await stream.aclose()
            return first.decode("utf-8"), second.decode("utf-8")

        connected_chunk, order_chunk = asyncio.run(_collect())
        self.assertIn("event: connected", connected_chunk)
        self.assertIn("event: order_created", order_chunk)
        self.assertIn('"order_id":42', order_chunk)
        self.assertIn('"table_number":"5"', order_chunk)

    def test_sync_wsgi_sse_stream_fallback_yields_incrementally(self):
        from .services.realtime import (
            public_menu_channel,
            publish_menu_updated,
            subscribe_sse_events_sync,
        )

        stream = subscribe_sse_events_sync(
            (public_menu_channel("stream-bistro"),),
            heartbeat_seconds=1.0,
            max_events=1,
        )
        connected_chunk = next(stream).decode("utf-8")
        publish_menu_updated(
            restaurant_id=self.restaurant.id,
            slug="stream-bistro",
            reason="sync_test",
            defer_commit=False,
        )
        event_chunk = next(stream).decode("utf-8")
        stream.close()

        self.assertIn("event: connected", connected_chunk)
        self.assertIn("event: menu_updated", event_chunk)
        self.assertIn("sync_test", event_chunk)

    def test_shared_async_redis_hub_reuses_single_connection_across_clients(self):
        from .services.realtime import public_menu_channel, subscribe_sse_events

        channel = public_menu_channel("stream-bistro")
        connection_count = 0

        class _FakePubSub:
            def __init__(self):
                self.subscribed = set()
                self.messages = asyncio.Queue()

            async def subscribe(self, *channels):
                self.subscribed.update(channels)

            async def unsubscribe(self, *channels):
                self.subscribed.difference_update(channels)

            async def get_message(self, ignore_subscribe_messages=True, timeout=0.15):
                try:
                    return await asyncio.wait_for(self.messages.get(), timeout=timeout)
                except TimeoutError:
                    return None

            async def aclose(self):
                return None

        fake_pubsub = _FakePubSub()

        class _FakeRedisClient:
            def pubsub(self, ignore_subscribe_messages=True):
                return fake_pubsub

            async def aclose(self):
                return None

        def _fake_from_url(*args, **kwargs):
            nonlocal connection_count
            connection_count += 1
            return _FakeRedisClient()

        async def _run():
            s1 = subscribe_sse_events((channel,), heartbeat_seconds=1.0, max_events=1)
            s2 = subscribe_sse_events((channel,), heartbeat_seconds=1.0, max_events=1)
            c1 = (await anext(s1)).decode("utf-8")
            c2 = (await anext(s2)).decode("utf-8")

            await fake_pubsub.messages.put(
                {
                    "type": "message",
                    "channel": channel,
                    "data": '{"event":"menu_updated","data":{"slug":"stream-bistro"}}',
                }
            )
            m1 = (await anext(s1)).decode("utf-8")
            m2 = (await anext(s2)).decode("utf-8")
            await s1.aclose()
            await s2.aclose()
            return c1, c2, m1, m2

        with (
            override_settings(REDIS_URL="redis://localhost:6379/0"),
            patch("menu.services.realtime.aioredis.from_url", side_effect=_fake_from_url),
        ):
            c1, c2, m1, m2 = asyncio.run(_run())

        self.assertEqual(connection_count, 1)
        self.assertIn("event: connected", c1)
        self.assertIn("event: connected", c2)
        self.assertIn("event: menu_updated", m1)
        self.assertIn("event: menu_updated", m2)

    @patch("menu.services.realtime.publish_event")
    def test_mutations_publish_realtime_events(self, mock_publish):
        from .services.realtime import (
            public_menu_channel,
            staff_restaurant_channel,
            table_order_channel,
        )

        staff_channel = staff_restaurant_channel(self.restaurant.id)
        table_channel = table_order_channel("stream-bistro", "5")
        public_channel = public_menu_channel("stream-bistro")

        # 1. Guest submits a table order -> staff + table channels receive order_created
        create_resp = self.client.post(
            "/api/menu/stream-bistro/table/5/orders/",
            {
                "items": [{"menu_item_id": self.dish.id, "quantity": 1}],
                "client_token": "guest-sse-token-1234",
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        order_id = create_resp.json()["id"]

        published_events = [(call.args[0], call.args[1]) for call in mock_publish.call_args_list]
        self.assertIn((staff_channel, "order_created"), published_events)
        self.assertIn((table_channel, "order_created"), published_events)

        mock_publish.reset_mock()

        # 2. Staff updates order status -> staff + table channels receive order_updated
        self.client.force_authenticate(user=self.staff_a)
        accept_resp = self.client.patch(
            f"/api/staff/orders/{order_id}/status/",
            {"status": "preparing"},
            format="json",
        )
        self.assertEqual(accept_resp.status_code, status.HTTP_200_OK)
        bill_id = accept_resp.json()["bill"]
        published_events = [(call.args[0], call.args[1]) for call in mock_publish.call_args_list]
        self.assertIn((staff_channel, "order_updated"), published_events)
        self.assertIn((table_channel, "order_updated"), published_events)

        mock_publish.reset_mock()

        # 3. Staff marks bill paid -> staff + table channels receive bill_paid
        paid_resp = self.client.post(f"/api/staff/bills/{bill_id}/mark-paid/")
        self.assertEqual(paid_resp.status_code, status.HTTP_200_OK)
        published_events = [(call.args[0], call.args[1]) for call in mock_publish.call_args_list]
        self.assertIn((staff_channel, "bill_paid"), published_events)
        self.assertIn((table_channel, "bill_paid"), published_events)

        mock_publish.reset_mock()

        # 4. Bulk availability toggle -> public menu + staff channels receive menu_updated
        bulk_resp = self.client.post(
            "/api/staff/items/bulk-availability/",
            {"item_ids": [self.dish.id], "is_available_today": False},
            format="json",
        )
        self.assertEqual(bulk_resp.status_code, status.HTTP_200_OK)
        published_events = [(call.args[0], call.args[1]) for call in mock_publish.call_args_list]
        self.assertIn((public_channel, "menu_updated"), published_events)
        self.assertIn((staff_channel, "menu_updated"), published_events)


class RealtimeEndpointAsyncTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.staff_a = User.objects.create_user(
            username="async_staff_a",
            email="async_a@example.com",
            password="strong-password-123",
        )
        self.staff_b = User.objects.create_user(
            username="async_staff_b",
            email="async_b@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(
            name="Async Kitchen",
            slug="async-kitchen",
            table_ordering_enabled=True,
        )
        self.restaurant.staff.add(self.staff_a)

    async def test_public_and_staff_sse_endpoints_auth_headers_and_stream(self):
        public_resp = await self.async_client.get("/api/menu/async-kitchen/events/")
        self.assertEqual(public_resp.status_code, 200)
        self.assertIn("text/event-stream", public_resp["Content-Type"])
        self.assertEqual(public_resp["X-Accel-Buffering"], "no")
        public_stream = public_resp.streaming_content.__aiter__()
        first_public = (await anext(public_stream)).decode("utf-8")
        self.assertIn("event: connected", first_public)
        await public_resp.streaming_content.aclose()

        bad_table_resp = await self.async_client.get("/api/menu/async-kitchen/table/bad!!/events/")
        self.assertEqual(bad_table_resp.status_code, 400)

        table_resp = await self.async_client.get("/api/menu/async-kitchen/table/5/events/")
        self.assertEqual(table_resp.status_code, 200)
        table_stream = table_resp.streaming_content.__aiter__()
        first_table = (await anext(table_stream)).decode("utf-8")
        self.assertIn("menu:table:async-kitchen:5", first_table)
        await table_resp.streaming_content.aclose()

        unauth_staff = await self.async_client.get("/api/staff/events/")
        self.assertEqual(unauth_staff.status_code, 401)

        token_b = str(AccessToken.for_user(self.staff_b))
        forbidden_staff = await self.async_client.get(
            f"/api/staff/events/?restaurant={self.restaurant.id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(forbidden_staff.status_code, 403)

        token_a = str(AccessToken.for_user(self.staff_a))
        ok_staff = await self.async_client.get(
            f"/api/staff/events/?restaurant={self.restaurant.id}",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(ok_staff.status_code, 200)
        self.assertIn("text/event-stream", ok_staff["Content-Type"])
        staff_stream = ok_staff.streaming_content.__aiter__()
        first_staff = (await anext(staff_stream)).decode("utf-8")
        self.assertIn(f"menu:staff:{self.restaurant.id}", first_staff)
        await ok_staff.streaming_content.aclose()
