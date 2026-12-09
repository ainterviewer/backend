"""Explore's filters, from how a request spells them to what a query applies.

The query parameters name questions by their place in the current guide and
spell survey selections and keyword queries as text; this turns them into an
`EmbeddingFilters` keyed by question id, and refuses a malformed one by name
rather than letting it become a filter that silently matches nothing.
"""

from uuid import UUID

from pydantic import UUID4
from sqlalchemy.orm import Session

from ...db.crud import InterviewDataBase
from ...db.repositories.embedding import EmbeddingFilters
from ...db.search.code_lookup import resolve_all
from ...db.search.keyword_query import parse
from ...db.search.places import Coordinate, Places
from ...db.search.survey_answers import (
    OptionValue,
    Range,
    SurveyFilter,
    TextValue,
    Value,
    normalize_answer,
)
from ...errors import AppError
from ...schemas.embeddings import EmbeddingFilterParams


class FilterError(AppError):
    """A filter parameter that cannot be read, said in terms of the parameter."""

    status = 400


def parse_embedding_filters(
    db: InterviewDataBase, project_id: UUID4, params: EmbeddingFilterParams
) -> EmbeddingFilters:
    """The filters a search asked for, parsed and checked against the project.

    A function rather than a validator on the model because checking the
    `code:` terms of a keyword query takes the project's codebook, and because
    the question and survey parameters name questions by their place in the
    current guide, which takes the project's guide to turn into the questions
    rows carry.
    """
    places = db.projects.places(project_id)
    questions = parse_questions(params.question)
    return EmbeddingFilters(
        interview_ids=params.interview_id,
        languages=params.language,
        status=params.status,
        participant_id=params.participant_id,
        created_after=params.created_after,
        created_before=params.created_before,
        include_synthetic=params.include_synthetic,
        questions=None if questions is None else places.selection(questions),
        keyword=checked_keyword(params.keyword, db.session, project_id),
        keyword_scope=params.keyword_scope,
        survey=parse_survey(params.survey, params.survey_range, places),
        coded_mine=params.coded_mine,
        coded_others=params.coded_others,
        coder_join=params.coder_join,
        coder_id=params.coder_id,
        main_answers_only=params.main_answers_only,
    )


def parse_questions(raw: list[str] | None) -> list[tuple[int, int]] | None:
    """`["0,2", "1,0"]` to `[(0, 2), (1, 0)]`, or 400 saying which one was bad.

    Guide coordinates are a pair and FastAPI has no query type for one, so they
    arrive as text and are checked here. Rejecting the malformed value by name
    beats a filter that silently matches nothing -- the difference between a
    typo and an empty corpus is not something a reader can see on the map.
    """
    if not raw:
        return None

    questions: list[tuple[int, int]] = []
    for value in raw:
        parts = value.split(",")
        if len(parts) != 2:
            raise FilterError(
                (
                    f"question {value!r} is not a 'section,main_question' pair, "
                    "e.g. '0,2'"
                ),
            )
        try:
            section, main_question = (int(part) for part in parts)
        except ValueError:
            raise FilterError(
                (
                    f"question {value!r} is not a 'section,main_question' pair "
                    "of whole numbers, e.g. '0,2'"
                ),
            ) from None
        if section < 0 or main_question < 0:
            raise FilterError(
                (
                    f"question {value!r} has a negative index; guide "
                    "coordinates are zero-based and count up"
                ),
            )
        pair = (section, main_question)
        # Deduplicated because the same question arriving twice would widen
        # nothing and only lengthen the OR the scan is filtered by.
        if pair not in questions:
            questions.append(pair)

    return questions


def _survey_coordinate(param: str, value: str) -> tuple[Coordinate, str]:
    """Split `"0,2=option:1"` into `((0, 2), "option:1")`, or 400 saying why not.

    The coordinate is separated from the value by the first `=`, which no guide
    coordinate can contain -- so a value holding one, as a write-in easily
    might, still arrives whole.
    """
    coordinate, separator, rest = value.partition("=")
    if not separator:
        raise FilterError(
            (
                f"{param} {value!r} is not a 'section,main_question=value' "
                "selection, e.g. '0,2=option:1'"
            ),
        )
    pairs = parse_questions([coordinate])
    if not pairs:
        raise FilterError(f"{param} {value!r} names no question")
    return pairs[0], rest


