from django.urls import path

from . import editing, views

app_name = "browser"

urlpatterns = [
    path("", views.home, name="home"),
    path("schema/", views.schema, name="schema"),
    path("sidebar/", views.sidebar, name="sidebar"),
    path("palette/", views.palette, name="palette"),
    path("table/", views.table, name="table"),
    path("table/row/", views.row, name="row"),
    path("table/row/form/", editing.row_form, name="row_form"),
    path("table/edit/", editing.save, name="edit"),
    path("table/count/", views.count, name="count"),
    path("table/export/", views.export, name="export"),
]
