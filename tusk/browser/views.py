"""The read-only browser: databases, schemas, objects and table rows.

Views are async: target-server pools live on the server's event loop, and a
slow query must not hold up other requests. Names of databases, schemas and
tables travel in the query string (``?db=…&schema=…&table=…``), never in the
path, because they can contain any character, including ``/``.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import psycopg
from django.conf import settings
from django.http import HttpResponseBadRequest, QueryDict, StreamingHttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_http_methods
from django_htmx.http import HttpResponseClientRedirect

from tusk.audit.services import Action, arecord
from tusk.connections import access, services
from tusk.connections.models import ConnectionProfile
from tusk.connections.views import host_key_url, mark_used
from tusk.core.pg import browse, catalog
from tusk.core.pg.browse import OPERATORS, BrowseError
from tusk.core.pg.network import NetworkRefused
from tusk.core.pg.tunnel import HostKeyUntrusted, TunnelError

from . import links
from . import params as qp

SHOW_SYSTEM_KEY = "tusk_show_system"
FILTERS_KEY = "tusk_table_filters"
WHERE_TOKEN_KEY = "tusk_where_token"  # noqa: S105 (a session key, not a secret)
HELD_WHERE = (
    "This WHERE clause came from a link, so it hasn't run. Check it, then press Apply to run it."
)
MAX_REMEMBERED = 50
ROW_GROUP = 50


@dataclass
class Target:
    profile: ConnectionProfile
    db: str
    schema: str = ""
    table: str = ""

    def query(self, **extra) -> str:
        pairs = [("db", self.db)]
        if self.schema:
            pairs.append(("schema", self.schema))
        if self.table:
            pairs.append(("table", self.table))
        pairs += [(k, v) for k, v in extra.items() if v not in (None, "")]
        return urlencode(pairs)

    def url(self, name: str, **extra) -> str:
        return f"{reverse(name, args=[self.profile.pk])}?{self.query(**extra)}"


class RelationMissing(BrowseError):
    """The table or view in the URL doesn't exist (any more)."""


def target_view(view):
    """Load the profile and target names; turn connection trouble into pages.

    * an "ask every time" profile without a password in memory redirects to
      the password prompt, then back here;
    * an SSH server whose key isn't trusted redirects to the page that asks;
    * a connection or query error renders a readable message (as a fragment
      for HTMX requests) instead of a 500.
    """

    @functools.wraps(view)
    async def wrapper(request, pk, *args, **kwargs):
        user = await request.auser()
        profile = await access.aget_usable(user, pk)
        target = Target(
            profile=profile,
            db=request.GET.get("db") or profile.database,
            schema=request.GET.get("schema", ""),
            table=request.GET.get("table", ""),
        )
        was_open = services.is_open(profile, target.db)
        try:
            response = await view(request, target, *args, **kwargs)
        except services.PasswordRequired:
            unlock = reverse("connections:unlock", args=[profile.pk])
            return _detour(request, f"{unlock}?{urlencode({'next': _here(request)})}")
        except HostKeyUntrusted:
            return _detour(request, host_key_url(profile, _here(request)))
        except (TunnelError, NetworkRefused) as exc:
            return _error(request, target, str(exc), status=502)
        except psycopg.OperationalError as exc:
            return _error(request, target, services.error_message(exc), status=502)
        except psycopg.Error as exc:
            return _error(request, target, services.error_message(exc), status=400)
        except RelationMissing as exc:
            if target.table:
                from tusk.tabs import services as open_tabs

                await open_tabs.forget_table(user, target)
            return _error(request, target, str(exc), status=404)
        except BrowseError as exc:
            return _error(request, target, str(exc), status=400)
        await mark_used(profile)
        if not was_open and services.is_open(profile, target.db):
            await arecord(request, Action.OPENED, profile=profile, database=target.db)
        return response

    return wrapper


def _here(request) -> str:
    """The page to come back to after a detour."""
    if request.htmx:
        return request.htmx.current_url_abs_path or ""
    return request.get_full_path() if request.method == "GET" else ""


