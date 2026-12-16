"""Development resource URLs survive reseeding; random IDs remain opt-in."""

from contextlib import nullcontext

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from ainterviewer.utils import now
from app.db.cli import cli
from app.db.crud import InterviewDataBase
from app.db.seed.accounts import create as create_accounts
from app.db.seed.ids import seed_uuid, stable_ids
from app.db.seed.projects import create as create_projects
from app.db.tables import Base, InterviewTable, MessageTable, ProjectFolderTable
from tests.helpers import create_schema


def _seed(*, random_uuids=False, check=None):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    create_schema(engine)
    try:
        with Session(engine) as session:
            db = InterviewDataBase(session)
            with nullcontext() if random_uuids else stable_ids(session):
                create_projects(db, session, create_accounts(db, session))
            if check is not None:
                check(session)
            ids = {
                table.name: set(session.scalars(select(table.c.id)))
                for table in Base.metadata.sorted_tables
            }
            # The listener must not affect subsequent application inserts.
            folder = ProjectFolderTable(title="Created after seeding")
            session.add(folder)
            session.commit()
            assert folder.id != seed_uuid("projectfolder", 3)
            return ids
    finally:
        engine.dispose()


def test_seed_resource_ids_are_stable():
    first = _seed()
    assert first == _seed()
    assert len(first["project"]) == 8
    assert first["interview"]
    assert first["project"] == {seed_uuid("project", n) for n in range(1, 9)}
    assert all(id.version == 4 for ids in first.values() for id in ids)


def test_random_seed_resource_ids_change():
    first, second = _seed(random_uuids=True), _seed(random_uuids=True)
    for table, ids in first.items():
        assert ids.isdisjoint(second[table])


def test_cli_random_uuids_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.db.cli.reset_and_seed", lambda **kwargs: calls.append(kwargs)
    )
    runner = CliRunner()
    assert runner.invoke(cli, ["seed-dev", "--yes"]).exit_code == 0
    assert runner.invoke(cli, ["seed-dev", "--yes", "--random-uuids"]).exit_code == 0
    assert calls == [
        {"yes": True, "random_uuids": False},
        {"yes": True, "random_uuids": True},
    ]


def test_seeded_messages_name_their_questions():
    """As the interview loop does: the analysis views match questions by id."""

    def check(session):
        placed = session.scalars(
            select(MessageTable).where(MessageTable.main_question.is_not(None))
        ).all()
        assert placed
        assert all(
            m.question_id is not None and m.section_id is not None for m in placed
        )

    _seed(check=check)


def test_seeded_interviews_come_in_over_days():
    """As a collection does, so date rules and orderings have something to
    tell apart; each started, and its transcript lies within its time."""

    def check(session):
        interviews = session.scalars(select(InterviewTable)).all()
        assert interviews
        today = now().date()
        for interview in interviews:
            assert interview.started_at == interview.created_at
            assert interview.created_at.date() < today
            assert interview.last_updated is not None
            for message in interview.messages:
                assert (
                    interview.started_at <= message.created_at <= interview.last_updated
                )
        by_project = {}
        for interview in interviews:
            by_project.setdefault(interview.project_id, set()).add(
                interview.created_at.date()
            )
        assert all(len(days) > 1 for days in by_project.values())

    _seed(check=check)
