"""Persist task GitHub delivery evidence."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_task_git_delivery"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    op.add_column(
        "tasks",
        sa.Column("git_delivery_json", json_type, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tasks", "git_delivery_json")
