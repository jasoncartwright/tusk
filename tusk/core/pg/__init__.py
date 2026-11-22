"""Services that talk to *target* PostgreSQL servers.

Everything here uses psycopg 3 directly, never the Django ORM, and builds SQL
only with ``psycopg.sql`` composition. Modules in this package have no views
and no Django request objects, so they are easy to unit test against real
servers (see tests/test_pg_session.py).
"""
