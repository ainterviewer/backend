"""Survey responses as one table: a row per interview, a column per survey item.

The message export is long -- a row per message -- which is what a transcript
is, but not what a survey is analysed as. A statistics package wants each
respondent once and each variable once, so this lays the same answers out
wide.

A column is an authored main question with a survey item, and its answers are
read by `answer_rows` (`app/db/search/survey_answers.py`), the same rows the
explore view's survey filter reads, so the two agree on what counts as an
answer. Probes are left out -- they are follow-ups the model wrote, not
variables -- and so are questions with no survey item, whose answer to the main
question is only the start of what the respondent said about it.

A column is a question, not a position: answers are grouped by the id of the
question they answer, so they follow it through shuffles and versions that
moved it, and only the header says where it stands in the current guide
(`Places`). A question no longer in the guide keeps its answers in a column
marked as removed, after the guide's.

The answer is written as the respondent saw it, in their interview's language,
with an encoded answer described as text (a Likert grid's as "row: option"
lines, as in the message export). A cell is blank where the question was never
put to the respondent (a condition skipped it, the interview ended first) and
where they declined it: neither is a value anybody chose.
"""

import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import polars as pl
from pydantic import UUID4
from xlsxwriter import Workbook

from ainterviewer.interview_guides import InterviewGuide, SurveyItem
from ainterviewer.interview_guides.survey_items import NumberItem, SliderItem

from ...db.search.places import Places
from ...db.search.survey_answers import AnswerRow
from ...db.utils import EXTERNAL_PARAM_PREFIX
from ...schemas.interviews import InterviewSummaryPublic
from ...types import ExternalParam
from ...utils import as_aware
from . import markup
from .transcripts import MEDIA_TYPES, SURVEY_LABELS, ExportFile

SurveyExportFormat = Literal["csv", "xlsx"]

#: The columns before the answers, one row per interview.
META_COLUMNS = (
    "interview_id",
    "pid",
    "type",
    "status",
    "language",
    "version",
    "created_at",
    "last_updated",
)


#: One interview's answers, by question id.
Answers = dict[UUID, AnswerRow]


@dataclass(frozen=True)
class Respondent:
    """One interview, as a row of the table."""

    summary: InterviewSummaryPublic
    external_params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SurveyColumn:
    """One survey item, as a column of the table."""

    question_id: UUID
    #: Its number in the current guide, `2.3`; None once it has been removed.
    label: str | None
    question: str
    item: SurveyItem | None
    #: The header: led by the number, so two questions worded alike never
    #: share one; a removed question is marked as such instead.
    name: str

    @property
    def is_numeric(self) -> bool:
        return isinstance(self.item, (SliderItem, NumberItem))


def _plain(text: str) -> str:
    """Question text without the guide's markup, on one line."""
    return " ".join(markup.plain(markup.parse(text, markup=True)).split())


def survey_answers(rows: Sequence[AnswerRow]) -> dict[UUID, Answers]:
    """The answer rows by interview and question.

    `rows` come in message order (`answer_rows`), so a question asked twice
    keeps its last answer: the one the respondent left standing.
    """
    answers: dict[UUID, Answers] = {}
    for row in rows:
        answers.setdefault(row.interview_id, {})[row.question_id] = row
    return answers


def _text(row: AnswerRow) -> str:
    """The answer as text: an encoded one (a grid's, a ranking's) described."""
    return row.content if row.item is None else row.item.describe_answer(row.content)


def survey_columns(
    guide: InterviewGuide | None, places: Places, answers: Mapping[UUID, Answers]
) -> list[SurveyColumn]:
    """Every survey item of the current guide, then any other the interviews
    answered.

    The current guide's are numbered and worded as the analysis views show
    them, in the project's default language. A question since removed (or one
    whose survey item was) is worded as its first respondent saw it and
    follows, in its place (`Places`), so its answers are not dropped.
    """
    columns: list[SurveyColumn] = []
    names: set[str] = set()

    def add(question_id, label, question, item):
        name = f"{label} {question}" if label else f"(removed) {question}"
        unique, n = name, 1
        while unique in names:
            n += 1
            unique = f"{name} ({n})"
        names.add(unique)
        columns.append(SurveyColumn(question_id, label, question, item, unique))

    def number(question_id: UUID) -> str | None:
        """Its number in the current guide; None for a removed question,
        which has no number there."""
        section, main_question = places.of(question_id)
        if section >= places.removed_section:
            return None
        return f"{section + 1}.{main_question + 1}"

    authored: set[UUID] = set()
    if guide is not None:
        for section in guide.question_sections:
            for question in section.questions:
                if question.survey_item is not None and question.can_answer:
                    authored.add(question.id)
                    add(
                        question.id,
                        number(question.id),
                        _plain(question.main_question),
                        question.survey_item,
                    )

    others: dict[UUID, AnswerRow] = {}
    for interview in answers.values():
        for question_id, row in interview.items():
            if question_id not in authored:
                others.setdefault(question_id, row)
    for question_id in sorted(others, key=places.of):
        # Either removed, or still in the guide but no longer a survey item.
        row = others[question_id]
        add(question_id, number(question_id), _plain(row.question), row.item)

    return columns


