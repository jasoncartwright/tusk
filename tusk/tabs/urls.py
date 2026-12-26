from django.urls import path

from . import views

app_name = "tabs"

urlpatterns = [
    path("tabs/<int:tab_id>/close/", views.close, name="close"),
]
