from django.urls import path

from .views import PublicMenuDetailView, PublicMenuVisitView

urlpatterns = [
    path("<slug:slug>/", PublicMenuDetailView.as_view(), name="public-menu-detail"),
    path("<slug:slug>/visit/", PublicMenuVisitView.as_view(), name="public-menu-visit"),
]
