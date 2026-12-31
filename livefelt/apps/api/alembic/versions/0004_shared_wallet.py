"""Map users to their authoritative HazardLiska account."""
from alembic import op
import sqlalchemy as sa

revision = "0004_shared_wallet"
down_revision = "0003_phase3_5_multi_seat"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("hazard_id", sa.String(24), nullable=True))
    op.create_index("ix_users_hazard_id", "users", ["hazard_id"], unique=True)


def downgrade():
    op.drop_index("ix_users_hazard_id", table_name="users")
    op.drop_column("users", "hazard_id")