def _scalar(value):
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return json.dumps(value)


def survey_table(
    respondents: Sequence[Respondent],
    rows: Sequence[AnswerRow],
    guide: InterviewGuide | None,
    places: Places,
    external_params: Sequence[ExternalParam],
    tz: ZoneInfo,
) -> tuple[pl.DataFrame, list[SurveyColumn]]:
    """The wide table, and the survey columns it holds in order.

    `rows` are the respondents' answers (`answer_rows`), `guide` the
    project's current one and `places` where its questions stand in it.
    """
    answers = survey_answers(rows)
    columns = survey_columns(guide, places, answers)
    param_names = [param.name for param in external_params]

    def local(value):
        # Naive, in the requested zone: Excel has no time zones, and a CSV
        # reader would otherwise get a different offset per row.
        return (
            None
            if value is None
            else as_aware(value).astimezone(tz).replace(tzinfo=None)
        )

    data: dict[str, list] = {name: [] for name in META_COLUMNS}
    for name in param_names:
        data[f"{EXTERNAL_PARAM_PREFIX}{name}"] = []
    for column in columns:
        data[column.name] = []

    for respondent in respondents:
        summary = respondent.summary
        given = answers.get(summary.id, {})
        data["interview_id"].append(str(summary.id))
        data["pid"].append(summary.pid)
        data["type"].append(summary.type.value)
        data["status"].append(summary.status.value)
        data["language"].append(summary.language)
        data["version"].append(
            summary.semver
            or (str(summary.version_no) if summary.version_no is not None else None)
        )
        data["created_at"].append(local(summary.created_at))
        data["last_updated"].append(local(summary.last_updated))
        for name in param_names:
            data[f"{EXTERNAL_PARAM_PREFIX}{name}"].append(
                _scalar(respondent.external_params.get(name))
            )
        for column in columns:
            answer = given.get(column.question_id)
            data[column.name].append(None if answer is None else _text(answer))

    schema: dict[str, pl.DataType | type[pl.DataType]] = dict.fromkeys(data, pl.String)
    schema["created_at"] = schema["last_updated"] = pl.Datetime("us")
    for name in param_names:
        del schema[f"{EXTERNAL_PARAM_PREFIX}{name}"]
    # Parameter values retain their types; mixed historical values use a
    # common inferred type rather than failing the whole export.
    df = pl.DataFrame(data, schema_overrides=schema, strict=False)

    # A slider or number item is a number to whoever reads the table, and a
    # text cell holding one sorts and sums as text. Only where every answer
    # parses, though: one that does not -- the item's type changed after some
    # interviews ran -- would otherwise be blanked without a trace.
    for column in columns:
        if not column.is_numeric:
            continue
        values = df[column.name]
        numbers = (
            values.str.strip_chars()
            .str.replace(",", ".")
            .cast(pl.Float64, strict=False)
        )
        if numbers.null_count() == values.null_count():
            # A year or a postcode is a whole number, and 2100.0 is not how
            # anybody writes one.
            if (numbers.drop_nulls() % 1 == 0).all():
                numbers = numbers.cast(pl.Int64)
            df = df.with_columns(numbers.alias(column.name))

    return df, columns


def _questions_sheet(columns: Sequence[SurveyColumn]) -> pl.DataFrame:
    """A codebook for the Excel export: what each column asked, and how."""
    return pl.DataFrame(
        {
            "column": [column.name for column in columns],
            "number": [column.label for column in columns],
            "question": [column.question for column in columns],
            "type": [
                SURVEY_LABELS.get(column.item.type, str(column.item.type))
                if column.item is not None
                else None
                for column in columns
            ],
            "options": [
                "\n".join(getattr(column.item, "options", None) or []) or None
                for column in columns
            ],
        },
        schema=dict.fromkeys(
            ("column", "number", "question", "type", "options"), pl.String
        ),
    )


def export_survey_responses(
    respondents: Sequence[Respondent],
    rows: Sequence[AnswerRow],
    *,
    project_id: UUID4,
    format: SurveyExportFormat,
    guide: InterviewGuide | None,
    places: Places,
    external_params: Sequence[ExternalParam],
    tz: ZoneInfo,
) -> ExportFile:
    """Every selected interview's survey answers, as one CSV or Excel file.

    The Excel file has a second sheet, `Questions`, listing each column's full
    question, item type and options.
    """
    df, columns = survey_table(respondents, rows, guide, places, external_params, tz)
    with io.BytesIO() as stream:
        if format == "csv":
            df.write_csv(stream)
        else:
            with Workbook(stream) as workbook:
                df.write_excel(workbook, worksheet="Responses", autofit=True)
                _questions_sheet(columns).write_excel(
                    workbook, worksheet="Questions", autofit=True
                )
        content = stream.getvalue()
    return ExportFile(
        content=content,
        filename=f"{project_id}-survey-responses.{format}",
        media_type=MEDIA_TYPES[format],
    )
