"""Selected-run deletion is scoped, atomic, and cleans interview data and media."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import EmbeddingKind, MessageRole, TestType
from ainterviewer.utils import now
from app.api.dashboard import synthesize
from app.db.tables import (
    CollaboratorTable,
    EmbeddingTable,
    IntervieweeTable,
    InterviewResumeTokenTable,
    InterviewTable,
    MessageCommentTable,
    MessageTable,
    TaskTable,
    TestRunTable,
    TestSetupTable,
)
from app.types import CollaboratorRole, InterviewType, TestRunStatus
from tests.test_storage_cleanup import client_as
from tests.test_storage_cleanup import world as world  # noqa: PLC0414 -- expose the shared fixture


@pytest.fixture(params=[False, True], ids=["fk-off", "fk-on"])
def runs(world, request):
    with world.engine.connect() as connection:
        connection.exec_driver_sql(
            f"PRAGMA foreign_keys={'ON' if request.param else 'OFF'}"
        )
    with world.session() as session:
        setup = TestSetupTable(
            project_id=world.ada_project,
            type=TestType.FIXED_ANSWERS,
            answering_model="m",
        )
        other_setup = TestSetupTable(
            project_id=world.ada_project,
            type=TestType.FIXED_ANSWERS,
            answering_model="m",
        )
        foreign_setup = TestSetupTable(
            project_id=world.bob_project,
            type=TestType.FIXED_ANSWERS,
            answering_model="m",
        )
        session.add_all([setup, other_setup, foreign_setup])
        session.flush()
        rows = {}
        interviews = {}
        for name, parent, status in (
            ("completed", setup, TestRunStatus.COMPLETED),
            ("failed", setup, TestRunStatus.FAILED),
            ("running", setup, TestRunStatus.RUNNING),
            ("pending", setup, TestRunStatus.PENDING),
            ("other_setup", other_setup, TestRunStatus.COMPLETED),
            ("other_project", foreign_setup, TestRunStatus.COMPLETED),
        ):
            run = TestRunTable(test_setup_id=parent.id, n_interviews=1, status=status)
            session.add(run)
            session.flush()
            interview = InterviewTable(
                project_id=parent.project_id,
                test_run_id=run.id,
                interview_guide=InterviewGuide(),
                type=InterviewType.SYNTHETIC_TEST,
            )
            session.add(interview)
            session.flush()
            session.add_all(
                [
                    MessageTable(
                        project_id=parent.project_id,
                        interview_id=interview.id,
                        message_id=1,
                        role=MessageRole.USER,
                        content="hi",
                    ),
                    TaskTable(
                        project_id=parent.project_id,
                        interview_id=interview.id,
                        message_id=1,
                        task="test",
                    ),
                    IntervieweeTable(
                        project_id=parent.project_id,
                        interview_id=interview.id,
                        interview_subject="a researcher",
                    ),
                ]
            )
            session.flush()
            message = session.scalar(
                select(MessageTable).where(MessageTable.interview_id == interview.id)
            )
            session.add_all(
                [
                    MessageCommentTable(
                        message_id=message.id, user_id=world.ada, body="comment"
                    ),
                    EmbeddingTable(
                        project_id=parent.project_id,
                        interview_id=interview.id,
                        kind=EmbeddingKind.INTERVIEW,
                        model="m",
                        dim=1,
                        chunk_key=str(interview.id),
                        content_hash="h",
                        vector=b"x",
                    ),
                    InterviewResumeTokenTable(
                        interview_id=interview.id,
                        token_hash=str(interview.id),
                        expires_at=now(),
                    ),
                ]
            )
            rows[name] = run.id
            interviews[name] = interview.id
            world.add_media("interviews", interview.id)
        session.commit()
        world.setup = setup.id
    world.runs = rows
    world.interviews = interviews
    return world


def delete(w, ids, setup=None, user=None):
    return client_as(user or w.ada).request(
        "DELETE",
        f"/api/projects/{w.ada_project}/tests/{setup or w.setup}/runs",
        json={"run_ids": [str(i) for i in ids]},
    )


def test_selected_runs_and_interviews_are_removed(runs, monkeypatch):
    async def before_delete(project_ids, interview_ids):
        with runs.session() as session:
            assert all(
                session.get(InterviewTable, interview_id) is not None
                for interview_id in interview_ids
            )

    end = AsyncMock(side_effect=before_delete)
    monkeypatch.setattr(synthesize.session_manager, "end", end)
    selected = [runs.runs["completed"], runs.runs["failed"]]
    response = delete(runs, selected + selected)
    assert response.status_code == 200, response.text
    deleted_interviews = {runs.interviews["completed"], runs.interviews["failed"]}
    end.assert_awaited_once()
    assert end.call_args.args[0] == [runs.ada_project]
    assert set(end.call_args.args[1]) == deleted_interviews
    with runs.session() as session:
        for table in (
            InterviewTable,
            MessageTable,
            TaskTable,
            IntervieweeTable,
            EmbeddingTable,
            InterviewResumeTokenTable,
        ):
            column = table.id if table is InterviewTable else table.interview_id
            assert not session.scalars(
                select(table).where(column.in_(deleted_interviews))
            ).all()
        assert not session.scalars(
            select(TestRunTable).where(TestRunTable.id.in_(selected))
        ).all()
        remaining_messages = select(MessageTable.id)
        assert not session.scalars(
            select(MessageCommentTable).where(
                MessageCommentTable.message_id.not_in(remaining_messages)
            )
        ).all()
        assert session.get(TestSetupTable, runs.setup) is not None
        for name in ("running", "pending", "other_setup", "other_project"):
            assert session.get(TestRunTable, runs.runs[name]) is not None
            assert session.get(InterviewTable, runs.interviews[name]) is not None
            assert runs.dir("interviews", runs.interviews[name]).exists()
    for interview_id in deleted_interviews:
        assert not runs.dir("interviews", interview_id).exists()
    assert runs.dir("interviews", runs.ada_interview).exists()


@pytest.mark.parametrize(
    "invalid", ["running", "pending", "other_setup", "other_project", "missing"]
)
def test_invalid_selection_deletes_nothing(runs, invalid, monkeypatch):
    end = AsyncMock()
    monkeypatch.setattr(synthesize.session_manager, "end", end)
    response = delete(
        runs, [runs.runs["completed"], runs.runs.get(invalid, uuid.uuid4())]
    )
    assert response.status_code == (
        409 if invalid in ("running", "pending") else 404
    ), response.text
    end.assert_not_awaited()
    with runs.session() as session:
        assert session.get(TestRunTable, runs.runs["completed"]) is not None
        assert session.get(InterviewTable, runs.interviews["completed"]) is not None
    assert runs.dir("interviews", runs.interviews["completed"]).exists()


def test_empty_selection_is_rejected(runs):
    assert delete(runs, []).status_code == 422


def test_another_project_cannot_delete_runs(runs):
    response = delete(runs, [runs.runs["completed"]], user=runs.bob)
    assert response.status_code == 404
    with runs.session() as session:
        assert session.get(TestRunTable, runs.runs["completed"]) is not None


def test_viewers_cannot_delete_runs(runs):
    with runs.session() as session:
        membership = session.scalar(
            select(CollaboratorTable).where(
                CollaboratorTable.folder_id == runs.ada_folder,
                CollaboratorTable.user_id == runs.ada,
            )
        )
        membership.role = CollaboratorRole.VIEWER
        session.commit()
    response = delete(runs, [runs.runs["completed"]])
    assert response.status_code == 403
    with runs.session() as session:
        assert session.get(TestRunTable, runs.runs["completed"]) is not None
