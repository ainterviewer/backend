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
from .interviews import FacetCount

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
    #: Started at or after this.
    created_from: datetime.datetime | None = None
    #: Started before this, exclusive, so a range ending on a day ends at
    #: the next day's start and misses no fraction of its last second.
    created_before: datetime.datetime | None = None
    #: Guide versions, by the per-project number (`version_no`), as the
    #: interview list filters them. `None` is the interviews that ran no
    #: version: those from before content versions existed.
    versions: list[int | None] | None = None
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
    #: Put where it is by hand rather than by the rules: pinned in, for a
    #: member; pinned out, for an interview outside the sample.
    pinned: bool


class SampleFunnel(Schema):
    """How a sample comes to its size, step by step in the order the rules
    apply (see `app/services/analysis/samples.py`). Each step counts what is
    left after it, so a step whose rule is unset repeats the one before.

    The rule steps are null for a frozen sample, which holds its snapshot
    whatever the rules match now.
    """

    #: By the interview's own fields: type, status, language, created, version.
    columns: int | None
    #: ... then by survey answers.
    survey: int | None
    #: ... then one interview per participant ID.
    one_per_participant: int | None
    #: What the pins apply to: the last rule step, or the snapshot.
    base: int
    #: Interviews the pins add that the base lacks.
    pinned_in: int
    #: Interviews the pins take out that the base holds.
    pinned_out: int
    size: int


class SampleStats(Schema):
    """Who a sample holds, for the Sample page.

    The breakdowns count interviews; one with no language or no version is
    left out of that breakdown. The completion rate is the status breakdown's
    `completed` over `funnel.size`.
    """

    funnel: SampleFunnel
    type: list[FacetCount] = []
    status: list[FacetCount] = []
    language: list[FacetCount] = []
    #: Guide versions by `version_no`, newest first, each with its name as
    #: the interview list names it, then `"none"` for interviews that ran no
    #: version.
    version: list[FacetCount] = []
    first_created_at: datetime.datetime | None = None
    last_created_at: datetime.datetime | None = None


class SamplePreviewRequest(Schema):
    """Rules not yet saved, to see what they would hold.

    `sample_id` names the saved sample being edited, if any: its pins apply,
    as they would once the rules are saved.
    """

    rules: SampleRules
    sample_id: UUID4 | None = None


class SamplePreview(Schema):
    """What a set of rules would hold, for the sample editor.

    `facets` are the survey items with their counts. Each item is counted over
    the interviews the other rules leave, so choosing an option shows what
    the rest of the item would add (see `survey_facets`).
    """

    stats: SampleStats
    facets: SurveyFacets
    stale: list[StaleSurveyRule] = []
    #: The project's interviews that ran no version, so the editor offers
    #: them as a choice of the version rule only where there are some.
    unversioned: int = 0
