"""Probing strategies are a preview feature: only a caller with the probing
preview feature changes them, though anyone who may edit a project saves its
agents.
"""

from types import SimpleNamespace

import pytest
from fastapi import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.agents.types import ProbingStrategy
from app.api.dashboard.projects import create_interview_agents
from app.db.crud import InterviewDataBase
from app.db.tables import Base, ProjectFolderTable, UserTable
from app.db.triggers import register_trigger_functions

DICE = ProbingStrategy.DICE_MASTER_TO_ONE_PROBE


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    register_trigger_functions(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield InterviewDataBase(session)


@pytest.fixture
def project_id(database):
    user = UserTable(email="a@example.com", password="x", first_name="A")
    folder = ProjectFolderTable(title="f")
    database.session.add_all([user, folder])
    database.session.commit()

    project_id = database.projects.create_project(
        folder_id=folder.id, title="p", owner_id=user.id, default_language="EN"
    )
    database.projects.update_agent_configs(
        project_id,
        AgentConfigs.model_validate({"probing": {"strategies": ["standard", DICE]}}),
    )
    return project_id


async def save(database, project_id, *, probing_preview: bool, **probing) -> None:
    await create_interview_agents(
        project_id,
        AgentConfigs.model_validate({"probing": {"model": "other", **probing}}),
        database,
        SimpleNamespace(has_preview=lambda feature: probing_preview),  # ty: ignore[invalid-argument-type]
        None,  # ty: ignore[invalid-argument-type]
        None,  # ty: ignore[invalid-argument-type]
        Response(),
    )


@pytest.mark.anyio
async def test_a_save_without_preview_features_keeps_the_strategies(
    database, project_id
):
    await save(database, project_id, probing_preview=False, strategies=["standard"])

    probing = database.projects.get_agent_configs(project_id).probing
    assert probing.strategies == {ProbingStrategy.STANDARD, DICE}
    # The rest of what was posted is saved.
    assert probing.model == "other"


@pytest.mark.anyio
async def test_a_save_with_preview_features_changes_them(database, project_id):
    await save(database, project_id, probing_preview=True, strategies=["standard"])

    probing = database.projects.get_agent_configs(project_id).probing
    assert probing.strategies == {ProbingStrategy.STANDARD}
