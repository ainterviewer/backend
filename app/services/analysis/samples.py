"""Which interviews an analysis sample holds.

A sample is stored as rules (`SampleRules`), pins (interviews put in or kept
out by hand) and, once frozen, a snapshot. It holds:

    (snapshot if frozen, else what the rules match now)  + pinned in  - pinned out

The rules are applied in this order, which matters:

1. the interview's own columns -- type, status, language, created, version;
2. the survey answers (`matching_interviews`);
3. one per participant (`interview_cohort`), over what 1 and 2 left, so the
   interview kept for a participant is the furthest *among those that
   qualify* rather than one the rules then throw away;
4. the pins, last, so pinning a second interview of the same participant
   keeps both: a pin is the analyst overruling the rules, deduplication
   included.

A frozen sample stores the result of 1-3, not of 4, so its pins can still be
changed, and unfreezing goes back to the rules with the pins as they are.

Survey rules name questions and options by id; `survey_filter_by_id` turns
them into the `SurveyFilter` Explore's survey filter compiles to as well,
placing each option where the guide of each interview's own version put it.
"""

import datetime
from collections import Counter
from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import Select, func, select, union
from sqlalchemy.orm import Session

from ainterviewer.interview_guides.localized import LocalizedInterviewGuide

from ...db.crud import InterviewDataBase
from ...db.repositories.sample import sample_rules
from ...db.search.interviews import InterviewScope, interview_conditions
from ...db.search.survey_answers import (
    OptionValue,
    Range,
    SurveyFilter,
    TextValue,
    Value,
    matching_interviews,
    normalize_answer,
)
from ...db.tables import (
    AnalysisSampleMemberTable,
    AnalysisSampleOverrideTable,
    AnalysisSampleTable,
    InterviewTable,
    ParticipantTable,
    ProjectContentVersionTable,
    ProjectParticipantTable,
)
from ...schemas.common import PaginatedResponse
from ...schemas.interviews import FacetCount
from ...schemas.samples import (
    SampleFunnel,
    SampleInterview,
    SampleOverride,
    SamplePreview,
    SamplePublic,
    SampleRules,
    SampleStats,
    StaleSurveyRule,
    SurveyRule,
)
from .cohort import interview_cohort
from .facets import survey_facets

#: The version breakdown's value for interviews that ran no content version
#: -- those from before versions existed, which the version rule names `None`.
NO_VERSION = "none"
NO_VERSION_LABEL = "Before versions"

#: A guide's questions, each with its option ids in the order the guide
#: offers them (empty for a question with no options).
OptionOrder = dict[UUID, list[UUID]]


def option_order(guide: LocalizedInterviewGuide | None) -> OptionOrder:
    order: OptionOrder = {}
    if guide is not None:
        for section in guide.question_sections:
            for question in section.questions:
                offered = getattr(question.survey_item, "options", None) or []
                order[question.id] = [option.id for option in offered]
    return order


def _chosen(rule: SurveyRule, offered: list[UUID] | None) -> tuple[Value, ...]:
    """What a value rule chooses, its options placed as `offered` orders
    them. Possibly empty, which `matching_interviews` reads as nobody."""
    chosen: list[Value] = [
        OptionValue(offered.index(option))
        for option in rule.option_ids
        if offered and option in offered
    ]
    chosen.extend(TextValue(normalize_answer(text)) for text in rule.texts)
    return tuple(dict.fromkeys(chosen))


