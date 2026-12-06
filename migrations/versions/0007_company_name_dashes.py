"""Привести ранее сохранённые ключи названий МСП к формату Matcher."""
import re

from alembic import op
from sqlalchemy import text

from ml.entity_resolver import normalize_company

revision = "0007"
down_revision = "0006"


def upgrade():
    # Previous keys already have single ASCII spaces. INNs and original names stay intact.
    op.execute("""
        UPDATE companies SET match_key = regexp_replace(match_key, ' *[-–] *', '-', 'g')
        WHERE match_key ~ '–| -|- '
    """)


def downgrade():
    conn = op.get_bind()
    after = ""
    while rows := conn.execute(text("""
        SELECT inn, payload->>'name' AS name FROM companies
        WHERE inn > :after AND match_key LIKE '%-%' ORDER BY inn LIMIT 2000
    """), {"after": after}).all():
        keys = [{"inn": inn, "key": " ".join(re.sub(r'[«»"„“”]', '', normalize_company(name)).split())}
                for inn, name in rows]
        conn.execute(text("UPDATE companies SET match_key=:key WHERE inn=:inn AND match_key<>:key"), keys)
        after = rows[-1].inn
