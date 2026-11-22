from django.urls import include, path

urlpatterns = [
    path("accounts/", include("tusk.accounts.urls")),
    path("", include("tusk.core.urls")),
]
