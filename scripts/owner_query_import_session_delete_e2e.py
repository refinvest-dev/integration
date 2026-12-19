"""ImportSession deletion through Core, Go API and ImportSession deletion Worker, and real Compute."""
from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime
import secrets
import time

from book_normalization_deletion_e2e import ATTEMPT, RUN_ID, SESSION_ID, SOURCE_GENERATION
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_PARENT, AcceptanceFailure, private_write, require
from owner_query_subtree_delete_e2e import ARTIFACT, COMPONENTS, LOCATOR, NODE, OTHER_MEMBER, SubtreeDeletionAcceptance

# SESSION_ID is deleted while its Normalization is running. PUBLISHED_SESSION is deleted after it published a
# Ledger Revision. KEPT_SESSION shares the Book, and a record ID with PUBLISHED_SESSION, and must survive.
PUBLISHED_SESSION = "9007199254741201"
KEPT_SESSION = "9007199254741301"

# (artifact, session, role, locator)
ADDED_ARTIFACTS = (
    ("9007199254741102", SESSION_ID, "POSITION_HISTORY", "objects/00000000-0000-4000-8000-000000000203"),
    ("9007199254741202", PUBLISHED_SESSION, "TRADE_HISTORY", "objects/00000000-0000-4000-8000-000000000204"),
    ("9007199254741203", PUBLISHED_SESSION, "POSITION_HISTORY", "objects/00000000-0000-4000-8000-000000000205"),
    ("9007199254741302", KEPT_SESSION, "TRADE_HISTORY", "objects/00000000-0000-4000-8000-000000000206"),
)
RUNS = {
    PUBLISHED_SESSION: {"run": "00000000-0000-0000-0000-000000000302", "attempt": "00000000-0000-0000-0000-000000000402",
                        "revision": "00000000-0000-0000-0000-000000000502", "number": 2,
                        "artifact": "9007199254741202", "hash": "c"},
    KEPT_SESSION: {"run": "00000000-0000-0000-0000-000000000303", "attempt": "00000000-0000-0000-0000-000000000404",
                   "revision": "00000000-0000-0000-0000-000000000503", "number": 1,
                   "artifact": "9007199254741302", "hash": "d"},
}
SESSION_MIGRATIONS = (
    "tradingrecord/0004_account_deletion_worksets.sql",
    "tradingrecord/0005_account_book_dependency_proofs.sql",
    "tradingrecord/0006_account_internal_book_primary.sql",
    "tradingrecord/0007_account_deletion_retained_book_scope.sql",
    "tradingrecord/0008_raw_artifact_deletion_details.sql",
    "tradingrecord/0009_raw_deletion_normalization_inventory.sql",
    "tradingrecord/0010_import_session_deletion.sql",
    "analysis/0001_account_deletion_inventory.sql",
    "analysis/0002_session_deletion_inventory.sql",
)
OTHER_PERMISSION_COLUMNS = (
    "book_list_allowed", "account_create_allowed", "book_create_allowed", "import_create_allowed",
    "import_session_get_allowed", "import_session_list_allowed", "account_delete_allowed",
    "book_delete_allowed", "import_artifact_upload_allowed", "artifact_delete_allowed",
)
INTERNAL_PREFIX = "/internal/trading-review/v1/"


def expected_counts(revisions):
    return {"accounts": 0, "books": 0, "importSessions": 1, "artifacts": 2, "ledgerRevisions": revisions,
            "analysisRuns": 0, "reprocessingRuns": 0, "snapshotStatus": "REQUEST_TIME_SNAPSHOT"}


def legacy_spellings(identifier):
    """Numeric forms the pre-relay Spring Long path conversion accepted."""
    return ("+" + identifier, "00" + identifier, "0x" + format(int(identifier), "x"))


class ImportSessionDeletionAcceptance(SubtreeDeletionAcceptance):
    scenario_source = "owner_query_import_session_delete_e2e.py"
    worker_mode = "import-session-deletion"
    worker_prefix = "TRADING_REVIEW_IMPORT_SESSION_DELETE_"
    delete_key = "fixture.session-delete"
    published_key = "fixture.published-session-delete"

    # -- fixture --------------------------------------------------------------------------------------------

    def initialize(self):
        super().initialize()
        go_migrations = self.args.go_path / "migrations"
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        files = [*(go_migrations / name for name in SESSION_MIGRATIONS),
                 auth / "member-authority-import-session-delete-candidate.sql"]
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
-- Only the dedicated permission is granted; every other write/read permission is off.
UPDATE auth_authority_callers SET import_session_delete_allowed=true, book_delete_allowed=false
WHERE caller_id='core-api';
-- The running Run was created at this deletion generation, so its Session carries the same one.
UPDATE trading_import_sessions SET deletion_generation={SOURCE_GENERATION}, active_normalization_run_id='{RUN_ID}'
WHERE id={SESSION_ID};
INSERT INTO trading_normalization_dispatches
    (id,run_id,compute_key,status,next_attempt_at,created_at,updated_at,
     result_schema_version,result_hash_specification_version)
