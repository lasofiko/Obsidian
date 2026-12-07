-- Internal, read-only inventory. Intended for psql against the configured database.
\pset pager off
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SELECT current_database() AS database, current_schema() AS schema,
       current_setting('server_version') AS postgres_version,
       pg_size_pretty(pg_database_size(current_database())) AS database_size;
SELECT datname AS available_database FROM pg_database
WHERE datallowconn AND NOT datistemplate ORDER BY datname;
SELECT version_num AS alembic_revision FROM alembic_version;
SELECT relname AS table_name, n_live_tup AS estimated_rows,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables WHERE schemaname = current_schema()
ORDER BY pg_total_relation_size(relid) DESC;

-- Exactly one scan of the multi-million row companies table.
SELECT count(*) AS companies FROM companies;
SELECT report->>'version' AS snapshot_version, report->>'saved' AS snapshot_reported_companies,
       report->>'imported_at' AS normalized_at, report->>'sha256' AS snapshot_sha256
FROM company_registry_snapshot;
SELECT EXISTS(SELECT 1 FROM company_registry_snapshot) AS full_registry,
       EXISTS(SELECT 1 FROM control_registry_import) AS control_registry;

SELECT count(*) AS raw_records, count(*) FILTER (WHERE processed_at IS NULL) AS pending,
       count(*) FILTER (WHERE processed_at IS NOT NULL) AS processed FROM raw_records;
SELECT source, COALESCE(payload#>>'{metadata,document_type}', 'unspecified') AS document_type,
       count(*) AS total, count(*) FILTER (WHERE processed_at IS NULL) AS pending
FROM raw_records GROUP BY 1, 2 ORDER BY 1, 2;
SELECT status, outcome, count(*) AS records FROM company_events GROUP BY 1, 2 ORDER BY 1, 2;
SELECT ce.status, ce.candidate->>'reason' AS reason, count(*) AS records
FROM company_events ce JOIN raw_records r ON r.id=ce.raw_record_id
WHERE r.payload#>>'{metadata,document_type}'='news_event'
GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2;
SELECT to_regclass('source_job_health') IS NOT NULL AS has_durable_queue \gset
\if :has_durable_queue
SELECT count(*) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS pending,
       count(*) FILTER (WHERE processed_at IS NULL AND next_attempt_at > now()) AS delayed,
       count(*) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NOT NULL) AS dead_letter,
       coalesce(sum(processing_failures), 0) AS failed_attempts,
       now() - min(enqueued_at) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS oldest_pending
FROM raw_records;
SELECT job_id, last_success_at, successes, errors, last_error
FROM source_job_health WHERE enabled ORDER BY job_id;
\endif
SELECT candidate->>'status' AS status, outcome, count(*) AS records
FROM candidate_results GROUP BY 1, 2 ORDER BY 1, 2;

SELECT count(*) AS active_events,
       count(DISTINCT e.payload->>'inn') AS companies_with_active_events,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM companies c WHERE c.inn=e.payload->>'inn'))
           AS absent_from_current_registry,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM triggers t WHERE t.event_id=e.event_id))
           AS without_triggers
FROM events e;
SELECT payload->>'event_type' AS event_type, count(*) AS events FROM events GROUP BY 1 ORDER BY 1;
SELECT rule_id, payload->>'type' AS signal_type, count(*) AS triggers
FROM triggers GROUP BY 1, 2 ORDER BY 1, 2;
SELECT count(*) AS trigger_rows,
       count(*) FILTER (WHERE payload->>'type'='product') AS primary_recommendations,
       COALESCE(sum(CASE WHEN jsonb_typeof(payload->'additional')='array'
                         THEN jsonb_array_length(payload->'additional') ELSE 0 END), 0)
         AS additional_recommendations
FROM triggers;
-- Count matching rules separately from consolidated product recommendations.
WITH matched AS (
    SELECT t.event_id, e.payload->>'inn' AS inn, r.rule_id
    FROM triggers t JOIN events e USING(event_id)
    CROSS JOIN LATERAL jsonb_array_elements_text(
        CASE WHEN jsonb_typeof(t.payload->'matched_rule_ids')='array'
             AND jsonb_array_length(t.payload->'matched_rule_ids') > 0
             THEN t.payload->'matched_rule_ids' ELSE jsonb_build_array(t.rule_id) END
    ) AS r(rule_id)
)
SELECT count(DISTINCT rule_id) AS distinct_confirmed_rules,
       count(DISTINCT (event_id, rule_id)) AS event_rule_matches
FROM matched;
SELECT to_regclass('recommendation_events') IS NOT NULL AS has_recommendations \gset
\if :has_recommendations
SELECT count(*) AS projected_events, count(DISTINCT inn) AS projected_companies,
       count(*) FILTER (WHERE needs_review) AS projected_needing_review,
       count(*) FILTER (WHERE valid_until < CURRENT_DATE) AS expired_projections
FROM recommendation_events;
SELECT count(*) AS projection_queue FROM recommendation_dirty;
SELECT to_regclass('recommendation_projection_errors') IS NOT NULL AS has_projection_errors \gset
\if :has_projection_errors
SELECT count(*) AS rejected_projections FROM recommendation_projection_errors;
\endif
\endif
SELECT count(*) AS notifications FROM notifications;
SELECT kind, count(*) AS archived_materials FROM demo_materials GROUP BY 1 ORDER BY 1;
SELECT to_regclass('sector_programs') IS NOT NULL AS has_sector \gset
\if :has_sector
SELECT count(*) AS sector_programs FROM sector_programs;
SELECT count(*) AS sector_matches FROM sector_matches;
\endif
SELECT count(*) AS worker_runs,
       count(*) FILTER (WHERE error IS NOT NULL) AS runs_with_errors,
       max(finished_at) FILTER (WHERE error IS NULL AND NOT waiting_for_registry) AS last_successful_run
FROM pipeline_runs;
SELECT id, started_at, finished_at, processed, published, waiting_for_registry,
       error IS NOT NULL AS had_error
FROM pipeline_runs ORDER BY id DESC LIMIT 1;
COMMIT;
