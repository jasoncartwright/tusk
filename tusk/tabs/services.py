"""Opening, finding and listing tabs."""

from __future__ import annotations

from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone

from tusk.browser.views import Target

from .models import OpenTab

# Opening one more table closes the one used longest ago. Its filters are
# remembered anyway, so nothing is lost. Query tabs never close by themselves.
MAX_TABLES = 12


def _mine(user, target: Target):
    return OpenTab.objects.filter(
        owner=user, profile=target.profile, database=target.db
    ).select_related("saved")


def _queries(user, target: Target):
    return _mine(user, target).filter(kind=OpenTab.Kind.QUERY)


async def show_table(user, target: Target) -> OpenTab:
    """The tab of the table being looked at, opened if it isn't yet."""
    tab, created = await OpenTab.objects.aupdate_or_create(
        owner=user,
        profile=target.profile,
        database=target.db,
        kind=OpenTab.Kind.TABLE,
        schema=target.schema,
        table=target.table,
        defaults={"used_at": timezone.now()},
    )
    if created:
        tables = _mine(user, target).filter(kind=OpenTab.Kind.TABLE).order_by("-used_at", "-pk")
        extra = [pk async for pk in tables.values_list("pk", flat=True)[MAX_TABLES:]]
        if extra:
            await OpenTab.objects.filter(pk__in=extra).adelete()
    return tab


async def forget_table(user, target: Target) -> None:
    """The table is gone, so its tab goes too."""
    tables = _mine(user, target).filter(kind=OpenTab.Kind.TABLE)
    await tables.filter(schema=target.schema, table=target.table).adelete()


async def find(user, target: Target, tab_id: int) -> OpenTab | None:
    return await _mine(user, target).filter(pk=tab_id).afirst()


async def show_query(user, target: Target, tab_id: int = 0) -> OpenTab:
    """A query tab: this one, or the one used last, or a new one."""
    tabs = _queries(user, target)
    tab = await tabs.filter(pk=tab_id).afirst() if tab_id else None
    tab = tab or await tabs.order_by("-used_at", "-pk").afirst()
    if tab is None:
        return await open_query(user, target)
    await OpenTab.objects.filter(pk=tab.pk).aupdate(used_at=timezone.now())
    return tab


async def open_query(user, target: Target, *, saved=None, sql: str = "") -> OpenTab:
    """A tab for a saved query or some SQL, or an empty one. Asking for the
    same query again returns to its tab."""
    tabs = _queries(user, target)
    if saved is not None or sql:
        same = tabs.filter(saved=saved) if saved else tabs.filter(saved=None, sql=sql)
        if tab := await same.afirst():
            return tab
    taken = {n async for n in tabs.filter(saved=None).values_list("number", flat=True)}
    number = next(n for n in range(1, len(taken) + 2) if n not in taken)
    return await OpenTab.objects.acreate(
        owner=user,
        profile=target.profile,
        database=target.db,
        kind=OpenTab.Kind.QUERY,
        saved=saved,
        sql=sql,
        number=number,
    )


def url(target: Target, tab: OpenTab) -> str:
    if tab.kind == OpenTab.Kind.TABLE:
        table = Target(target.profile, target.db, tab.schema, tab.table)
        return table.url("browser:table")
    query = urlencode({"db": target.db, "tab": tab.pk})
    return f"{reverse('sqlrunner:editor', args=[target.profile.pk])}?{query}"


async def strip(request, target: Target, current: OpenTab | None = None) -> dict:
    """What tabs/_tabs.html shows."""
    from tusk.sqlrunner.views import open_transactions

    user = await request.auser()
    tabs = [tab async for tab in _mine(user, target)]
    queries = [t.pk for t in tabs if t.kind == OpenTab.Kind.QUERY]
    in_transaction = await open_transactions(request, target, queries)
    names = [t.table for t in tabs if t.kind == OpenTab.Kind.TABLE]
    return {
        "current": current.pk if current else 0,
        "items": [
            {
                "tab": tab,
                "url": url(target, tab),
                "current": current is not None and tab.pk == current.pk,
                # Two tables of one name are told apart by their schemas.
                "schema": tab.schema if names.count(tab.table) > 1 else "",
                "transaction": tab.pk in in_transaction,
            }
            for tab in tabs
        ],
    }
