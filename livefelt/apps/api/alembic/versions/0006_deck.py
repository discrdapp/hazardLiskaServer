"""Persist the approved private detector across service restarts."""
from alembic import op
import sqlalchemy as sa

revision = "0006_deck"
down_revision = "0005_lobby"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("vision_decks",sa.Column("digest",sa.String(64),primary_key=True),
                    sa.Column("weights",sa.LargeBinary,nullable=False))


def downgrade():
    op.drop_table("vision_decks")
