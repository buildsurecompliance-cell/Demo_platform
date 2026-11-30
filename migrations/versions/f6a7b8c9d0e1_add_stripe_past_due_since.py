"""Persist the Stripe delinquency reference."""

from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("subscription", sa.Column("stripe_past_due_since", sa.DateTime(timezone=True)))


def downgrade():
    with op.batch_alter_table("subscription") as batch:
        batch.drop_column("stripe_past_due_since")
