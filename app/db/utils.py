import base64
import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import IO, Any

import polars as pl
from pydantic import UUID4
from sqlalchemy.exc import IntegrityError
from xlsxwriter import Workbook

from ..schemas.interviews import MessagePublic
from ..types import AnswerInputEventKind, ExternalParam
from .search.survey_answers import survey_items_by_answer


def _json_serialize(x):
    if x is None:
        return None
    if hasattr(x, "to_list"):
        return json.dumps(x.to_list())
    return json.dumps(x)


def fix_nested_columns(df: pl.DataFrame) -> pl.DataFrame:
    """
    Converts nested columns of type Struct or List (ie. dicts or lists) to JSON strings.
    """

    stringified_cols = []

    for col_name, col_type in df.schema.items():
        # Check if the type is Struct or List
        if isinstance(col_type, pl.Struct):
            stringified_cols.append(
                pl.col(col_name).struct.json_encode().alias(col_name)
            )
        elif isinstance(col_type, pl.List):
            stringified_cols.append(
                pl.col(col_name)
                .map_elements(_json_serialize, return_dtype=pl.String)
                .alias(col_name)
            )

    # Apply the casting if any nested columns were found
    if stringified_cols:
        df = df.with_columns(stringified_cols)

    return df


EXTERNAL_PARAM_PREFIX = "ext_"


def _report_reason(report: dict) -> str:
    """A report's reason, or ``safety:<decision>`` for a safety-check flag,
    which has no reason of its own."""
    if report.get("reason"):
        return report["reason"]
    return f"safety:{(report.get('safety') or {}).get('decision', 'unknown')}"


#: The flat export columns per input event kind: `n_<column>` counts them,
#: `<column>_chars` sums their length (`left_page_seconds` their time).
_INPUT_EVENT_COLUMNS = {
    AnswerInputEventKind.PASTE: "pastes",
    AnswerInputEventKind.DROP: "drops",
    AnswerInputEventKind.BLOCKED_PASTE: "blocked_pastes",
    AnswerInputEventKind.BLOCKED_DROP: "blocked_drops",
    AnswerInputEventKind.COPY: "copies",
    AnswerInputEventKind.LEFT_PAGE: "left_page",
}


def _described_answers(messages: Sequence[MessagePublic]) -> dict[UUID4, str]:
    """The survey answers among `messages` that are stored as an encoding,
    by message id, described as text (`SurveyItem.describe_answer`).

    A Likert grid's answer, say, is stored as JSON keyed by row id, which
    means nothing in a spreadsheet: the rows are named only in the question's
    survey item, on another row of the table. Which item an answer was given
    to is `survey_items_by_answer`'s to say.
    """
    by_interview: defaultdict[UUID4, list[MessagePublic]] = defaultdict(list)
    for message in messages:
        by_interview[message.interview_id].append(message)

    described: dict[UUID4, str] = {}
    for thread in by_interview.values():
        items = survey_items_by_answer(thread)
        for message in thread:
            item = items.get(message.message_id)
            if (
                item is not None
                and (text := item.describe_answer(message.content)) != message.content
            ):
                described[message.id] = text
    return described


