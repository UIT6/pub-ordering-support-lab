"""Short-lived database connections for synchronous FastAPI handlers.

libpq reads PGHOST, PGDATABASE, PGUSER and PGPASSWORD from the environment.
The application role only has permissions on Tabs business tables.
"""

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        connect_timeout=3,
        options="-c statement_timeout=5000 -c lock_timeout=3000",
        row_factory=dict_row,
    )
