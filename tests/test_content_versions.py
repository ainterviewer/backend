"""Versions of a project's content: publishing, snapshots, restore, pruning,
and the semantic version a publish gets.

These pin that respondents only ever see what was published, that a test runs
the draft without duplicating snapshots, and that the version number says
whether interviews on either side of it are comparable.
"""

import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import (
    InterviewGuide,
    LocalizedConsent,
    LocalizedInterviewGuide,
    Question,
    QuestionSection,
    RadioItem,
)
from ainterviewer.interview_guides.localized import LocalizedQuestion
from app.db.crud import InterviewDataBase
from app.db.repositories.errors import (
    ContentRevisionError,
    NotPublishedError,
    ProjectLanguageError,
    PublishError,
)
from app.db.tables import (
    InterviewTable,
    ProjectContentTable,
    ProjectContentVersionTable,
    ProjectFolderTable,
    ProjectTable,
    UserTable,
)
from app.db.versioning import Bump, classify
from app.errors import AppError
from app.types import ContentPart, ContentVersionKind, InterviewType, ProjectStatus
from tests.helpers import create_schema


@pytest.fixture
def db():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enforce(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    create_schema(engine)
    with Session(engine) as session:
        user = UserTable(email="a@example.com", password="x", first_name="Ada")
        folder = ProjectFolderTable(title="f")
        session.add_all([user, folder])
        session.commit()
        database = InterviewDataBase(session)
        project_id = database.projects.create_project(
            folder_id=folder.id, title="p", owner_id=user.id, default_language="EN"
        )
        database.projects.update_guide(project_id, _guide())
        yield database, project_id, user.id


def _guide() -> LocalizedInterviewGuide:
    en = InterviewGuide(
        introduction="Hello",
        question_sections=[
            QuestionSection(
                description="Section",
                questions=[
                    Question(main_question="How are you?"),
                    Question(
                        main_question="Pick one",
                        survey_item=RadioItem(options=["Yes", "No"]),
                    ),
                ],
            )
        ],
    )
    return LocalizedInterviewGuide.from_rendered({"EN": en}, structure="EN")


def _content(database, project_id) -> ProjectContentTable:
    return database.session.execute(
        select(ProjectContentTable).where(ProjectContentTable.project_id == project_id)
    ).scalar_one()


def _edit_guide(database, project_id, edit):
    guide = database.projects.get_guide(project_id).model_copy(deep=True)
    edit(guide)
    database.projects.update_guide(project_id, guide)


# ---- publishing --------------------------------------------------------------


def test_a_new_project_is_not_published(db):
    database, project_id, _ = db

    with pytest.raises(NotPublishedError):
        database.versions.published(project_id)
    status = database.versions.status(project_id)
    assert status.published is None
    assert status.has_unpublished_changes
    assert status.next_semver == "1.0.0"


def test_publishing_snapshots_the_draft_and_respondents_keep_it(db):
    database, project_id, user_id = db

    first = database.versions.publish(project_id, user_id, "Launch")
    assert (first.semver, first.label, first.created_by_name) == (
        "1.0.0",
        "Launch",
        "Ada",
    )
    assert first.is_published

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))

    # The draft moved on; respondents did not.
    assert database.versions.published(project_id).guide.introduction == {"EN": "Hello"}
    assert database.versions.status(project_id).has_unpublished_changes


def test_publishing_an_unchanged_draft_changes_nothing(db):
    database, project_id, user_id = db
    first = database.versions.publish(project_id, user_id, None)

    again = database.versions.publish(project_id, user_id, None)

    assert again.id == first.id
    assert database.versions.list_versions(project_id, 10, 0)[1] == 1


def test_publishing_is_refused_while_a_language_lacks_text(db):
    database, project_id, user_id = db
    _content(database, project_id).languages = ["EN", "DA"]
    database.session.commit()

    with pytest.raises(PublishError) as raised:
        database.versions.publish(project_id, user_id, None)

    assert "guide.introduction" in raised.value.missing["DA"]
    assert "EN" not in raised.value.missing


