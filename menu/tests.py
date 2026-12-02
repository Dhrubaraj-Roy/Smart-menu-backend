from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase

from .models import Category, MenuItem, Restaurant

User = get_user_model()


class MenuSchemaTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="owner",
            email="owner@example.com",
            password="strong-password-123",
        )
        self.restaurant = Restaurant.objects.create(
            owner=self.owner,
            name="Spice Garden",
        )
        self.starters = Category.objects.create(
            restaurant=self.restaurant,
            name="Starters",
            display_order=1,
        )

    def test_restaurant_auto_generates_unique_slugs(self):
        self.assertEqual(self.restaurant.slug, "spice-garden")

        second = Restaurant.objects.create(
            owner=self.owner,
            name="Spice Garden",
        )
        self.assertEqual(second.slug, "spice-garden-2")

    def test_category_name_unique_per_restaurant_only(self):
        other_restaurant = Restaurant.objects.create(
            owner=self.owner,
            name="Cafe Blue",
        )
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
        other_restaurant = Restaurant.objects.create(
            owner=self.owner,
            name="Bistro Nine",
        )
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