def _parse_survey_values(raw: list[str] | None) -> dict[Coordinate, tuple[Value, ...]]:
    """`["0,2=option:1", "0,2=text:kayaking"]` to the values chosen per item."""
    chosen: dict[Coordinate, list[Value]] = {}
    for entry in raw or []:
        coordinate, rest = _survey_coordinate("survey", entry)
        kind, separator, body = rest.partition(":")
        if not separator or kind not in {"option", "text"}:
            raise FilterError(
                (f"survey value {rest!r} is neither 'option:<n>' nor 'text:<answer>'"),
            )

        if kind == "option":
            try:
                position = int(body)
            except ValueError:
                raise FilterError(
                    f"survey value {rest!r} has a non-numeric option"
                ) from None
            if position < 0:
                raise FilterError(
                    (
                        f"survey value {rest!r} has a negative option; option "
                        "positions are zero-based and count up"
                    ),
                )
            value: Value = OptionValue(position)
        else:
            # Normalized here so the filter compares the way the answers were
            # counted -- an option and a write-in only ever differ by whether
            # the item had it, never by spacing or case.
            value = TextValue(normalize_answer(body))

        values = chosen.setdefault(coordinate, [])
        # Deduplicated: the same value twice widens nothing.
        if value not in values:
            values.append(value)

    return {coordinate: tuple(values) for coordinate, values in chosen.items()}


def _parse_survey_ranges(raw: list[str] | None) -> dict[Coordinate, Range]:
    """`["0,3=25..34"]` to a range per item, either end allowed to be open."""
    ranges: dict[Coordinate, Range] = {}
    for entry in raw or []:
        coordinate, rest = _survey_coordinate("survey_range", entry)
        low, separator, high = rest.partition("..")
        if not separator:
            raise FilterError(
                (
                    f"survey_range {rest!r} is not a 'low..high' range; leave a "
                    "side empty for an open end, e.g. '25..' or '..34'"
                ),
            )
        if not low and not high:
            # Both ends open is every answer, which is what asking for no
            # filter looks like -- and a range nothing can fail is not one.
            continue
        ranges[coordinate] = Range(low=low or None, high=high or None)
    return ranges


def parse_survey(
    values: list[str] | None, ranges: list[str] | None, places: Places
) -> SurveyFilter | None:
    """The survey filter both parameters describe, or None where neither asks
    for anything. The parameters name items by place in the current guide;
    the filter holds the questions there."""

    def question_at(coordinate: Coordinate) -> UUID:
        question_id = places.key_at(coordinate)
        if question_id is None:
            section, main_question = coordinate
            raise FilterError(
                (f"survey names no question at {section},{main_question}"),
            )
        return question_id

    parsed = SurveyFilter(
        values={
            question_at(coordinate): chosen
            for coordinate, chosen in _parse_survey_values(values).items()
        },
        ranges={
            question_at(coordinate): bounds
            for coordinate, bounds in _parse_survey_ranges(ranges).items()
        },
    )
    return parsed or None


def checked_keyword(raw: str | None, session: Session, project_id: UUID4) -> str | None:
    """The keyword query, parsed here so a bad one is a 400 and not a 500.

    Parsed and thrown away rather than passed on as a tree: the repository takes
    a string and parses it itself, so that a caller which never touches this
    endpoint -- a script, a test -- gets the same language. Parsing twice costs
    nothing next to the scan, and it buys an error raised where FastAPI can turn
    it into a response.

    Any `code:` reference is placed in the project's codebook here too, and for
    the same reason. It is the half of reading a query that needs a project:
    whether `code:stress` names anything, and whether it names only one thing,
    cannot be known by a parser. Left to the repository it would surface as a
    500 from inside a scan; left out altogether it would be a filter that
    quietly matched nothing, which reads as "nobody was coded that way" rather
    than as "there is no such code".

    A `KeywordQueryError` from either answers 400 with the `position` of the
    offending character, so the client can point at it.
    """
    if raw is None or not raw.strip():
        return raw

    node = parse(raw)
    if node is not None:
        resolve_all(session, project_id, node)
    return raw