VALUES ('00000000-0000-0000-0000-000000000601','{RUN_ID}',repeat('e',64),'SUBMITTED',now(),now(),now(),
    'TRADING_NORMALIZATION_RESULT_V1','TRADING_NORMALIZATION_RESULT_HASH_V1');
{self.published_sessions_sql()}
{self.artifacts_sql()}
INSERT INTO trading_artifact_read_grants
    (token_hash,artifact_id,logical_job_id,session_id,artifact_role,raw_sha256,attempt_token,
     deletion_generation,expires_at,created_at)
VALUES (repeat('f',64),{ARTIFACT},'{RUN_ID}',{SESSION_ID},'TRADE_HISTORY',repeat('a',64),'{ATTEMPT}',
    {SOURCE_GENERATION},now()+interval '1 hour',now());
{self.ledger_sql()}
COMMIT;""")
        self.evidence["sessionDeletionMigrations"] = list(SESSION_MIGRATIONS)

    def published_sessions_sql(self):
        statements = []
        for session, item in RUNS.items():
            statements.append(f"""
INSERT INTO trading_import_sessions
    (id,trading_book_id,owner_member_id,source_timezone,review_timezone,declared_position_mode,data_policy_version,
     retention_policy,masking_policy_version,evidence_retention,deletion_policy_version,version_set_json,status,
     accepted_at,created_at,updated_at)
VALUES ({session},{BOOK},{MEMBER},'UTC','Asia/Seoul','ONE_WAY','fixture','fixture','fixture','BOOK_LIFECYCLE',
    'fixture','{{}}','ACCEPTED',now(),now(),now());
INSERT INTO trading_normalization_runs
    (id,import_session_id,trading_book_id,owner_member_id,input_fingerprint,logical_key,input_json,
     target_version_set_json,instrument_terms_json,data_policy_version,retry_policy_version,retry_policy_json,
     deletion_generation,status,current_attempt,attempt_token,next_attempt_at,created_at,completed_at,updated_at,
     result_schema_version,result_hash_specification_version)
VALUES ('{item["run"]}',{session},{BOOK},{MEMBER},repeat('{item["hash"]}',64),repeat('{item["hash"]}',64),'{{}}',
    '{{}}','{{}}','fixture','POLICY_V1','{{}}',0,'PUBLISHED',1,'{item["attempt"]}',now(),now(),now(),now(),
    'TRADING_NORMALIZATION_RESULT_V1','TRADING_NORMALIZATION_RESULT_HASH_V1');
INSERT INTO trading_normalization_attempts(run_id,attempt_number,attempt_token,started_at,completed_at)
VALUES ('{item["run"]}',1,'{item["attempt"]}',now(),now());""")
        return "\n".join(statements)

    def artifacts_sql(self):
        return "\n".join(f"""
INSERT INTO trading_source_artifacts (
    id,import_session_id,artifact_role,content_type,byte_size,content_sha256,dialect_candidate,
    object_key,wrapped_dek,key_version,upload_status,retention_status,uploaded_at,raw_expires_at
) VALUES ({artifact},{session},'{role}','text/csv',7,repeat('b',64),'fixture',
    '{locator}',decode('040506','hex'),'fixture','UPLOADED','ACTIVE',now(),now()+interval '1 hour');"""
                         for artifact, session, role, locator in ADDED_ARTIFACTS)

    def ledger_sql(self):
        """Published Ledger rows on the real Core schema, including its foreign keys and ADR-101 record rows."""
        statements = []
        for session, item in RUNS.items():
            evidence = "evidence-" + session
            revision = item["revision"]
            statements.append(f"""
INSERT INTO trading_ledger_revisions
    (id,run_id,trading_book_id,import_session_id,revision_number,input_set_hash,input_hash_specification_version,
     input_identity_json,target_version_set_json,result_schema_version,result_hash_specification_version,result_hash,
     ledger_content_hash,reconciliation_manifest_hash,reconciliation_manifest_json,coverage_json,capability_json,
     quality_report_json,counts_json,section_digests_json,published_at)
