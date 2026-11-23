"""Model fields for secrets encrypted at rest."""

from django.db import models

from . import crypto


class EncryptedTextField(models.TextField):
    """A text column whose value is sealed with AES-GCM (see tusk.core.crypto).

    In Python the attribute holds the plaintext; in the database it holds a
    ``tusk1$...`` token bound to ``<app_label>.<model>.<field>``. Empty and
    NULL values are stored as-is, so "no secret saved" stays visible without
    decrypting anything.

    Never render these values into templates or forms: secrets are write-only.
    """

    description = "Text encrypted with AES-GCM"

    def contribute_to_class(self, cls, name, *args, **kwargs):
        super().contribute_to_class(cls, name, *args, **kwargs)
        self.purpose = f"{cls._meta.label_lower}.{self.name}"

    def from_db_value(self, value, expression, connection):
        if value is None or value == "":
            return value
        return crypto.decrypt(value, purpose=self.purpose)

    def to_python(self, value):
        return value

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value is None or value == "":
            return value
        return crypto.encrypt(value, purpose=self.purpose)

    def formfield(self, **kwargs):
        # Write-only in forms: never render the stored secret back to the browser.
        from django import forms

        defaults = {
            "form_class": forms.CharField,
            "widget": forms.PasswordInput(render_value=False),
            "strip": False,
        }
        defaults.update(kwargs)
        return super().formfield(**defaults)

    def value_to_string(self, obj):
        # Keep secrets out of dumpdata / serializers.
        return ""

    def get_internal_type(self):
        return "TextField"


def encrypted_fields():
    """Yield (model, field) for every EncryptedTextField in installed apps."""
    from django.apps import apps

    for model in apps.get_models():
        for field in model._meta.concrete_fields:
            if isinstance(field, EncryptedTextField):
                yield model, field
