"""The survey responses export: a row per interview, a column per survey item.

Built on a real in-memory database, so what is tested is the route's path:
the answers as `answer_rows` reads them, the question ids as
`get_guide_question_ids` reads them, and the table made of both.
"""

import datetime
import io
import json
import uuid
import zipfile
from zoneinfo import ZoneInfo

import polars as pl
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.interview_guides.survey_items import (
    CheckboxItem,
    RadioItem,
    SliderItem,
)
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import InterviewStatus, MessageRole
from app.db.repositories.interview import InterviewRepository, _question_ids
from app.db.search.survey_answers import answer_rows
from app.db.sqlite.regexp import register_regexp
from app.db.tables import Base, InterviewTable, MessageTable
from app.schemas.interviews import InterviewSummaryPublic
from app.services.exports.survey import (
    Respondent,
    export_survey_responses,
    survey_table,
)
from app.types import ExternalParam, InterviewType

PROJECT = uuid.uuid4()
UTC = ZoneInfo("UTC")
STARTED = datetime.datetime(2026, 9, 8, 10, 48, tzinfo=datetime.UTC)

GENDER = RadioItem.model_validate({"type": "radio", "options": ["Female", "Male"]})
GENDER_DA = RadioItem.model_validate({"type": "radio", "options": ["Kvinde", "Mand"]})
SATISFACTION = SliderItem.model_validate({"type": "slider", "min": 0, "max": 10})
FRUIT = CheckboxItem.model_validate(
    {"type": "checkbox", "options": ["Apple", "Pear", "Plum"]}
)

GUIDE = InterviewGuide.model_validate(
    {
        "framing": "",
        "introduction": "",
        "outro": "",
        "question_sections": [
            {
                "description": "About you",
                "questions": [
                    {
                        "main_question": "What is your <b>gender</b>?",
                        "survey_item": GENDER.model_dump(),
                    },
                    {"main_question": "Tell me about your day."},
                    {
                        "main_question": "How satisfied are you?",
                        "survey_item": SATISFACTION.model_dump(),
                    },
                ],
            },
            {
                "description": "Food",
                "questions": [
                    {
                        "main_question": "Which fruit do you eat?",
                        "survey_item": FRUIT.model_dump(),
                    },
                ],
            },
        ],
    }
)
GENDER_ID, DAY_ID, SATISFACTION_ID = (
    q.id for q in GUIDE.question_sections[0].questions
)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    register_regexp(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


class Interview:
    """One interview, written as the conversation it was."""

    def __init__(self, session, *, guide=GUIDE, language="EN", **kwargs):
        self.session = session
        self.language = language
        self.params = kwargs.pop("params", {})
        self.pid = kwargs.pop("pid", None)
        self.table = InterviewTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            interview_guide=guide,
            language=language,
            type=InterviewType.DISTRIBUTED,
            **kwargs,
        )
        session.add(self.table)
        self.position = 0

    def say(self, role, content, *, section=0, question=0, **kwargs):
        self.position += 1
        self.session.add(
            MessageTable(
                id=uuid.uuid4(),
                message_id=self.position,
                interview_id=self.table.id,
                project_id=PROJECT,
                role=role,
                content=content,
                section=section,
                main_question=question,
                **kwargs,
            )
        )
        return self

    def ask(self, section, question, prompt, answer, item=None, **kwargs):
        self.say(
            MessageRole.ASSISTANT,
            prompt,
            section=section,
            question=question,
            sub_question=0,
            survey_item=item,
            **kwargs,
        )
        return self.say(MessageRole.USER, answer, section=section, question=question)

    @property
    def respondent(self) -> Respondent:
        return Respondent(
            InterviewSummaryPublic(
                id=self.table.id,
                language=self.language,
                status=InterviewStatus.COMPLETED,
                type=InterviewType.DISTRIBUTED,
                created_at=STARTED,
                n_messages=self.position,
                pid=self.pid,
                version_no=3,
                semver="1.2.0",
            ),
            self.params,
        )


def english(session, **kwargs) -> Interview:
    return (
        Interview(session, **kwargs)
        .ask(0, 0, "What is your gender?", "Female", GENDER)
        .ask(0, 1, "Tell me about your day.", "It was fine")
        .say(MessageRole.ASSISTANT, "Why fine?", section=0, question=1, sub_question=1)
        .say(MessageRole.USER, "Just was", section=0, question=1)
        .ask(0, 2, "How satisfied are you?", "7", SATISFACTION)
        .ask(1, 0, "Which fruit do you eat?", "Apple, Plum", FRUIT)
    )


