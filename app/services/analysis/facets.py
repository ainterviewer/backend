"""The counts beside Explore's filters: survey answers and codes."""

import re
from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from sqlalchemy import Select

from ainterviewer.interview_guides import SurveyItem
from ainterviewer.interview_guides.survey_items import CheckboxItem
from ainterviewer.types import EmbeddingKind

from ...db.repositories.embedding import CodeCoverage
from ...db.repositories.project import render_default_guide
from ...db.search.code_lookup import CodeIndex
from ...db.search.keyword_query import MARKUP_PATTERN
from ...db.search.places import project_places
from ...db.search.survey_answers import (
    CATEGORICAL_TYPES,
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    OptionValue,
    SurveyFilter,
    answer_rows,
    matching_interviews,
    options_of,
    values_of,
)
from ...schemas.embeddings import (
    CodeFacet,
    CodeFacets,
    SurveyFacet,
    SurveyFacets,
    SurveyFacetValue,
)

# The longest tail of write-in answers the picker is offered. A conversational
# interview can put a distinct wording on nearly every respondent, and a filter
# listing four hundred one-interview values is a filter nobody can read.
MAX_WRITE_INS = 20

_MARKUP = re.compile(MARKUP_PATTERN)


def _facet_filter(item) -> tuple[Literal["values", "range"], bool] | None:
    """How an item is filtered, or None where it cannot be.

    A free-text question has no survey item and so nothing to offer: its
    answers are what the keyword filter is for.
    """
    if isinstance(item, CATEGORICAL_TYPES):
        return "values", isinstance(item, CheckboxItem)
    if isinstance(item, NUMERIC_TYPES + TEMPORAL_TYPES):
        return "range", False
    return None


def _facet_values(rows: list, options: list[str]) -> tuple[list[SurveyFacetValue], int]:
    """Every answer on offer for one categorical item, and how many gave it.

    Counted by interview and not by answer: the two only differ for a checkbox,
    where one respondent holds several values, and a count that read higher
    than the number of interviews it can return would be a count of the wrong
    thing.

    The authored options are always listed, in order and even at zero. The
    write-ins follow, commonest first, because they have no order of their own
    and no promise that there are few of them.
    """
    by_option: dict[int, set[UUID]] = {}
    write_ins: dict[str, tuple[str, set[UUID]]] = {}

    for row in rows:
        for value in values_of(row):
            if isinstance(value, OptionValue):
                by_option.setdefault(value.index, set()).add(row.interview_id)
            else:
                # The first spelling seen is the one shown; the key is the
                # normalized form, which is what the filter matches on.
                _, seen = write_ins.setdefault(value.text, (value.text, set()))
                seen.add(row.interview_id)

    values = [
        SurveyFacetValue(
            option=position,
            label=option,
            count=len(by_option.get(position, ())),
        )
        for position, option in enumerate(options)
    ]

    # Positions past the authored list: the item offered more options when
    # these interviews ran than the guide does now. Kept rather than dropped --
    # somebody answered them -- and labelled by position, which is all that is
    # left of them.
    for position in sorted(set(by_option) - set(range(len(options)))):
        values.append(
            SurveyFacetValue(
                option=position,
                label=f"Option {position + 1}",
                count=len(by_option[position]),
            )
        )

    ranked = sorted(write_ins.values(), key=lambda entry: (-len(entry[1]), entry[0]))
    values.extend(
        SurveyFacetValue(option=None, label=label, count=len(seen))
        for label, seen in ranked[:MAX_WRITE_INS]
    )

    answered = {row.interview_id for row in rows}
    return values, len(answered)


def _facet_cohorts(
    session,
    project_id: UUID,
    questions: Iterable[UUID],
    survey: SurveyFilter | None,
    scope: set[UUID],
    within: Select | None,
) -> dict[UUID, set[UUID]]:
    """Which interviews each item is counted over.

    Every filter applies except the item's own selection. That exception is the
    whole design: counted with it, choosing "Male" would take every other
    option in the same item to zero and leave the reader inside a selection
    they can no longer see out of -- the count that would tell them what
    widening to "Non-binary" costs is exactly the one their current choice has
    erased. Counted without it, the gender item still reads 56/62/3/1 over the
    completed interviews, and the *age* item reads the ages of completed men.

    One resolved set per selected item, intersected per facet, rather than one
    query per facet: the selections are a handful and the sets are small.
    """
    if survey is None or not survey:
        return {question: scope for question in questions}

    each: dict[UUID, set[UUID]] = {}
    for selected in survey.questions:
        one = SurveyFilter(
            values={selected: survey.values[selected]}
            if selected in survey.values
            else {},
            ranges={selected: survey.ranges[selected]}
            if selected in survey.ranges
            else {},
        )
        each[selected] = matching_interviews(session, project_id, one, within=within)

    cohorts: dict[UUID, set[UUID]] = {}
    for question in questions:
        cohort = set(scope)
        for selected, matched in each.items():
            if selected != question:
                cohort &= matched
        cohorts[question] = cohort
    return cohorts


