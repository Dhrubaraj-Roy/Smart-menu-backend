from django.urls import path

from .views import PublicMenuDetailView

urlpatterns = [
    path("<slug:slug>/", PublicMenuDetailView.as_view(), name="public-menu-detail"),
]
