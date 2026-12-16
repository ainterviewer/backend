"""Analysis samples: what they hold, and who may change them.

What a sample holds is tested on the service against a real schema, since it
is SQL plus the survey matching, and the order the rules are applied in is
the point (see `app/services/analysis/samples.py`). The routes are tested
through the app, for the wiring a repository cannot see: roles, the preview
gate, the 404 for another project's sample, and the error codes.
"""

import datetime
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ainterviewer.interview_guides import InterviewGuide, Question, QuestionSection
from ainterviewer.interview_guides.localized import (
    LocalizedInterviewGuide,
    LocalizedRadioItem,
)
from ainterviewer.interview_guides.survey_items import NumberItem, RadioItem
from ainterviewer.types import EmbeddingKind, InterviewStatus, MessageRole, MessageType
from app.auth import AuthToken
from app.db.crud import InterviewDataBase
from app.db.repositories.embedding import encode_vector
from app.db.repositories.errors import (
    DefaultSampleError,
    SampleFrozenError,
    SampleNameTakenError,
    SampleNotFoundError,
)
from app.db.repositories.project import render_default_guide
from app.db.repositories.sample import DEFAULT_SAMPLE_NAME, sample_rules
from app.db.sqlite import register_sqlite
from app.db.tables import (
    AnalysisSampleTable,
    CodeTable,
    CodingTable,
    CollaboratorTable,
    EmbeddingTable,
    InterviewTable,
    MessageTable,
    ParticipantTable,
    ProjectContentTable,
    ProjectFolderTable,
    ProjectParticipantTable,
    UserTable,
)
from app.dependencies import get_db
from app.main import app
from app.schemas.samples import SampleCreate, SampleRules, SampleUpdate, SurveyRule
from app.services.analysis import samples as service
from app.types import CollaboratorRole, InterviewType, Scope
from tests.helpers import create_schema

GENDER = RadioItem(options=["Female", "Male", "Non-binary"], with_other=True)
AGE = NumberItem()


def _guide() -> InterviewGuide:
    return InterviewGuide(
        question_sections=[
            QuestionSection(
                description="About you",
                questions=[
                    Question(main_question="Your gender?", survey_item=GENDER),
                    Question(main_question="Your age?", survey_item=AGE),
                    Question(main_question="How was your year?"),
                ],
            )
        ]
    )


class World:
    """A folder with two projects, and people with roles on it."""

    def __init__(self, session: Session):
        self.session = session
        self.db = InterviewDataBase(session)
        self.owner = self.user("Owner")
        folder = ProjectFolderTable(title="Folder")
        session.add(folder)
        session.flush()
        self.folder = folder.id
        self.project = self.db.projects.create_project(folder.id, "Ours", self.owner)
        self.other = self.db.projects.create_project(folder.id, "Theirs", self.owner)
        content = session.execute(
            select(ProjectContentTable).where(
                ProjectContentTable.project_id == self.project
            )
        ).scalar_one()
        content.guide = LocalizedInterviewGuide.from_rendered({"EN": _guide()}, "EN")
        session.commit()
        [questions] = [
            s.questions
            for s in self.db.projects.get_guide(self.project).question_sections
        ]
        self.gender = questions[0].id
        gender_item = questions[0].survey_item
        assert isinstance(gender_item, LocalizedRadioItem)
        self.female, self.male, self.non_binary = (
            option.id for option in gender_item.options
        )
        self.age = questions[1].id

    def user(self, name: str, role: CollaboratorRole | None = None) -> uuid.UUID:
        row = UserTable(
            email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.org",
            password="x",
            first_name=name,
        )
        self.session.add(row)
        self.session.flush()
        if role is not None:
            self.session.add(
                CollaboratorTable(folder_id=self.folder, user_id=row.id, role=role)
            )
            self.session.commit()
        return row.id

    def interview(
        self,
        gender: str | None = None,
        age: str | None = None,
        year: str | None = None,
        *,
        pid: str | None = None,
        project: uuid.UUID | None = None,
        gender_item: RadioItem = GENDER,
        **kwargs,
    ) -> uuid.UUID:
        project_id = project or self.project
        participant_id = None
        if pid is not None:
            # One link per participant and project, however many interviews.
            link = self.session.execute(
                select(ProjectParticipantTable)
                .join(ParticipantTable)
                .where(
                    ParticipantTable.pid == pid,
                    ProjectParticipantTable.project_id == project_id,
                )
            ).scalar_one_or_none()
            if link is None:
                person = ParticipantTable(folder_id=self.folder, pid=pid)
                link = ProjectParticipantTable(
                    project_id=project_id, participant=person
                )
                self.session.add(link)
                self.session.flush()
            participant_id = link.id
        guide = render_default_guide(self.session, project_id)
        assert guide is not None
        interview = InterviewTable(
            project_id=project_id,
            interview_guide=guide,
            participant_id=participant_id,
            **{
                "type": InterviewType.DISTRIBUTED,
                "status": InterviewStatus.COMPLETED,
                "language": "EN",
                **kwargs,
            },
        )
        self.session.add(interview)
        self.session.flush()
        position = 0
        for question, (answer, item) in enumerate(
            [(gender, gender_item), (age, AGE), (year, None)]
        ):
            if answer is None:
                continue
            ids = dict(
                zip(
                    ("section_id", "question_id"),
                    guide.ids_at(0, question),
                    strict=True,
                )
            )
            for role, content in (
                (MessageRole.ASSISTANT, "?"),
                (MessageRole.USER, answer),
            ):
                position += 1
                self.session.add(
                    MessageTable(
                        message_id=position,
                        interview_id=interview.id,
                        project_id=project_id,
                        role=role,
                        content=content,
                        section=0,
                        main_question=question,
                        sub_question=0,
                        message_type=MessageType.TEXT,
                        survey_item=item if role is MessageRole.ASSISTANT else None,
                        **ids,
                    )
                )
        self.session.commit()
        return interview.id

    def sample(self, name: str = "Sample", **rules) -> AnalysisSampleTable:
        return self.db.samples.create(
            self.project,
            self.owner,
            SampleCreate(name=name, rules=SampleRules(**rules)),
        )

    def held(self, sample: AnalysisSampleTable) -> set[uuid.UUID]:
        sample = self.db.samples.get(sample.project_id, sample.id)
        ids = service.sample_interviews(
            self.session, sample, self.db.projects.get_guide(sample.project_id)
        )
        return set(self.session.execute(ids).scalars())


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    register_sqlite(engine)
    create_schema(engine)
    return engine


