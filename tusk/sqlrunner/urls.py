from django.urls import path

from . import views

app_name = "sqlrunner"

urlpatterns = [
    path("", views.editor, name="editor"),
    path("run/", views.run, name="run"),
    path("cancel/", views.cancel, name="cancel"),
    path("export/", views.export, name="export"),
    path("completions/", views.completions, name="completions"),
    path("history/", views.history, name="history"),
    path("history/<int:hid>/", views.history_sql, name="history_sql"),
    path("saved/", views.save, name="save"),
    path("saved/<int:sid>/", views.saved_sql, name="saved_sql"),
    path("saved/<int:sid>/delete/", views.delete_saved, name="delete_saved"),
]
