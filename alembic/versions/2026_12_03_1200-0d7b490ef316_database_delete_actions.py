"""Apply the ownership rules for project, folder and account deletion."""

from alembic import op

revision = "0d7b490ef316"
down_revision = "8c3ffd5abf91"
branch_labels = None
depends_on = None

_ACTIONS = (
    ("interview", "project_id", "project", "CASCADE"),
    ("testsetup", "project_id", "project", "CASCADE"),
    ("collaborator", "folder_id", "projectfolder", "CASCADE"),
    ("experiment", "user_id", "user", "CASCADE"),
    ("access_requests", "processed_by_id", "user", "SET NULL"),
)


def _rewrite(upgrading: bool) -> None:
    for table, column, parent, action in _ACTIONS:
        name = f"fk_{table}_{column}_{parent}"
        with op.batch_alter_table(
            table,
            naming_convention={
                "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"
            },
        ) as batch:
            batch.drop_constraint(name, type_="foreignkey")
            batch.create_foreign_key(
                name, parent, [column], ["id"], ondelete=action if upgrading else None
            )


def upgrade() -> None:
    _rewrite(True)


def downgrade() -> None:
    _rewrite(False)
