from django.urls import path

from .sse_views import PublicMenuEventsView, PublicTableEventsView
from .views import PublicMenuDetailView, PublicMenuVisitView, PublicTableOrderView

urlpatterns = [
    path("<slug:slug>/", PublicMenuDetailView.as_view(), name="public-menu-detail"),
    path("<slug:slug>/events/", PublicMenuEventsView.as_view(), name="public-menu-events"),
    path("<slug:slug>/visit/", PublicMenuVisitView.as_view(), name="public-menu-visit"),
    path(
        "<slug:slug>/table/<str:table_number>/orders/",
        PublicTableOrderView.as_view(),
        name="public-table-orders",
    ),
    path(
        "<slug:slug>/table/<str:table_number>/events/",
        PublicTableEventsView.as_view(),
        name="public-table-events",
    ),
]