@pytest.fixture
def world(engine):
    with Session(engine) as session:
        yield World(session)


class TestTheDefault:
    def test_a_new_project_has_one(self, world):
        [sample] = world.db.samples.for_project(world.project)
        assert sample.is_default
        assert sample.name == DEFAULT_SAMPLE_NAME

    def test_it_holds_every_distributed_interview_whatever_its_status(self, world):
        done = world.interview()
        abandoned = world.interview(status=InterviewStatus.INACTIVE)
        world.interview(type=InterviewType.MANUAL_TEST)
        world.interview(project=world.other)

        default = world.db.samples.get_default(world.project)
        assert world.held(default) == {done, abandoned}

    def test_it_cannot_be_deleted(self, world):
        default = world.db.samples.get_default(world.project)
        with pytest.raises(DefaultSampleError):
            world.db.samples.delete(world.project, default.id)

    def test_making_another_the_default_unmakes_the_first(self, world):
        first = world.db.samples.get_default(world.project)
        second = world.sample()

        world.db.samples.set_default(world.project, second.id)

        assert world.db.samples.get_default(world.project).id == second.id
        assert not world.db.samples.get(world.project, first.id).is_default
        world.db.samples.delete(world.project, first.id)

    def test_a_project_left_without_one_is_given_one(self, world):
        world.session.query(AnalysisSampleTable).delete()
        world.session.commit()

        assert world.db.samples.get_default(world.project).name == DEFAULT_SAMPLE_NAME

    def test_a_copied_project_copies_the_definitions_not_the_pins(self, world):
        kept = world.interview()
        sample = world.sample("Completed", statuses=[InterviewStatus.COMPLETED])
        world.db.samples.set_override(world.project, sample.id, kept, False)
        service.freeze(world.db, world.project, sample.id)

        copy = world.db.projects.clone_project(world.project, world.owner)

        samples = {s.name: s for s in world.db.samples.for_project(copy.id)}
        assert set(samples) == {DEFAULT_SAMPLE_NAME, "Completed"}
        assert samples[DEFAULT_SAMPLE_NAME].is_default
        assert samples["Completed"].frozen_at is None
        assert world.db.samples.overrides(samples["Completed"].id) == []

    def test_a_copy_drops_the_rules_on_versions_and_dates(self, world):
        # The source's version numbers would name the copy's versions of
        # those numbers, and its dates bound the source's fieldwork.
        world.sample(
            "Pilot",
            statuses=[InterviewStatus.COMPLETED],
            versions=[3, None],
            created_from=datetime.datetime(2026, 1, 1),
            created_before=datetime.datetime(2026, 2, 1),
        )

        copy = world.db.projects.clone_project(world.project, world.owner)

        [pilot] = [
            s for s in world.db.samples.for_project(copy.id) if s.name == "Pilot"
        ]
        rules = SampleRules.model_validate(pilot.rules)
        assert rules.statuses == [InterviewStatus.COMPLETED]
        assert rules.versions is None
        assert rules.created_from is None
        assert rules.created_before is None


