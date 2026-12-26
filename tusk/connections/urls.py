from django.urls import path

from . import views

app_name = "connections"

urlpatterns = [
    path("connections/", views.connection_list, name="list"),
    path("connections/new/", views.connection_create, name="create"),
    path("connections/test/", views.connection_test, name="test"),
    path("connections/<int:pk>/edit/", views.connection_edit, name="edit"),
    path("connections/<int:pk>/test/", views.connection_test, name="test_saved"),
    path("connections/<int:pk>/host-key/", views.connection_host_key, name="host_key"),
    path("connections/<int:pk>/share/", views.connection_share, name="share"),
    path("connections/<int:pk>/delete/", views.connection_delete, name="delete"),
    path("connections/<int:pk>/unlock/", views.connection_unlock, name="unlock"),
    path("connections/<int:pk>/disconnect/", views.connection_disconnect, name="disconnect"),
]
