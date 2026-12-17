"""Merge production credentials and the completed management migration branch.

Both parents retain their data. No stamping or role rewriting is required.
"""

revision = "20261016_0018"
down_revision = ("20261016_0017", "20261005_0008")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