class TestRules:
    def test_column_rules_are_and_ed(self, world):
        danish = world.interview(language="DA")
        world.interview(language="DA", status=InterviewStatus.INACTIVE)
        world.interview(language="EN")

        sample = world.sample(languages=["DA"], statuses=[InterviewStatus.COMPLETED])

        assert world.held(sample) == {danish}

    def test_test_interviews_only_when_asked_for(self, world):
        test = world.interview(type=InterviewType.MANUAL_TEST)
        real = world.interview()

        sample = world.sample(
            interview_types=[InterviewType.DISTRIBUTED, InterviewType.MANUAL_TEST]
        )

        assert world.held(sample) == {test, real}

    def test_a_survey_rule_names_options_by_id(self, world):
        woman = world.interview("Female")
        man = world.interview("Male")
        world.interview("Non-binary")

        sample = world.sample(
            survey=[
                SurveyRule(
                    question_id=world.gender, option_ids=[world.female, world.male]
                )
            ]
        )

        assert world.held(sample) == {woman, man}

    def test_a_write_in_is_named_by_its_text(self, world):
        kayaker = world.interview("Kayaker")
        world.interview("Female")

        sample = world.sample(
            survey=[SurveyRule(question_id=world.gender, texts=["kayaker "])]
        )

        assert world.held(sample) == {kayaker}

    def test_a_range_rule(self, world):
        young = world.interview(age="25")
        world.interview(age="40")

        sample = world.sample(survey=[SurveyRule(question_id=world.age, high="30")])

        assert world.held(sample) == {young}

    def test_survey_rules_on_two_items_are_and_ed(self, world):
        young_woman = world.interview("Female", "25")
        world.interview("Female", "40")
        world.interview("Male", "25")

        sample = world.sample(
            survey=[
                SurveyRule(question_id=world.gender, option_ids=[world.female]),
                SurveyRule(question_id=world.age, low="20", high="30"),
            ]
        )

        assert world.held(sample) == {young_woman}

    def test_an_option_the_guide_no_longer_offers_matches_nobody(self, world):
        world.interview("Female")
        gone = uuid.uuid4()

        sample = world.sample(
            survey=[SurveyRule(question_id=world.gender, option_ids=[gone])]
        )

        assert world.held(sample) == set()
        public = service.sample_public(world.db, sample)
        [stale] = public.stale
        assert stale.option_ids == [gone]
        assert not stale.question_missing

    def test_an_option_is_placed_by_the_guide_of_the_interview_s_version(self, world):
        # The answers carry positions in each interview's own option list,
        # so reordering the options between versions must not swap who a
        # rule on "Female" holds.
        first = world.db.versions.save_version(world.project, world.owner, None)
        before = world.interview("Female", content_version_id=first.id)
        guide = world.db.projects.get_guide(world.project).model_copy(deep=True)
        item = guide.question_sections[0].questions[0].survey_item
        assert isinstance(item, LocalizedRadioItem)
        item.options[0], item.options[1] = item.options[1], item.options[0]
        world.db.projects.update_guide(world.project, guide)
        second = world.db.versions.save_version(world.project, world.owner, None)
        reordered = RadioItem(options=["Male", "Female", "Non-binary"], with_other=True)
        after = world.interview(
            "Female", gender_item=reordered, content_version_id=second.id
        )
        world.interview("Male", gender_item=reordered, content_version_id=second.id)
        world.interview("Male", content_version_id=first.id)

        sample = world.sample(
            survey=[SurveyRule(question_id=world.gender, option_ids=[world.female])]
        )

        assert world.held(sample) == {before, after}
        assert service.stats(world.db, sample).funnel.survey == 2
        preview = service.preview(world.db, world.project, sample_rules(sample))
        assert preview.stats.funnel.size == 2

    def test_started_before_is_exclusive_and_misses_no_fraction_of_a_second(
        self, world
    ):
        last_moment = world.interview(
            created_at=datetime.datetime(2026, 3, 1, 23, 59, 59, 999000)
        )
        world.interview(created_at=datetime.datetime(2026, 3, 2))

        sample = world.sample(created_before=datetime.datetime(2026, 3, 2))

        assert world.held(sample) == {last_moment}

    def test_one_interview_per_participant_the_furthest(self, world):
        world.interview(pid="p1", status=InterviewStatus.INACTIVE)
        finished = world.interview(pid="p1")
        alone = world.interview()

        sample = world.sample(deduplicate_by_pid=True)

        assert world.held(sample) == {finished, alone}

    def test_dedup_picks_among_the_interviews_the_rules_keep(self, world):
        """The furthest *qualifying* interview, not the furthest one, which the
        survey rule would then throw away."""
        world.interview("Male", pid="p1")
        woman = world.interview("Female", pid="p1", status=InterviewStatus.INACTIVE)

        sample = world.sample(
            deduplicate_by_pid=True,
            survey=[SurveyRule(question_id=world.gender, option_ids=[world.female])],
        )

        assert world.held(sample) == {woman}

    def test_a_rule_asks_for_values_or_a_range_not_both(self, world):
        with pytest.raises(ValueError):
            SurveyRule(question_id=world.age, texts=["x"], low="1")
        with pytest.raises(ValueError):
            SurveyRule(question_id=world.age)


