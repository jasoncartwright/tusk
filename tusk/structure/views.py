"""Viewing and changing how a table is built.

The structure page keeps its staged changes in the page itself, as JSON in a
hidden field. Every button posts that field back with what to do next; the
server applies it to the change set and renders the page again with the SQL
those changes amount to. Nothing is stored and nothing runs until Apply,
which rebuilds the SQL and only runs it if it's what the user was shown (the
digest). See ``tusk/core/pg/structure.py``.

Guards: read-only profiles can't change anything, and Postgres refuses the
writes anyway; only a table's owner can change it; production profiles must
type the database name.
"""

from __future__ import annotations

import psycopg
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_GET, require_http_methods
from django_htmx.http import HttpResponseClientRedirect

from tusk.audit.services import Action, arecord
from tusk.browser.views import (
    RelationMissing,
    Target,
    _base,
    _error,
    _relation,
    sidebar_context,
    target_view,
)
from tusk.connections import services
from tusk.core.pg import catalog, ddl
from tusk.core.pg import structure as pg
from tusk.core.pg.structure import Changes, Drop, StructureError
from tusk.tabs import services as open_tabs

from . import forms

READ_ONLY = "This connection is read-only, so its structure can't be changed."
WRONG_DB = "That isn't the database name."
CHECK_AGAIN = "The SQL is different from what you were shown. Check it again."
BLANK_ROWS = 4


def _failure_message(exc: pg.StatementFailed) -> list[str]:
    """What Postgres said, including which objects are in the way."""
    error = exc.error
    if isinstance(error, psycopg.errors.LockNotAvailable):
        return ["The table is in use by another session. Try again in a moment."]
    if isinstance(error, psycopg.errors.QueryCanceled):
        return [
            "It took too long and was cancelled. For a big table, use the SQL editor "
            "with a longer statement_timeout."
        ]
    if error.sqlstate is None:
        raise error from None  # the connection broke: not about this change
    lines = [services.error_message(error)]
    if error.diag.message_detail:
        lines += error.diag.message_detail.splitlines()
    if error.diag.message_hint and not exc.needs_cascade:
        lines.append(error.diag.message_hint)
    return lines


async def _log(request, target: Target, detail: str) -> None:
    await arecord(
        request, Action.STRUCTURE, profile=target.profile, database=target.db, detail=detail
    )


def _redirect(request, url: str):
    if request.htmx:
        response = HttpResponseClientRedirect(url)
        # Let the page know its staged changes are done with (structure.js).
        response["HX-Trigger"] = "tusk:applied"
        return response
    return HttpResponseRedirect(url)


def _confirmed(target: Target, data) -> bool:
    return not target.profile.is_production or data.get("confirm_db", "").strip() == target.db


# --- The structure page ---------------------------------------------------------


