"""An interview's transcript as the partner API serves it.

The same reading of messages the transcript exports make
(`app/services/exports/transcripts.py`): system messages and questions a
condition skipped are left out, as the respondent never saw them; guide
markup becomes plain text; an encoded survey answer is described. What
differs is the shape: each turn names its question by id rather than by
position, because a partner compares interviews, and positions differ
between them (AGENTS.md, "Rows belong to questions, not positions").
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.interview_guides.survey_items import (
    CheckboxItem,
    LikertGridItem,
    ListItem,
    RankingItem,
    split_checkbox_answer,
)
from ainterviewer.types import MessageRole

from ...db.search.survey_answers import survey_items_by_answer
from ...db.tables import InterviewTable, MessageTable
from ...schemas.partner import PartnerSurveyAnswer, PartnerTranscriptPublic, PartnerTurn
from ..exports import markup


def _questions(guide: InterviewGuide) -> dict[UUID, str]:
    return {
        question.id: question.main_question
        for section in guide.question_sections
        for question in section.questions
    }


def _survey(item: Any, answer: str) -> PartnerSurveyAnswer:
    options = [str(option) for option in getattr(item, "options", None) or []]
    if isinstance(item, CheckboxItem):
        chosen = split_checkbox_answer(answer, options)
    elif isinstance(item, (ListItem, RankingItem)):
        chosen = item.parse_answer(answer)
    elif isinstance(item, LikertGridItem):
        # One rating per row: `content` describes them, "row: option".
        chosen = []
    elif options:
        chosen = [answer.strip()] if answer.strip() else []
    else:
        chosen = []
    return PartnerSurveyAnswer(item_type=str(item.type), options=options, chosen=chosen)


def build_transcript(
    interview: InterviewTable, messages: Sequence[MessageTable]
) -> PartnerTranscriptPublic:
    questions = _questions(interview.interview_guide)
    answered_items = survey_items_by_answer(messages)
    turns: list[PartnerTurn] = []
    for message in sorted(messages, key=lambda m: m.message_id):
        if message.role == MessageRole.SYSTEM or message.skipped_by_condition:
            continue
        is_respondent = message.role == MessageRole.USER
        # Guide markup is the interviewer's; a respondent's `<b>` is text.
        spans = markup.parse(message.content, markup=not is_respondent)
        # Control tokens (`<|endofprobe|>`) steer the interview; a declined
        # answer is nothing but one.
        text = "".join(span.text for span in spans if not span.token).strip()
        item = answered_items.get(message.message_id) if is_respondent else None
        if not text and not is_respondent:
            continue
        survey = None
        if item is not None and text:
            survey = _survey(item, text)
            text = item.describe_answer(text)
        turns.append(
            PartnerTurn(
                role="respondent" if is_respondent else "interviewer",
                content=text,
                created_at=message.created_at,
                section_id=message.section_id,
                question_id=message.question_id,
                question=(
                    questions.get(message.question_id)
                    if message.question_id is not None
                    else None
                ),
                skipped=is_respondent and not text,
                survey=survey,
            )
        )
    return PartnerTranscriptPublic(
        interview_id=interview.id, language=interview.language, turns=turns
    )