VALUES ('{revision}','{item["run"]}',{BOOK},{session},{item["number"]},repeat('{item["hash"]}',64),'fixture',
    '{{}}','{{}}','TRADING_NORMALIZATION_RESULT_V1','TRADING_NORMALIZATION_RESULT_HASH_V1',repeat('1',64),
    repeat('2',64),repeat('3',64),'{{}}','{{}}','{{}}','{{}}','{{}}','{{}}',now());
INSERT INTO trading_source_evidence_snapshots
    (trading_book_id,import_session_id,snapshot_id,source_artifact_id,source_row_number,evidence_schema_version,
     masking_policy_version,evidence_json)
VALUES ({BOOK},{session},'{evidence}',{item["artifact"]},1,'fixture','fixture','{{}}');
INSERT INTO trading_records(trading_book_id,record_id,source_evidence_snapshot_id,record_hash,record_json)
VALUES ({BOOK},'shared-record','{evidence}',repeat('4',64),'{{}}');
INSERT INTO trading_ledger_revision_records
    (revision_id,trading_book_id,record_id,semantic_order_key,source_evidence_snapshot_id)
VALUES ('{revision}',{BOOK},'shared-record','1','{evidence}');
INSERT INTO trading_ledger_review_units(revision_id,review_unit_id,unit_json) VALUES ('{revision}','unit','{{}}');
INSERT INTO trading_ledger_allocations(revision_id,allocation_id,review_unit_id,record_id,allocation_json)
VALUES ('{revision}','allocation','unit','shared-record','{{}}');
INSERT INTO trading_ledger_analytics_supplement(revision_id,review_unit_id,engine_input_json)
VALUES ('{revision}','unit','{{}}');
UPDATE trading_import_sessions
SET created_ledger_revision_id='{revision}', active_normalization_run_id='{item["run"]}' WHERE id={session};""")
        latest = RUNS[PUBLISHED_SESSION]["revision"]
        statements.append(f"UPDATE trading_books SET latest_ledger_revision_id='{latest}' WHERE id={BOOK};")
        return "\n".join(statements)

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, importSessionDeleteEnabled=True,
                              snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, deleteImportSessionAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.import-session-delete-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-import-session-delete", fixtureWriterOnly=True)

    def prepare_worker_storage(self):
        super().prepare_worker_storage()
        self.files = {artifact: self.directory / "core-raw" / locator for artifact, _, _, locator in ADDED_ARTIFACTS}
        self.files[ARTIFACT] = self.directory / "core-raw" / LOCATOR
        for path in self.files.values():
            path.write_bytes(b"fixture")

    def seed_session_jobs(self):
        """One Compute job per Run. The kept Session's job must survive both deletions."""
        jobs, _ = self.seed_compute_jobs()
        from tests.integration.test_postgres_trading_review_jobs import _job

        identifiers = {}
        for index, (session, item) in enumerate(RUNS.items()):
            job = replace(_job(f"session-delete-{index}"), core_normalization_run_id=item["run"],
                          core_import_session_id=session, deletion_generation=0, attempt_token=item["attempt"])
            jobs.create_idempotently(job, str(index) * 64)
            identifiers[session] = job.job_id
        return jobs, identifiers[KEPT_SESSION]

    # -- public helpers -------------------------------------------------------------------------------------

    def public_delete(self, session=SESSION_ID, key=None, status=202, *, csrf=True, member=MEMBER, query=""):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        headers = {"traceparent": TRACE_PARENT}
        if key != "":
            headers["Idempotency-Key"] = key or self.delete_key
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "SESSION_DELETE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookie += "; XSRF-TOKEN=" + token
        else:
            self.session.cookies.clear()
        headers["Cookie"] = cookie
        response = self.session.delete(self.core_origin + "/trading-import-sessions/" + session + query,
                                       headers=headers, timeout=(3, 15), allow_redirects=False)
        require(response.status_code == status, "SESSION_DELETE_PUBLIC_STATUS_" + str(response.status_code))
        self.cache_policy.setdefault(str(status), set()).add(response.headers.get("Cache-Control"))
        if status == 202:
            require(response.headers.get("Cache-Control") == "no-store", "SESSION_DELETE_CACHE_POLICY")
        return response

    def error(self, response, code, retryable):
        body = response.json()
        require(set(body) == {"code", "message", "traceId", "retryable"} and body["code"] == code
                and body["retryable"] is retryable,
                f"SESSION_DELETE_ERROR_ENVELOPE_{response.status_code}_{body.get('code')}")
        return body

    def status(self, request_id, expected=200, *, member=MEMBER):
        url = self.core_origin + f"/trading-deletion-requests/{request_id}"
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)}
        response = self.session.get(url, headers=headers, timeout=(3, 8), allow_redirects=False)
        require(response.status_code == expected, "SESSION_DELETE_RECEIPT_STATUS_" + str(response.status_code))
        return response.json()

    def requests(self):
        return self.sql("SELECT count(*) FROM trading_deletion_requests;")

    def assert_receipt(self, receipt, request_id, state, *, session=SESSION_ID, revisions=0):
        require(receipt["id"] == str(request_id) and receipt["targetId"] == session
                and receipt["targetType"] == "TRADING_IMPORT_SESSION"
                and receipt["requestedScope"] == "IMPORT_SESSION_SUBTREE"
                and receipt["state"] == state and receipt["affectedResources"] == expected_counts(revisions),
                "SESSION_DELETE_RECEIPT_DRIFT")

    def restart_go(self, name, config):
        private_write(self.directory / "go-runtime.json", config)
        self.stop(self.go_process)
        self.go_process = self.start(name, [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")

    def set_core_grant(self, allowed):
        self.sql(f"UPDATE auth_authority_callers SET import_session_delete_allowed={'TRUE' if allowed else 'FALSE'},"
                 "revision=revision+1 WHERE caller_id='core-api';")

    def set_member_access(self, allowed):
        self.sql(f"UPDATE auth_member_access SET allowed={'TRUE' if allowed else 'FALSE'},revision=revision+1 "
                 f"WHERE member_id={MEMBER};")

    # -- scenarios ------------------------------------------------------------------------------------------

    def fixture_boundaries(self):
        columns = " AND ".join(f"NOT {name}" for name in OTHER_PERMISSION_COLUMNS)
        require(self.sql(f"SELECT import_session_delete_allowed AND {columns} FROM auth_authority_callers "
                         "WHERE caller_id='core-api';") == "t", "SESSION_DELETE_PERMISSION_FIXTURE_DRIFT")
        require(self.go_config["callers"][0]["deleteImportSessionAllowed"] is True
                and not any(self.go_config["callers"][0].get(name) for name in (
                    "readAllowed", "deleteAccountAllowed", "deleteBookAllowed", "deleteArtifactAllowed")),
                "SESSION_DELETE_GO_CALLER_DRIFT")
        selected = sorted(name for name, value in self.settings.items() if name.endswith("-proxy.enabled") and value)
        require(selected == ["trading-review.import-session-delete-proxy.enabled"]
                and self.settings["refinvest.trading-review.deletion-enabled"] is False,
                "SESSION_DELETE_CORE_SELECTION_DRIFT")
        self.evidence["permissionFixture"] = {
            "coreApiImportSessionDeleteAllowed": True, "otherCoreApiPermissionsGranted": False,
            "goCallerDeleteImportSessionAllowedOnly": True, "coreDeletionWorkerEnabled": False,
        }

    def untouched(self, code):
        require(self.requests() == "0" and self.sql(f"""
SELECT NOT deletion_pending AND deletion_generation={SOURCE_GENERATION} AND status='VALIDATING'
FROM trading_import_sessions WHERE id={SESSION_ID};""") == "t" and self.sql(
            f"SELECT bool_and(retention_status='ACTIVE') FROM trading_source_artifacts WHERE import_session_id={SESSION_ID};"
        ) == "t", code)

    def input_rejections(self):
        self.error_code(self.public_delete(csrf=False, status=403), "CSRF_VALIDATION_FAILED")
        self.error(self.public_delete(member=OTHER_MEMBER, status=404), "RESOURCE_NOT_FOUND", False)
        for invalid in ("0", "-1", "abc", "9223372036854775808"):
            self.error(self.public_delete(invalid, status=400), "REQUEST_INVALID", False)
        self.error(self.public_delete(key="", status=400), "IDEMPOTENCY_KEY_INVALID", False)
        self.error(self.public_delete(query="?ownerId=2", status=400), "REQUEST_INVALID", False)
        self.untouched("REJECTED_INPUT_CHANGED_STATE")
        self.mark("csrf_foreign_member_invalid_id_and_key_create_no_request")

    def error_code(self, response, code):
        require(response.json().get("code") == code, "SESSION_DELETE_ERROR_CODE_" + str(response.status_code))

    def permission_rejections(self):
        results = {}
        self.set_core_grant(False)
        try:
            self.error(self.public_delete(status=403), "MEMBER_ACCESS_DENIED", False)
            results["coreAuthorityGrantOff"] = "403 MEMBER_ACCESS_DENIED"
        finally:
            self.set_core_grant(True)

        self.set_member_access(False)
        try:
            self.error(self.public_delete(status=403), "MEMBER_ACCESS_DENIED", False)
            results["memberBlocked"] = "403 MEMBER_ACCESS_DENIED"
        finally:
            self.set_member_access(True)

        faulty = copy.deepcopy(self.go_config)
        faulty["callers"][0]["deleteImportSessionAllowed"] = False
        self.restart_go("go-caller-without-session-delete", faulty)
        try:
            body = self.public_delete(status=502).json()
            require(body.get("code") == "UPSTREAM_SERVICE_ERROR", "SESSION_DELETE_502_ENVELOPE")
            results["goCallerPermissionOff"] = "502 UPSTREAM_SERVICE_ERROR"
        finally:
            self.restart_go("go-restored-caller", self.go_config)

        faulty = copy.deepcopy(self.go_config)
        faulty["callers"][0]["credentials"] = [secrets.token_urlsafe(32)]
        self.restart_go("go-other-service-credential", faulty)
        try:
            body = self.public_delete(status=502).json()
            require(body.get("code") == "UPSTREAM_SERVICE_ERROR", "SESSION_DELETE_502_ENVELOPE")
            results["serviceCredentialMismatch"] = "502 UPSTREAM_SERVICE_ERROR"
        finally:
            self.restart_go("go-restored-credential", self.go_config)

        # With Go stopped the selected controller must fail, not fall back to the Kotlin write.
        self.stop(self.go_process)
        try:
            body = self.public_delete(status=502).json()
            require(body.get("code") == "UPSTREAM_SERVICE_ERROR", "SESSION_DELETE_502_ENVELOPE")
            results["goStopped"] = "502 UPSTREAM_SERVICE_ERROR"
        finally:
            self.go_process = self.start("go-restarted", [str(self.args.go_binary)], self.go_env,
                                         self.go_origin + "/readyz")

        self.untouched("DENIED_SESSION_DELETE_CHANGED_STATE")
        self.evidence["deniedBeforeAdmission"] = results
        self.mark("permission_off_member_block_and_go_failures_create_nothing_without_kotlin_fallback")

    def accept(self, response, session, revisions):
        accepted = response.json()
        identifier = accepted["id"]
        require(type(identifier) is str and identifier.isascii() and identifier.isdecimal(), "INVALID_SESSION_DELETION_ID")
        request_id = int(identifier)
        require(0 < request_id <= 2**63 - 1, "INVALID_SESSION_DELETION_ID")
        self.assert_receipt(accepted, request_id, "REQUESTED", session=session, revisions=revisions)
        # Only the Go admission writes these two inventories.
        require(self.sql(f"""
SELECT (SELECT count(*) FROM trading_reprocessing_session_deletion_worksets WHERE request_id={request_id})=1
   AND (SELECT count(*) FROM trading_analysis_session_deletion_worksets WHERE request_id={request_id})=1
   AND (SELECT count(*) FROM trading_deletion_requests WHERE id={request_id} AND owner_member_id={MEMBER}
        AND target_type='TRADING_IMPORT_SESSION' AND target_id={session})=1
   AND (SELECT count(*) FROM trading_deleted_resources WHERE owner_member_id={MEMBER}
        AND target_type='TRADING_IMPORT_SESSION' AND target_id={session} AND deletion_request_id={request_id})=1
   AND (SELECT deletion_pending FROM trading_import_sessions WHERE id={session})
   AND (SELECT bool_and(retention_status='DELETION_PENDING') FROM trading_source_artifacts
        WHERE import_session_id={session});""") == "t", "GO_SESSION_DELETE_ADMISSION_NOT_USED")
        self.assert_receipt(self.status(request_id), request_id, "REQUESTED", session=session, revisions=revisions)
        self.status(request_id, expected=404, member=OTHER_MEMBER)
        return request_id, accepted

    def admit_running(self):
        request_id, accepted = self.accept(self.public_delete(), SESSION_ID, 0)
        self.evidence["acceptedReceiptFields"] = sorted(accepted)
        require(self.sql(f"""
SELECT (SELECT status='VALIDATING' AND failure_code IS NULL AND deletion_generation={SOURCE_GENERATION + 1}
        FROM trading_import_sessions WHERE id={SESSION_ID})
   AND (SELECT status='OBSOLETE' FROM trading_normalization_runs WHERE id='{RUN_ID}')
   AND (SELECT bool_and(status='OBSOLETE') FROM trading_normalization_dispatches WHERE run_id='{RUN_ID}')
   AND NOT EXISTS (SELECT 1 FROM trading_artifact_read_grants WHERE session_id={SESSION_ID});""") == "t",
                "RUNNING_SESSION_NOT_FENCED")
        self.mark("running_session_admitted_by_go_fenced_and_status_get_visible_only_to_owner")

        for spelling in (SESSION_ID, *legacy_spellings(SESSION_ID)):
            replay = self.public_delete(spelling).json()
            self.assert_receipt(replay, request_id, "REQUESTED")
            require(replay["requestedAt"] == accepted["requestedAt"], "SESSION_REPLAY_CHANGED_REQUEST_TIME")
        rebound = self.public_delete(key="fixture.session-delete.second").json()
        self.assert_receipt(rebound, request_id, "REQUESTED")
        require(rebound["requestedAt"] == accepted["requestedAt"], "SESSION_NEW_KEY_CHANGED_RECEIPT")
        self.error(self.public_delete(KEPT_SESSION, status=409), "IDEMPOTENCY_PAYLOAD_CONFLICT", False)
        require(self.requests() == "1" and self.sql(
            f"SELECT NOT deletion_pending FROM trading_import_sessions WHERE id={KEPT_SESSION};") == "t",
            "SESSION_REPLAY_CREATED_SECOND_REQUEST")
        self.mark("same_key_and_legacy_id_spellings_replay_new_key_binds_and_other_target_conflicts")
        return request_id, accepted

    def denied_replays(self, request_id):
        for name, off, on in (("grant", lambda: self.set_core_grant(False), lambda: self.set_core_grant(True)),
                              ("member", lambda: self.set_member_access(False), lambda: self.set_member_access(True))):
            off()
            try:
                self.error(self.public_delete(status=403), "MEMBER_ACCESS_DENIED", False)
                self.error(self.public_delete(key="fixture.session-delete." + name, status=403),
                           "MEMBER_ACCESS_DENIED", False)
            finally:
                on()
        require(self.requests() == "1", "DENIED_REPLAY_CREATED_REQUEST")
        self.assert_receipt(self.public_delete().json(), request_id, "REQUESTED")
        self.mark("replay_requires_current_permission_and_member_access")

    def admit_published(self):
        # First admission with a legacy spelling; the canonical spelling must hit the same fingerprint.
        hexadecimal = legacy_spellings(PUBLISHED_SESSION)[2]
        request_id, accepted = self.accept(
            self.public_delete(hexadecimal, key=self.published_key), PUBLISHED_SESSION, 1)
        for spelling in (PUBLISHED_SESSION, hexadecimal):
            replay = self.public_delete(spelling, key=self.published_key).json()
            self.assert_receipt(replay, request_id, "REQUESTED", session=PUBLISHED_SESSION, revisions=1)
        require(self.requests() == "2", "PUBLISHED_SESSION_REQUEST_COUNT")
        self.mark("published_session_admitted_with_legacy_id_and_replayed_with_canonical_id")
        return request_id, accepted

    def wait_for_completion(self, request_id):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            receipt = self.status(request_id)
            require(receipt["state"] != "FAILED", "SESSION_DELETE_FAILED")
            if receipt["state"] == "COMPLETED":
                return receipt
            time.sleep(0.25)
        self.evidence["lastReceiptObserved"] = receipt
        self.evidence["stalledRequest"] = self.diagnostics(request_id)
        raise AcceptanceFailure("SESSION_DELETE_NOT_COMPLETED")

    def diagnostics(self, request_id):
        """Bounded, secret-free rows that explain a stalled request; recorded only on failure."""
        names = ("trading_deletion_requests", "trading_deletion_checkpoints", "trading_deletion_runtime_tasks",
                 "trading_deletion_object_tasks", "trading_deletion_session_tasks", "trading_deletion_revision_tasks")
        key = {"trading_deletion_requests": "id"}
        return {name: self.sql(f"SELECT coalesce(json_agg(to_jsonb(t)), '[]') FROM {name} t "
                               f"WHERE {key.get(name, 'request_id')}={request_id};") for name in names}

    def complete(self, admissions, jobs, kept_job, book_version):
        self.start("go-worker", *self.worker_argv)
        completed = {}
        for session, (request_id, accepted, revisions) in admissions.items():
            receipt = self.wait_for_completion(request_id)
            self.assert_receipt(receipt, request_id, "COMPLETED", session=session, revisions=revisions)
            require(receipt["completedAt"] and receipt["requestedAt"] and receipt["backupPurgeStatus"] == "IN_PROGRESS"
                    and all(receipt[name] == "COMPLETED" for name in (
                        "primaryPurgeStatus", "objectPurgeStatus", "computeRuntimePurgeStatus")),
                    "SESSION_TERMINAL_PROJECTION_MISMATCH")
            checkpoints = self.sql(f"SELECT string_agg(component,',' ORDER BY component) "
                                   f"FROM trading_deletion_checkpoints WHERE request_id={request_id};")
            require(checkpoints == COMPONENTS, "SESSION_TERMINAL_CHECKPOINTS_MISSING")
            self.evidence["completedReceiptFields"] = sorted(receipt)
            completed[session] = receipt
        self.mark("import_session_worker_completes_both_requests_read_through_core")
        self.verify_runtime_and_files(admissions, jobs, kept_job)
        self.verify_database(book_version)
        return completed

    def verify_runtime_and_files(self, admissions, jobs, kept_job):
        runs = {SESSION_ID: RUN_ID, PUBLISHED_SESSION: RUNS[PUBLISHED_SESSION]["run"]}
        with self.compute_connect() as connection:
            for session, run in runs.items():
                actual = connection.execute("""SELECT d.verified_absent_at IS NOT NULL, NOT EXISTS (
                    SELECT 1 FROM trading_review_jobs j WHERE j.core_normalization_run_id=d.core_normalization_run_id)
                    FROM trading_normalization_deletions d
                    JOIN trading_normalization_deletion_receipts r USING (core_normalization_run_id)
                    WHERE d.core_normalization_run_id=%s AND r.deletion_request_id=%s""",
                                            (run, str(admissions[session][0]))).fetchone()
                require(actual == (True, True), "SESSION_COMPUTE_ABSENCE_MISMATCH")
        require(jobs.get(kept_job) is not None, "KEPT_SESSION_COMPUTE_JOB_LOST")
        kept = next(artifact for artifact, session, _, _ in ADDED_ARTIFACTS if session == KEPT_SESSION)
        for artifact, path in self.files.items():
            if artifact == kept:
                require(path.read_bytes() == b"fixture", "KEPT_SESSION_RAW_FILE_LOST")
            else:
                require(not path.exists(), "SESSION_RAW_FILE_REMAINS")
        require(self.unrelated.read_bytes() == b"fixture", "UNRELATED_GO_RAW_FILE_LOST")
        self.mark("compute_absence_and_raw_files_removed_only_for_deleted_sessions")

    def verify_database(self, book_version):
        deleted = f"{SESSION_ID},{PUBLISHED_SESSION}"
        removed = RUNS[PUBLISHED_SESSION]["revision"]
        kept = RUNS[KEPT_SESSION]["revision"]
        checks = {
            "deletedSessionRows": f"""
SELECT NOT EXISTS (SELECT 1 FROM trading_import_sessions WHERE id IN ({deleted}))
   AND NOT EXISTS (SELECT 1 FROM trading_source_artifacts WHERE import_session_id IN ({deleted}))
   AND NOT EXISTS (SELECT 1 FROM trading_normalization_runs WHERE import_session_id IN ({deleted}))
   AND NOT EXISTS (SELECT 1 FROM trading_ledger_revisions WHERE import_session_id IN ({deleted}))
   AND NOT EXISTS (SELECT 1 FROM trading_source_evidence_snapshots WHERE import_session_id IN ({deleted}));""",
            "removedLedgerChildren": f"""
SELECT NOT EXISTS (SELECT 1 FROM trading_records WHERE source_evidence_snapshot_id='evidence-{PUBLISHED_SESSION}')
   AND NOT EXISTS (SELECT 1 FROM trading_ledger_revision_records WHERE revision_id='{removed}')
   AND NOT EXISTS (SELECT 1 FROM trading_ledger_review_units WHERE revision_id='{removed}')
   AND NOT EXISTS (SELECT 1 FROM trading_ledger_allocations WHERE revision_id='{removed}')
   AND NOT EXISTS (SELECT 1 FROM trading_ledger_analytics_supplement WHERE revision_id='{removed}');""",
            "keptSessionIntact": f"""
SELECT (SELECT status='ACCEPTED' AND NOT deletion_pending FROM trading_import_sessions WHERE id={KEPT_SESSION})
   AND (SELECT bool_and(retention_status='ACTIVE' AND object_key IS NOT NULL)
        FROM trading_source_artifacts WHERE import_session_id={KEPT_SESSION})
   AND (SELECT count(*)=1 FROM trading_records WHERE record_id='shared-record'
        AND source_evidence_snapshot_id='evidence-{KEPT_SESSION}')
   AND (SELECT count(*)=1 FROM trading_ledger_revision_records WHERE revision_id='{kept}')
   AND (SELECT count(*)=1 FROM trading_ledger_review_units WHERE revision_id='{kept}')
   AND (SELECT count(*)=1 FROM trading_ledger_allocations WHERE revision_id='{kept}')
   AND (SELECT count(*)=1 FROM trading_ledger_analytics_supplement WHERE revision_id='{kept}');""",
            "parentsKeptAndLatestPointerMoved": f"""
SELECT EXISTS (SELECT 1 FROM trading_accounts WHERE id={ACCOUNT} AND status='ACTIVE')
   AND EXISTS (SELECT 1 FROM trading_books WHERE id={BOOK} AND status='ACTIVE'
       AND latest_ledger_revision_id='{kept}' AND version={book_version + 1})
   AND (SELECT count(*) FROM trading_deletion_requests)=2;""",
        }
        for name, statement in checks.items():
            require(self.sql(statement) == "t", "SESSION_PRIMARY_DATA_" + name.upper())
        self.mark("primary_data_removed_under_core_foreign_keys_and_other_session_ledger_preserved")

    def completed_replays(self, admissions, completed):
        keys = {SESSION_ID: self.delete_key, PUBLISHED_SESSION: self.published_key}
        for session, (request_id, accepted, revisions) in admissions.items():
            times = set()
            for spelling, key in ((session, keys[session]), (legacy_spellings(session)[0], keys[session]),
                                  (session, keys[session] + ".after-completion")):
                replay = self.public_delete(spelling, key=key).json()
                self.assert_receipt(replay, request_id, "COMPLETED", session=session, revisions=revisions)
                times.add((replay["requestedAt"], replay["completedAt"]))
            require(len(times) == 1, "SESSION_TERMINAL_REPLAY_CHANGED_RECEIPT")
            requested_at, completed_at = times.pop()
            # Go writes the replay and Core writes the status GET, so the same instant can differ in trailing zeros.
            observed = {"goReplayCompletedAt": completed_at, "coreStatusCompletedAt": completed[session]["completedAt"],
                        "goAcceptedRequestedAt": accepted["requestedAt"], "goReplayRequestedAt": requested_at}
            self.evidence.setdefault("terminalTimestamps", {})[session] = observed
            require(requested_at == accepted["requestedAt"] and datetime.fromisoformat(completed_at)
                    == datetime.fromisoformat(completed[session]["completedAt"]), "SESSION_TERMINAL_REPLAY_CHANGED_TIME")
        self.set_core_grant(False)
        try:
            self.error(self.public_delete(status=403), "MEMBER_ACCESS_DENIED", False)
        finally:
            self.set_core_grant(True)
        require(self.requests() == "2", "SESSION_REPLAY_INSERTED_REQUEST")
        self.mark("completed_requests_replay_original_receipt_only_under_current_permission")

    def scope_isolation(self):
        # Only the ImportSession operation is selected in Go; the other DELETE routes are not mounted.
        statuses = {}
        for route in ("import-sessions", "source-artifacts", "accounts", "books"):
            response = self.session.delete(self.go_origin + INTERNAL_PREFIX + route + "/" + KEPT_SESSION,
                                           headers={"Idempotency-Key": "fixture.scope-probe"}, timeout=(3, 6),
                                           allow_redirects=False)
            statuses[route] = response.status_code
        require(statuses == {"import-sessions": 401, "source-artifacts": 404, "accounts": 404, "books": 404},
                "SESSION_DELETE_SCOPE_ISOLATION_DRIFT")
        require(self.requests() == "2", "SCOPE_PROBE_CREATED_REQUEST")
        self.evidence["goRouteProbeWithoutCredential"] = statuses
        self.mark("only_import_session_delete_route_is_mounted")

    def scenarios(self):
        self.cache_policy = {}
        self.inspect_beans()
        self.fixture_boundaries()
        self.prepare_worker()
        jobs, kept_job = self.seed_session_jobs()
        self.input_rejections()
        self.permission_rejections()
        running_id, running = self.admit_running()
        self.denied_replays(running_id)
        published_id, published = self.admit_published()
        book_version = int(self.sql(f"SELECT version FROM trading_books WHERE id={BOOK};"))
        admissions = {SESSION_ID: (running_id, running, 0), PUBLISHED_SESSION: (published_id, published, 1)}
        completed = self.complete(admissions, jobs, kept_job, book_version)
        self.completed_replays(admissions, completed)
        self.scope_isolation()
        self.evidence["cacheControlByPublicStatus"] = {
            status: sorted(value or "<absent>" for value in values) for status, values in sorted(self.cache_policy.items())}
