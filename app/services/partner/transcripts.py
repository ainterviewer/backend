"""An interview's transcript as the partner API serves it.

What the transcript holds is the exports' reading of the messages
(`app/services/exports/reading.py`); only the shape is the API's own. Each
turn names its question by id rather than by position, because a partner
compares interviews, and positions differ between them (AGENTS.md, "Rows
belong to questions, not positions").
"""

from collections.abc import Sequence

from ...db.tables import InterviewTable, MessageTable
from ...schemas.partner import PartnerSurveyAnswer, PartnerTranscriptPublic, PartnerTurn
from ..exports.reading import chosen_options, item_options, read_messages


def build_transcript(
    interview: InterviewTable, messages: Sequence[MessageTable]
) -> PartnerTranscriptPublic:
    questions = {
        question.id: question.main_question
        for section in interview.interview_guide.question_sections
        for question in section.questions
    }
    turns: list[PartnerTurn] = []
    for read in read_messages(messages):
        # An interviewer's control tokens steer the interview; a declined
        # answer is nothing but one.
        if not read.text and not read.is_participant:
            continue
        message = read.message
        survey = None
        if read.item is not None and read.answer is not None and read.text:
            survey = PartnerSurveyAnswer(
                item_type=str(read.item.type),
                options=item_options(read.item),
                chosen=chosen_options(read.item, read.answer),
            )
        turns.append(
            PartnerTurn(
                role="respondent" if read.is_participant else "interviewer",
                content=read.text,
                created_at=message.created_at,
                section_id=message.section_id,
                question_id=message.question_id,
                question=(
                    None
                    if message.question_id is None
                    else questions.get(message.question_id)
                ),
                skipped=read.is_participant and not read.text,
                survey=survey,
            )
        )
    return PartnerTranscriptPublic(
        interview_id=interview.id, language=interview.language, turns=turns
    )