def survey_filter_by_id(
    rules: Sequence[SurveyRule],
    guide: LocalizedInterviewGuide | None,
    versions: Mapping[UUID, OptionOrder] | None = None,
) -> tuple[SurveyFilter | None, list[StaleSurveyRule]]:
    """A sample's survey rules as a `SurveyFilter`, and the rules that name
    what the draft guide no longer has.

    The filter matches options by position in the option list each
    respondent saw, which is their interview's version's: an edit between
    versions can reorder it. So ids are placed through each version's own
    order (`versions`, `SurveyFilter.by_version`), and through the draft's
    for interviews of a version not given or of none -- those from before
    versions, whose copies carry no option ids.

    An option a version does not offer matches none of its interviews
    rather than being dropped: dropping it would leave a rule that has lost
    all its options asking for nothing, which is everyone. One the draft no
    longer offers is reported as stale.
    """
    current = option_order(guide)

    values: dict[UUID, tuple[Value, ...]] = {}
    ranges: dict[UUID, Range] = {}
    stale: list[StaleSurveyRule] = []
    by_choice: list[SurveyRule] = []
    for rule in rules:
        offered = current.get(rule.question_id)
        missing = [
            option for option in rule.option_ids if option not in (offered or [])
        ]
        if offered is None or missing:
            stale.append(
                StaleSurveyRule(
                    question_id=rule.question_id,
                    question_missing=offered is None,
                    option_ids=missing,
                )
            )

        if rule.low is not None or rule.high is not None:
            ranges[rule.question_id] = Range(low=rule.low, high=rule.high)
            continue

        values[rule.question_id] = _chosen(rule, offered)
        by_choice.append(rule)

    if not values and not ranges:
        return None, stale
    by_version = {
        version: {
            rule.question_id: _chosen(rule, order.get(rule.question_id))
            for rule in by_choice
        }
        for version, order in (versions or {}).items()
    }
    return SurveyFilter(values=values, ranges=ranges, by_version=by_version), stale


#: The option orders of content versions read so far, by version id. A
#: version never changes once written, so its guide is parsed once per
#: process rather than on every request a sample answers.
_VERSION_ORDERS: dict[UUID, OptionOrder] = {}
_MAX_VERSION_ORDERS = 1024


def _version_orders(session: Session, within: Select) -> dict[UUID, OptionOrder]:
    """The option orders of the versions the interviews of `within` ran."""
    ran = {
        version
        for version in session.execute(
            select(InterviewTable.content_version_id)
            .where(InterviewTable.id.in_(within))
            .distinct()
        ).scalars()
        if version is not None
    }
    unread = ran - _VERSION_ORDERS.keys()
    if unread:
        for version_id, guide in session.execute(
            select(
                ProjectContentVersionTable.id, ProjectContentVersionTable.guide
            ).where(ProjectContentVersionTable.id.in_(unread))
        ):
            if len(_VERSION_ORDERS) >= _MAX_VERSION_ORDERS:
                del _VERSION_ORDERS[next(iter(_VERSION_ORDERS))]
            _VERSION_ORDERS[version_id] = option_order(guide)
    return {
        version: _VERSION_ORDERS[version]
        for version in ran
        if version in _VERSION_ORDERS
    }


def _survey_filter(
    session: Session,
    rules: SampleRules,
    guide: LocalizedInterviewGuide | None,
    within: Select,
) -> tuple[SurveyFilter | None, list[StaleSurveyRule]]:
    """`survey_filter_by_id` for the interviews of `within`, reading the
    versions they ran only when a rule chooses options."""
    by_option = any(
        rule.option_ids and rule.low is None and rule.high is None
        for rule in rules.survey
    )
    versions = _version_orders(session, within) if by_option else None
    return survey_filter_by_id(rules.survey, guide, versions)


def _column_conditions(project_id: UUID, rules: SampleRules) -> list:
    return interview_conditions(
        project_id,
        types=rules.interview_types,
        statuses=rules.statuses,
        languages=rules.languages,
        created_from=rules.created_from,
        created_before=rules.created_before,
        versions=rules.versions,
    )


def _survey_conditions(
    session: Session,
    project_id: UUID,
    rules: SampleRules,
    guide: LocalizedInterviewGuide | None,
    columns: list,
) -> list:
    """Step 2: the survey rules, over what the column rules leave."""
    within = select(InterviewTable.id).where(*columns)
    parsed, _ = _survey_filter(session, rules, guide, within)
    if parsed is None:
        return []
    allowed = matching_interviews(session, project_id, parsed, within=within)
    return [InterviewTable.id.in_(sorted(allowed))]