def test_emails_count_towards_a_complete_language(db):
    database, project_id, _ = db
    database.projects.set_participant_email_template(
        project_id, "EN", "Hi", "<p>Hi</p>"
    )
    status = database.versions.status(project_id)
    assert status.missing == {}

    _content(database, project_id).languages = ["EN", "DA"]
    database.session.commit()

    missing = database.versions.status(project_id).missing["DA"]
    assert "emails.invite.subject" in missing


# ---- semantic versions -------------------------------------------------------


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (lambda g: g.introduction.update(EN="Hi"), Bump.PATCH),
        (lambda g: g.introduction.update(DA="Hej"), Bump.PATCH),
        (
            lambda g: g.question_sections[0].questions.append(
                LocalizedQuestion(main_question={"EN": "New?"})
            ),
            Bump.MINOR,
        ),
        (lambda g: g.question_sections[0].questions.reverse(), Bump.MINOR),
        (
            lambda g: setattr(g.question_sections[0].questions[0], "max_probes_n", 1),
            Bump.MINOR,
        ),
        (lambda g: g.question_sections[0].questions.pop(0), Bump.MAJOR),
        (lambda g: g.question_sections.clear(), Bump.MAJOR),
        (
            lambda g: g.question_sections[0].questions[1].survey_item.options.pop(),
            Bump.MAJOR,
        ),
    ],
    ids=[
        "wording",
        "translation",
        "question added",
        "reordered",
        "setting",
        "question removed",
        "section removed",
        "option removed",
    ],
)
def test_the_bump_follows_whether_interviews_stay_comparable(db, edit, expected):
    database, project_id, _ = db
    # Offered before the snapshot, so the translation is the only change.
    _content(database, project_id).languages = ["EN", "DA"]
    database.session.commit()
    before = _content(database, project_id)
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.MANUAL)

    _edit_guide(database, project_id, edit)

    assert classify(snapshot, before) == expected


def test_adding_an_option_is_minor(db):
    database, project_id, _ = db
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.MANUAL)

    def add(g):
        item = g.question_sections[0].questions[1].survey_item
        item.options.append(item.options[0].model_copy(update={"id": uuid.uuid4()}))

    _edit_guide(database, project_id, add)

    assert classify(snapshot, _content(database, project_id)) == Bump.MINOR


def test_consent_is_a_patch(db):
    database, project_id, _ = db
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.MANUAL)

    database.projects.update_consent(
        project_id, LocalizedConsent(title={"EN": "Consent"}, text={"EN": "OK?"})
    )

    assert classify(snapshot, _content(database, project_id)) == Bump.PATCH


def test_versions_number_on_from_the_last_publish(db):
    database, project_id, user_id = db
    assert database.versions.publish(project_id, user_id, None).semver == "1.0.0"

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    assert database.versions.status(project_id).pending_bump == "patch"
    assert database.versions.publish(project_id, user_id, None).semver == "1.0.1"

    _edit_guide(
        database,
        project_id,
        lambda g: g.question_sections[0].questions.append(
            LocalizedQuestion(main_question={"EN": "Added"})
        ),
    )
    assert database.versions.publish(project_id, user_id, None).semver == "1.1.0"

    _edit_guide(database, project_id, lambda g: g.question_sections[0].questions.pop())
    assert database.versions.publish(project_id, user_id, None).semver == "2.0.0"


def test_the_bump_can_be_raised_but_not_lowered(db):
    database, project_id, user_id = db
    database.versions.publish(project_id, user_id, None)

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    assert (
        database.versions.publish(project_id, user_id, None, Bump.MAJOR).semver
        == "2.0.0"
    )

    _edit_guide(database, project_id, lambda g: g.question_sections[0].questions.pop())
    with pytest.raises(PublishError):
        database.versions.publish(project_id, user_id, None, Bump.MINOR)