def _detour(request, url: str):
    return HttpResponseClientRedirect(url) if request.htmx else redirect(url)


def _error(request, target: Target, message: str, status: int):
    if request.htmx:
        # htmx only swaps 2xx responses, and the message should show in place.
        return TemplateResponse(
            request,
            "browser/_error.html",
            {"message": message, "region": request.htmx.target == "grid-region"},
        )
    return TemplateResponse(
        request,
        "browser/error.html",
        {
            "target": target,
            "profile": target.profile,
            "message": message,
            "not_found": status == 404,
        },
        status=status,
    )


async def sidebar_context(
    request, conn, target: Target, *, open_schema: str = "", tab=None, tabs: bool = True
) -> dict:
    """What the sidebar and the strip of open tabs show.

    A page about a table opens a tab for it. The query editor passes its own.
    """
    show_system = bool(await request.session.aget(SHOW_SYSTEM_KEY, False))
    databases = await catalog.list_databases(conn)
    schemas = await catalog.list_schemas(conn, include_system=show_system)
    names = [s.name for s in schemas]
    # A hidden system schema can still be open if the user navigated to it.
    if (
        open_schema
        and open_schema not in names
        and not await catalog.schema_exists(conn, open_schema)
    ):
        open_schema = ""
    if not open_schema:
        open_schema = "public" if "public" in names else (names[0] if names else "")
    groups = []
    if open_schema:
        groups = catalog.group_objects(await catalog.list_objects(conn, [open_schema]))
    from tusk.sqlrunner.views import saved_queries_for
    from tusk.tabs import services as open_tabs

    user = await request.auser()
    if tabs and tab is None and target.table:
        tab = await open_tabs.show_table(user, target)
    return {
        "tabs": await open_tabs.strip(request, target, tab) if tabs else None,
        "databases": databases,
        "schemas": schemas,
        "open_schema": open_schema,
        "open_groups": groups,
        "show_system": show_system,
        "saved_queries": await saved_queries_for(user, target.profile),
    }


@require_GET
@target_view
async def palette(request, target: Target):
    """Command palette results for this connection: browsable objects and
    saved queries whose names contain the typed text."""
    q = request.GET.get("q", "").strip()[:100]
    objects, saved = [], []
    if q:
        show_system = bool(await request.session.aget(SHOW_SYSTEM_KEY, False))
        async with services.connection(target.profile, target.db) as conn:
            schemas = await catalog.list_schemas(conn, include_system=show_system)
            found = await catalog.list_objects(conn, [s.name for s in schemas], q=q, limit=60)
        objects = [o for o in found if o.browsable][:30]
        from tusk.sqlrunner.views import saved_queries_for

        user = await request.auser()
        needle = q.casefold()
        saved = [
            s for s in await saved_queries_for(user, target.profile) if needle in s.name.casefold()
        ][:10]
    return TemplateResponse(
        request, "browser/_palette_results.html", _base(target, objects=objects, saved=saved, q=q)
    )


def _base(target: Target, **extra) -> dict:
    return {"target": target, "profile": target.profile, **extra}


@require_GET
@target_view
async def home(request, target: Target):
    """Database overview: its schemas and how many objects each holds."""
    async with services.connection(target.profile, target.db) as conn:
        sidebar = await sidebar_context(request, conn, target)
        objects = await catalog.list_objects(conn, [s.name for s in sidebar["schemas"]])
    counts: dict[str, dict[str, int]] = {}
    for obj in objects:
        group = next((g for g, _, kinds in catalog.GROUPS if obj.kind in kinds), "other")
        counts.setdefault(obj.schema, {}).setdefault(group, 0)
        counts[obj.schema][group] += 1
    schemas = [(s, counts.get(s.name, {})) for s in sidebar["schemas"]]
    return TemplateResponse(
        request, "browser/home.html", _base(target, sidebar=sidebar, schema_rows=schemas)
    )


