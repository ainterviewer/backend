"""Replaying a stored interview to a respondent who reconnects."""

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import MessageRole, MessageType

from ....schemas.interviews import MessagePublic
from ..schemas import (
    ControlFrame,
    HistoryFrame,
    MessageFrame,
    SecurityFrame,
    ServerFrame,
)


def _can_skip(message: MessagePublic, interview_guide: InterviewGuide | None) -> bool:
    """Whether the guide lets the respondent skip the question `message` asks.

    Not stored on the message, so read off the interview's own guide, whose
    positions are the ones the message was asked at. Anything that is not a
    guide question (or a guide it cannot be found in) keeps the default.
    """
    if (
        interview_guide is None
        or message.section is None
        or message.main_question is None
    ):
        return True
    try:
        section = interview_guide.question_sections[message.section]
        return section.questions[message.main_question].can_skip
    except IndexError:
        return True


def _as_modal(message: MessagePublic, interview_guide: InterviewGuide | None) -> bool:
    """Whether `message` is a timed message the guide shows in a modal.

    Not stored on the message, so read off the interview's own guide by the
    timed message's id.
    """
    if interview_guide is None or message.timed_message_id is None:
        return False
    return any(
        timed.id == message.timed_message_id and timed.as_modal
        for timed in interview_guide.timed_messages or []
    )


def replay_history(
    interview_history: list[MessagePublic],
    interview_guide: InterviewGuide | None = None,
) -> tuple[list[ServerFrame], bool]:
    """The frames that replay an interview's stored messages to a reconnecting
    client, and whether the interview goes on from there or has ended.

    The last message, the one the interview is waiting on, goes out live, so it
    carries the question's `can_skip` from `interview_guide`, and an
    intervention still waiting on the respondent opens its modal again."""
    frames: list[ServerFrame] = []
    continue_from_history = True

    # A survey question goes out with its item, and its answer as stored
    # (a grid's JSON included): the client pairs the two and draws the
    # answered item read-only, the way it looked when it was answered.
    for message in interview_history[:-1]:
        # NOTE: Why did we skip these in the first place?
        # if message.content in CustomTokens:
        #     continue

        # An override answer was given in the intervention's modal, never in
        # the chat.
        # A timed message shown in a modal never joined the chat, and the
        # respondent closed it already.
        if (
            message.skipped_by_condition
            or message.message_type == MessageType.SECURITY_OVERRIDE
            or _as_modal(message, interview_guide)
        ):
            continue

        frames.append(
            HistoryFrame(
                content=message.content,
                role=message.role,
                message_id=message.message_id,
                feedback=message.feedback,
                image=message.image,
                survey_item=message.survey_item,
                security_intervention=message.security_intervention,
            )
        )

    if (last_message := interview_history[-1]).message_type == (
        MessageType.SECURITY_OVERRIDE
    ):
        pass
    elif last_message.role == "user":
        frames.append(
            HistoryFrame(
                content=last_message.content,
                role=last_message.role,
                message_id=last_message.message_id,
            )
        )
    elif last_message.content == CustomToken.end_of_interview:
        frames.append(ControlFrame(action="end"))
        continue_from_history = False
    elif last_message.content in CustomToken:
        pass
    else:
        frames.append(_live(last_message, interview_guide))

    return frames, continue_from_history


def _live(
    message: MessagePublic,
    interview_guide: InterviewGuide | None,
) -> MessageFrame | SecurityFrame:
    """`message` as it went out when it was first sent: a security
    intervention opens its modal again."""
    if (intervention := message.security_intervention) is not None:
        return SecurityFrame(
            message_id=message.message_id,
            content=message.content,
            action=intervention.action,
            respondent_override=intervention.respondent_override,
        )

    return MessageFrame(
        content=message.content,
        message_id=message.message_id,
        can_answer=message.can_answer,
        can_skip=_can_skip(message, interview_guide),
        feedback=message.feedback,
        image=message.image,
        survey_item=message.survey_item,
        timed=message.timed_message_id is not None,
        as_modal=_as_modal(message, interview_guide),
    )


def resume_message(
    interview_history: list[MessagePublic],
    interview_guide: InterviewGuide | None = None,
) -> MessageFrame | SecurityFrame | None:
    """What a client that reconnects with the chat still on screen is sent:
    the message the interview is waiting on the respondent to answer, or
    nothing when it is not waiting on them.

    The history is not replayed to such a client, so this is how it learns
    whose turn it is. A question it missed during the drop shows up; one it
    already has tells it that its answer never arrived, and to take one
    again. When the interview is not waiting, it goes on by itself and what
    it sends next sets the turn."""
    if not interview_history:
        return None
    last = interview_history[-1]

    if (
        last.role != MessageRole.ASSISTANT
        or last.message_type == MessageType.SECURITY_OVERRIDE
        or last.skipped_by_condition
        or last.content in CustomToken
        or _as_modal(last, interview_guide)
    ):
        return None

    if last.security_intervention is not None:
        # Waits only on one the respondent may override, and has not.
        waiting = last.security_intervention.respondent_override
    else:
        # Outside the guide's structure (a timed message) or taking no
        # answer, the interview moves on without the respondent.
        waiting = (
            last.can_answer
            and last.section is not None
            and last.main_question is not None
        )

    return _live(last, interview_guide) if waiting else None
