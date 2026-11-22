"""Project-wide middleware."""

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.http import HttpResponse
from django.utils.deprecation import MiddlewareMixin

HEALTH_PATH = "/healthz"

# Tusk needs none of these browser features.
PERMISSIONS_POLICY = ", ".join(
    f"{feature}=()"
    for feature in (
        "accelerometer",
        "camera",
        "geolocation",
        "gyroscope",
        "magnetometer",
        "microphone",
        "payment",
        "usb",
        "browsing-topics",
    )
)


class HealthCheckMiddleware:
    """Answer the container health check before host validation, sessions or
    auth run, so it works from 127.0.0.1 whatever ALLOWED_HOSTS says. It
    reveals nothing but "ok"."""

    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        self.is_async = iscoroutinefunction(get_response)
        if self.is_async:
            markcoroutinefunction(self)

    def __call__(self, request):
        if self.is_async:
            return self.__acall__(request)
        if self._is_health_check(request):
            return self._ok()
        return self.get_response(request)

    async def __acall__(self, request):
        if self._is_health_check(request):
            return self._ok()
        return await self.get_response(request)

    def _is_health_check(self, request):
        return request.path == HEALTH_PATH and request.method in ("GET", "HEAD")

    def _ok(self):
        response = HttpResponse("ok\n", content_type="text/plain")
        response["Cache-Control"] = "no-store"
        return response


class SecurityHeadersMiddleware(MiddlewareMixin):
    """Headers Django doesn't set itself: Permissions-Policy, and no-store on
    every page for a signed-in user, because pages can hold database rows."""

    def process_response(self, request, response):
        response.headers.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            response.headers["Cache-Control"] = "no-store"
        return response
