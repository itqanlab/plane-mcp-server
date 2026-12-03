"""Plane's own URLs, unchanged, with /api/v1/itqan/ in front."""

from django.urls import include, path
from plane.urls import handler404  # noqa: F401  (Django reads it from the root urlconf)
from plane.urls import urlpatterns as plane_urlpatterns

urlpatterns = [
    path("api/v1/itqan/", include("itqan_ext.urls")),
    *plane_urlpatterns,
]
