"""probing strategies in agent configs

How the probing agent probes moves from the `InterviewConfig` to
`AgentConfigs.probing.strategies`: the engine acts on it, so it is frozen with
the rest of the agents' settings in what a version publishes. What is left of
the config (`with_consent`, `with_welcome`, `with_audio`) only shapes the
pages around an interview and is never sent to a worker.

Both are versioned content (`081b6053adbe` moved the config off `project`),
so each row -- the draft and every version -- moves its own:

- `config` loses `probing_strategy`. `InterviewConfig` forbids unknown fields,
  so every row holding it is rewritten.
- A strategy other than the default `["standard"]` is written into that row's
  `agent_configs.probing.strategies`. A missing `strategies` means
  `["standard"]`, so the rest need nothing.
- The draft's revisions are bumped, as an ORM write would, so an editor that
  loaded the old config or agent configs gets a conflict rather than saving
  them back.

A version's stored `content_hash` no longer matches its columns after this,
as after any change to the models; nothing but dedupe reads it.

Reversible: the downgrade moves each row's strategies back into its config.

Revision ID: 2b10a28eb4b6
Revises: 4a3da5ecfa98
Create Date: 2026-12-04 13:00:00.000000

"""

import json
import logging
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2b10a28eb4b6"
down_revision: str | None = "4a3da5ecfa98"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

DEFAULT = ["standard"]

DRAFT = sa.table(
    "projectcontent",
    sa.column("id"),
    sa.column("config", sa.JSON()),
    sa.column("agent_configs", sa.JSON()),
    sa.column("revision", sa.Integer()),
    sa.column("settings_revision", sa.Integer()),
    sa.column("agents_revision", sa.Integer()),
)
VERSION = sa.table(
    "projectcontentversion",
    sa.column("id"),
    sa.column("config", sa.JSON()),
    sa.column("agent_configs", sa.JSON()),
)


def _loaded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _rows(table: sa.TableClause) -> Sequence[Any]:
    return (
        op.get_bind()
        .execute(sa.select(table.c.id, table.c.config, table.c.agent_configs))
        .all()
    )


def _write(table: sa.TableClause, row_id: Any, values: dict[str, Any]) -> None:
    if table is DRAFT:
        values |= {"revision": table.c.revision + 1}
        if "config" in values:
            values |= {"settings_revision": table.c.settings_revision + 1}
        if "agent_configs" in values:
            values |= {"agents_revision": table.c.agents_revision + 1}
    op.get_bind().execute(sa.update(table).where(table.c.id == row_id).values(values))


def upgrade() -> None:
    moved = 0

    for table in (DRAFT, VERSION):
        for row in _rows(table):
            config = _loaded(row.config) or {}
            if "probing_strategy" not in config:
                continue

            strategies = sorted(set(config.pop("probing_strategy") or DEFAULT))
            values: dict[str, Any] = {"config": config}

            if strategies != DEFAULT:
                agent_configs = _loaded(row.agent_configs) or {}
                agent_configs.setdefault("probing", {})["strategies"] = strategies
                values["agent_configs"] = agent_configs
                moved += 1

            _write(table, row.id, values)

    logger.info("Moved the probing strategies of %d draft(s) and version(s)", moved)


def downgrade() -> None:
    for table in (DRAFT, VERSION):
        for row in _rows(table):
            agent_configs = _loaded(row.agent_configs) or {}
            probing = agent_configs.get("probing") or {}
            strategies = probing.pop("strategies", None)

            config = _loaded(row.config) or {}
            config["probing_strategy"] = strategies or DEFAULT
            values: dict[str, Any] = {"config": config}
            if strategies is not None:
                values["agent_configs"] = agent_configs

            _write(table, row.id, values)
