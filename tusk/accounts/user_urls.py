from django.urls import path

from . import user_views as views

app_name = "users"

urlpatterns = [
    path("", views.user_list, name="list"),
    path("new/", views.user_create, name="create"),
    path("<int:pk>/", views.user_edit, name="edit"),
    path("<int:pk>/link/", views.user_link, name="link"),
    path("<int:pk>/delete/", views.user_delete, name="delete"),
]