def test_republishing_restored_content_still_moves_forward(db):
    database, project_id, user_id = db
    first = database.versions.publish(project_id, user_id, None)
    _edit_guide(database, project_id, lambda g: g.question_sections[0].questions.pop())
    database.versions.publish(project_id, user_id, None)  # 2.0.0

    database.versions.restore(project_id, first.id, user_id)

    # The question comes back: an addition against 2.0.0, numbered after it.
    assert database.versions.publish(project_id, user_id, None).semver == "2.1.0"


# ---- snapshots, restore, pruning --------------------------------------------


def test_test_snapshots_are_deduped_and_reuse_the_published_version(db):
    database, project_id, user_id = db
    published = database.versions.publish(project_id, user_id, None)

    # The draft is what was published: no snapshot of its own.
    assert (
        database.versions.snapshot(project_id, ContentVersionKind.TEST).id
        == published.id
    )

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    one = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    two = database.versions.snapshot(project_id, ContentVersionKind.TEST)

    assert one.id == two.id and one.kind == ContentVersionKind.TEST
    assert one.major is None


def test_restore_replaces_the_draft_and_keeps_what_it_replaced(db):
    database, project_id, user_id = db
    first = database.versions.publish(project_id, user_id, None)
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))

    database.versions.restore(project_id, first.id, user_id)

    assert database.projects.get_guide(project_id).introduction == {"EN": "Hello"}
    (backup,) = [
        v
        for v in database.versions.list_versions(project_id, 10, 0)[0]
        if v.kind == ContentVersionKind.RESTORE
    ]
    assert backup.label == "Before restoring version 1"
    restored = database.versions.get_version(project_id, backup.id)
    assert restored.guide.introduction == {"EN": "Hi"}


def test_the_history_marks_the_versions_holding_the_draft(db):
    database, project_id, user_id = db

    def matching():
        versions, _ = database.versions.list_versions(project_id, 10, 0)
        return {v.version_no for v in versions if v.matches_draft}

    first = database.versions.publish(project_id, user_id, None)
    assert first.matches_draft
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    assert matching() == set()

    saved = database.versions.save_version(project_id, user_id, None)
    assert saved.matches_draft
    assert matching() == {saved.version_no}

    # Not only the newest: restoring brings an older one back level with it.
    database.versions.restore(project_id, first.id, user_id)
    assert matching() == {first.version_no}


def test_prune_keeps_saved_published_and_referenced_versions(db):
    database, project_id, user_id = db
    published = database.versions.publish(project_id, user_id, None)
    manual = database.versions.save_version(project_id, user_id, "Keep me")

    tests = []
    for n in range(5):
        _edit_guide(
            database, project_id, lambda g, n=n: g.introduction.update(EN=f"v{n}")
        )
        tests.append(database.versions.snapshot(project_id, ContentVersionKind.TEST))
    referenced = tests[0]
    database.session.add(
        InterviewTable(
            project_id=project_id,
            interview_guide=InterviewGuide(),
            type=InterviewType.MANUAL_TEST,
            content_version_id=referenced.id,
        )
    )
    database.session.commit()

    database.versions.prune(project_id, keep=1)
    database.session.commit()

    kept = set(
        database.session.execute(
            select(ProjectContentVersionTable.id).where(
                ProjectContentVersionTable.project_id == project_id
            )
        ).scalars()
    )
    assert {published.id, manual.id, referenced.id, tests[-1].id} == kept


