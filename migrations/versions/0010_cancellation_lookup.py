"""Index original records for cancellation reconciliation by purchase number."""
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""
        CREATE INDEX raw_cancellations_by_purchase ON raw_records
            ((payload#>>'{metadata,protocol,purchase_number}'))
        WHERE payload#>>'{metadata,protocol,kind}'='cancellation'
          AND payload#>>'{metadata,protocol,purchase_number}' ~ '^([0-9]{11}|[0-9]{19})$'
    """)


def downgrade():
    op.execute("DROP INDEX raw_cancellations_by_purchase")
