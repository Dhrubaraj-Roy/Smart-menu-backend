from django.urls import path

from .views import health_check, site_config, version_info

urlpatterns = [
    path("health/", health_check, name="health-check"),
    path("version/", version_info, name="version-info"),
    path("site-config/", site_config, name="site-config"),
]
