"""one stored bar per trading date of daily/weekly series; series request time

Removes duplicate bars of `1d`/`1w` series (same `bar_date`, different `bar_start`),
keeping the latest stamp: Schwab stamps a bar New York midnight right after the
close and Chicago midnight from the next day on. Adds `history_series.requested_at`
for the after-close warm-up, initialised with `synced_at`.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM price_bars AS b
        USING history_series AS s
        WHERE s.id = b.series_id
          AND s.interval IN ('1d', '1w')
          AND EXISTS (
              SELECT 1 FROM price_bars AS newer
              WHERE newer.series_id = b.series_id
                AND newer.bar_date = b.bar_date
                AND newer.bar_start > b.bar_start
          )
        """
    )
    op.add_column(
        "history_series",
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE history_series SET requested_at = synced_at")


def downgrade() -> None:
    op.drop_column("history_series", "requested_at")