def messages_to_dataframe(
    messages: list[MessagePublic],
    external_params: Sequence[ExternalParam] | None = None,
    external_param_values: dict[UUID4, dict[str, Any]] | None = None,
) -> pl.DataFrame:
    """Normalize interview messages into a flat DataFrame for export.

    A survey answer stored as an encoding is written as described text, as in
    the readable transcripts: a Likert grid's as "row: option" lines rather
    than the JSON it is stored as.

    Nested/optional fields (feedback, attachment, image, survey_item,
    codings, reports, input_events) are coerced to strings so the result can be written to
    csv/xlsx without struct columns. Reports also get flat ``n_reports`` and
    ``report_reasons`` columns, which are what an analyst can actually count
    and filter on.

    When ``external_params`` is given, one ``ext_<name>`` column per declared
    param is added to every row, filled from that message's interview in
    ``external_param_values`` (blank where the interview has no value).
    """
    rows = []
    param_names = [param.name for param in external_params or []]
    param_values = external_param_values or {}
    described_answers = _described_answers(messages)

    for message in messages:
        d = json.loads(message.model_dump_json())

        if (described := described_answers.get(message.id)) is not None:
            d["content"] = described

        if param_names:
            values = param_values.get(message.interview_id) or {}
            for name in param_names:
                value = values.get(name)
                if not isinstance(value, (str, int, float, bool, type(None))):
                    value = json.dumps(value)
                d[f"{EXTERNAL_PARAM_PREFIX}{name}"] = value

        if d.get("feedback") is None:
            d["feedback"] = ""

        if (attachment := d.get("attachment")) is not None:
            d["attachment"] = str(attachment)
        else:
            d["attachment"] = ""

        if (image := d.get("image")) is not None:
            d["image"] = json.dumps(image)
        else:
            d["image"] = ""

        if (survey_item := d.get("survey_item")) is not None:
            d["survey_item"] = json.dumps(survey_item)
        else:
            d["survey_item"] = ""

        if (codings := d.get("codings")) is not None:
            d["codings"] = json.dumps(codings)
        else:
            d["codings"] = ""

        # Reports get three columns rather than one. The JSON keeps the whole
        # record, but nothing can be counted or filtered in a spreadsheet from
        # a JSON string -- and "how often was this question reported, and what
        # for" is the question an analyst brings to it. The reasons are joined
        # rather than one column each: a question may be reported twice for
        # different reasons, so a column per reason would be mostly empty and
        # still not say how many.
        #
        # Serialized here rather than left to `fix_nested_columns`, which the
        # csv path applies to whatever nested columns are left: that keeps csv
        # working but renders an unreported message as "[]", and the xlsx path
        # does not run it at all. An empty cell is what the other optional
        # fields above give an analyst. `comments` is still left to it.
        reports = d.get("reports") or []
        d["n_reports"] = len(reports)
        d["report_reasons"] = "; ".join(_report_reason(report) for report in reports)
        d["reports"] = json.dumps(reports) if reports else ""

        # Input events (pastes, copies, page leaves) the same way: counts an
        # analyst can filter on, and the JSON for the rest. They sit on the
        # question's row, the question that was open when they happened; the
        # answer is the respondent's row after it.
        events = d.get("input_events") or []
        for kind, column in _INPUT_EVENT_COLUMNS.items():
            of_kind = [event for event in events if event["kind"] == kind]
            d[f"n_{column}"] = len(of_kind)
            if kind == AnswerInputEventKind.LEFT_PAGE:
                d["left_page_seconds"] = round(
                    sum(event["duration_ms"] or 0 for event in of_kind) / 1000, 1
                )
            else:
                d[f"{column}_chars"] = sum(event["length"] or 0 for event in of_kind)
        d["input_events"] = json.dumps(events) if events else ""

        rows.append(d)

    if not rows:
        # An interview nobody wrote in yet. There is nothing to infer a schema
        # from, so the header is spelled out: an empty export, not a 500.
        columns = [*MessagePublic.model_fields] + [
            f"{EXTERNAL_PARAM_PREFIX}{name}" for name in param_names
        ]
        return pl.DataFrame(schema=dict.fromkeys(columns, pl.String))

    # Infer from every row: optional columns (pid, ext_* params) can be null
    # for the first 100 rows and then hold strings, which the default sample
    # types as Null and then fails to append to.
    return pl.from_dicts(rows, infer_schema_length=None)


def write_messages_xlsx(df: pl.DataFrame, target: "str | IO[bytes]") -> None:
    """Write a messages DataFrame to xlsx, one worksheet per interview.

    ``target`` may be a file path or a binary file-like object.
    """
    with Workbook(target) as workbook:
        text_format = workbook.add_format({"text_wrap": True})
        for interview_id, interview in df.group_by("interview_id", maintain_order=True):
            interview.write_excel(
                workbook,
                column_formats={"backend_content": text_format},
                column_widths={"backend_content": 400},
                worksheet=interview_id[0][:31],
            )


def uuid_to_urlid(uuid_: uuid.UUID) -> str:
    """Convert a UUID to a short URL-safe string.

    >>> import base64
    >>> import uuid
    >>> id_ = uuid.UUID('5d98d578-2731-4a4d-b666-70ca16f10aa2')
    >>> url_id = uuid_to_urlid(id_)
    >>> print(url_id)
    XZjVeCcxSk22ZnDKFvEKog
    """
    return base64.urlsafe_b64encode(uuid_.bytes).rstrip(b"=").decode("utf-8")


def urlid_to_uuid(url: str) -> uuid.UUID:
    """Convert a base64url encoded UUID string to a UUID.

    >>> import base64
    >>> import uuid
    >>> url_id = 'XZjVeCcxSk22ZnDKFvEKog'
    >>> id_ = urlid_to_uuid(url_id)
    >>> print(id_)
    5d98d578-2731-4a4d-b666-70ca16f10aa2
    """
    return uuid.UUID(bytes=base64.urlsafe_b64decode(url + "=" * (-len(url) % 4)))


def is_foreign_key_violation(error: IntegrityError) -> bool:
    """Whether `error` is a foreign-key failure, as opposed to a unique or NOT
    NULL one.

    Callers that expect one kind of IntegrityError -- a duplicate insert, say --
    must not swallow the other: a foreign-key failure means the parent row is
    gone, which is never the benign case.
    """
    orig = error.orig
    # sqlite3 (Python 3.11+) names the extended result code.
    if getattr(orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_FOREIGNKEY":
        return True
    # PostgreSQL's SQLSTATE for foreign_key_violation, under psycopg 3 and 2.
    return "23503" in (getattr(orig, "sqlstate", None), getattr(orig, "pgcode", None))
