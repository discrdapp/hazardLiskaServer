"""Keep pre-lobby tables private until explicitly published."""
from alembic import op
import sqlalchemy as sa

revision = "0005_lobby"
down_revision = "0004_shared_wallet"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tables", sa.Column("listed", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("tables", "listed")
