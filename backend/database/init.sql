CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (payload ? 'event_id' AND payload->>'event_id' = event_id)
);