def test_interview_list_names_the_version_each_ran(db):
    database, project_id, user_id = db
    published = database.versions.publish(project_id, user_id, None)
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    snapshot.label = "Shorter intro"

    def interview(type_, version_id):
        row = InterviewTable(
            project_id=project_id,
            interview_guide=InterviewGuide(),
            type=type_,
            content_version_id=version_id,
        )
        database.session.add(row)
        return row

    live = interview(InterviewType.DISTRIBUTED, published.id)
    test = interview(InterviewType.MANUAL_TEST, snapshot.id)
    legacy = interview(InterviewType.DISTRIBUTED, None)
    database.session.commit()

    summaries, _ = database.interviews.get_interviews(
        project_id,
        interview_types=list(InterviewType),
        sorting_column="version_no",
        sorting_order="desc",
    )
    by_id = {s.id: (s.version_no, s.semver, s.version_label) for s in summaries}
    assert by_id == {
        live.id: (published.version_no, "1.0.0", None),
        test.id: (snapshot.version_no, None, "Shorter intro"),
        legacy.id: (None, None, None),
    }
    # Newest version first; where NULL lands differs between databases.
    versioned = [s.id for s in summaries if s.version_no is not None]
    assert versioned == [test.id, live.id]


def test_interview_list_filters_and_counts_by_version(db):
    database, project_id, user_id = db
    published = database.versions.publish(project_id, user_id, None)
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    snapshot = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    snapshot.label = "Shorter intro"

    def interview(version_id):
        row = InterviewTable(
            project_id=project_id,
            interview_guide=InterviewGuide(),
            type=InterviewType.MANUAL_TEST,
            content_version_id=version_id,
        )
        database.session.add(row)
        return row

    on_published = [interview(published.id), interview(published.id)]
    on_snapshot = interview(snapshot.id)
    interview(None)
    database.session.commit()
    scope = {"interview_types": list(InterviewType)}

    rows, total = database.interviews.get_interviews(
        project_id, versions=[snapshot.version_no], **scope
    )
    assert [row.id for row in rows] == [on_snapshot.id]
    assert total == 1

    # Its own selection is left out of the version facet, and an interview
    # without a version is not offered.
    facets = database.interviews.get_interview_facets(
        project_id, versions=[snapshot.version_no], **scope
    )
    assert facets["version"] == {
        str(published.version_no): len(on_published),
        str(snapshot.version_no): 1,
    }

    names = database.interviews.get_version_names(
        project_id, [published.version_no, snapshot.version_no]
    )
    assert names == {
        published.version_no: "v1.0.0",
        snapshot.version_no: f"#{snapshot.version_no} · Shorter intro",
    }


# ---- revisions ---------------------------------------------------------------


def test_a_content_write_bumps_the_revision_but_publishing_does_not(db):
    database, project_id, user_id = db
    start = _content(database, project_id).revision

    database.versions.publish(project_id, user_id, None)
    assert _content(database, project_id).revision == start

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))
    assert _content(database, project_id).revision == start + 1

    database.versions.check_revision(project_id, start + 1)
    with pytest.raises(ContentRevisionError) as raised:
        database.versions.check_revision(project_id, start)
    assert raised.value.current == start + 1


def test_a_write_bumps_only_its_own_part_and_the_overall_revision(db):
    database, project_id, _ = db
    before = _content(database, project_id)
    start = {part: before.revision_of(part) for part in ContentPart}
    overall = before.revision

    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Hi"))

    after = _content(database, project_id)
    assert after.revision == overall + 1
    assert after.revision_of(ContentPart.GUIDE) == start[ContentPart.GUIDE] + 1
    for part in set(ContentPart) - {ContentPart.GUIDE}:
        assert after.revision_of(part) == start[part]

    # So an editor holding the consent's revision can still save it, and one
    # holding the guide's old one cannot.
    database.versions.check_revision(
        project_id, start[ContentPart.CONSENT], ContentPart.CONSENT
    )
    with pytest.raises(ContentRevisionError) as raised:
        database.versions.check_revision(
            project_id, start[ContentPart.GUIDE], ContentPart.GUIDE
        )
    assert raised.value.part == ContentPart.GUIDE


# ---- languages in progress ---------------------------------------------------


