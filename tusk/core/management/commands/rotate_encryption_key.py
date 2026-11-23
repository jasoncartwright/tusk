from django.core.management.base import BaseCommand
from django.db import connection, transaction

from tusk.core import crypto
from tusk.core.fields import encrypted_fields


class Command(BaseCommand):
    help = (
        "Re-encrypt every stored secret with the first key in FIELD_ENCRYPTION_KEY. "
        "Put the new key first (keeping the old one after a comma), run this, "
        "then remove the old key."
    )

    def handle(self, *args, **options):
        current = crypto.get_keys()[0].id
        total = 0
        with transaction.atomic():
            for model, field in encrypted_fields():
                for pk, token in _raw_tokens(model, field):
                    if not crypto.needs_rotation(token):
                        continue
                    plaintext = crypto.decrypt(token, purpose=field.purpose)
                    # update() runs get_prep_value, which seals with the current key.
                    model._base_manager.filter(pk=pk).update(**{field.attname: plaintext})
                    total += 1
        self.stdout.write(f"Re-encrypted {total} value(s) with key {current}.")


def _raw_tokens(model, field):
    """(pk, stored token) pairs, read without from_db_value decrypting them."""
    quote = connection.ops.quote_name
    table = quote(model._meta.db_table)
    column = quote(field.column)
    pk_column = quote(model._meta.pk.column)
    sql = (
        f"SELECT {pk_column}, {column} FROM {table} "  # noqa: S608 (identifiers quoted)
        f"WHERE {column} IS NOT NULL AND {column} <> ''"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()