def danish(session) -> Interview:
    return (
        Interview(session, language="DA")
        .ask(0, 0, "Hvad er dit køn?", "Kvinde", GENDER_DA)
        # Declined, then a question a condition skipped past.
        .ask(0, 2, "Hvor tilfreds?", CustomToken.skip_question.value, SATISFACTION)
        .ask(1, 0, "Hvilken frugt?", "Æble", FRUIT, skipped_by_condition=True)
    )


def _inputs(session, interviews):
    session.flush()
    ids = [interview.table.id for interview in interviews]
    return (
        [interview.respondent for interview in interviews],
        answer_rows(session, PROJECT, interview_ids=ids),
        InterviewRepository(session).get_guide_question_ids(PROJECT, ids),
    )


def table(session, interviews, *, params=(), tz=UTC) -> pl.DataFrame:
    respondents, rows, question_ids = _inputs(session, interviews)
    df, _ = survey_table(respondents, rows, GUIDE, question_ids, list(params), tz)
    return df


def test_one_row_per_interview_one_column_per_survey_item(session):
    df = table(session, [english(session, pid="P1"), danish(session)])

    assert df.columns == [
        "interview_id",
        "pid",
        "type",
        "status",
        "language",
        "version",
        "created_at",
        "last_updated",
        "1.1 What is your gender?",
        "1.3 How satisfied are you?",
        "2.1 Which fruit do you eat?",
    ]
    en, da = df.rows(named=True)
    assert en["pid"] == "P1"
    assert en["version"] == "1.2.0"
    assert en["1.1 What is your gender?"] == "Female"
    assert en["1.3 How satisfied are you?"] == 7
    assert en["2.1 Which fruit do you eat?"] == "Apple, Plum"
    # Answered as seen, in the interview's own language.
    assert da["1.1 What is your gender?"] == "Kvinde"
    # Declined and skipped by a condition are both blank.
    assert da["1.3 How satisfied are you?"] is None
    assert da["2.1 Which fruit do you eat?"] is None


def test_an_interview_with_no_answers_still_gets_its_row(session):
    df = table(session, [Interview(session)])
    assert df.height == 1
    assert df["1.1 What is your gender?"].to_list() == [None]


def test_only_the_selected_interviews_are_read(session):
    english(session)
    chosen = danish(session)
    df = table(session, [chosen])
    assert df["1.1 What is your gender?"].to_list() == ["Kvinde"]


def test_a_repeated_question_keeps_its_last_answer(session):
    restarted = (
        Interview(session)
        .ask(0, 0, "What is your gender?", "Male", GENDER)
        .ask(0, 0, "What is your gender?", "Female", GENDER)
    )
    df = table(session, [restarted])
    assert df["1.1 What is your gender?"].to_list() == ["Female"]


def test_whole_numbers_are_integers_and_odd_answers_keep_a_column_text(session):
    column = table(session, [english(session)])["1.3 How satisfied are you?"]
    assert column.dtype == pl.Int64

    odd = Interview(session).ask(0, 2, "How satisfied?", "lots", SATISFACTION)
    column = table(session, [english(session), odd])["1.3 How satisfied are you?"]
    assert column.dtype == pl.String
    assert column.to_list() == ["7", "lots"]


def test_answers_follow_the_question_not_its_position(session):
    # This interview's guide had satisfaction first and gender third: a
    # shuffle, or a version from before the questions were reordered.
    reordered = GUIDE.model_copy(deep=True)
    questions = reordered.question_sections[0].questions
    questions[0], questions[2] = questions[2], questions[0]

    interview = (
        Interview(session, guide=reordered)
        .ask(0, 0, "How satisfied are you?", "3", SATISFACTION)
        .ask(0, 2, "What is your gender?", "Male", GENDER)
    )
    df = table(session, [interview])
    assert df["1.1 What is your gender?"].to_list() == ["Male"]
    assert df["1.3 How satisfied are you?"].to_list() == [3]


def test_a_question_no_longer_in_the_guide_keeps_its_answers(session):
    # A different question once stood where gender stands now.
    older = GUIDE.model_copy(deep=True)
    older.question_sections[0].questions[0].id = uuid.uuid4()

    interview = Interview(session, guide=older).ask(
        0, 0, "Do you own a <i>boat</i>?", "Male", GENDER
    )
    df = table(session, [interview])
    assert df["1.1 What is your gender?"].to_list() == [None]
    assert df["(removed) Do you own a boat?"].to_list() == ["Male"]