class TestPins:
    def test_a_pin_overrules_the_rules_both_ways(self, world):
        kept = world.interview()
        test = world.interview(type=InterviewType.MANUAL_TEST)
        sample = world.sample()

        world.db.samples.set_override(world.project, sample.id, kept, False)
        world.db.samples.set_override(world.project, sample.id, test, True)

        assert world.held(sample) == {test}

    def test_a_pin_survives_deduplication(self, world):
        first = world.interview(pid="p1")
        second = world.interview(pid="p1")
        sample = world.sample(deduplicate_by_pid=True)
        [kept] = world.held(sample)
        dropped = first if kept == second else second

        world.db.samples.set_override(world.project, sample.id, dropped, True)

        assert world.held(sample) == {first, second}

    def test_unpinning_hands_the_interview_back_to_the_rules(self, world):
        kept = world.interview()
        sample = world.sample()
        world.db.samples.set_override(world.project, sample.id, kept, False)

        world.db.samples.clear_override(world.project, sample.id, kept)

        assert world.held(sample) == {kept}

    def test_another_project_s_interview_cannot_be_pinned(self, world):
        theirs = world.interview(project=world.other)
        sample = world.sample()

        with pytest.raises(SampleNotFoundError):
            world.db.samples.set_override(world.project, sample.id, theirs, True)

    def test_every_change_bumps_the_revision(self, world):
        kept = world.interview()
        sample = world.sample()
        revisions = [sample.revision]
        for change in (
            lambda: world.db.samples.set_override(
                world.project, sample.id, kept, False
            ),
            lambda: world.db.samples.clear_override(world.project, sample.id, kept),
            lambda: world.db.samples.update(
                world.project, sample.id, SampleUpdate(rules=SampleRules())
            ),
            lambda: world.db.samples.freeze(world.project, sample.id, [kept]),
            lambda: world.db.samples.unfreeze(world.project, sample.id),
        ):
            revisions.append(change().revision)
        assert revisions == sorted(set(revisions))


class TestFreezing:
    def test_a_frozen_sample_takes_in_nothing_new(self, world):
        early = world.interview()
        sample = world.sample()
        service.freeze(world.db, world.project, sample.id)

        world.interview()

        assert world.held(sample) == {early}

    def test_a_frozen_sample_keeps_what_its_rules_have_since_dropped(self, world):
        interview = world.interview(status=InterviewStatus.ACTIVE)
        sample = world.sample(statuses=[InterviewStatus.ACTIVE])
        service.freeze(world.db, world.project, sample.id)

        world.session.get(InterviewTable, interview).status = InterviewStatus.COMPLETED
        world.session.commit()

        assert world.held(sample) == {interview}

    def test_pins_still_apply_and_survive_unfreezing(self, world):
        early = world.interview()
        sample = world.sample()
        service.freeze(world.db, world.project, sample.id)
        world.db.samples.set_override(world.project, sample.id, early, False)
        assert world.held(sample) == set()

        late = world.interview()
        world.db.samples.unfreeze(world.project, sample.id)

        assert world.held(sample) == {late}

    def test_freezing_twice_keeps_the_first_snapshot(self, world):
        # As two freezes at once do: the second finds the sample marked.
        early = world.interview()
        sample = world.sample()
        world.db.samples.freeze(world.project, sample.id, [early])
        late = world.interview()

        world.db.samples.freeze(world.project, sample.id, [early, late])

        assert world.held(sample) == {early}

    def test_a_frozen_sample_s_rules_cannot_change(self, world):
        sample = world.sample()
        service.freeze(world.db, world.project, sample.id)

        with pytest.raises(SampleFrozenError):
            world.db.samples.update(
                world.project, sample.id, SampleUpdate(rules=SampleRules())
            )
        renamed = world.db.samples.update(
            world.project, sample.id, SampleUpdate(name="Renamed")
        )
        assert renamed.name == "Renamed"


