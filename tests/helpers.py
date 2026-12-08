"""Shared test setup that is not a fixture."""

import sqlite3
from functools import cache
from uuid import UUID

from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import PoolProxiedConnection, StaticPool

from app.db.crud import InterviewDataBase
from app.db.tables import Base


def _sqlite(connection: PoolProxiedConnection) -> sqlite3.Connection:
    driver = connection.driver_connection
    assert isinstance(driver, sqlite3.Connection)
    return driver


@cache
def _schema() -> tuple[Engine, sqlite3.Connection]:
    """A database `create_all` built, once per process. The engine is kept
    with its connection: the pool closes the connection when it goes."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return engine, _sqlite(engine.raw_connection())


def create_schema(engine: Engine) -> None:
    """`Base.metadata.create_all(engine)`, copied from a database built once.

    create_all issues a statement per table and index, about 13ms; SQLite's
    backup API copies the finished database in about 0.5ms, which most tests
    pay. The copy replaces whatever the database held, so call it on a new
    one, as create_all was. What lives on a connection rather than in the
    database -- pragmas, functions like `app_now` -- is not copied and stays
    the engine's own.
    """
    _, schema = _schema()
    with engine.connect() as connection:
        schema.backup(_sqlite(connection.connection))


def ask_first_question(database: InterviewDataBase, project_id: UUID) -> None:
    """Give a new project's one question text. It starts empty, for its
    editor to discover the question settings on, and neither a save nor a
    publish accepts an empty question."""
    guide = database.projects.get_guide(project_id)
    guide.question_sections[0].questions[0].main_question["EN"] = "Asked"
    database.projects.update_guide(project_id, guide)
