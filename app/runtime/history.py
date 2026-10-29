from collections.abc import Iterable
from typing import Any

from ainterviewer.interview_guides.history import HistoryRecord


def history_records(messages: Iterable[Any]) -> list[HistoryRecord]:
    """Stored messages -- rows or `MessagePublic`s -- as the engine reads them
    back, to resume an interview or rebuild its chunks."""
    return [
        HistoryRecord.model_validate(message, from_attributes=True)
        for message in messages
    ]
