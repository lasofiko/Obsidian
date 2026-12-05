"""Индекс нормализованного названия для поиска кандидатов Matcher."""
import sqlalchemy as sa
from alembic import op

from ml.entity_resolver import company_name_key

revision = "0004"
down_revision = "0003"


def upgrade():
    op.add_column("companies", sa.Column("match_key", sa.Text()))
    conn = op.get_bind()
    after = ""
    while True:
        rows = conn.execute(sa.text("""
            SELECT inn, payload->>'name' AS name FROM companies
            WHERE inn > :after ORDER BY inn LIMIT 1000
        """), {"after": after}).all()
        if not rows:
            break
        conn.execute(sa.text("UPDATE companies SET match_key=:key WHERE inn=:inn"),
                     [{"inn": row.inn, "key": company_name_key(row.name)} for row in rows])
        after = rows[-1].inn
    op.alter_column("companies", "match_key", nullable=False)
    op.create_index("companies_match_key", "companies", ["match_key"])


def downgrade():
    op.drop_index("companies_match_key", table_name="companies")
    op.drop_column("companies", "match_key")
