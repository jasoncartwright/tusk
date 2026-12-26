"""The import page's options, and one small form per column of the file."""

from __future__ import annotations

from django import forms

from tusk.core.pg import csvimport
from tusk.core.pg.csvimport import CsvColumn, Format
from tusk.core.pg.structure import NewColumn
from tusk.structure.forms import NameField, SqlField


class UploadForm(forms.Form):
    file = forms.FileField(
        label="CSV file",
        widget=forms.FileInput(attrs={"accept": ".csv,.tsv,.txt,text/csv"}),
    )

    def __init__(self, *args, max_mb: int, **kwargs):
        super().__init__(*args, label_suffix="", **kwargs)
        self.max_mb = max_mb
        self.fields["file"].help_text = (
            f"Comma, semicolon or tab separated text, up to {max_mb:,} MB. "
            "You choose where each column goes next; nothing is imported yet."
        )

    def clean_file(self):
        file = self.cleaned_data["file"]
        if file.size > self.max_mb * 1024 * 1024:
            raise forms.ValidationError(f"Choose a file of at most {self.max_mb:,} MB.")
        return file


class FormatForm(forms.Form):
    delimiter = forms.ChoiceField(label="Separator", choices=csvimport.DELIMITERS)
    encoding = forms.ChoiceField(label="Encoding", choices=csvimport.ENCODINGS)
    nulls = forms.ChoiceField(label="Import as NULL", choices=csvimport.NULLS)
    header = forms.BooleanField(label="The first line holds column names", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, label_suffix="", **kwargs)

    def format(self) -> Format:
        return Format(**self.cleaned_data)


class TableNameForm(forms.Form):
    table = NameField(label="Table name")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, label_suffix="", **kwargs)


class ColumnForm(forms.Form):
    def __init__(self, *args, index: int, source: CsvColumn, **kwargs):
        super().__init__(*args, prefix=f"col{index}", label_suffix="", **kwargs)
        self.index = index
        self.source = source


class TargetForm(ColumnForm):
    """A column of an existing table."""

    target = forms.ChoiceField(required=False)

    def __init__(self, *args, columns: list[tuple[str, str]], **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target"].choices = [("", "Don't import"), *columns]


class NewColumnForm(ColumnForm):
    """A column of a new table."""

    skip = forms.BooleanField(required=False)
    name = NameField()
    type = SqlField(suggestions="type-names")
    primary_key = forms.BooleanField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and self["skip"].value():
            self.fields["name"].required = self.fields["type"].required = False

    def column(self) -> NewColumn:
        data = self.cleaned_data
        return NewColumn(name=data["name"], type=data["type"], not_null=data["primary_key"])
