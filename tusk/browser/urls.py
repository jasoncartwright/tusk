from django.urls import path

from . import views

app_name = "browser"

urlpatterns = [
    path("", views.home, name="home"),
    path("schema/", views.schema, name="schema"),
    path("sidebar/", views.sidebar, name="sidebar"),
    path("table/", views.table, name="table"),
    path("table/row/", views.row, name="row"),
    path("table/count/", views.count, name="count"),
    path("table/export/", views.export, name="export"),
]
