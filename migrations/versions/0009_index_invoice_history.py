"""Index a client's invoices by creation time.

Revision ID: 0009
Revises: 0008
"""

from alembic import op

revision: str = "0009"
down_revision: str = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_invoices_client_id_created_at_id", "invoices", ["client_id", "created_at", "id"]
    )


def downgrade() -> None:
    op.drop_index("ix_invoices_client_id_created_at_id", table_name="invoices")
