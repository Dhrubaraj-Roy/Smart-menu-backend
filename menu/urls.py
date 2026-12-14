from django.urls import path
from rest_framework.routers import DefaultRouter

from .sse_views import StaffEventsView
from .views import (
    StaffCategoryViewSet,
    StaffMenuItemViewSet,
    StaffOrderViewSet,
    StaffRestaurantViewSet,
    StaffTableBillViewSet,
)

router = DefaultRouter()
router.register("restaurants", StaffRestaurantViewSet, basename="staff-restaurant")
router.register("categories", StaffCategoryViewSet, basename="staff-category")
router.register("items", StaffMenuItemViewSet, basename="staff-item")
router.register("orders", StaffOrderViewSet, basename="staff-order")
router.register("bills", StaffTableBillViewSet, basename="staff-bill")

urlpatterns = [
    path("events/", StaffEventsView.as_view(), name="staff-events"),
    *router.urls,
]
