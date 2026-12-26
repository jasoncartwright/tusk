from urllib.parse import urlencode

from django.conf import settings
from django.shortcuts import render
from django.views.decorators.http import require_GET

from tusk.accounts.decorators import admin_required

from .models import AuditEvent

PAGE = 100
KINDS = {
    "auth": "Sign-ins",
    "user": "Users",
    "connection": "Connections",
    "data": "Databases",
}


@require_GET
@admin_required
def activity(request):
    who = request.GET.get("who", "")
    kind = request.GET.get("kind", "")
    before = request.GET.get("before", "")
    events = AuditEvent.objects.all()
    if who:
        events = events.filter(actor_name=who)
    if kind in KINDS:
        events = events.filter(action__startswith=f"{kind}.")
    if before.isdecimal() and len(before) < 19:
        events = events.filter(pk__lt=int(before))
    items = list(events[: PAGE + 1])
    older = ""
    if len(items) > PAGE:
        items = items[:PAGE]
        older = "?" + urlencode({"who": who, "kind": kind, "before": items[-1].pk})
    names = AuditEvent.objects.exclude(actor_name="").order_by("actor_name")
    context = {
        "events": items,
        "older": older,
        "newest": "?" + urlencode({"who": who, "kind": kind}) if before else "",
        "people": names.values_list("actor_name", flat=True).distinct(),
        "kinds": KINDS.items(),
        "who": who,
        "kind": kind,
        "days": settings.TUSK_AUDIT_DAYS,
    }
    return render(request, "audit/activity.html", context)
