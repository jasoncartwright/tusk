"""Editing rows in the table browser.

Edits are staged in the page (``static/tusk/js/grid-edit.js``) or made in
the row form, then reviewed: the preview shows the exact SQL that will run.
Saving rebuilds the statements from the same change set and runs them only
if they match what was shown (the digest), in one transaction.

Guards, in order:

* read-only profiles can't edit at all, and Postgres refuses the writes
  anyway (``default_transaction_read_only``);
* only tables with a primary key are editable (``Relation.editable``);
* production profiles must type the database name before saving, as in
  the query editor;
* each UPDATE checks that the columns it changes still hold the values the
  user started from, so a concurrent change rolls the save back.
"""

from __future__ import annotations

import json
import re

import psycopg
from django.contrib import messages
from django.http import Http404, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_GET, require_POST

from tusk.audit.services import Action, arecord
from tusk.connections import services
from tusk.core.pg import browse, edit
from tusk.core.pg.edit import ChangeSet, EditError

from .views import Target, _base, _error, _relation, target_view

READ_ONLY = "This connection is read-only, so rows can't be changed."
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
WRONG_DB = "That isn't the database name."


def edit_columns(rel) -> list[dict]:
    """Column facts the grid's editing script needs, for ``json_script``."""
    return [
        {
            "name": c.name,
            "type": c.type,
            "nullable": not c.not_null,
            "editable": c.editable,
            "kind": _widget(c),
            "options": list(c.enum_values),
        }
        for c in rel.columns
    ]


def _widget(col) -> str:
    if col.is_bool:
        return "bool"
    if col.enum_values:
        return "enum"
    if col.is_json:
        return "json"
    if col.is_date:
        return "date"
    return "text"


def can_edit(target: Target, rel) -> bool:
    return rel.editable and not target.profile.read_only


def _refuse(request, target: Target, rel=None) -> TemplateResponse | None:
    if target.profile.read_only:
        return _error(request, target, READ_ONLY, status=403)
    if rel is not None and not rel.editable:
        return _error(request, target, rel.not_editable_reason, status=400)
    return None


# --- The row form --------------------------------------------------------------


def _form_fields(rel, row=None) -> list[dict]:
    fields = []
    for index, col in enumerate(rel.columns):
        cell = row.cells[index] if row is not None else None
        value = cell.value if cell is not None else None
        widget = _widget(col)
        if widget == "date" and value and not ISO_DATE.fullmatch(value):
            widget = "text"  # infinity, BC dates or a non-ISO DateStyle
        fields.append(
            {
                "index": index,
                "col": col,
                "widget": widget,
                "value": value if value is not None else "",
                "is_null": cell is not None and cell.is_null,
                "original": json.dumps(value),
                "truncated": bool(cell and cell.truncated),
                "multiline": col.is_json or "\n" in (value or "") or len(value or "") > 80,
            }
        )
    return fields


@require_GET
@target_view
async def row_form(request, target: Target):
    """The form for editing one row (``?key=``) or adding one (no key)."""
    key = request.GET.get("key", "")
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        if refused := _refuse(request, target, rel):
            return refused
        row = None
        if key:
            row = await browse.fetch_row(conn, rel, key=key)
            if row is None:
                return _error(request, target, "That row no longer exists.", status=404)
    return TemplateResponse(
        request,
        "browser/_row_form.html",
        _base(
            target,
            rel=rel,
            key=key,
            inserting=not key,
            fields=_form_fields(rel, row),
            limit=browse.DETAIL_LIMIT,
            detail_url=target.url("browser:row", key=key) if key else "",
        ),
    )