@require_GET
@target_view
async def schema(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        if not await catalog.schema_exists(conn, target.schema):
            raise RelationMissing(f"There's no schema called “{target.schema}” in this database.")
        sidebar = await sidebar_context(request, conn, target, open_schema=target.schema)
        objects = await catalog.list_objects(conn, [target.schema])
    return TemplateResponse(
        request,
        "browser/schema.html",
        _base(target, sidebar=sidebar, groups=catalog.group_objects(objects)),
    )


@require_GET
@target_view
async def sidebar(request, target: Target):
    """Sidebar fragments: one schema's objects, or search results."""
    if "system" in request.GET:
        await request.session.aset(SHOW_SYSTEM_KEY, request.GET.get("system") == "1")
    q = request.GET.get("q", "").strip()[:200]
    async with services.connection(target.profile, target.db) as conn:
        if target.schema and not q:
            objects = await catalog.list_objects(conn, [target.schema])
            return TemplateResponse(
                request,
                "browser/_sidebar_groups.html",
                _base(target, groups=catalog.group_objects(objects), schema_name=target.schema),
            )
        side = await sidebar_context(request, conn, target, open_schema=target.schema, tabs=False)
        results = []
        if q:
            names = [s.name for s in side["schemas"]]
            results = await catalog.list_objects(conn, names, q=q, limit=200)
    return TemplateResponse(
        request,
        "browser/_sidebar_tree.html",
        _base(target, sidebar=side, q=q, results=results),
    )


async def _relation(conn, target: Target) -> catalog.Relation:
    rel = await catalog.get_relation(conn, target.schema, target.table)
    if rel is None:
        raise RelationMissing(
            f"There's no table or view called “{target.table}” in “{target.schema}”. "
            "It may have been renamed or dropped."
        )
    return rel


async def _effective_params(request, target: Target):
    """The request's browse parameters, or the ones remembered for this
    table earlier in the session."""
    key = f"{target.profile.pk}|{target.db}|{target.schema}|{target.table}"
    remembered: dict = await request.session.aget(FILTERS_KEY, {})
    params = request.GET
    if "reset" in params:
        if remembered.pop(key, None) is not None:
            await request.session.aset(FILTERS_KEY, remembered)
        return params
    if qp.has_state(params):
        return params
    saved = remembered.get(key)
    if saved:
        merged = QueryDict(saved, mutable=True)
        for name in ("after", "before", "offset"):
            if name in params:
                merged[name] = params[name]
        return merged
    return params


async def _where_token(request) -> str:
    """The session's token for running raw WHERE clauses (see params.py)."""
    token = await request.session.aget(WHERE_TOKEN_KEY, "")
    if not token:
        token = secrets.token_urlsafe(18)
        await request.session.aset(WHERE_TOKEN_KEY, token)
    return token


async def _parse_to_run(request, data, rel) -> qp.Parsed:
    """Parse parameters for a view that runs them straight away."""
    parsed = qp.parse(data, rel, await _where_token(request))
    if parsed.held:
        raise BrowseError(HELD_WHERE)
    return parsed


async def _forget(request, target: Target) -> None:
    key = f"{target.profile.pk}|{target.db}|{target.schema}|{target.table}"
    remembered: dict = await request.session.aget(FILTERS_KEY, {})
    if remembered.pop(key, None) is not None:
        await request.session.aset(FILTERS_KEY, remembered)


def _query_error_message(exc: psycopg.Error, where: str) -> str:
    """The Postgres message, reworded where Tusk's own wrapping shows through.

    The WHERE box is sent inside parentheses, so an unfinished condition
    ("price >") fails "at or near )", naming a bracket the user never typed.
    """
    message = services.error_message(exc)
    raw = where.strip()
    if (
        raw
        and isinstance(exc, psycopg.errors.SyntaxError)
        and message.endswith('at or near ")"')
        and raw.count("(") == raw.count(")")
    ):
        return "The WHERE clause looks unfinished. Check the end of the condition."
    if raw and isinstance(exc, psycopg.errors.SyntaxError):
        return f"WHERE clause: {message}"
    return message


async def _remember(request, target: Target, parsed: qp.Parsed) -> None:
    key = f"{target.profile.pk}|{target.db}|{target.schema}|{target.table}"
    remembered: dict = await request.session.aget(FILTERS_KEY, {})
    state = qp.encode(qp.state_pairs(parsed))
    if remembered.get(key, "") == state:
        return
    remembered.pop(key, None)
    if state:
        remembered[key] = state
        while len(remembered) > MAX_REMEMBERED:
            remembered.pop(next(iter(remembered)))
    await request.session.aset(FILTERS_KEY, remembered)


@require_GET
@target_view
async def table(request, target: Target):
    params = await _effective_params(request, target)
    grid_only = bool(request.htmx and request.htmx.target == "grid-region")
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        foreign_keys = await catalog.foreign_keys(conn, rel.oid)
        where_token = await _where_token(request)
        parsed = qp.parse(params, rel, where_token)
        page = None
        query_error = HELD_WHERE if parsed.held else ""
        # A bad filter or WHERE clause shows as a message above the grid,
        # with the filter bar still there to fix it.
        try:
            if not parsed.held:
                page = await browse.fetch_page(conn, rel, parsed.query)
        except psycopg.errors.QueryCanceled:
            query_error = "The query took too long and was cancelled."
        except psycopg.OperationalError:
            raise
        except psycopg.Error as exc:
            query_error = _query_error_message(exc, parsed.query.where)
        except BrowseError as exc:
            query_error = str(exc)
        sidebar = (
            None
            if grid_only
            else await sidebar_context(request, conn, target, open_schema=rel.schema)
        )
    if parsed.held:
        pass  # someone else's link: leave the remembered filters alone
    elif links.FROM in params:
        pass  # a followed foreign key: a detour, not how this table is viewed
    elif query_error or parsed.errors:
        # A broken filter is never remembered, so reopening the table from
        # the sidebar starts clean instead of showing the same error again.
        await _forget(request, target)
    else:
        await _remember(request, target, parsed)
    context = _base(
        target,
        sidebar=sidebar,
        rel=rel,
        **_grid_context(target, rel, parsed, page, params, foreign_keys),
    )
    context["back"] = links.back(target, params.get(links.FROM, ""))
    context["where_token"] = where_token
    context["query_error"] = " ".join([*parsed.errors, query_error]).strip()
    context.update(_edit_context(target, rel))
    # Reloads this page of the grid after a save, with the same filters.
    paging = [(n, params[n]) for n in (*links.PAGING_KEYS, links.FROM) if params.get(n)]
    context["refresh_url"] = (
        target.url("browser:table") + "&" + qp.encode([*qp.state_pairs(parsed), *paging])
    )
    template = "browser/_grid.html" if grid_only else "browser/table.html"
    return TemplateResponse(request, template, context)


def _edit_context(target: Target, rel) -> dict:
    from .editing import can_edit, edit_columns

    editable = can_edit(target, rel)
    return {
        "editable": editable,
        "edit_columns_json": json.dumps(edit_columns(rel)) if editable else "",
        "edit_url": target.url("browser:edit") if editable else "",
        "new_row_url": target.url("browser:row_form") if editable else "",
        "not_editable_reason": (
            "This connection is read-only." if target.profile.read_only else rel.not_editable_reason
        ),
    }


def _grid_context(
    target: Target, rel, parsed: qp.Parsed, page, params: QueryDict, foreign_keys
) -> dict:
    state = qp.state_pairs(parsed)
    base_url = reverse("browser:table", args=[target.profile.pk])
    base_q = target.query()
    came_from = params.get(links.FROM, "")

    def link(pairs):
        # Sorting and paging a view opened from a foreign key keep its way back.
        if came_from:
            pairs = [*pairs, (links.FROM, came_from)]
        extra = qp.encode(pairs)
        return f"{base_url}?{base_q}" + (f"&{extra}" if extra else "")

    here = links.origin(target, params, state)
    references: dict[str, list[str]] = {}
    for key in foreign_keys:
        for name, ref in zip(key.columns, key.ref_columns, strict=True):
            references.setdefault(name, []).append(f"{key.ref_table}.{ref}")

    without_sort = [p for p in state if p[0] not in ("sort", "desc")]
    columns = []
    sort = parsed.query.sort
    for col in rel.columns:
        sorted_here = sort is not None and sort.column == col.name
        descending = sorted_here and sort.descending
        next_pairs = [*without_sort, ("sort", col.name)]
        if sorted_here and not descending:
            next_pairs.append(("desc", "1"))
        columns.append(
            {
                "col": col,
                "references": ", ".join(references.get(col.name, [])),
                "sort_url": link(next_pairs),
                "aria_sort": ("descending" if descending else "ascending") if sorted_here else "",
            }
        )

    rows, prev_url, next_url, first_url = [], "", "", ""
    start = 0
    if page is not None:
        start = page.offset
        for index, row in enumerate(page.rows):
            position = page.offset + index
            if rel.identity == "offset":
                detail = target.url("browser:row", position=position) + "&" + qp.encode(state)
            else:
                detail = target.url("browser:row", key=row.key)
            detail += "&" + qp.encode([(links.FROM, here)])
            followed = links.by_column(links.outgoing(target, rel, foreign_keys, row.cells, here))
            rows.append(
                {
                    "key": row.key,
                    "index": index + 1,
                    "number": position + 1 if not page.keyset else None,
                    "detail_url": detail,
                    "edit_url": target.url("browser:row_form", key=row.key) if rel.editable else "",
                    "cells": [
                        (col, cell, followed.get(col.name))
                        for col, cell in zip(rel.columns, row.cells, strict=True)
                    ],
                }
            )
        if page.keyset:
            if page.has_prev and page.prev_cursor:
                prev_url = link([*state, ("before", page.prev_cursor)])
            if page.has_next and page.next_cursor:
                next_url = link([*state, ("after", page.next_cursor)])
        else:
            size = parsed.query.page_size
            if page.has_prev:
                prev_off = max(page.offset - size, 0)
                prev_url = link([*state, *([("offset", str(prev_off))] if prev_off else [])])
            if page.has_next:
                next_url = link([*state, ("offset", str(page.offset + size))])
        if page.has_prev:
            first_url = link(state)

    groups = [rows[i : i + ROW_GROUP] for i in range(0, len(rows), ROW_GROUP)]
    filter_rows = parsed.rows or [qp.FilterRow(column=rel.columns[0].name if rel.columns else "")]
    return {
        "parsed": parsed,
        "query": parsed.query,
        "page": page,
        "columns": columns,
        "row_groups": groups,
        "row_count": len(rows),
        "start": start,
        "first_url": first_url,
        "prev_url": prev_url,
        "next_url": next_url,
        "filter_rows": filter_rows,
        "operators": [(code, label) for code, (label, _) in OPERATORS.items()],
        "value_free_ops": [code for code, (_, needs) in OPERATORS.items() if not needs],
        "page_sizes": qp.PAGE_SIZES,
        "state_query": qp.encode(state),
        "state_pairs": state,
        "count_url": target.url("browser:count") + ("&" + qp.encode(state) if state else ""),
        "export_url": target.url("browser:export") + ("&" + qp.encode(state) if state else ""),
        "reset_url": f"{base_url}?{base_q}&reset=1",
        "deep_offset": bool(page and not page.keyset and page.offset >= 100_000),
    }


@require_GET
@target_view
async def row(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        key = request.GET.get("key", "")
        if rel.identity == "offset":
            parsed = await _parse_to_run(request, request.GET, rel)
            try:
                position = int(request.GET.get("position", ""))
            except ValueError:
                raise BrowseError("That row link is out of date.") from None
            found = await browse.fetch_row(conn, rel, query=parsed.query, position=position)
        else:
            found = await browse.fetch_row(conn, rel, key=key)
        foreign_keys = await catalog.foreign_keys(conn, rel.oid)
        referencing = await catalog.referencing_keys(conn, rel.oid)
    if found is None:
        return _error(request, target, "That row no longer exists.", status=404)
    here = request.GET.get(links.FROM, "")
    if links.back(target, here) is None:
        here = links.origin(target, QueryDict(), [])
    followed: dict[str, list[links.RowLink]] = {}
    for fk, link in links.outgoing(target, rel, foreign_keys, found.cells, here):
        followed.setdefault(fk.columns[-1], []).append(link)
    fields = []
    for col, cell in zip(rel.columns, found.cells, strict=True):
        pretty = ""
        if col.is_json and cell.value and not cell.truncated:
            try:
                pretty = json.dumps(json.loads(cell.value), indent=2, ensure_ascii=False)
            except ValueError:
                pretty = ""
        byte_count = None
        if col.is_bytea and cell.value and cell.value.startswith("\\x"):
            byte_count = (len(cell.value) - 2) // 2
        fields.append(
            {
                "col": col,
                "cell": cell,
                "pretty": pretty,
                "bytes": byte_count,
                "links": followed.get(col.name, []),
            }
        )
    from .editing import can_edit

    edit_url = target.url("browser:row_form", key=key) if can_edit(target, rel) else ""
    return TemplateResponse(
        request,
        "browser/_row_detail.html",
        _base(
            target,
            rel=rel,
            fields=fields,
            limit=browse.DETAIL_LIMIT,
            edit_url=edit_url,
            referenced_by=links.incoming(target, rel, referencing, found.cells, here),
        ),
    )


@require_GET
@target_view
async def count(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        parsed = await _parse_to_run(request, request.GET, rel)
        total, timed_out = None, False
        try:
            total = await browse.exact_count(
                conn, rel, parsed.query, timeout_ms=settings.TUSK_COUNT_TIMEOUT_MS
            )
        except psycopg.errors.QueryCanceled:
            timed_out = True
    return TemplateResponse(
        request,
        "browser/_count.html",
        _base(
            target,
            rel=rel,
            total=total,
            timed_out=timed_out,
            timeout_seconds=settings.TUSK_COUNT_TIMEOUT_MS // 1000,
            filtered=parsed.query.is_filtered,
        ),
    )


@require_http_methods(["GET", "POST"])
@target_view
async def export(request, target: Target):
    """Download rows: all rows matching the filters (GET), or the selected
    rows (POST, since a selection can be too long for a URL)."""
    data = request.POST if request.method == "POST" else request.GET
    fmt = data.get("format", "csv")
    if fmt not in browse.EXPORT_FORMATS:
        return HttpResponseBadRequest("Unknown export format.")
    keys = data.getlist("key") if request.method == "POST" else None
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        parsed = await _parse_to_run(request, data, rel)
        if keys is not None:
            browse.selection_condition(rel, keys)
        # Run the filters once so a mistake is a readable error, not a
        # broken download.
        probe = dataclasses.replace(parsed.query, page_size=1, after=None, before=None, offset=0)
        await browse.fetch_page(conn, rel, probe)

    profile, db, query = target.profile, target.db, parsed.query
    chosen = "" if keys is None else f", {len(keys)} selected"
    await arecord(
        request,
        Action.EXPORTED,
        profile=profile,
        database=db,
        detail=f"{rel.schema}.{rel.name} as {fmt.upper()}{chosen}",
    )

    async def stream():
        async with services.connection(profile, db) as conn:
            async for chunk in browse.export_rows(conn, rel, query, fmt, keys=keys):
                yield chunk

    content_type, extension = browse.EXPORT_FORMATS[fmt]
    response = StreamingHttpResponse(stream(), content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename=f"{rel.name}.{extension}"
    )
    return response
