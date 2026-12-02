from rest_framework.routers import DefaultRouter

from .views import StaffCategoryViewSet, StaffMenuItemViewSet, StaffRestaurantViewSet

router = DefaultRouter()
router.register("restaurants", StaffRestaurantViewSet, basename="staff-restaurant")
router.register("categories", StaffCategoryViewSet, basename="staff-category")
router.register("items", StaffMenuItemViewSet, basename="staff-item")

urlpatterns = router.urls
