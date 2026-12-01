"""Loading the sqlite-vector extension on every connection.

Nothing calls the extension's functions at present: search is an exact scan
in `EmbeddingRepository.search`, because `vector_quantize_scan` returns a
global top-k that cannot be filtered by project. It stays loaded for the day
one project outgrows the scan and an ANN index goes behind that method.
"""

import importlib.resources
import logging

from sqlalchemy import Engine, event

logger = logging.getLogger(__name__)


def _load_vector_extension(dbapi_connection, _connection_record) -> None:
    try:
        ext_path = importlib.resources.files("sqlite_vector.binaries") / "vector"
        dbapi_connection.enable_load_extension(True)
        dbapi_connection.load_extension(str(ext_path))
        dbapi_connection.enable_load_extension(False)
    except Exception:
        logger.exception("Failed to load the sqlite-vector extension")


def register_vector_extension(engine: Engine) -> None:
    """Load the sqlite-vector extension on every new connection of `engine`."""
    event.listen(engine, "connect", _load_vector_extension)
