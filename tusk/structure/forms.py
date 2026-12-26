"""The structure page's dialogs and the new table form.

Forms only check that each piece of SQL is self-contained (see
``structure.fragment``). Whether a type exists or a default fits is for
Postgres to say when the change is applied.
"""

from __future__ import annotations

from django import forms

from tusk.core.pg import structure as pg
from tusk.core.pg.structure import StructureError


class NameField(forms.CharField):
    """A Postgres name. Spaces are kept: they can be part of a name."""

    def __init__(self, **kwargs):
        super().__init__(strip=False, max_length=200, **kwargs)
        self.widget.attrs.update(spellcheck="false", autocomplete="off", autocapitalize="none")

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return value
        try:
            return pg.check_name(value)
        except StructureError as exc:
            raise forms.ValidationError(str(exc)) from None


class SqlField(forms.CharField):
    """One self-contained piece of SQL."""

    def __init__(self, *, commas: bool = False, suggestions: str = "", **kwargs):
        super().__init__(max_length=pg.MAX_FRAGMENT, **kwargs)
        self.commas = commas
        self.widget.attrs.update(
            {
                "spellcheck": "false",
                "autocomplete": "off",
                "autocapitalize": "none",
                "class": "sql-input",
            }
        )
        if suggestions:
            self.widget.attrs["list"] = suggestions

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return value
        try:
            return pg.fragment(value, commas=self.commas)
        except StructureError as exc:
            raise forms.ValidationError(str(exc)) from None


class StructureForm(forms.Form):
    def __init__(self, *args, **kwargs):
        # The dialog can share a page with other forms.
        kwargs.setdefault("auto_id", "sf-%s")
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        # The dialog opens ready to type in, not on its Close button.
        next(iter(self.fields.values())).widget.attrs["autofocus"] = True


class TableForm(StructureForm):
    name = NameField(label="Name")
    comment = forms.CharField(
        label="Comment", required=False, max_length=5000, widget=forms.Textarea(attrs={"rows": 2})
    )


class NewColumnForm(StructureForm):
    name = NameField(label="Name")
    type = SqlField(label="Type", suggestions="type-names")
    identity = forms.BooleanField(
        label="Number new rows automatically",
        required=False,
        help_text="Makes an identity column. The type must be smallint, integer or bigint.",
    )
    nullable = forms.BooleanField(label="Allow NULL", required=False, initial=True)
    default = SqlField(
        label="Default",
        required=False,
        help_text="A value or expression as SQL, such as 0, 'new' or now().",
    )
    comment = forms.CharField(label="Comment", required=False, max_length=5000)

    def clean(self):
        data = super().clean()
        if data.get("identity") and data.get("default"):
            self.add_error("default", "A column that numbers itself can't have a default as well.")
        return data

    def column(self) -> pg.NewColumn:
        data = self.cleaned_data
        return pg.NewColumn(
            name=data["name"],
            type=data["type"],
            not_null=not data["nullable"],
            default=data["default"],
            identity=data["identity"],
            comment=data["comment"],
        )


class EditColumnForm(StructureForm):
    name = NameField(label="Name")
    type = SqlField(label="Type", suggestions="type-names")
    using = SqlField(
        label="Convert existing values with",
        required=False,
        help_text="Only needed when Postgres can't convert to the new type by itself. "
        "An expression, such as price::integer.",
    )
    nullable = forms.BooleanField(label="Allow NULL", required=False)
    default = SqlField(
        label="Default",
        required=False,
        help_text="A value or expression as SQL. Leave it empty for no default.",
    )
    comment = forms.CharField(label="Comment", required=False, max_length=5000)

    def __init__(self, *args, column, **kwargs):
        super().__init__(*args, **kwargs)
        self.column = column
        if column.generated:
            for name in ("type", "using", "nullable", "default"):
                del self.fields[name]
        elif column.identity:
            for name in ("nullable", "default"):
                del self.fields[name]

    def edit(self) -> pg.ColumnEdit:
        """What differs from the column as it is now."""
        data, col = self.cleaned_data, self.column
        edit = pg.ColumnEdit()
        if data["name"] != col.name:
            edit.name = data["name"]
        if data.get("type", col.type) != col.type:
            edit.type = data["type"]
            edit.using = data["using"]
        if "nullable" in data and data["nullable"] == col.not_null:
            edit.not_null = not data["nullable"]
        if "default" in data and data["default"] != (col.default or ""):
            edit.default = data["default"]
        if data["comment"] != (col.comment or ""):
            edit.comment = data["comment"]
        return edit