class TestNames:
    def test_two_samples_cannot_share_a_name(self, world):
        world.sample("Pilot")
        with pytest.raises(SampleNameTakenError):
            world.sample("Pilot")

    def test_another_project_may_use_it(self, world):
        world.sample("Pilot")
        world.db.samples.create(world.other, world.owner, SampleCreate(name="Pilot"))


class TestPreview:
    def test_it_counts_unsaved_rules_and_their_facets(self, world):
        world.interview("Female", language="DA")
        world.interview("Male", language="DA")
        world.interview("Female", language="EN")

        preview = service.preview(
            world.db,
            world.project,
            SampleRules(
                languages=["DA"],
                survey=[
                    SurveyRule(question_id=world.gender, option_ids=[world.female])
                ],
            ),
        )

        assert preview.stats.funnel.size == 1
        [gender] = [item for item in preview.facets.items if item.main_question == 0]
        # Counted over the Danish respondents, exempt from its own selection.
        assert [value.count for value in gender.values][:2] == [1, 1]


class TestStatistics:
    def test_the_funnel_counts_each_step(self, world):
        # Danish respondents who chose "Female", one per participant.
        first = world.interview("Female", language="DA", pid="p1")
        world.interview(
            "Female", language="DA", pid="p1", status=InterviewStatus.ACTIVE
        )
        world.interview("Male", language="DA")
        english = world.interview("Female", language="EN")
        world.interview("Female", language="DA", type=InterviewType.MANUAL_TEST)
        sample = world.sample(
            languages=["DA"],
            deduplicate_by_pid=True,
            survey=[SurveyRule(question_id=world.gender, option_ids=[world.female])],
        )
        world.db.samples.set_override(world.project, sample.id, english, True)
        world.db.samples.set_override(world.project, sample.id, first, False)

        funnel = service.stats(world.db, sample).funnel

        assert (funnel.columns, funnel.survey, funnel.one_per_participant) == (
            3,
            2,
            1,
        )
        assert (funnel.base, funnel.pinned_in, funnel.pinned_out) == (1, 1, 1)
        assert funnel.size == len(world.held(sample)) == 1

    def test_a_step_whose_rule_is_unset_repeats_the_one_before(self, world):
        world.interview(pid="p1")
        world.interview(pid="p1")
        funnel = service.stats(world.db, world.sample()).funnel
        assert (funnel.columns, funnel.survey, funnel.one_per_participant) == (
            2,
            2,
            2,
        )

    def test_a_pin_that_agrees_with_the_rules_counts_for_nothing(self, world):
        kept = world.interview()
        sample = world.sample()
        world.db.samples.set_override(world.project, sample.id, kept, True)
        funnel = service.stats(world.db, sample).funnel
        assert (funnel.base, funnel.pinned_in, funnel.size) == (1, 0, 1)

    def test_the_breakdowns(self, world):
        early = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        late = datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC)
        world.interview(language="DA", created_at=early)
        world.interview(language="DA", status=InterviewStatus.ACTIVE)
        world.interview(language="EN", created_at=late)
        world.interview(language="EN", type=InterviewType.MANUAL_TEST)

        stats = service.stats(world.db, world.sample())

        def counts(facets):
            return {facet.value: facet.count for facet in facets}

        assert counts(stats.type) == {"distributed": 3}
        assert counts(stats.status) == {"completed": 2, "active": 1}
        assert counts(stats.language) == {"DA": 2, "EN": 1}
        # No interview here ran a stored version.
        assert counts(stats.version) == {service.NO_VERSION: 3}
        assert stats.first_created_at == early
        assert stats.last_created_at is not None and stats.last_created_at > late

    def test_the_version_breakdown_adds_up_to_the_sample(self, world):
        saved = world.db.versions.save_version(world.project, world.owner, "Pilot")
        world.interview(content_version_id=saved.id)
        world.interview()

        version = service.stats(world.db, world.sample()).version

        assert [(f.value, f.count, f.label) for f in version] == [
            (str(saved.version_no), 1, f"#{saved.version_no} · Pilot"),
            (service.NO_VERSION, 1, service.NO_VERSION_LABEL),
        ]

    def test_the_version_rule_can_name_interviews_without_a_version(self, world):
        saved = world.db.versions.save_version(world.project, world.owner, None)
        versioned = world.interview(content_version_id=saved.id)
        unversioned = world.interview()

        def held(*versions):
            return world.held(world.sample(str(versions), versions=list(versions)))

        assert held(saved.version_no) == {versioned}
        assert held(None) == {unversioned}
        assert held(saved.version_no, None) == {versioned, unversioned}

    def test_a_preview_counts_the_project_s_interviews_without_a_version(self, world):
        saved = world.db.versions.save_version(world.project, world.owner, None)
        world.interview(content_version_id=saved.id)
        world.interview(type=InterviewType.MANUAL_TEST)

        assert service.preview(world.db, world.project, SampleRules()).unversioned == 1

    def test_a_frozen_sample_counts_its_snapshot(self, world):
        world.interview()
        sample = world.sample()
        service.freeze(world.db, world.project, sample.id)
        world.interview()

        funnel = service.stats(
            world.db, world.db.samples.get(world.project, sample.id)
        ).funnel

        assert (funnel.columns, funnel.survey, funnel.one_per_participant) == (
            None,
            None,
            None,
        )
        assert (funnel.base, funnel.size) == (1, 1)

    def test_a_preview_applies_the_pins_of_the_sample_it_edits(self, world):
        world.interview()
        test = world.interview(type=InterviewType.MANUAL_TEST)
        sample = world.sample()
        world.db.samples.set_override(world.project, sample.id, test, True)
        rules = SampleRules(statuses=[InterviewStatus.COMPLETED])

        unsaved = service.preview(world.db, world.project, rules).stats.funnel
        edited = service.preview(world.db, world.project, rules, sample).stats.funnel

        assert (unsaved.pinned_in, unsaved.size) == (0, 1)
        assert (edited.pinned_in, edited.size) == (1, 2)


