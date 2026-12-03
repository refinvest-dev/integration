-- Synthetic reads in the disposable owner-query schema. Pin input comes from the checked-in Go fixture.
INSERT INTO trading_import_sessions (
    id, trading_book_id, owner_member_id, source_timezone, review_timezone, declared_position_mode,
    data_policy_version, retention_policy, masking_policy_version, evidence_retention, deletion_policy_version,
    version_set_json, status, created_at, updated_at
)
SELECT n, $book, $member, 'UTC', 'Asia/Seoul', 'ONE_WAY',
       $data_policy, $retention, $masking, $evidence, $deletion,
       $version_set, 'RECEIVED', statement_timestamp(), statement_timestamp()
FROM generate_series($first, $last) n;