class IndexForm(StructureForm):
    columns = SqlField(
        label="Columns",
        commas=True,
        suggestions="column-names",
        help_text="In order, separated by commas. Expressions work too, "
        "such as lower(email) or created_at DESC.",
    )
    unique = forms.BooleanField(label="Unique", required=False)
    method = forms.ChoiceField(label="Method", choices=[(m, m) for m in pg.INDEX_METHODS])
    where = SqlField(
        label="Only rows where",
        required=False,
        help_text="Makes a smaller index over the rows that match a condition.",
    )
    name = NameField(label="Name", required=False, help_text="Leave empty to let Postgres pick.")

    def index(self) -> pg.NewIndex:
        return pg.NewIndex(**self.cleaned_data)


class ConstraintForm(StructureForm):
    kind = ""
    name = NameField(label="Name", required=False, help_text="Leave empty to let Postgres pick.")

    def constraint(self) -> pg.NewConstraint:
        return pg.NewConstraint(kind=self.kind, **self.cleaned_data)


class KeyForm(ConstraintForm):
    body = SqlField(
        label="Columns",
        commas=True,
        suggestions="column-names",
        help_text="Separated by commas.",
    )
    field_order = ("body", "name")


class PrimaryKeyForm(KeyForm):
    kind = "primary"


class UniqueForm(KeyForm):
    kind = "unique"


class CheckForm(ConstraintForm):
    kind = "check"
    body = SqlField(
        label="Condition",
        help_text="What must be true for every row, such as price >= 0.",
    )
    field_order = ("body", "name")


class ForeignKeyForm(ConstraintForm):
    kind = "foreign"
    body = SqlField(
        label="Columns",
        commas=True,
        suggestions="column-names",
        help_text="The columns in this table, separated by commas.",
    )
    references = SqlField(
        label="Refers to",
        suggestions="key-targets",
        help_text="A table and its key, such as public.customers (id).",
    )
    on_delete = forms.ChoiceField(
        label="When the row it refers to is deleted",
        required=False,
        choices=list(pg.ON_DELETE.items()),
    )
    field_order = ("body", "references", "on_delete", "name")


CONSTRAINT_FORMS = {
    "foreign": ("Add foreign key", ForeignKeyForm),
    "unique": ("Add unique constraint", UniqueForm),
    "check": ("Add check", CheckForm),
    "primary": ("Add primary key", PrimaryKeyForm),
}


class CreateTableForm(StructureForm):
    name = NameField(label="Name")
    comment = forms.CharField(label="Comment", required=False, max_length=5000)


class TableColumnForm(NewColumnForm):
    """One row of the new table form."""

    primary_key = forms.BooleanField(label="Primary key", required=False)

    def __init__(self, *args, **kwargs):
        kwargs.pop("auto_id", None)
        super().__init__(*args, auto_id="nt-%s", **kwargs)
        del self.fields["comment"]
        del self.fields["name"].widget.attrs["autofocus"]
        for field in self.fields.values():
            field.help_text = ""

    def column(self) -> pg.NewColumn:
        self.cleaned_data.setdefault("comment", "")
        return super().column()


ColumnFormSet = forms.formset_factory(
    TableColumnForm, extra=0, max_num=200, absolute_max=200, validate_max=True
)
