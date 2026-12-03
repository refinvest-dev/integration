-- A published fixture matching the read projection. No worker, dispatch, or migration is run here.
INSERT INTO trading_normalization_runs (
    id, import_session_id, trading_book_id, owner_member_id, input_fingerprint, logical_key, input_json,
    target_version_set_json, instrument_terms_json, data_policy_version, retry_policy_version, retry_policy_json,
    deletion_generation, status, current_attempt, attempt_token, next_attempt_at, created_at, updated_at, completed_at,
    result_schema_version, result_hash_specification_version
)
SELECT ('ad093000-0000-4000-8000-' || lpad(id::text, 12, '0'))::uuid,
       id, trading_book_id, owner_member_id, lpad(id::text, 64, '0'), lpad(id::text, 64, '0'),
       '{}'::jsonb, version_set_json::jsonb, '{}'::jsonb, data_policy_version, 'FIXTURE', '{}'::jsonb,
       deletion_generation, 'PUBLISHED', 1, ('ad093000-0000-4000-9000-' || lpad(id::text, 12, '0'))::uuid,
       updated_at, created_at, updated_at, updated_at,
       'TRADING_NORMALIZATION_RESULT_V1', 'TRADING_NORMALIZATION_RESULT_HASH_V1'
FROM trading_import_sessions WHERE id BETWEEN 101 AND 200;

WITH quality AS (
    SELECT jsonb_build_object(
        'qualityStatus', 'ACCEPTABLE', 'rowCountsByArtifactRole', '{}'::jsonb,
        'ignoredNonTradingRowCounts', '{}'::jsonb, 'reconciliationStatusCounts', '{}'::jsonb,
        'excludedReasonCounts', '{}'::jsonb,
        'validationIssues', jsonb_agg(jsonb_build_object(
            'code', 'TEST_QUALITY_ISSUE', 'severity', 'WARNING', 'artifactRole', 'TRADE_HISTORY',
            'sourceRowNumber', n, 'field', repeat('x', 80)
        ) ORDER BY n)
    ) AS body FROM generate_series(1, 5000) n
)
INSERT INTO trading_ledger_revisions (
    id, run_id, trading_book_id, import_session_id, revision_number, input_set_hash, input_hash_specification_version,
    input_identity_json, target_version_set_json, result_schema_version, result_hash_specification_version, result_hash,
    ledger_content_hash, reconciliation_manifest_hash, reconciliation_manifest_json, coverage_json, capability_json,
    quality_report_json, counts_json, section_digests_json, published_at
)
SELECT ('ad093001-0000-4000-8000-' || lpad(s.id::text, 12, '0'))::uuid,
       r.id, s.trading_book_id, s.id, s.id, r.input_fingerprint, 'FIXTURE',
       '{}'::jsonb, r.target_version_set_json, r.result_schema_version, r.result_hash_specification_version,
       repeat('a', 64), repeat('b', 64), repeat('c', 64), '{}'::jsonb, '{}'::jsonb,
       '["EXECUTION_ORIGIN_KNOWN"]'::jsonb, quality.body, '{}'::jsonb, '{}'::jsonb, s.updated_at
FROM trading_import_sessions s JOIN trading_normalization_runs r ON r.import_session_id = s.id CROSS JOIN quality
WHERE s.id BETWEEN 101 AND 200;

UPDATE trading_import_sessions s SET status = 'ACCEPTED', accepted_at = r.published_at, created_ledger_revision_id = r.id
FROM trading_ledger_revisions r WHERE r.import_session_id = s.id AND s.id BETWEEN 101 AND 200;