@require_http_methods(["GET", "POST"])
@target_view
async def structure(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        info = await ddl.get_structure(conn, rel)
        reason = READ_ONLY if target.profile.read_only else info.not_editable_reason
        page = _Page(request, target, conn, info, reason)
        if request.method == "GET":
            return await page.render()
        if reason:
            return _error(request, target, reason, status=403)
        try:
            page.changes = Changes.from_json(request.POST.get("changes", ""))
            return await page.act()
        except StructureError as exc:
            page.errors = [str(exc)]
            return await page.render()


class _Page:
    """One request to the structure page."""

    def __init__(self, request, target: Target, conn, info: ddl.Structure, reason: str):
        self.request = request
        self.target = target
        self.conn = conn
        self.info = info
        self.reason = reason
        self.changes = Changes()
        self.errors: list[str] = []
        self.failed: int | None = None
        self.confirm_error = ""
        self.close_dialog = False

    async def act(self):
        # "drop column_name": the name is everything after the first space.
        verb, _, arg = self.request.POST.get("do", "").partition(" ")
        action = getattr(self, f"do_{verb}", None) if verb in ACTIONS else None
        if action is None:
            raise StructureError("Unknown action. Reload the page and try again.")
        return await action(arg)

    # Dialogs. "show" opens an empty or prefilled form, the others save it.

    async def do_show(self, what: str):
        title, form, save = self._form(what, None)
        return await self.dialog(title, form, save)

    async def do_save(self, what: str):
        title, form, save = self._form(what, self.request.POST)
        if not form.is_valid():
            return await self.dialog(title, form, save)
        kind, _, arg = what.partition(" ")
        changes = self.changes
        if kind == "table":
            data, rel = form.cleaned_data, self.info.rel
            changes.name = data["name"] if data["name"] != rel.name else None
            changes.comment = data["comment"] if data["comment"] != (rel.comment or "") else None
        elif kind == "column":
            edit = form.edit()
            if edit:
                changes.columns[arg] = edit
            else:
                changes.columns.pop(arg, None)
        elif kind == "added":
            changes.add_columns[self._position(changes.add_columns, arg)] = form.column()
        elif kind == "new-column":
            changes.add_columns.append(form.column())
        elif kind == "new-index":
            changes.add_indexes.append(form.index())
        else:
            changes.add_constraints.append(form.constraint())
        self.close_dialog = True
        return await self.render()

    def _form(self, what: str, data):
        """(title, form, value of its save button) for a dialog."""
        kind, _, arg = what.partition(" ")
        changes, rel = self.changes, self.info.rel
        save = f"save {what}"
        if kind == "table":
            initial = {
                "name": rel.name if changes.name is None else changes.name,
                "comment": (rel.comment or "") if changes.comment is None else changes.comment,
            }
            return "Rename or describe", forms.TableForm(data, initial=initial), save
        if kind == "column":
            col = rel.column(arg)
            if col is None:
                raise StructureError(f"The column {arg} no longer exists.")
            edit = changes.columns.get(arg) or pg.ColumnEdit()
            not_null = col.not_null if edit.not_null is None else edit.not_null
            initial = {
                "name": col.name if edit.name is None else edit.name,
                "type": col.type if edit.type is None else edit.type,
                "using": edit.using,
                "nullable": not not_null,
                "default": (col.default or "") if edit.default is None else edit.default,
                "comment": (col.comment or "") if edit.comment is None else edit.comment,
            }
            form = forms.EditColumnForm(data, column=col, initial=initial)
            return f"Edit column {arg}", form, save
        if kind == "added":
            new = changes.add_columns[self._position(changes.add_columns, arg)]
            initial = {
                "name": new.name,
                "type": new.type,
                "identity": new.identity,
                "nullable": not new.not_null,
                "default": new.default,
                "comment": new.comment,
            }
            return f"Edit new column {new.name}", forms.NewColumnForm(data, initial=initial), save
        if kind == "new-column":
            return "Add column", forms.NewColumnForm(data), save
        if kind == "new-index":
            return "Add index", forms.IndexForm(data), save
        if kind == "new-constraint" and arg in forms.CONSTRAINT_FORMS:
            title, form_class = forms.CONSTRAINT_FORMS[arg]
            return title, form_class(data), save
        raise StructureError("Unknown action. Reload the page and try again.")

    @staticmethod
    def _position(items: list, arg: str) -> int:
        if arg.isascii() and arg.isdigit() and int(arg) < len(items):
            return int(arg)
        raise StructureError("That change is no longer in the list.")

    # Staging without a dialog

    async def do_drop(self, what: str):
        kind, _, name = what.partition(" ")
        if not self.changes.dropped(kind, name):
            self.changes.drops.append(Drop(kind, name))
        if kind == "column":
            self.changes.columns.pop(name, None)
        return await self.render()

    async def do_cascade(self, arg: str):
        drop = self.changes.drops[self._position(self.changes.drops, arg)]
        drop.cascade = not drop.cascade
        return await self.render()

    async def do_undo(self, what: str):
        kind, _, arg = what.partition(" ")
        changes = self.changes
        lists = {
            "added": changes.add_columns,
            "index": changes.add_indexes,
            "constraint": changes.add_constraints,
            "drop": changes.drops,
        }
        if kind == "table":
            changes.name = changes.comment = None
        elif kind == "column":
            changes.columns.pop(arg, None)
        elif kind in lists:
            del lists[kind][self._position(lists[kind], arg)]
        return await self.render()

    async def do_discard(self, _arg: str):
        self.changes = Changes()
        return await self.render()

    async def do_apply(self, _arg: str):
        data, target = self.request.POST, self.target
        if not len(self.changes):
            return await self.render()
        statements = pg.texts(self.conn, pg.plan(self.info, self.changes))
        if data.get("digest") != pg.digest(statements):
            self.errors = [CHECK_AGAIN]
            return await self.render()
        if not _confirmed(target, data):
            self.confirm_error = WRONG_DB
            return await self.render()
        try:
            await pg.apply(self.conn, statements)
        except pg.StatementFailed as exc:
            self.errors = ["Nothing was changed.", *_failure_message(exc)]
            self.failed = exc.index
            return await self.render()
        name = target.table if self.changes.name is None else self.changes.name
        count = len(self.changes)
        changes = "1 change" if count == 1 else f"{count} changes"
        await _log(self.request, target, f"{target.schema}.{target.table}: {changes}")
        messages.success(self.request, f"{changes} applied to {name}.")
        after = Target(target.profile, target.db, target.schema, name)
        if name != target.table:
            await open_tabs.forget_table(await self.request.auser(), target)
        return _redirect(self.request, after.url("structure:structure"))

    # Rendering

    async def dialog(self, title: str, form, save: str):
        names = await ddl.quoted_names(self.conn, self._column_names())
        dialog = {
            "title": title,
            "form": form,
            "save": save,
            "column_names": names,
            "type_names": await ddl.type_names(self.conn),
            "key_targets": await ddl.key_targets(self.conn) if "foreign" in save else [],
        }
        if not self.request.htmx:
            return await self.render(dialog=dialog)
        context = _base(
            self.target,
            dialog=dialog,
            changes_json=self.changes.to_json(),
            url=self.target.url("structure:structure"),
        )
        response = TemplateResponse(self.request, "structure/_dialog.html", context)
        response["HX-Retarget"] = "#structure-dialog"
        response["HX-Reswap"] = "innerHTML"
        return response

    def _column_names(self) -> list[str]:
        """The columns as they'll be when constraints and indexes are added."""
        names = []
        for col in self.info.rel.columns:
            if not self.changes.dropped("column", col.name):
                edit = self.changes.columns.get(col.name)
                names.append(edit.name if edit and edit.name is not None else col.name)
        return names + [c.name for c in self.changes.add_columns]

    async def render(self, dialog: dict | None = None):
        info, changes = self.info, self.changes
        statements: list[str] = []
        if len(changes):
            try:
                statements = pg.texts(self.conn, pg.plan(info, changes))
            except StructureError as exc:
                if str(exc) not in self.errors:
                    self.errors.append(str(exc))
        context = _base(
            self.target,
            rel=info.rel,
            info=info,
            tab="structure",
            url=self.target.url("structure:structure"),
            editable=not self.reason,
            not_editable_reason=self.reason,
            changes=changes,
            changes_json=changes.to_json(),
            columns=self._column_rows(),
            indexes=[(i, self._drop("index", i.name)) for i in info.indexes],
            constraints=[(c, self._drop("constraint", c.name)) for c in info.constraints],
            has_primary_key=any(c.kind == "p" for c in info.constraints),
            statements=statements,
            digest=pg.digest(statements),
            failed=self.failed,
            errors=self.errors,
            confirm_error=self.confirm_error,
            production=self.target.profile.is_production,
            has_drops=bool(changes.drops),
            dialog=dialog,
        )
        if self.request.htmx:
            response = TemplateResponse(self.request, "structure/_structure.html", context)
            if self.close_dialog:
                response["HX-Trigger"] = "tusk:staged"
            return response
        context["sidebar"] = await sidebar_context(
            self.request, self.conn, self.target, open_schema=info.rel.schema
        )
        return TemplateResponse(self.request, "structure/structure.html", context)

    def _drop(self, kind: str, name: str) -> dict | None:
        """A staged drop with its position, for its Undo and Cascade buttons."""
        for index, drop in enumerate(self.changes.drops):
            if drop.kind == kind and drop.name == name:
                return {"index": index, "cascade": drop.cascade}
        return None

    def _column_rows(self) -> list[dict]:
        info = self.info
        references: dict[str, str] = {}
        for key in info.foreign_keys:
            for column, ref in zip(key.columns, key.ref_columns, strict=True):
                references.setdefault(column, f"{key.ref_table}.{ref}")
        rows = []
        for col in info.rel.columns:
            edit = self.changes.columns.get(col.name) or pg.ColumnEdit()

            def now(field, was, edit=edit):
                value = getattr(edit, field)
                return {"value": was if value is None else value, "changed": value is not None}

            rows.append(
                {
                    "col": col,
                    "name": now("name", col.name),
                    "type": now("type", col.type),
                    "not_null": now("not_null", col.not_null),
                    "default": now("default", col.default or ""),
                    "comment": now("comment", col.comment or ""),
                    "changed": bool(edit),
                    "drop": self._drop("column", col.name),
                    "inherited": col.name in info.inherited,
                    "references": references.get(col.name, ""),
                }
            )
        return rows


ACTIONS = {"show", "save", "drop", "cascade", "undo", "discard", "apply"}


# --- Creating a table --------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@target_view
async def create_table(request, target: Target):
    if target.profile.read_only:
        return _error(request, target, READ_ONLY, status=403)
    context = _base(target, production=target.profile.is_production)
    data = request.POST if request.method == "POST" else None
    async with services.connection(target.profile, target.db) as conn:
        if not await catalog.schema_exists(conn, target.schema):
            raise RelationMissing(f"There's no schema called “{target.schema}” in this database.")
        if data is None:
            form = forms.CreateTableForm()
            first = {
                "name": "id",
                "type": "bigint",
                "identity": True,
                "primary_key": True,
                "nullable": False,
            }
            columns = forms.ColumnFormSet(
                initial=[first, *({"nullable": True} for _ in range(BLANK_ROWS - 1))],
                prefix="columns",
            )
        else:
            data = data.copy()
            if data.get("do") == "add-column":
                total = data.get("columns-TOTAL_FORMS", "")
                if total.isascii() and total.isdigit() and int(total) < 200:
                    data[f"columns-{int(total)}-nullable"] = "on"
                    data["columns-TOTAL_FORMS"] = str(int(total) + 1)
            # Every row counts as blank until a name or type is typed, so
            # unused rows (with "Allow NULL" ticked) are skipped.
            _drop_blank_rows(data)
            form = forms.CreateTableForm(data)
            columns = forms.ColumnFormSet(data, prefix="columns")
            if data.get("do") == "add-column":
                form = forms.CreateTableForm(initial=_values(form))
                columns = forms.ColumnFormSet(
                    initial=[_values(f) for f in columns.forms], prefix="columns"
                )
            elif form.is_valid() and columns.is_valid():
                done = await _create(request, target, conn, form, columns, data, context)
                if done:
                    return done
        context |= {"form": form, "columns": columns, "type_names": await ddl.type_names(conn)}
        if request.htmx:
            return TemplateResponse(request, "structure/_create.html", context)
        context["sidebar"] = await sidebar_context(request, conn, target, open_schema=target.schema)
    return TemplateResponse(request, "structure/create.html", context)


def _values(form) -> dict:
    """What was typed in a bound form, to show again without judging it yet."""
    return {name: form[name].value() for name in form.fields}


def _row_is_blank(data, index: int) -> bool:
    return not any(
        data.get(f"columns-{index}-{f}", "").strip() for f in ("name", "type", "default")
    )


def _drop_blank_rows(data) -> None:
    """Untick the boxes of unused rows, so Django sees them as unchanged."""
    total = data.get("columns-TOTAL_FORMS", "")
    if data.get("do") == "add-column" or not (total.isascii() and total.isdigit()):
        return
    data["columns-INITIAL_FORMS"] = "0"
    for index in range(min(int(total), 200)):
        if _row_is_blank(data, index):
            data[f"columns-{index}-nullable"] = "on"
            for name in ("identity", "primary_key"):
                data.pop(f"columns-{index}-{name}", None)


async def _create(request, target: Target, conn, form, columns, data, context: dict):
    """Preview the new table, or make it if the preview was confirmed."""
    used = [f for f in columns.forms if f.has_changed()]
    try:
        statements = pg.texts(
            conn,
            pg.plan_create(
                target.schema,
                form.cleaned_data["name"],
                [f.column() for f in used],
                [f.cleaned_data["name"] for f in used if f.cleaned_data["primary_key"]],
                form.cleaned_data["comment"],
            ),
        )
    except StructureError as exc:
        context["errors"] = [str(exc)]
        return None
    digest = pg.digest(statements)
    context |= {"statements": statements, "digest": digest}
    if data.get("do") != "create":
        return None
    if data.get("digest") != digest:
        context["errors"] = [CHECK_AGAIN]
        return None
    if not _confirmed(target, data):
        context["confirm_error"] = WRONG_DB
        return None
    try:
        await pg.apply(conn, statements)
    except pg.StatementFailed as exc:
        context |= {
            "errors": ["The table wasn't created.", *_failure_message(exc)],
            "failed": exc.index,
        }
        return None
    name = form.cleaned_data["name"]
    await _log(request, target, f"Created {target.schema}.{name}")
    messages.success(request, f"Table {name} created.")
    made = Target(target.profile, target.db, target.schema, name)
    return _redirect(request, made.url("structure:structure"))


# --- Dropping a table --------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@target_view
async def drop_table(request, target: Target):
    """Confirm and drop. CASCADE is only offered once Postgres has listed what
    depends on the table."""
    if target.profile.read_only:
        return _error(request, target, READ_ONLY, status=403)
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        info = await ddl.get_structure(conn, rel)
        cascade = request.method == "POST" and request.POST.get("cascade") == "1"
        statements = pg.texts(conn, pg.plan_drop(info, cascade=cascade))
        context = _base(target, rel=rel, info=info, production=target.profile.is_production)
        if request.method == "POST":
            if request.POST.get("digest") != pg.digest(statements):
                context["errors"] = [CHECK_AGAIN]
            elif not _confirmed(target, request.POST):
                context["confirm_error"] = WRONG_DB
            else:
                try:
                    await pg.apply(conn, statements)
                except pg.StatementFailed as exc:
                    context["errors"] = ["The table wasn't dropped.", *_failure_message(exc)]
                    if exc.needs_cascade:
                        cascade = True
                        statements = pg.texts(conn, pg.plan_drop(info, cascade=True))
                else:
                    await _log(request, target, f"Dropped {rel.schema}.{rel.name}")
                    messages.success(request, f"Table {rel.name} dropped.")
                    await open_tabs.forget_table(await request.auser(), target)
                    parent = Target(target.profile, target.db, target.schema)
                    return HttpResponseRedirect(parent.url("browser:schema"))
        context |= {
            "cascade": cascade,
            "statements": statements,
            "digest": pg.digest(statements),
            "sidebar": await sidebar_context(request, conn, target, open_schema=rel.schema),
        }
    return TemplateResponse(request, "structure/drop.html", context)


# --- DDL ------------------------------------------------------------------------------


@require_GET
@target_view
async def ddl_page(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        rel = await _relation(conn, target)
        text = await ddl.relation_ddl(conn, target.schema, target.table)
        sidebar = await sidebar_context(request, conn, target, open_schema=rel.schema)
    return TemplateResponse(
        request, "structure/ddl.html", _base(target, rel=rel, tab="ddl", ddl=text, sidebar=sidebar)
    )


@require_GET
@target_view
async def object_page(request, target: Target):
    """The CREATE statement of a function, type or sequence."""
    kind = request.GET.get("kind", "")
    name = request.GET.get("name", "")
    arguments = request.GET.get("args", "")
    async with services.connection(target.profile, target.db) as conn:
        text = await ddl.object_ddl(conn, kind, target.schema, name, arguments)
        if text is None:
            raise RelationMissing(
                f"There's nothing called “{name}” to show in “{target.schema}”. "
                "It may have been renamed or dropped."
            )
        sidebar = await sidebar_context(request, conn, target, open_schema=target.schema)
    obj = catalog.DbObject(target.schema, name, kind, arguments)
    return TemplateResponse(
        request, "structure/object.html", _base(target, object=obj, ddl=text, sidebar=sidebar)
    )
