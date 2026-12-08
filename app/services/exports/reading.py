"""Reading an interview's messages as the respondent saw them.

The transcript exports (`transcripts.py`) and the partner API
(`app/services/partner/transcripts.py`) lay a transcript out differently,
but what it holds is decided once, here: which messages count, how their
text reads, and which survey answer each one gives. What an answer chose is
the item's to say (`SurveyItem.chosen_options`). Two copies of these
rules would let a Word file and the API disagree about what was said.
"""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

from ainterviewer.interview_guides import SurveyItem
from ainterviewer.types import MessageRole

from ...db.search.survey_answers import survey_items_by_answer
from . import markup
from .markup import Span

# Characters XML 1.0 forbids. python-docx raises on them, and they mean
# nothing in a transcript anyway.
_XML_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean(text: str) -> str:
    return _XML_INVALID.sub("", text)


class Message(Protocol):
    message_id: int
    role: MessageRole
    content: str
    survey_item: SurveyItem | None
    skipped_by_condition: bool


@dataclass(frozen=True)
class ReadMessage[M: Message]:
    message: M
    is_participant: bool
    #: The message's text, with a survey answer described ("1. Price") and
    #: guide markup parsed. A participant's markup is text they typed.
    spans: list[Span]
    #: The survey item the message answers, and the answer as stored, for
    #: `SurveyItem.chosen_options`.
    item: SurveyItem | None = None
    answer: str | None = None

    @property
    def token(self) -> str | None:
        """The control token's label, when the message is nothing but one: a
        probe ending, or a participant declining a question."""
        return markup.only_token(self.spans)

    @property
    def text(self) -> str:
        """Plain text, with control tokens left out."""
        return "".join(span.text for span in self.spans if not span.token).strip()


def read_messages[M: Message](messages: Iterable[M]) -> Iterator[ReadMessage[M]]:
    """The messages the participant saw, in order. System messages and
    questions a condition skipped past are left out: they never saw
    either."""
    ordered = sorted(messages, key=lambda message: message.message_id)
    answered_items = survey_items_by_answer(ordered)
    for message in ordered:
        if message.role == MessageRole.SYSTEM or message.skipped_by_condition:
            continue
        is_participant = message.role == MessageRole.USER
        content = clean(message.content.strip())
        item = answered_items.get(message.message_id) if is_participant else None
        answer = None
        if item is not None:
            # A structured answer is stored encoded (a grid's as JSON keyed by
            # row id); a reader wants it described.
            answer, content = content, clean(item.describe_answer(content))
        yield ReadMessage(
            message=message,
            is_participant=is_participant,
            spans=markup.parse(content, markup=not is_participant),
            item=item,
            answer=answer,
        )


def item_options(item: SurveyItem) -> list[str]:
    """The options a survey item offered, in the order it showed them; a
    grid's are its scale. Empty for an item answered by value."""
    return [str(option) for option in getattr(item, "options", None) or []]
