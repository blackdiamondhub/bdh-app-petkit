from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="petkit_index"),
    path("state/", views.state, name="petkit_state"),
    path("feed/", views.feed, name="petkit_feed"),
    path("feed/status/", views.feed_status, name="petkit_feed_status"),
    path("prepare/", views.prepare, name="petkit_prepare"),
    path("plan/prepare/", views.prepare_plan, name="petkit_prepare_plan"),
    path("confirm/<uuid:draft_id>/", views.confirmation, name="petkit_confirmation"),
    path("confirm/<uuid:draft_id>/send/", views.confirm, name="petkit_confirm"),
]
