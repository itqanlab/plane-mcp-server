from django.urls import path

from .views import (
    PingEndpoint,
    WorkItemCountEndpoint,
    WorkItemQueryEndpoint,
    WorkItemRelationsEndpoint,
    WorkItemSearchEndpoint,
    WorkItemTreeEndpoint,
)

PROJECT = "workspaces/<str:slug>/projects/<uuid:project_id>/work-items"

urlpatterns = [
    path("ping/", PingEndpoint.as_view(), name="itqan-ping"),
    path("workspaces/<str:slug>/work-items/search/", WorkItemSearchEndpoint.as_view(), name="itqan-work-item-search"),
    path(f"{PROJECT}/query/", WorkItemQueryEndpoint.as_view(), name="itqan-work-item-query"),
    path(f"{PROJECT}/count/", WorkItemCountEndpoint.as_view(), name="itqan-work-item-count"),
    path(f"{PROJECT}/<str:ref>/tree/", WorkItemTreeEndpoint.as_view(), name="itqan-work-item-tree"),
    path(f"{PROJECT}/<str:ref>/relations/", WorkItemRelationsEndpoint.as_view(), name="itqan-work-item-relations"),
]