def _changes_from_form(rel, data) -> ChangeSet:
    """The change in a submitted row form, if the request carries one."""
    mode = data.get("form")
    if mode not in ("update", "insert"):
        return ChangeSet()
    values: dict[str, str | None] = {}
    original: dict[str, str | None] = {}
    for index, col in enumerate(rel.columns):
        how = data.get(f"m{index}")
        if how is None or not col.editable:
            continue
        if data.get(f"n{index}") != col.name:
            raise EditError("The table changed while you were editing. Reload and try again.")
        if how == "default":
            continue
        value = None if how == "null" else data.get(f"v{index}", "")
        if mode == "update":
            try:
                was = json.loads(data.get(f"o{index}", ""))
            except ValueError:
                raise EditError(edit.UNREADABLE) from None
            if not (was is None or isinstance(was, str)):
                raise EditError(edit.UNREADABLE)
            # Browsers send line breaks as CRLF; compare like for like.
            if value is not None and was is not None and "\r\n" not in was:
                value = value.replace("\r\n", "\n")
            if value == was:
                continue
            original[col.name] = was
        values[col.name] = value
    if mode == "insert":
        return ChangeSet(inserts=[edit.Insert(values)])
    key = data.get("key", "")
    if not values:
        return ChangeSet()
    return ChangeSet(updates=[edit.Update(key, values, original)])


def _changes(rel, data) -> ChangeSet:
    staged = ChangeSet.from_json(data.get("changes", ""))
    if data.get("action") == "delete":
        keys = data.getlist("key")
        if not keys:
            raise EditError("Select the rows to delete first.")
        staged = staged.merge(ChangeSet(deletes=keys))
    return staged.merge(_changes_from_form(rel, data))


# --- Review and save -----------------------------------------------------------


@require_POST
@target_view
async def save(request, target: Target):
    """Preview the SQL for a change set (``step=preview``, the default) or
    run it (``step=save``)."""
    data = request.POST
    step = data.get("step", "preview")
    if refused := _refuse(request, target):
        return refused
    production = target.profile.is_production
    context = _base(target, production=production, step="preview")
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        context["rel"] = rel
        if refused := _refuse(request, target, rel):
            return refused
        try:
            changes = _changes(rel, data)
            the_plan = edit.plan(rel, changes)
        except EditError as exc:
            context["error"] = str(exc)
            return _preview_response(request, target, context)
        texts = the_plan.texts(conn)
        digest = the_plan.digest(conn)
        context.update(
            changes_json=changes.to_json(),
            statements=texts,
            digest=digest,
            counts=the_plan.counts,
            total=len(texts),
        )
        if step != "save":
            return _preview_response(request, target, context)

        if data.get("digest") != digest:
            context["notice"] = "The changes were rebuilt because the table changed. Check again."
            return _preview_response(request, target, context)
        if production and data.get("confirm_db", "").strip() != target.db:
            context["confirm_error"] = WRONG_DB
            return _preview_response(request, target, context)
        try:
            applied = await edit.apply(conn, the_plan)
        except edit.Conflict as exc:
            context.update(error=f"Nothing was saved. {exc}", failed=exc.index, stale=True)
            return _preview_response(request, target, context)
        except edit.StatementFailed as exc:
            if isinstance(exc.error, psycopg.OperationalError):
                raise exc.error from None
            message = services.error_message(exc.error)
            context.update(error=f"Nothing was saved. {message}", failed=exc.index)
            return _preview_response(request, target, context)

    summary = applied.summary
    await arecord(
        request,
        Action.EDITED,
        profile=target.profile,
        database=target.db,
        detail=f"{rel.schema}.{rel.name}: {summary}",
    )
    if not request.htmx:
        messages.success(request, summary)
        return HttpResponseRedirect(target.url("browser:table"))
    response = TemplateResponse(
        request, "browser/_edit_saved.html", _base(target, rel=rel, summary=summary)
    )
    response["HX-Trigger"] = json.dumps({"tusk:saved": {"message": summary}})
    return response


def _preview_response(request, target: Target, context: dict):
    context["save_url"] = target.url("browser:edit")
    context["table_url"] = target.url("browser:table")
    if request.htmx:
        return TemplateResponse(request, "browser/_edit_preview.html", context)
    if "rel" not in context:  # pragma: no cover
        raise Http404
    return TemplateResponse(request, "browser/edit_preview.html", context)
