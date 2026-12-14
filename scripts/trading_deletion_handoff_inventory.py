"""Read-only inventory for the Account and Book deletion handoff rehearsal."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

from owner_query_e2e import AcceptanceFailure, environment


CORE_TABLES = {
    "trading_deletion_requests", "trading_deletion_worksets", "trading_deleted_resources",
}
GO_MARKER_TABLES = {
    "trading_reprocessing_account_deletion_worksets", "trading_analysis_account_deletion_worksets",
    "trading_reprocessing_book_deletion_worksets", "trading_analysis_book_deletion_worksets",
    "trading_book_deletion_parents",
}
OPEN_STATES = {"REQUESTED", "CANCELLING_JOBS", "PURGING_PRIMARY", "PURGING_OBJECTS"}
SCOPES = {
    "TRADING_ACCOUNT": {"ACCOUNT_SUBTREE"},
    "TRADING_BOOK": {"BOOK_SUBTREE"},
    "TRADING_IMPORT_SESSION": {"IMPORT_SESSION_SUBTREE", "IMPORT_SUBTREE"},
    "TRADING_SOURCE_ARTIFACT": {"RAW_ONLY"},
}
TERMINAL_STATES = {"COMPLETED", "FAILED"}
CORE_ONLY = {"TRADING_IMPORT_SESSION", "TRADING_SOURCE_ARTIFACT"}
UNBLOCKED_CLASSIFICATIONS = {"COMPLETED", "GO_PENDING_CANDIDATE"}


def classification(row, schema_mode):
    target_type, state = row["target_type"], row["state"]
    if state not in OPEN_STATES | TERMINAL_STATES or row["requested_scope"] not in SCOPES.get(target_type, ()):
        return "UNRECOGNIZED_REQUEST"
    if state == "COMPLETED":
        return "COMPLETED" if row["has_completion"] else "INCONSISTENT_COMPLETION"
    if state == "FAILED":
        return "FAILED_NEEDS_DISPOSITION"
    if row["completion_present"]:
        return "INCONSISTENT_COMPLETION"
    if row["remediation"] or row["legacy_coverage_unknown"]:
        return "NEEDS_RECOVERY_REVIEW"
    if schema_mode == "PARTIAL_GO":
        return "INCOMPLETE_GO_SCHEMA"
    if row["has_go_marker"]:
        if not row["matches_go_provenance"]:
            return "INCONSISTENT_GO_PROVENANCE"
        if row["has_analysis_or_reprocessing_runs"]:
            return "UNSUPPORTED_GO_RUN_SCOPE"
        return "GO_PENDING_CANDIDATE"
    if target_type in CORE_ONLY:
        return "CORE_ONLY_PENDING"
    return "NEEDS_CORE_DISPOSITION"


def summarize(observed_at, schema_mode, rows):
    requests = []
    for row in rows:
        kind = classification(row, schema_mode)
        lease = row["lease"]
        blocked = (kind not in UNBLOCKED_CLASSIFICATIONS or lease in {"ACTIVE", "INCONSISTENT"}
                   or kind == "COMPLETED" and lease != "NONE")
        requests.append({"requestId": row["request_id"], "scope": row["requested_scope"],
                         "state": row["state"], "classification": kind, "lease": lease, "blocking": blocked})
    blocking = sum(row["blocking"] for row in requests)
    return {
        "observedAt": observed_at.isoformat(),
        "schemaMode": schema_mode,
        "result": "BLOCKED" if blocking or schema_mode == "PARTIAL_GO" else "NO_BLOCKING_ROWS_OBSERVED",
        "blockingRequests": blocking,
        "counts": dict(sorted(Counter(row["classification"] for row in requests).items())),
        "completedReceiptsOmitted": True,
        "requests": requests,
    }


def schema_mode(tables):
    if not CORE_TABLES <= tables:
        raise AcceptanceFailure("DELETION_BASELINE_MISSING")
    if not GO_MARKER_TABLES & tables:
        return "CORE_BASELINE"
    if not (GO_MARKER_TABLES | {"trading_account_controls"}).issubset(tables):
        return "PARTIAL_GO"
    return "GO_DELETION_SCHEMA"


def select_requests(connection, ns, mode):
    from psycopg import sql

    markers = sql.SQL("FALSE")
    provenance = sql.SQL("FALSE")
    if mode == "GO_DELETION_SCHEMA":
        markers = sql.SQL(" OR ").join(
            sql.SQL("EXISTS (SELECT FROM {}.{} WHERE request_id=r.id)").format(ns, sql.Identifier(name))
            for name in sorted(GO_MARKER_TABLES)
        )
        provenance = sql.SQL("""
            r.execution_policy_version='DELETION_EXECUTION_V1'
            AND r.count_snapshot_status='REQUEST_TIME_SNAPSHOT' AND r.deletion_generation>0
            AND EXISTS (SELECT FROM {ns}.trading_deleted_resources d
                WHERE d.deletion_request_id=r.id AND d.owner_member_id=r.owner_member_id
                    AND d.target_type=r.target_type AND d.target_id=r.target_id)
            AND EXISTS (SELECT FROM {ns}.trading_deletion_worksets w WHERE w.request_id=r.id
                AND (r.target_type='TRADING_BOOK' OR w.captured_at=r.requested_at))
            AND CASE r.target_type
                WHEN 'TRADING_ACCOUNT' THEN r.account_count=1 AND EXISTS (
                    SELECT FROM {ns}.trading_account_controls c
                    JOIN {ns}.trading_analysis_account_deletion_worksets a ON a.request_id=r.id
                        AND a.account_id=c.account_id AND a.owner_member_id=c.owner_member_id
                        AND a.deletion_generation=r.deletion_generation AND a.run_count=r.analysis_run_count
                    JOIN {ns}.trading_reprocessing_account_deletion_worksets p ON p.request_id=r.id
                        AND p.account_id=c.account_id AND p.owner_member_id=c.owner_member_id
                        AND p.deletion_generation=r.deletion_generation AND p.run_count=r.reprocessing_run_count
                    WHERE c.account_id=r.target_id AND c.owner_member_id=r.owner_member_id)
                WHEN 'TRADING_BOOK' THEN r.account_count=0 AND r.book_count=1 AND EXISTS (
                    SELECT FROM {ns}.trading_book_deletion_parents b
                    JOIN {ns}.trading_account_controls c
                        ON c.account_id=b.account_id AND c.owner_member_id=b.owner_member_id
                    JOIN {ns}.trading_analysis_book_deletion_worksets a ON a.request_id=r.id
                        AND a.trading_book_id=b.book_id AND a.owner_member_id=b.owner_member_id
                        AND a.deletion_generation=b.deletion_generation AND a.run_count=r.analysis_run_count
                    JOIN {ns}.trading_reprocessing_book_deletion_worksets p ON p.request_id=r.id
                        AND p.trading_book_id=b.book_id AND p.owner_member_id=b.owner_member_id
                        AND p.deletion_generation=b.deletion_generation AND p.run_count=r.reprocessing_run_count
                    WHERE b.request_id=r.id AND b.book_id=r.target_id AND b.owner_member_id=r.owner_member_id
                        AND b.deletion_generation=r.deletion_generation)
                ELSE FALSE
            END
        """).format(ns=ns)
    return connection.execute(sql.SQL("""
        SELECT r.id::text AS request_id,r.target_type,r.requested_scope,r.state,
            (r.completed_at IS NOT NULL AND isfinite(r.completed_at)) AS has_completion,
            r.completed_at IS NOT NULL AS completion_present,
            r.remediation_of IS NOT NULL AS remediation,r.legacy_coverage_unknown,
            r.analysis_run_count<>0 OR r.reprocessing_run_count<>0 AS has_analysis_or_reprocessing_runs,
            ({markers}) AS has_go_marker, ({provenance}) AS matches_go_provenance,
            CASE
                WHEN r.execution_lease_token IS NULL AND r.execution_lease_expires_at IS NULL THEN 'NONE'
                WHEN r.execution_lease_token IS NULL OR r.execution_lease_expires_at IS NULL
                    OR NOT isfinite(r.execution_lease_expires_at) THEN 'INCONSISTENT'
                WHEN r.execution_lease_expires_at>transaction_timestamp() THEN 'ACTIVE'
                ELSE 'EXPIRED'
            END AS lease
        FROM {ns}.trading_deletion_requests r
        WHERE r.state<>'COMPLETED' OR r.completed_at IS NULL OR NOT isfinite(r.completed_at)
            OR r.execution_lease_token IS NOT NULL OR r.execution_lease_expires_at IS NOT NULL
            OR NOT (
                (r.target_type='TRADING_ACCOUNT' AND r.requested_scope='ACCOUNT_SUBTREE')
                OR (r.target_type='TRADING_BOOK' AND r.requested_scope='BOOK_SUBTREE')
                OR (r.target_type='TRADING_IMPORT_SESSION' AND r.requested_scope IN ('IMPORT_SESSION_SUBTREE','IMPORT_SUBTREE'))
                OR (r.target_type='TRADING_SOURCE_ARTIFACT' AND r.requested_scope='RAW_ONLY')
            )
        ORDER BY r.id
    """).format(ns=ns, markers=markers, provenance=provenance))


def inspect_inventory(environment_file, schema):
    from psycopg import connect, sql
    from psycopg.rows import dict_row

    values = environment(environment_file)
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise AcceptanceFailure("INVALID_SCHEMA")
    with connect(
        host=values["INTEGRATION_POSTGRES_HOST"], hostaddr=values["INTEGRATION_POSTGRES_HOST"],
        port=values.get("INTEGRATION_POSTGRES_PORT", "5433"),
        user=values["POSTGRES_USER"], password=values["POSTGRES_PASSWORD"], dbname=values["POSTGRES_DB"],
        connect_timeout=5, options="-c search_path=pg_catalog -c default_transaction_read_only=on",
        application_name="trading-deletion-handoff-inventory", row_factory=dict_row, autocommit=True,
    ) as connection, connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        connection.execute("SET LOCAL statement_timeout='15s'")
        connection.execute("SET LOCAL lock_timeout='3s'")
        identity = connection.execute("""
            SELECT current_database() AS db, pg_is_in_recovery() AS replica, transaction_timestamp() AS observed_at
        """).fetchone()
        if identity["db"] != "refinvest_integration" or identity["replica"]:
            raise AcceptanceFailure("UNEXPECTED_INTEGRATION_PRIMARY")
        tables = {
            row["relname"] for row in connection.execute("""
                SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=%s AND c.relkind IN ('r','p')
            """, (schema,))
        }
        mode = schema_mode(tables)
        return summarize(identity["observed_at"], mode, select_requests(connection, sql.Identifier(schema), mode))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env.local")
    parser.add_argument("--schema", required=True)
    args = parser.parse_args()
    try:
        from psycopg import Error
    except ImportError:
        print("Deletion handoff inventory requires psycopg.", file=sys.stderr)
        return 1
    try:
        report = inspect_inventory(args.environment_file, args.schema)
    except (AcceptanceFailure, Error, OSError) as error:
        detail = str(error) if isinstance(error, AcceptanceFailure) else type(error).__name__
        print("Deletion handoff inventory failed: " + detail, file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 2 if report["result"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