# ==================== Routes ====================


@pytest.fixture
def api(engine, world):
    def _db():
        with Session(engine) as session:
            yield InterviewDataBase(session)

    app.dependency_overrides[get_db] = _db
    yield
    app.dependency_overrides.clear()


def client(user_id: uuid.UUID, features=("codebook",)) -> TestClient:
    token = AuthToken(
        user_id=user_id, scope=Scope.USER, preview_features=list(features)
    ).encode()
    return TestClient(app, cookies={"access_token": token})


def url(world, *parts: object) -> str:
    return "/".join(
        [f"/api/projects/{world.project}/analysis/samples", *map(str, parts)]
    ).rstrip("/")


@pytest.mark.usefixtures("api")
class TestRoutes:
    def test_viewers_read_editors_write(self, world):
        viewer = client(world.user("Viewer", CollaboratorRole.VIEWER))
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))

        [default] = viewer.get(url(world)).json()
        assert default["is_default"] and default["size"] == 0
        assert viewer.post(url(world), json={"name": "Mine"}).status_code == 403

        created = editor.post(url(world), json={"name": "Mine"})
        assert created.status_code == 201
        sample = created.json()
        assert sample["rules"]["interview_types"] == ["distributed"]
        assert viewer.get(url(world, sample["id"])).status_code == 200
        assert (
            viewer.patch(url(world, sample["id"]), json={"name": "x"}).status_code
            == 403
        )

    def test_an_annotator_may_not_define_samples(self, world):
        annotator = client(world.user("Annotator", CollaboratorRole.ANNOTATOR))
        assert annotator.post(url(world), json={"name": "Mine"}).status_code == 403

    def test_either_preview_feature_opens_them(self, world):
        editor = world.user("Editor", CollaboratorRole.EDITOR)
        assert client(editor, ["report"]).get(url(world)).status_code == 200
        refused = client(editor, []).get(url(world))
        assert refused.status_code == 403
        assert refused.json()["code"] == "preview_features_required"

    def test_another_project_s_sample_is_not_found(self, world):
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))
        theirs = world.db.samples.get_default(world.other)

        assert editor.get(url(world, theirs.id)).status_code == 404
        assert editor.delete(url(world, theirs.id)).status_code == 404

    def test_the_error_codes(self, world):
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))
        [default] = editor.get(url(world)).json()

        refused = editor.delete(url(world, default["id"]))
        assert (refused.status_code, refused.json()["code"]) == (409, "default_sample")

        taken = editor.post(url(world), json={"name": DEFAULT_SAMPLE_NAME})
        assert (taken.status_code, taken.json()["code"]) == (409, "sample_name_taken")

        assert editor.post(url(world, default["id"], "freeze")).status_code == 200
        frozen = editor.patch(url(world, default["id"]), json={"rules": {}})
        assert (frozen.status_code, frozen.json()["code"]) == (409, "sample_frozen")

    def test_pinning_and_the_member_list(self, world):
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))
        test = world.interview(type=InterviewType.MANUAL_TEST)
        real = world.interview()
        [default] = editor.get(url(world)).json()

        pinned = editor.put(
            url(world, default["id"], "overrides", test), json={"included": True}
        ).json()
        assert pinned["size"] == 2
        assert pinned["overrides"] == [{"interview_id": str(test), "included": True}]

        members = editor.get(url(world, default["id"], "interviews")).json()
        assert members["total"] == 2
        assert {(m["id"], m["pinned"]) for m in members["items"]} == {
            (str(test), True),
            (str(real), False),
        }

        unpinned = editor.delete(url(world, default["id"], "overrides", test)).json()
        assert unpinned["size"] == 1

    def test_the_interviews_outside_a_sample(self, world):
        viewer = client(world.user("Viewer", CollaboratorRole.VIEWER))
        test = world.interview(type=InterviewType.MANUAL_TEST)
        dropped = world.interview()
        world.interview()
        world.interview(project=world.other)
        default = world.db.samples.get_default(world.project)
        world.db.samples.set_override(world.project, default.id, dropped, False)

        outside = viewer.get(
            url(world, default.id, "interviews"), params={"outside": True}
        ).json()

        # Another project's interviews are nobody's to pin.
        assert outside["total"] == 2
        assert {(m["id"], m["pinned"]) for m in outside["items"]} == {
            (str(test), False),
            (str(dropped), True),
        }

    def test_preview(self, world):
        viewer = client(world.user("Viewer", CollaboratorRole.VIEWER))
        world.interview("Female")
        world.interview("Male")

        preview = viewer.post(
            url(world, "preview"),
            json={
                "rules": {
                    "survey": [
                        {
                            "question_id": str(world.gender),
                            "option_ids": [str(world.male)],
                        }
                    ]
                }
            },
        )

        assert preview.status_code == 200
        assert preview.json()["stats"]["funnel"]["size"] == 1

    def test_statistics(self, world):
        viewer = client(world.user("Viewer", CollaboratorRole.VIEWER))
        world.interview()
        default = world.db.samples.get_default(world.project).id

        stats = viewer.get(url(world, default, "stats"))

        assert stats.status_code == 200
        assert stats.json()["funnel"]["size"] == 1
        assert stats.json()["status"] == [
            {"value": "completed", "count": 1, "label": None}
        ]

    def test_a_preview_of_another_project_s_sample_is_not_found(self, world):
        viewer = client(world.user("Viewer", CollaboratorRole.VIEWER))
        theirs = world.db.samples.get_default(world.other).id
        preview = viewer.post(
            url(world, "preview"), json={"rules": {}, "sample_id": str(theirs)}
        )
        assert preview.status_code == 404

    def test_an_unknown_language_is_refused_by_the_schema(self, world):
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))
        refused = editor.post(
            url(world), json={"name": "x", "rules": {"languages": ["DK"]}}
        )
        assert refused.status_code == 422