@pytest.mark.anyio
async def test_a_language_in_progress_is_drafted_but_not_published(db):
    database, project_id, user_id = db
    projects = database.projects
    database.versions.publish(project_id, user_id, None)

    await projects.add_project_language(project_id, "DA", translate=False)

    # New, so in progress: it holds nothing back, and respondents get no DA.
    assert database.versions.status(project_id).missing == {}
    database.versions.publish(project_id, user_id, None)
    published = projects.get_available_languages_optimized(project_id, "published")
    assert [lang["code"] for lang in published] == ["EN"]
    with pytest.raises(NoResultFound):
        projects.get_project_localization(project_id, "DA", source="published")
    fallback = projects.get_project_localization(
        project_id, "DA", source="published", or_default=True
    )
    assert fallback.language == "EN"

    # Editors and test interviews still have it.
    draft = projects.get_available_languages_optimized(project_id)
    assert {lang["code"]: lang["in_progress"] for lang in draft} == {
        "DA": True,
        "EN": False,
    }
    test = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    assert projects.get_project_localization(project_id, "DA", source=test.id)


@pytest.mark.anyio
async def test_marking_a_language_ready_offers_it_and_holds_it_to_complete(db):
    database, project_id, user_id = db
    projects = database.projects
    await projects.add_project_language(project_id, "DA", translate=False)
    database.versions.publish(project_id, user_id, None)
    before = database.versions.snapshot(project_id, ContentVersionKind.MANUAL)

    projects.set_language_in_progress(project_id, "DA", False)

    assert classify(before, _content(database, project_id)) == Bump.MINOR
    with pytest.raises(PublishError) as raised:
        database.versions.publish(project_id, user_id, None)
    assert "DA" in raised.value.missing


@pytest.mark.anyio
async def test_the_default_is_never_in_progress(db):
    database, project_id, _ = db

    with pytest.raises(ProjectLanguageError):
        database.projects.set_language_in_progress(project_id, "EN", True)

    content = _content(database, project_id)
    content.languages_in_progress = ["EN"]
    with pytest.raises(IntegrityError):
        database.session.commit()
    database.session.rollback()


@pytest.mark.anyio
async def test_removing_a_language_takes_it_out_of_progress_too(db):
    database, project_id, _ = db
    await database.projects.add_project_language(project_id, "DA", translate=False)

    database.projects.remove_project_language(project_id, "DA")

    assert _content(database, project_id).languages_in_progress == []


@pytest.mark.anyio
async def test_emails_go_out_only_in_offered_languages(db):
    database, project_id, user_id = db
    projects = database.projects
    projects.set_participant_email_template(project_id, "EN", "Hi", "<p>Hi</p>")
    await projects.add_project_language(project_id, "DA", translate=False)
    projects.set_participant_email_template(project_id, "DA", "Hej", "<p>Hej</p>")
    database.versions.publish(project_id, user_id, None)

    sent = projects.get_participant_email_templates_ordered(project_id)

    assert [language for language, _, _ in sent] == ["EN"]


# ---- copying a project -------------------------------------------------------


def _versions_of(database, project_id) -> list[ProjectContentVersionTable]:
    return list(
        database.session.execute(
            select(ProjectContentVersionTable).where(
                ProjectContentVersionTable.project_id == project_id
            )
        ).scalars()
    )


def test_a_copy_starts_its_own_history_from_the_draft(db):
    database, project_id, user_id = db
    database.versions.publish(project_id, user_id, "Launch")
    database.versions.save_version(project_id, user_id, "Saved")
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Draft"))

    copy = database.projects.clone_project(project_id, user_id)

    assert database.projects.get_guide(copy.id).introduction == {"EN": "Draft"}
    (first,) = _versions_of(database, copy.id)
    assert (first.kind, first.label, first.created_by_id, first.major) == (
        ContentVersionKind.MANUAL,
        "Copied from p",
        user_id,
        None,
    )
    status = database.versions.status(copy.id)
    assert status.published is None
    assert status.next_semver == "1.0.0"
    assert (copy.cloned_from_project_id, copy.cloned_from_version_id) == (
        project_id,
        None,
    )
    assert len(_versions_of(database, project_id)) == 2