def _one_per_participant(conditions: list, rules: SampleRules) -> Select:
    """Step 3, over the interviews `conditions` leave."""
    cohort = interview_cohort(
        (InterviewTable.id.label("id"),),
        conditions,
        deduplicate_by_pid=rules.deduplicate_by_pid,
        name="sample_matches",
    )
    return select(cohort.c.id)


def matching(
    session: Session,
    project_id: UUID,
    rules: SampleRules,
    guide: LocalizedInterviewGuide | None,
    *,
    survey: bool = True,
) -> Select:
    """What `rules` match now, before any pins, as a select of interview ids
    (steps 1-3 of the module docstring).

    `survey=False` leaves the survey rules out, which is what the editor's
    facets are counted over: each item is exempt from its own selection.
    """
    conditions = _column_conditions(project_id, rules)
    if survey:
        conditions += _survey_conditions(session, project_id, rules, guide, conditions)
    return _one_per_participant(conditions, rules)


def _snapshot(sample_id: UUID) -> Select:
    return select(AnalysisSampleMemberTable.interview_id.label("id")).where(
        AnalysisSampleMemberTable.sample_id == sample_id
    )


def _pins(sample_id: UUID, *, included: bool) -> Select:
    return select(AnalysisSampleOverrideTable.interview_id.label("id")).where(
        AnalysisSampleOverrideTable.sample_id == sample_id,
        AnalysisSampleOverrideTable.included.is_(included),
    )


def _with_pins(base: Select, sample_id: UUID) -> Select:
    """Step 4: `base` with the sample's pins in, and without its pins out."""
    held = union(base, _pins(sample_id, included=True)).subquery("sample_held")
    return select(held.c.id).where(held.c.id.not_in(_pins(sample_id, included=False)))


def sample_interviews(
    session: Session,
    sample: AnalysisSampleTable,
    guide: LocalizedInterviewGuide | None,
) -> Select:
    """The interviews the sample holds, as a select of ids (`id`)."""
    if sample.frozen_at is not None:
        base = _snapshot(sample.id)
    else:
        base = matching(session, sample.project_id, sample_rules(sample), guide)
    return _with_pins(base, sample.id)


def sample_scope(
    db: InterviewDataBase, project_id: UUID, sample_id: UUID
) -> InterviewScope:
    """The sample an analysis request names, resolved for composing into its
    queries. A sample of another project is not found (404)."""
    sample = db.samples.get(project_id, sample_id)
    return InterviewScope(
        key=(sample.id, sample.revision),
        ids=sample_interviews(db.session, sample, db.projects.get_guide(project_id)),
    )


def count(session: Session, ids: Select) -> int:
    return session.execute(
        select(func.count()).select_from(ids.subquery())
    ).scalar_one()


def sample_public(db: InterviewDataBase, sample: AnalysisSampleTable) -> SamplePublic:
    """The sample as the API serves it, with its size and stale rules."""
    guide = db.projects.get_guide(sample.project_id)
    rules = sample_rules(sample)
    _, stale = survey_filter_by_id(rules.survey, guide)
    return SamplePublic(
        id=sample.id,
        project_id=sample.project_id,
        name=sample.name,
        description=sample.description,
        rules=rules,
        is_default=sample.is_default,
        frozen_at=sample.frozen_at,
        revision=sample.revision,
        created_by_id=sample.created_by_id,
        created_at=sample.created_at,
        updated_at=sample.updated_at,
        size=count(db.session, sample_interviews(db.session, sample, guide)),
        overrides=[
            SampleOverride(interview_id=pin.interview_id, included=pin.included)
            for pin in db.samples.overrides(sample.id)
        ],
        stale=stale,
    )


