from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .models import Category, MenuItem, Restaurant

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
