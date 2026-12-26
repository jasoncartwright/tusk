from django.urls import path

from . import views

app_name = "structure"

urlpatterns = [
    path("structure/", views.structure, name="structure"),
    path("structure/new/", views.create_table, name="create"),
    path("structure/drop/", views.drop_table, name="drop"),
    path("ddl/", views.ddl_page, name="ddl"),
    path("object/", views.object_page, name="object"),
]
