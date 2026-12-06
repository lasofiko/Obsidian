"""Store official sector selections and their preliminary registry matches."""
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    op.execute("""
        CREATE TABLE sector_programs (
            program_id text PRIMARY KEY,
            raw_id bigint NOT NULL REFERENCES raw_records(id),
            source_url text NOT NULL,
            title text NOT NULL,
            program jsonb NOT NULL,
            stage text NOT NULL DEFAULT 'scheduled' CHECK(stage IN ('scheduled','open','closed')),
            reason text,
            revision bigint NOT NULL DEFAULT 0,
            snapshot_hash text
        )
    """)
    op.execute("""
        CREATE TABLE sector_matches (
            program_id text NOT NULL REFERENCES sector_programs ON DELETE CASCADE,
            inn text NOT NULL,
            payload jsonb NOT NULL,
            PRIMARY KEY(program_id, inn)
        )
    """)
    op.execute("""
        CREATE TABLE sector_amendments (
            program_id text NOT NULL,
            raw_id bigint NOT NULL REFERENCES raw_records(id),
            status text NOT NULL CHECK(status IN ('no_change','requires_review')),
            reason text NOT NULL,
            PRIMARY KEY(program_id, raw_id)
        )
    """)


def downgrade():
    op.drop_table("sector_amendments")
    op.drop_table("sector_matches")
    op.drop_table("sector_programs")
