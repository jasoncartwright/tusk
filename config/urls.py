from django.urls import include, path

urlpatterns = [
    path("accounts/", include("tusk.accounts.urls")),
    path("users/", include("tusk.accounts.user_urls")),
    path("activity/", include("tusk.audit.urls")),
    path("c/<int:pk>/sql/", include("tusk.sqlrunner.urls")),
    path("c/<int:pk>/", include("tusk.structure.urls")),
    path("c/<int:pk>/", include("tusk.importer.urls")),
    path("c/<int:pk>/", include("tusk.tabs.urls")),
    path("c/<int:pk>/", include("tusk.browser.urls")),
    path("", include("tusk.connections.urls")),
    path("", include("tusk.core.urls")),
]