def survey_facets(
    session,
    project_id: UUID,
    within: Select | None = None,
    scope: set[UUID] | None = None,
    survey: SurveyFilter | None = None,
) -> SurveyFacets:
    """The survey answers a project's interviews hold, as things to filter by.

    A plain function rather than the endpoint itself so it can be read against
    a database in a test, and so the session work happens in one place the
    route can hand to a threadpool.

    It reports the answers respondents *gave* rather than the options the guide
    offers, for two reasons: a write-in has no authored option and would
    otherwise be unfilterable, and a value with no interviews behind it is a
    filter that empties the view with nothing on screen to explain why.
    Authored options are still listed at zero, which says the same thing before
    it happens.

    Answers to a question the guide no longer has are still answers, and are
    carried on the wording and options the interviews were actually asked with.

    `within` is the population the view analyses -- an analysis sample's
    interviews, or None for the whole project -- and the items and their
    options are drawn from all of it. `scope` is the interviews the view's
    other filters leave within that, and `survey` the cohort filter currently
    applied; together they decide what each item is counted over -- see
    `_facet_cohorts`. A filter therefore never removes the control that would
    undo it: an option nobody in the cohort chose reads zero rather than
    disappearing.
    """
    # The current draft, for the authored wording and the option labels. The
    # interviews ran against per-interview snapshots, so this is what the
    # questions are *called* and not what they were. Answers are grouped by
    # the question they answer, and sent at its place in this guide.
    guide = render_default_guide(session, project_id)
    places = project_places(session, project_id, guide)

    rows = answer_rows(session, project_id, interview_ids=within)

    by_question: dict[UUID, list] = {}
    for row in rows:
        by_question.setdefault(row.question_id, []).append(row)

    authored: dict[UUID, tuple[str, SurveyItem | None]] = {}
    if guide is not None:
        for section in guide.question_sections:
            for question in section.questions:
                authored[question.id] = (question.main_question, question.survey_item)

    cohorts = _facet_cohorts(
        session,
        project_id,
        by_question,
        survey,
        {row.interview_id for row in rows} if scope is None else scope,
        within,
    )

    items: list[SurveyFacet] = []
    for key in sorted(by_question, key=places.of):
        offered = by_question[key]
        coordinate = places.of(key)
        # The item is described from every answer ever given to it and counted
        # over the cohort only: what the question *is* does not depend on who
        # is currently being looked at.
        cohort = cohorts[key]
        here = [row for row in offered if row.interview_id in cohort]
        observed = offered[0].item
        shape = _facet_filter(observed)
        if shape is None:
            continue
        filter_kind, multiple = shape

        # A question the draft no longer has keeps the wording it was asked in.
        question, draft_item = authored.get(key, (offered[0].question, None))
        # Guide questions carry markup -- an underlined word, a link -- and the
        # picker draws this as one truncated line of text, where a literal
        # `<u>` is noise. The keyword filter strips the same tags out of the
        # question side for the same reason: they are not words anybody said.
        question = _MARKUP.sub("", question).strip()

        facet = SurveyFacet(
            section=coordinate[0],
            main_question=coordinate[1],
            question=question,
            type=str(observed.type),
            filter=filter_kind,
            multiple=multiple,
        )

        if filter_kind == "values":
            observed_options = options_of(observed) or []
            draft_options = options_of(draft_item)
            # The draft's wording is preferred, but only while it describes the
            # same list: an item edited to offer a different number of options
            # is no longer describing the answers these interviews gave, and
            # labelling position 2 with whatever now sits there would put a
            # word in a respondent's mouth.
            options = (
                draft_options
                if draft_options is not None
                and len(draft_options) == len(observed_options)
                else observed_options
            )
            facet.values, facet.n_answered = _facet_values(here, options)
        else:
            ordered = sorted(row.content.strip() for row in here)
            facet.low, facet.high = (
                (ordered[0], ordered[-1]) if ordered else (None, None)
            )
            facet.n_answered = len({row.interview_id for row in here})

        items.append(facet)

    return SurveyFacets(items=items)


def code_facets(
    index: CodeIndex, coverage: CodeCoverage, kind: EmbeddingKind
) -> CodeFacets:
    """The coverage arranged as one number per code, plus one per branch.

    A plain function rather than the endpoint itself, so the arithmetic that
    turns chunk sets into badges can be read against a codebook in a test.

    The branch total is the *union* of its codes' chunks and not the sum down
    it: an answer coded both "Wellbeing/Strain" and its parent is one answer,
    and adding the rows up would report it twice -- which is how a branch ends
    up claiming more chunks than the corpus holds.
    """
    items = []
    for code_id, subtree in index.subtrees().items():
        branch: set[tuple] = set()
        for descendant in subtree:
            branch |= coverage.units.get(descendant, set())
        if not branch:
            # Nothing on it and nothing under it, so there is no number to
            # send. A code the client does not hear about reads zero, which is
            # what it is, and the alternative is the whole codebook coming back
            # on every filter change to say nothing.
            continue
        items.append(
            CodeFacet(
                code_id=code_id,
                count=len(coverage.units.get(code_id, set())),
                subtree=len(branch),
            )
        )
    return CodeFacets(kind=kind, total=coverage.total, items=items)
