"""Filter incomplete archived publications and rebuild commercial projections."""
from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.execute("""
        CREATE VIEW visible_events AS
        SELECT e.* FROM events e
        WHERE payload->>'verification_status' = 'verified'
          AND payload->>'event_id' = event_id
          AND jsonb_typeof(payload->'inn') = 'string'
          AND payload->>'inn' ~ '^([0-9]{10}|[0-9]{12})$'
          AND jsonb_typeof(payload->'company_name') = 'string'
          AND payload->>'company_name' ~ '[[:alnum:]А-Яа-яЁё]'
          AND jsonb_typeof(payload->'event_type') = 'string'
          AND payload->>'event_type' ~ '^[a-z][a-z0-9_]*$'
          AND payload->>'event_type' NOT IN ('unknown', 'unclassified', 'undefined')
          AND jsonb_typeof(payload->'description') = 'string'
          AND payload->>'description' ~ '[^[:space:]]'
          AND CASE WHEN jsonb_typeof(payload->'sources') = 'array'
                   THEN jsonb_array_length(payload->'sources') > 0
                    AND NOT EXISTS (SELECT FROM jsonb_array_elements(payload->'sources') s
                        WHERE (jsonb_typeof(s->'name') = 'string' AND s->>'name' ~ '[^[:space:]]'
                          AND jsonb_typeof(s->'url') = 'string'
                          AND s->>'url' ~* '^https?://[^/@[:space:]]+([/?#]|$)') IS NOT TRUE)
                   ELSE false END
          AND CASE WHEN jsonb_typeof(payload->'triggers') = 'array'
                   THEN jsonb_array_length(payload->'triggers') > 0
                    AND NOT EXISTS (SELECT FROM jsonb_array_elements(payload->'triggers') t
                        WHERE (t->>'type' IN ('product','risk')
                          AND jsonb_typeof(t->'rule_id') = 'string' AND t->>'rule_id' ~ '[^[:space:]]'
                          AND jsonb_typeof(t->'reason') = 'string' AND t->>'reason' ~ '[^[:space:]]'
                          AND (t->>'type' = 'risk' OR
                               (jsonb_typeof(t->'product') = 'string' AND t->>'product' ~ '[^[:space:]]'))
                          AND coalesce(jsonb_typeof(t->'additional'), 'array') = 'array'
                          AND coalesce(jsonb_typeof(t->'matched_rule_ids'), 'array') = 'array'
                          AND coalesce(jsonb_typeof(t->'categories'), 'array') = 'array') IS NOT TRUE)
                   ELSE false END
          AND EXISTS (SELECT FROM triggers WHERE triggers.event_id=e.event_id)
    """)
    op.execute("""
        INSERT INTO recommendation_dirty (event_id) SELECT event_id FROM events
        ON CONFLICT (event_id) DO UPDATE SET generation = EXCLUDED.generation
    """)


def downgrade():
    op.execute("DROP VIEW visible_events")
