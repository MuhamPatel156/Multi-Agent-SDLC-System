"""Initial MVS schema."""

import sqlalchemy as sa
from alembic import op

from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.domain import models  # noqa: F401

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    Base.metadata.create_all(bind=op.get_bind())


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        insp = sa.inspect(bind)
        existing_tables = set(insp.get_table_names())
        if "project_departments" in existing_tables:
            fk_names = {fk.get("name") for fk in insp.get_foreign_keys("project_departments")}
            if "fk_project_departments_manager_actor_id" in fk_names:
                op.execute(
                    sa.text(
                        "ALTER TABLE project_departments "
                        "DROP CONSTRAINT IF EXISTS fk_project_departments_manager_actor_id"
                    )
                )
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in existing_tables:
                op.execute(sa.text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
        return
    Base.metadata.drop_all(bind=bind)