def test_a_question_without_an_id_never_borrows_another_s_header(session):
    interview = english(session)
    session.flush()
    stored = GUIDE.model_dump(mode="json")
    del stored["question_sections"][0]["questions"][0]["id"]
    session.execute(
        text("UPDATE interview SET interview_guide = :guide WHERE id = :id"),
        {"guide": json.dumps(stored), "id": interview.table.id.hex},
    )

    df = table(session, [interview])
    assert df["1.1 What is your gender?"].to_list() == [None]
    assert df["(removed) What is your gender?"].to_list() == ["Female"]
    assert df["1.3 How satisfied are you?"].to_list() == [7]


def test_external_params_get_a_column_each(session):
    params = [
        ExternalParam(name="cohort", type="str"),
        ExternalParam(name="source", type="str"),
    ]
    df = table(session, [english(session, params={"cohort": "B"})], params=params)
    assert df["ext_cohort"].to_list() == ["B"]
    assert df["ext_source"].to_list() == [None]


def test_external_parameter_types_are_inferred(session):
    params = [
        ExternalParam(name="age", type="int"),
        ExternalParam(name="score", type="float"),
        ExternalParam(name="active", type="bool"),
        ExternalParam(name="mixed", type="str"),
    ]
    df = table(
        session,
        [
            Interview(
                session, params={"age": 42, "score": 1.5, "active": True, "mixed": 7}
            ),
            Interview(session, params={"mixed": "older"}),
        ],
        params=params,
    )
    assert df["ext_age"].to_list() == [42, None]
    assert df["ext_score"].to_list() == [1.5, None]
    assert df["ext_active"].to_list() == [True, None]
    assert df["ext_age"].dtype == pl.Int64
    assert df["ext_score"].dtype == pl.Float64
    assert df["ext_active"].dtype == pl.Boolean
    assert df["ext_mixed"].to_list() == ["7", "older"]


def test_timestamps_follow_the_requested_zone(session):
    df = table(session, [english(session)], tz=ZoneInfo("Europe/Copenhagen"))
    assert df["created_at"].to_list() == [datetime.datetime(2026, 9, 8, 12, 48)]


@pytest.mark.parametrize("format", ["csv", "xlsx"])
def test_export_writes_every_interview(session, format):
    respondents, rows, question_ids = _inputs(
        session,
        [
            english(session, params={"age": 42, "score": 1.5, "active": True}),
            danish(session),
        ],
    )
    export = export_survey_responses(
        respondents,
        rows,
        project_id=PROJECT,
        format=format,
        guide=GUIDE,
        question_ids=question_ids,
        external_params=[
            ExternalParam(name="age", type="int"),
            ExternalParam(name="score", type="float"),
            ExternalParam(name="active", type="bool"),
        ],
        tz=UTC,
    )
    assert export.filename == f"{PROJECT}-survey-responses.{format}"
    if format == "csv":
        df = pl.read_csv(io.BytesIO(export.content))
        assert df.height == 2
        assert "Kvinde" in df["1.1 What is your gender?"].to_list()
    else:
        # No xlsx reader is installed; the workbook's own XML says enough.
        with zipfile.ZipFile(io.BytesIO(export.content)) as workbook:
            names = workbook.read("xl/workbook.xml").decode()
            strings = workbook.read("xl/sharedStrings.xml").decode()
        assert 'name="Responses"' in names and 'name="Questions"' in names
        assert "Kvinde" in strings
        assert "Female\nMale" in strings


@pytest.mark.parametrize("format", ["csv", "xlsx"])
def test_no_interviews_still_exports_the_header(format):
    export = export_survey_responses(
        [],
        [],
        project_id=PROJECT,
        format=format,
        guide=GUIDE,
        question_ids={},
        external_params=[],
        tz=UTC,
    )
    assert export.content


def test_stored_guides_give_none_for_a_question_without_an_id():
    stored = GUIDE.model_dump(mode="json")
    fruit_id = stored["question_sections"][1]["questions"][0].pop("id")
    assert fruit_id
    assert _question_ids(stored) == [[GENDER_ID, DAY_ID, SATISFACTION_ID], [None]]
    assert _question_ids(None) == []