def test_a_copy_can_start_from_a_version(db):
    database, project_id, user_id = db
    launch = database.versions.publish(project_id, user_id, "Launch")
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="Draft"))
    saved = database.versions.save_version(project_id, user_id, None)

    from_launch = database.projects.clone_project(project_id, user_id, launch.id)
    from_saved = database.projects.clone_project(
        project_id, user_id, saved.id, title="Pilot"
    )
    assert from_saved.title == "Pilot"

    assert database.projects.get_guide(from_launch.id).introduction == {"EN": "Hello"}
    assert from_launch.cloned_from_version_id == launch.id
    assert [v.label for v in _versions_of(database, from_launch.id)] == [
        "Copied from p, v1.0.0"
    ]
    assert [v.label for v in _versions_of(database, from_saved.id)] == [
        f"Copied from p, version {saved.version_no}"
    ]
    # The source's draft is left alone.
    assert database.projects.get_guide(project_id).introduction == {"EN": "Draft"}


def test_a_copy_of_an_inactive_project_starts_active(db):
    database, project_id, user_id = db
    database.projects.change_project_status(project_id, ProjectStatus.INACTIVE)

    copy = database.projects.clone_project(project_id, user_id)

    assert copy.status == ProjectStatus.ACTIVE
    assert database.projects.get_project(project_id).status == ProjectStatus.INACTIVE


def test_clone_title_conflict_can_be_retried_without_an_extra_copy(db):
    database, project_id, user_id = db
    with pytest.raises(AppError) as conflict:
        database.projects.clone_project(project_id, user_id, title="p")
    assert conflict.value.status == 409
    copy = database.projects.clone_project(project_id, user_id, title="Field study")
    assert copy.title == "Field study"
    assert sorted(database.session.scalars(select(ProjectTable.title))) == [
        "Field study",
        "p",
    ]


def test_a_copy_cannot_start_from_another_projects_version(db):
    database, project_id, user_id = db
    other = database.projects.clone_project(project_id, user_id)
    (foreign,) = _versions_of(database, other.id)

    with pytest.raises(NoResultFound):
        database.projects.clone_project(project_id, user_id, foreign.id)
    titles = database.session.execute(select(ProjectTable.title)).scalars()
    assert sorted(titles) == ["p", "p (Copy)"]


def test_a_copy_forgets_a_deleted_source_but_keeps_its_label(db):
    database, project_id, user_id = db
    launch = database.versions.publish(project_id, user_id, None)
    copy = database.projects.clone_project(project_id, user_id, launch.id)

    database.projects.delete_project(project_id)

    kept = database.projects.get_project(copy.id)
    assert (kept.cloned_from_project_id, kept.cloned_from_version_id) == (None, None)
    assert [v.label for v in _versions_of(database, copy.id)] == [
        "Copied from p, v1.0.0"
    ]


def test_pruning_the_version_a_copy_came_from_forgets_it(db):
    database, project_id, user_id = db
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="v0"))
    tested = database.versions.snapshot(project_id, ContentVersionKind.TEST)
    database.session.commit()
    copy = database.projects.clone_project(project_id, user_id, tested.id)
    _edit_guide(database, project_id, lambda g: g.introduction.update(EN="v1"))
    database.versions.snapshot(project_id, ContentVersionKind.TEST)
    database.session.commit()

    assert database.versions.prune(project_id, keep=1) == 1
    database.session.commit()

    kept = database.projects.get_project(copy.id)
    assert (kept.cloned_from_project_id, kept.cloned_from_version_id) == (
        project_id,
        None,
    )
