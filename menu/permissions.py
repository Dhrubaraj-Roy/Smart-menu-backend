from rest_framework.permissions import BasePermission


class IsRestaurantStaff(BasePermission):
    """Allow access only to staff members assigned to the restaurant."""

    def has_object_permission(self, request, view, obj) -> bool:
        if not request.user or not request.user.is_authenticated:
            return False
        restaurant = obj if hasattr(obj, "staff") else obj.restaurant
        return restaurant.staff.filter(pk=request.user.id).exists()