def freeze(db: InterviewDataBase, project_id: UUID, sample_id: UUID) -> SamplePublic:
    """Snapshot what the sample's rules match now, before pins."""
    sample = db.samples.get(project_id, sample_id)
    if sample.frozen_at is None:
        guide = db.projects.get_guide(project_id)
        ids = list(
            db.session.execute(
                matching(db.session, project_id, sample_rules(sample), guide)
            ).scalars()
        )
        sample = db.samples.freeze(project_id, sample_id, ids)
    return sample_public(db, sample)


def _stats(
    db: InterviewDataBase,
    project_id: UUID,
    rules: SampleRules,
    guide: LocalizedInterviewGuide | None,
    *,
    sample_id: UUID | None = None,
    frozen: bool = False,
) -> SampleStats:
    """The funnel and breakdowns of what `rules` hold, with the pins of
    `sample_id` if given, and from its snapshot instead of the rules if
    `frozen`."""
    session = db.session
    if frozen:
        assert sample_id is not None
        base = _snapshot(sample_id)
        steps: tuple[int | None, ...] = (None, None, None)
        after_rules = count(session, base)
    else:
        columns = _column_conditions(project_id, rules)
        after_columns = count(session, select(InterviewTable.id).where(*columns))
        surveyed = _survey_conditions(session, project_id, rules, guide, columns)
        after_survey = (
            count(session, select(InterviewTable.id).where(*columns, *surveyed))
            if surveyed
            else after_columns
        )
        base = _one_per_participant(columns + surveyed, rules)
        after_rules = count(session, base) if rules.deduplicate_by_pid else after_survey
        steps = (after_columns, after_survey, after_rules)

    held = base
    pinned_in = pinned_out = 0
    if sample_id is not None:
        held = _with_pins(base, sample_id)
        pinned_in = count(
            session,
            _pins(sample_id, included=True).where(
                AnalysisSampleOverrideTable.interview_id.not_in(base)
            ),
        )
        pinned_out = count(
            session,
            _pins(sample_id, included=False).where(
                AnalysisSampleOverrideTable.interview_id.in_(base)
            ),
        )

    # One grouped query for every breakdown: the combinations of a sample's
    # types, statuses, languages and versions are few.
    ids = held.subquery()
    rows = session.execute(
        select(
            InterviewTable.type,
            InterviewTable.status,
            InterviewTable.language,
            ProjectContentVersionTable.version_no,
            func.count(),
            func.min(InterviewTable.created_at),
            func.max(InterviewTable.created_at),
        )
        .join(ids, ids.c.id == InterviewTable.id)
        .outerjoin(
            ProjectContentVersionTable,
            InterviewTable.content_version_id == ProjectContentVersionTable.id,
        )
        .group_by(
            InterviewTable.type,
            InterviewTable.status,
            InterviewTable.language,
            ProjectContentVersionTable.version_no,
        )
    ).all()

    types: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    languages: Counter[str] = Counter()
    versions: Counter[int] = Counter()
    unversioned = 0
    first: datetime.datetime | None = None
    last: datetime.datetime | None = None
    for type_, status, language, version_no, n, earliest, latest in rows:
        types[type_.value] += n
        statuses[status.value] += n
        if language is not None:
            languages[language] += n
        if version_no is not None:
            versions[version_no] += n
        else:
            unversioned += n
        first = earliest if first is None else min(first, earliest)
        last = latest if last is None else max(last, latest)

    names = db.interviews.get_version_names(project_id, list(versions))
    return SampleStats(
        funnel=SampleFunnel(
            columns=steps[0],
            survey=steps[1],
            one_per_participant=steps[2],
            base=after_rules,
            pinned_in=pinned_in,
            pinned_out=pinned_out,
            size=sum(types.values()),
        ),
        type=_counts(types),
        status=_counts(statuses),
        language=_counts(languages),
        # Newest first, as the interview list orders them, then the
        # interviews that ran no version, so the breakdown adds up to the
        # sample like the others do.
        version=[
            FacetCount(value=str(no), count=n, label=names.get(no))
            for no, n in sorted(versions.items(), reverse=True)
        ]
        + (
            [FacetCount(value=NO_VERSION, count=unversioned, label=NO_VERSION_LABEL)]
            if unversioned
            else []
        ),
        first_created_at=first,
        last_created_at=last,
    )


