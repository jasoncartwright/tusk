from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_POST
from django_htmx.http import HttpResponseClientRedirect

from tusk.browser.views import Target, _base, target_view

from . import services


@require_POST
@target_view
async def close(request, target: Target, tab_id: int):
    """Close a tab. A query tab's connection closes with it, which rolls back
    an open transaction. Closing the tab being looked at moves to the next."""
    from tusk.sqlrunner.views import close_editor

    user = await request.auser()
    before = (await services.strip(request, target))["items"]
    current = request.POST.get("current", "")
    tab = await services.find(user, target, tab_id)
    if tab is not None:
        if tab.kind == tab.Kind.QUERY:
            await close_editor(request, target, tab.pk)
        await tab.adelete()
    if request.htmx and current != str(tab_id):
        shown = await services.find(user, target, int(current)) if current.isdecimal() else None
        context = _base(target, tabs=await services.strip(request, target, shown))
        return TemplateResponse(request, "tabs/_tabs.html", context)
    ids = [item["tab"].pk for item in before]
    at = ids.index(tab_id) if tab_id in ids else 0
    left = [item for item in before if item["tab"].pk != tab_id]
    if current == str(tab_id):
        url = left[min(at, len(left) - 1)]["url"] if left else target.url("browser:home")
    else:
        url = next((i["url"] for i in left if str(i["tab"].pk) == current), None)
        url = url or target.url("browser:home")
    return HttpResponseClientRedirect(url) if request.htmx else redirect(url)
