"""Analysis samples: what they hold, and who may change them.

What a sample holds is tested on the service against a real schema, since it
is SQL plus the survey matching, and the order the rules are applied in is
the point (see `app/services/analysis/samples.py`). The routes are tested
through the app, for the wiring a repository cannot see: roles, the preview
gate, the 404 for another project's sample, and the error codes.
"""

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
from ainterviewer.types import InterviewStatus, MessageRole, MessageType
from app.auth import AuthToken
from app.db.crud import InterviewDataBase
from app.db.repositories.errors import (
    DefaultSampleError,
    SampleFrozenError,
    SampleNameTakenError,
    SampleNotFoundError,
)
from app.db.repositories.project import render_default_guide
from app.db.repositories.sample import DEFAULT_SAMPLE_NAME
from app.db.sqlite import register_sqlite
from app.db.tables import (
    AnalysisSampleTable,
    CollaboratorTable,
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
        *,
        pid: str | None = None,
        project: uuid.UUID | None = None,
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
        for question, (answer, item) in enumerate([(gender, GENDER), (age, AGE)]):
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

        assert preview.size == 1
        [gender] = [item for item in preview.facets.items if item.main_question == 0]
        # Counted over the Danish respondents, exempt from its own selection.
        assert [value.count for value in gender.values][:2] == [1, 1]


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
        assert preview.json()["size"] == 1

    def test_an_unknown_language_is_refused_by_the_schema(self, world):
        editor = client(world.user("Editor", CollaboratorRole.EDITOR))
        refused = editor.post(
            url(world), json={"name": "x", "rules": {"languages": ["DK"]}}
        )
        assert refused.status_code == 422
