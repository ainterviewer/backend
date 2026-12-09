"""Analysis samples: who an analysis view counts over.

A sample is a project's respondents chosen once, by rules, so that every
analysis view -- Explore, the codebook's counts, coding, the report -- counts
over the same people rather than each over its own filters. See
`app/services/analysis/samples.py` for how the rules become interviews.
"""

from __future__ import annotations

import datetime
from typing import Self
from uuid import UUID

from pydantic import MISSING, UUID4, Field, model_validator

from ainterviewer.types import InterviewStatus

from ..types import InterviewType
from .common import LanguageFilter, Schema
from .embeddings import SurveyFacets

#: How long a sample's name may be: a label on a picker, not a description.
MAX_SAMPLE_NAME = 120


class SurveyRule(Schema):
    """Which answers to one survey item keep a respondent in the sample.

    By id, never by position: the rule is stored, and outlives edits to the
    guide that would move a question or reorder its options. `option_ids` and
    `texts` (write-ins, as typed) are alternatives -- any of them keeps the
    respondent -- and `low`/`high` a range for a numeric, date or time item,
    either end open. A rule asks for values or for a range, not both.
    """

    question_id: UUID4
    option_ids: list[UUID4] = []
    texts: list[str] = []
    low: str | None = None
    high: str | None = None

    @model_validator(mode="after")
    def _values_or_range(self) -> Self:
        values = bool(self.option_ids or self.texts)
        bounded = self.low is not None or self.high is not None
        if values == bounded:
            raise ValueError(
                "A survey rule names options or write-ins, or a low..high "
                "range, and not both"
            )
        return self


class SampleRules(Schema):
    """What an interview must be to be in the sample. Every rule set must hold
    (AND); the values within one rule are alternatives (OR). A rule left
    unset does not narrow.

    The defaults are the "All respondents" sample: distributed interviews,
    whatever their status.
    """

    interview_types: list[InterviewType] = Field(
        default_factory=lambda: [InterviewType.DISTRIBUTED], min_length=1
    )
    statuses: list[InterviewStatus] | None = None
    languages: list[LanguageFilter] | None = None
    created_from: datetime.datetime | None = None
    created_to: datetime.datetime | None = None
    #: Guide versions, by the per-project number (`version_no`), as the
    #: interview list filters them.
    versions: list[int] | None = None
    #: One interview per participant ID: the one that got furthest. See
    #: `interview_cohort`.
    deduplicate_by_pid: bool = False
    #: Questions are AND-ed, as in Explore's survey filter.
    survey: list[SurveyRule] = []


class SampleCreate(Schema):
    name: str = Field(min_length=1, max_length=MAX_SAMPLE_NAME)
    description: str = ""
    rules: SampleRules = Field(default_factory=SampleRules)


class SampleUpdate(Schema):
    """A patch: an omitted field is left as it is. `rules` is refused on a
    frozen sample (`sample_frozen`)."""

    name: str | MISSING = Field(
        default=MISSING, min_length=1, max_length=MAX_SAMPLE_NAME
    )
    description: str | MISSING = MISSING
    rules: SampleRules | MISSING = MISSING


class SampleOverrideRequest(Schema):
    """Pin an interview into the sample (`included`) or out of it."""

    included: bool


class SampleOverride(Schema):
    interview_id: UUID4
    included: bool


class StaleSurveyRule(Schema):
    """A survey rule naming what the current guide no longer has.

    `option_ids` are the options it names that the question no longer offers;
    empty when it is the question itself that has gone. Such a rule still
    runs: an answer to a removed question is still an answer, and a write-in
    or a range is matched without the guide. An option that is gone, though,
    matches nobody, so the editor shows the rule rather than letting it go
    quiet.
    """

    question_id: UUID4
    question_missing: bool
    option_ids: list[UUID4] = []


class SamplePublic(Schema):
    id: UUID4
    project_id: UUID4
    name: str
    description: str
    rules: SampleRules
    is_default: bool
    frozen_at: datetime.datetime | None
    revision: int
    created_by_id: UUID4 | None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    #: How many interviews the sample holds now.
    size: int
    overrides: list[SampleOverride] = []
    stale: list[StaleSurveyRule] = []


class SampleInterview(Schema):
    """One interview of a sample, as its member list shows it."""

    id: UUID
    #: The interview's number in the project, as Explore shows it.
    number: int | None
    type: InterviewType
    status: InterviewStatus
    language: str | None
    created_at: datetime.datetime
    participant_pid: str | None
    #: True if pinned in by hand rather than matched by the rules.
    pinned: bool


class SamplePreviewRequest(Schema):
    """Rules not yet saved, to see what they would hold."""

    rules: SampleRules


class SamplePreview(Schema):
    """What a set of rules would hold, for the sample editor.

    `facets` are the survey items with their counts. Each item is counted over
    the interviews the other rules leave, so choosing an option shows what
    the rest of the item would add (see `survey_facets`).
    """

    size: int
    facets: SurveyFacets
    stale: list[StaleSurveyRule] = []
