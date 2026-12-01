"""What every SQLite connection gets: pragmas, functions and extensions.

All of it is per-connection state, so it is applied through SQLAlchemy's
`connect` event and has to be registered on every engine that opens the
database -- the app's (`app/dependencies.py`), Alembic's, a test's.
`register_sqlite` does all of it; Alembic deliberately takes only
`register_trigger_functions`, so that it runs with foreign keys off (see
`pragmas`).
"""

from sqlalchemy import Engine

from ..triggers import register_trigger_functions
from .pragmas import register_pragmas
from .regexp import register_regexp
from .vector import register_vector_extension


def register_sqlite(engine: Engine, *, enforce_foreign_keys: bool = True) -> None:
    """Register everything a connection of `engine` needs.

    A no-op on other dialects.
    """
    if engine.dialect.name != "sqlite":
        return
    register_vector_extension(engine)
    register_pragmas(engine, enforce_foreign_keys=enforce_foreign_keys)
    register_regexp(engine)
    register_trigger_functions(engine)
