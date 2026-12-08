from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="petkit_index"),
    path("state/", views.state, name="petkit_state"),
    path("command/<str:command_id>/", views.command_status, name="petkit_command_status"),
]
