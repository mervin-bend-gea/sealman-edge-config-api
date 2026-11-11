"""user-defined tags for module config template versions

Revision ID: c9e5a2b7d3f6
Revises: b8d4f1a6c2e5
Create Date: 2026-11-11

A version is identified for people by its tag (unique per template), chosen when it is saved. The number
stays as the internal order. Existing versions are tagged "v<number>".
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c9e5a2b7d3f6"
down_revision: Union[str, None] = "b8d4f1a6c2e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("module_config_template_versions", sa.Column("tag", sa.Text(), nullable=True))
    op.execute("UPDATE module_config_template_versions SET tag = 'v' || version")
    op.alter_column("module_config_template_versions", "tag", nullable=False)
    op.create_unique_constraint(
        "uq_module_config_template_version_tag", "module_config_template_versions", ["template_id", "tag"])


def downgrade() -> None:
    op.drop_constraint("uq_module_config_template_version_tag", "module_config_template_versions", type_="unique")
    op.drop_column("module_config_template_versions", "tag")
