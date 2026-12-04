"""frozen runtime payloads

Interviews run on the content frozen for their runtime version, never on the
backend's own copy (`app/runtime/payloads.py`):

- `projectcontentversion.runtime_version` and `runtime_payload`: the runtime
  version a version runs on, and its content in that version's shape -- the
  guide rendered in each of its languages, the agent configs and the prompt
  overrides. Set on `publish` and `test` versions, the ones interviews run.
- `interview.runtime_guide`: the interview's own guide as its runtime version
  runs it.

Every existing `publish` and `test` version is frozen for the default runtime
version, and every interview's `runtime_guide` is its `interview_guide`. This
is the cut-over to workers: the default is `0.10`, the library this backend
runs, so the backend's own shape is that version's and nothing needs
converting. No worker is asked here; validate the payloads against the
worker once it runs, before respondents are let in.

Reversible: the downgrade drops the three columns.

Revision ID: 6f2c9d1e8a47
Revises: 3e8a51c7d9b2
Create Date: 2026-12-04 14:00:00.000000

"""

import json
import logging
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ainterviewer import __version__ as lib_version
from ainterviewer.agents.config import AgentConfigs
from ainterviewer.compat import SCHEMA_VERSION
from ainterviewer.interview_guides import InterviewGuide, LocalizedInterviewGuide

# revision identifiers, used by Alembic.
revision: str = "6f2c9d1e8a47"
down_revision: str | None = "3e8a51c7d9b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: The kinds interviews run (`ContentVersionKind`).
RUN_KINDS = ("PUBLISH", "TEST")

RUNTIME_VERSION = sa.table(
    "runtime_version",
    sa.column("version", sa.String()),
    sa.column("is_default", sa.Boolean()),
)
VERSION = sa.table(
    "projectcontentversion",
    sa.column("id"),
    sa.column("kind", sa.String()),
    sa.column("languages", sa.JSON()),
    sa.column("default_language", sa.String()),
    sa.column("guide", sa.JSON()),
    sa.column("agent_configs", sa.JSON()),
    sa.column("prompt_overrides", sa.JSON()),
    sa.column("runtime_version", sa.String()),
    sa.column("runtime_payload", sa.JSON()),
)
INTERVIEW = sa.table(
    "interview",
    sa.column("id"),
    sa.column("interview_guide", sa.JSON()),
    sa.column("runtime_guide", sa.JSON()),
)


def _loaded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _payload(row: Any) -> dict[str, Any]:
    """A version's content as the default runtime version runs it: every
    field written out, as `serialise` writes it for a worker."""
    guide = LocalizedInterviewGuide.model_validate(_loaded(row.guide) or {})
    fallback = [row.default_language]
    return {
        "schema_version": SCHEMA_VERSION,
        "lib_version": lib_version,
        "guides": {
            language: guide.render(language, fallback).model_dump(mode="json")
            for language in _loaded(row.languages) or []
        },
        "agent_configs": AgentConfigs.model_validate(
            _loaded(row.agent_configs) or {}
        ).model_dump(mode="json"),
        "prompt_overrides": _loaded(row.prompt_overrides) or {},
    }


def upgrade() -> None:
    with op.batch_alter_table("projectcontentversion", schema=None) as batch_op:
        batch_op.add_column(sa.Column("runtime_version", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("runtime_payload", sa.JSON(), nullable=True))

    with op.batch_alter_table("interview", schema=None) as batch_op:
        batch_op.add_column(sa.Column("runtime_guide", sa.JSON(), nullable=True))

    bind = op.get_bind()
    default = bind.execute(
        sa.select(RUNTIME_VERSION.c.version).where(RUNTIME_VERSION.c.is_default)
    ).scalar_one_or_none()

    frozen = 0
    if default is not None:
        rows = bind.execute(
            sa.select(VERSION).where(VERSION.c.kind.in_(RUN_KINDS))
        ).all()
        for row in rows:
            bind.execute(
                sa.update(VERSION)
                .where(VERSION.c.id == row.id)
                .values(runtime_version=default, runtime_payload=_payload(row))
            )
            frozen += 1

    copied = 0
    for row in bind.execute(sa.select(INTERVIEW.c.id, INTERVIEW.c.interview_guide)):
        guide = _loaded(row.interview_guide)
        if guide is None:
            continue
        bind.execute(
            sa.update(INTERVIEW)
            .where(INTERVIEW.c.id == row.id)
            .values(
                runtime_guide=InterviewGuide.model_validate(guide).model_dump(
                    mode="json"
                )
            )
        )
        copied += 1

    logger.info(
        "Froze %d version(s) for runtime version %s and copied %d interview guide(s)",
        frozen,
        default,
        copied,
    )


def downgrade() -> None:
    with op.batch_alter_table("interview", schema=None) as batch_op:
        batch_op.drop_column("runtime_guide")

    with op.batch_alter_table("projectcontentversion", schema=None) as batch_op:
        batch_op.drop_column("runtime_payload")
        batch_op.drop_column("runtime_version")
