"""Which message answers which survey question, and what counts as an answer.

One rule, shared by every reader: the answer is the respondent message right
after its question (`message_id + 1`), unless a condition skipped the
question; a control token, a skip token or nothing at all is no answer.
"""

from dataclasses import dataclass

import pytest

from ainterviewer.interview_guides import SurveyItem
from ainterviewer.interview_guides.survey_items import RadioItem
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageRole, MessageType
from app.db.search.survey_answers import is_answer, survey_items_by_answer

ITEM = RadioItem.model_validate({"type": "radio", "options": ["Yes", "No"]})


@dataclass
class Turn:
    message_id: int
    role: MessageRole
    survey_item: SurveyItem | None = None
    skipped_by_condition: bool = False


def test_an_answer_takes_the_item_of_the_question_before_it():
    turns = [
        Turn(1, MessageRole.ASSISTANT, ITEM),
        Turn(2, MessageRole.USER),
        # A probe has no item, so its answer has none either.
        Turn(3, MessageRole.ASSISTANT),
        Turn(4, MessageRole.USER),
    ]
    assert survey_items_by_answer(reversed(turns)) == {2: ITEM}


def test_a_skipped_question_lends_its_item_to_nothing():
    turns = [
        Turn(1, MessageRole.ASSISTANT, ITEM, skipped_by_condition=True),
        Turn(2, MessageRole.USER),
    ]
    assert survey_items_by_answer(turns) == {}


def test_a_question_left_unanswered_pairs_with_nothing():
    turns = [Turn(1, MessageRole.ASSISTANT, ITEM), Turn(2, MessageRole.ASSISTANT)]
    assert survey_items_by_answer(turns) == {}


@pytest.mark.parametrize(
    ("content", "message_type", "expected"),
    [
        ("Yes", MessageType.TEXT, True),
        ("  ", MessageType.TEXT, False),
        (CustomToken.skip_question.value, MessageType.TEXT, False),
        (f" {CustomToken.end_of_interview.value}\n", MessageType.TEXT, False),
        ("Yes", MessageType.CUSTOM_TOKEN, False),
    ],
)
def test_what_counts_as_an_answer(content, message_type, expected):
    assert is_answer(content, message_type) is expected