def _counts(counts: Counter[str]) -> list[FacetCount]:
    """By value rather than by count, so a breakdown keeps its order while
    the editor's rules change under it."""
    return [FacetCount(value=value, count=n) for value, n in sorted(counts.items())]


def stats(db: InterviewDataBase, sample: AnalysisSampleTable) -> SampleStats:
    """The funnel and breakdowns of a saved sample."""
    return _stats(
        db,
        sample.project_id,
        sample_rules(sample),
        db.projects.get_guide(sample.project_id),
        sample_id=sample.id,
        frozen=sample.frozen_at is not None,
    )


def preview(
    db: InterviewDataBase,
    project_id: UUID,
    rules: SampleRules,
    sample: AnalysisSampleTable | None = None,
) -> SamplePreview:
    """What unsaved rules would hold, with the survey items counted for the
    editor: over what the other rules leave, each item exempt from its own
    selection (see `survey_facets`).

    `sample` is the saved sample being edited: its pins apply, as they will
    once the rules are saved. Its snapshot does not, since rules are only
    saved on a sample that is not frozen.
    """
    session = db.session
    guide = db.projects.get_guide(project_id)
    columns = select(InterviewTable.id).where(*_column_conditions(project_id, rules))
    parsed, stale = _survey_filter(session, rules, guide, columns)
    scope = set(
        session.execute(
            matching(session, project_id, rules, guide, survey=False)
        ).scalars()
    )
    return SamplePreview(
        stats=_stats(
            db,
            project_id,
            rules,
            guide,
            sample_id=sample.id if sample is not None else None,
        ),
        # Items drawn from what the column rules allow, so the editor offers
        # the answers of the interviews the sample could hold.
        facets=survey_facets(session, project_id, columns, scope, parsed),
        stale=stale,
        unversioned=count(
            session,
            select(InterviewTable.id).where(
                InterviewTable.project_id == project_id,
                InterviewTable.content_version_id.is_(None),
            ),
        ),
    )


def members(
    db: InterviewDataBase,
    sample: AnalysisSampleTable,
    offset: int,
    limit: int,
    *,
    outside: bool = False,
) -> PaginatedResponse[SampleInterview]:
    """A page of the interviews the sample holds, oldest first -- or, with
    `outside`, of the project's interviews it does not, which is where an
    interview is pinned in from."""
    session = db.session
    held = sample_interviews(session, sample, db.projects.get_guide(sample.project_id))
    listed = (
        select(InterviewTable.id.label("id")).where(
            InterviewTable.project_id == sample.project_id,
            InterviewTable.id.not_in(held),
        )
        if outside
        else held
    )
    # Pinned in among the members, pinned out among the rest.
    pinned = {
        pin.interview_id
        for pin in db.samples.overrides(sample.id)
        if pin.included is not outside
    }
    numbers = db.embeddings.interview_numbers(sample.project_id)
    ids = listed.subquery()

    rows = session.execute(
        select(InterviewTable, ParticipantTable.pid)
        .join(ids, ids.c.id == InterviewTable.id)
        .outerjoin(
            ProjectParticipantTable,
            InterviewTable.participant_id == ProjectParticipantTable.id,
        )
        .outerjoin(
            ParticipantTable,
            ProjectParticipantTable.participant_id == ParticipantTable.id,
        )
        .order_by(InterviewTable.created_at, InterviewTable.id)
        .offset(offset)
        .limit(limit)
    ).all()

    return PaginatedResponse(
        items=[
            SampleInterview(
                id=interview.id,
                number=numbers.get(interview.id),
                type=interview.type,
                status=interview.status,
                language=interview.language,
                created_at=interview.created_at,
                participant_pid=pid,
                pinned=interview.id in pinned,
            )
            for interview, pid in rows
        ],
        total=count(session, listed),
    )
