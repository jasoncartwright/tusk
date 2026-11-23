"""SQL composition helpers for queries sent with parameters.

psycopg looks for ``%s`` placeholders in the *whole* query text, including
inside quoted identifiers. A table called ``per%cent`` would make the query
fail, and one called ``x %s`` would steal a parameter. :class:`Ident` doubles
``%`` in the quoted name, which psycopg turns back into a single ``%`` when it
merges parameters.

Rule: a query built with :class:`Ident` must always be executed with a
parameter sequence, even an empty one (``[]``), never with ``None``. For SQL
text that is shown to the user rather than executed (exports, previews), use
plain ``sql.Identifier``.
"""

from psycopg import sql
from psycopg.abc import AdaptContext


class Ident(sql.Identifier):
    """``sql.Identifier`` that is safe in a query executed with parameters."""

    def as_bytes(self, context: AdaptContext | None = None) -> bytes:
        return super().as_bytes(context).replace(b"%", b"%%")