@pytest.mark.usefixtures("api")
class TestTheViewsCountOverTheSample:
    """Every analysis view takes the sample and counts over it: one real
    interview and one manual test, read through the default (distributed
    only) and through a sample that takes tests too."""

    @pytest.fixture
    def setup(self, world):
        viewer = client(
            world.user("Viewer", CollaboratorRole.VIEWER), ["codebook", "report"]
        )
        real = world.interview("Female", "25", "Busy.")
        test = world.interview("Male", "40", "Quiet.", type=InterviewType.MANUAL_TEST)
        default = world.db.samples.get_default(world.project)
        both = world.sample(
            "With tests",
            interview_types=[InterviewType.DISTRIBUTED, InterviewType.MANUAL_TEST],
        )
        return viewer, real, test, default.id, both.id

    def test_explore_browses_the_sample(self, world, setup):
        viewer, real, test, default, both = setup
        path = f"/api/projects/{world.project}/analysis/embeddings/browse"

        def interviews(sample):
            response = viewer.get(
                path, params={"sample_id": sample, "kind": "interview"}
            )
            assert response.status_code == 200
            return {item["interview_id"] for item in response.json()["items"]}

        assert interviews(default) == {str(real)}
        assert interviews(both) == {str(real), str(test)}

    def test_explore_s_filters_narrow_within_the_sample(self, world, setup):
        viewer, _, test, _, both = setup
        response = viewer.get(
            f"/api/projects/{world.project}/analysis/embeddings/browse",
            params={"sample_id": both, "kind": "interview", "survey": "0,0=option:1"},
        )
        assert [item["interview_id"] for item in response.json()["items"]] == [
            str(test)
        ]

    def test_survey_facets_are_drawn_from_the_sample(self, world, setup):
        viewer, _, _, default, _ = setup
        response = viewer.get(
            f"/api/projects/{world.project}/analysis/embeddings/survey-facets",
            params={"sample_id": default},
        )
        [gender] = [
            item for item in response.json()["items"] if item["main_question"] == 0
        ]
        assert [value["count"] for value in gender["values"]][:2] == [1, 0]

    def test_the_report_counts_the_sample(self, world, setup):
        viewer, _, _, default, both = setup
        path = f"/api/report/projects/{world.project}/item-distributions"
        for sample, expected in ((default, 1), (both, 2)):
            report = viewer.get(path, params={"sample_id": sample}).json()
            assert report["total_interviews"] == expected
            # The project's, whatever the sample: what colours are assigned by.
            assert report["languages"] == ["EN"]

    def test_coding_lists_the_sample_s_messages(self, world, setup):
        viewer, _, _, default, both = setup
        path = f"/api/analysis/{world.project}/messages/count"
        # Three questions and three answers an interview.
        assert viewer.post(path, json={"sample_id": str(default)}).json() == 6
        assert viewer.post(path, json={"sample_id": str(both)}).json() == 12

    def test_codebook_counts_are_within_the_sample(self, world, setup):
        viewer, real, test, default, both = setup
        code = CodeTable(project_id=world.project, name="Cost")
        world.session.add(code)
        world.session.flush()
        for interview in (real, test):
            message = world.session.execute(
                select(MessageTable.id).where(
                    MessageTable.interview_id == interview,
                    MessageTable.role == MessageRole.USER,
                )
            ).first()
            assert message is not None
            world.session.add(
                CodingTable(code_id=code.id, message_id=message[0], user_id=world.owner)
            )
        world.session.commit()

        path = f"/api/projects/{world.project}/analysis/codebook/counts"
        assert viewer.get(path, params={"sample_id": default}).json() == {
            str(code.id): 1
        }
        assert viewer.get(path, params={"sample_id": both}).json() == {str(code.id): 2}

    def test_explore_s_status_counts_the_sample(self, world, setup):
        viewer, real, test, default, both = setup
        for interview, language in ((real, "DA"), (test, "EN")):
            world.session.add(
                EmbeddingTable(
                    kind=EmbeddingKind.INTERVIEW,
                    project_id=world.project,
                    interview_id=interview,
                    language=language,
                    model="test",
                    dim=2,
                    chunk_key=f"interview-{interview}",
                    content_hash=f"hash-{interview}",
                    vector=encode_vector([1.0, 0.0]),
                )
            )
        world.session.commit()
        path = f"/api/projects/{world.project}/analysis/embeddings/status"

        def status(sample):
            response = viewer.get(path, params={"sample_id": sample})
            assert response.status_code == 200
            body = response.json()
            return body["coverage"], body["languages"], body["total"]

        assert status(default) == ({"interview": 1}, {"DA": 1}, 1)
        assert status(both) == ({"interview": 2}, {"DA": 1, "EN": 1}, 2)

    def test_every_view_requires_a_sample(self, world, setup):
        viewer = setup[0]
        project = world.project
        for response in (
            viewer.get(f"/api/projects/{project}/analysis/embeddings/status"),
            viewer.get(f"/api/projects/{project}/analysis/embeddings/browse"),
            viewer.get(f"/api/report/projects/{project}/item-distributions"),
            viewer.get(f"/api/projects/{project}/analysis/codebook/counts"),
            viewer.post(f"/api/analysis/{project}/messages/count", json={}),
        ):
            assert response.status_code == 422

    def test_another_project_s_sample_is_not_found(self, world, setup):
        viewer = setup[0]
        theirs = world.db.samples.get_default(world.other).id
        project = world.project
        for response in (
            viewer.get(
                f"/api/projects/{project}/analysis/embeddings/status",
                params={"sample_id": theirs},
            ),
            viewer.get(
                f"/api/projects/{project}/analysis/embeddings/browse",
                params={"sample_id": theirs},
            ),
            viewer.get(
                f"/api/report/projects/{project}/item-distributions",
                params={"sample_id": theirs},
            ),
            viewer.post(
                f"/api/analysis/{project}/messages/count",
                json={"sample_id": str(theirs)},
            ),
        ):
            assert response.status_code == 404
