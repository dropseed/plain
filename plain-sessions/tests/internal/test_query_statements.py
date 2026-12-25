"""The SQL SessionStore.save() emits, pinned statement by statement.

Saving a new session is one INSERT, and saving an existing one is one
`UPDATE ... RETURNING`. It is not an upsert, which would bring back a session
that another request ended. These pin the statement list so a regression to a
read-then-write shape shows up as a failing test rather than as extra round
trips in production.

The SAVEPOINT / RELEASE SAVEPOINT statements come from create()'s own
`transaction.atomic()` nesting inside the transaction every test runs in.
"""

import concurrent.futures
import threading
from datetime import timedelta

from plain.postgres.connection import DatabaseConnection
from plain.postgres.db import _db_conn, get_connection
from plain.postgres.sources import DirectSource
from plain.postgres.testing import capture_queries, isolated_db
from plain.sessions.core import SessionStore
from plain.sessions.models import Session
from plain.utils import timezone


def test_new_session_save_is_one_insert() -> None:
    store = SessionStore()
    store["a"] = 1

    with capture_queries() as queries:
        store.save()

    sql = queries.sql_statements()
    assert len(sql) == 4
    # _get_new_session_key() checks the key it minted isn't already taken.
    assert sql[0].startswith("SELECT")
    assert sql[1].startswith("SAVEPOINT")
    assert sql[2].startswith('INSERT INTO "plainsessions_session"')
    assert "ON CONFLICT" not in sql[2]
    assert sql[3].startswith("RELEASE SAVEPOINT")


def test_resaving_a_session_is_one_update() -> None:
    store = SessionStore()
    store["a"] = 1
    store.save()

    reopened = SessionStore(store.session_key)
    reopened["a"] = 2  # loads the row, before we start capturing

    with capture_queries() as queries:
        reopened.save()

    sql = queries.sql_statements()
    assert len(sql) == 1
    assert sql[0].startswith('UPDATE "plainsessions_session"')
    assert "RETURNING" in sql[0]


def test_resaving_a_session_does_not_change_created_at() -> None:
    store = SessionStore()
    store["a"] = 1
    store.save()

    reopened = SessionStore(store.session_key)
    reopened["a"] = 2

    with capture_queries() as queries:
        reopened.save()

    update = next(s for s in queries.sql_statements() if s.startswith("UPDATE"))
    set_clause = update.split(" SET ")[1].split(" WHERE ")[0]
    assert '"expires_at"' in set_clause
    assert '"session_data"' in set_clause
    assert '"created_at"' not in set_clause


@isolated_db
def test_concurrent_saves_of_one_session_key_write_one_row() -> None:
    """Eight requests carrying the same session cookie, saving at once.

    One statement per save, so there is no read-then-write window for a second
    writer to slip into. Each thread needs its own connection: the connection
    ContextVar does not cross thread boundaries.
    """
    workers = 8
    session_key = "y" * 32
    Session(
        session_key=session_key,
        session_data={"seed": True},
        expires_at=timezone.now() + timedelta(days=14),
    ).create()

    config = get_connection().settings_dict
    barrier = threading.Barrier(workers)
    errors: list[str] = []

    def save_concurrently(i: int) -> None:
        connection = DatabaseConnection(DirectSource(config))
        _db_conn.set(connection)
        try:
            store = SessionStore(session_key)
            store[f"w{i}"] = i
            barrier.wait()
            store.save()
        except Exception as e:
            errors.append(repr(e))
        finally:
            connection.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(save_concurrently, range(workers)))

    assert errors == []
    assert Session.query.filter(session_key=session_key).count() == 1
