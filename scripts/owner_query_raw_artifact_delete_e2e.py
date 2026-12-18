"""Raw-only source artifact deletion through Core, Go API and Raw-only Worker, and real Compute."""
from __future__ import annotations

import copy
import secrets
import time

from book_normalization_deletion_e2e import RUN_ID, SESSION_ID
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_PARENT, AcceptanceFailure, private_write, require
from owner_query_subtree_delete_e2e import ARTIFACT, NODE, OTHER_MEMBER, SubtreeDeletionAcceptance

SIBLING_ARTIFACT = "9007199254741101"
SIBLING_LOCATOR = "objects/00000000-0000-4000-8000-000000000203"
INTERNAL_PREFIX = "/internal/trading-review/v1/"
RAW_ONLY_MIGRATIONS = (
    "tradingrecord/0008_raw_artifact_deletion_details.sql",
    "tradingrecord/0009_raw_deletion_normalization_inventory.sql",
)
CHECKPOINTS = "COMPUTE_RUNTIME,RAW_KEYS,RAW_OBJECTS,TEMPORARY_COPIES"
EXPECTED_COUNTS = {
    "accounts": 0, "books": 0, "importSessions": 0, "artifacts": 1,
    "ledgerRevisions": 0, "analysisRuns": 0, "reprocessingRuns": 0,
    "snapshotStatus": "REQUEST_TIME_SNAPSHOT",
}
PERMISSION_COLUMNS = (
    "book_list_allowed", "account_create_allowed", "book_create_allowed", "import_create_allowed",
    "import_session_get_allowed", "import_session_list_allowed", "account_delete_allowed",
    "book_delete_allowed", "import_artifact_upload_allowed",
)


class RawArtifactDeletionAcceptance(SubtreeDeletionAcceptance):
    scenario_source = "owner_query_raw_artifact_delete_e2e.py"
    worker_mode = "raw-artifact-deletion"
    worker_prefix = "TRADING_REVIEW_RAW_ARTIFACT_DELETE_"
    delete_path = "/trading-source-artifacts/" + ARTIFACT
    delete_key = "fixture.raw-delete"

    def initialize(self):
        super().initialize()
        go_migrations = self.args.go_path / "migrations"
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        files = [*(go_migrations / name for name in RAW_ONLY_MIGRATIONS),
                 auth / "member-authority-source-artifact-delete-candidate.sql"]
        # Only the dedicated permission is granted; every other write/read permission stays at its default.
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
UPDATE auth_authority_callers SET artifact_delete_allowed=true, book_delete_allowed=false WHERE caller_id='core-api';
-- Core stores numeric artifact IDs and roles in the Run input; without them Go cannot prove the Run depends on the artifact.
UPDATE trading_normalization_runs
SET input_json='{{"artifacts":[{{"artifactId":{ARTIFACT},"role":"TRADE_HISTORY"}}]}}'
WHERE id='{RUN_ID}';
UPDATE trading_import_sessions SET active_normalization_run_id='{RUN_ID}' WHERE id={SESSION_ID};
INSERT INTO trading_source_artifacts (
    id,import_session_id,artifact_role,content_type,byte_size,content_sha256,dialect_candidate,
    object_key,wrapped_dek,key_version,upload_status,retention_status,uploaded_at,raw_expires_at
) VALUES (
    {SIBLING_ARTIFACT},{SESSION_ID},'POSITION_HISTORY','text/csv',7,repeat('b',64),'fixture',
    '{SIBLING_LOCATOR}',decode('040506','hex'),'fixture','UPLOADED','ACTIVE',now(),now()+interval '1 hour'
);
COMMIT;""")
        self.evidence["rawDeletionMigrations"] = list(RAW_ONLY_MIGRATIONS)

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, importArtifactDeleteEnabled=True,
                              snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, deleteArtifactAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.import-artifact-delete-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-raw-artifact-delete", fixtureWriterOnly=True)

    def prepare_worker_storage(self):
        super().prepare_worker_storage()
        self.sibling = self.directory / "core-raw" / SIBLING_LOCATOR
        self.sibling.write_bytes(b"fixture")

    def worker_launch(self, mode, prefix):
        # The Raw-only mode rejects the legacy Revision and Core JVM temp roots.
        argv, env, ready = super().worker_launch(mode, prefix)
        for name in ("REVISION_ROOT", "CORE_TEMP_ROOTS"):
            env.pop(prefix + name)
        return argv, env, ready

    # -- public helpers -------------------------------------------------------------------------------------

    def public_delete(self, artifact=ARTIFACT, key=None, status=202, *, csrf=True, member=MEMBER, observe=True):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        headers = {"traceparent": TRACE_PARENT, "Idempotency-Key": key or self.delete_key}
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "RAW_DELETE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookie += "; XSRF-TOKEN=" + token
        else:
            self.session.cookies.clear()
        headers["Cookie"] = cookie
        response = self.session.delete(self.core_origin + "/trading-source-artifacts/" + artifact, headers=headers,
                                       timeout=(3, 15), allow_redirects=False)
        require(response.status_code == status, "RAW_DELETE_PUBLIC_STATUS_" + str(response.status_code))
        if observe:
            self.cache_policy.setdefault(str(status), set()).add(response.headers.get("Cache-Control"))
        if status == 202:
            require(response.headers.get("Cache-Control") == "no-store", "RAW_DELETE_CACHE_POLICY")
        return response

    def error(self, response, code, retryable):
        body = response.json()
        require(set(body) == {"code", "message", "traceId", "retryable"} and body["code"] == code
                and body["retryable"] is retryable, "RAW_DELETE_ERROR_ENVELOPE_" + str(response.status_code))
        return body

    def status(self, request_id, expected=200, *, member=MEMBER):
        url = self.core_origin + f"/trading-deletion-requests/{request_id}"
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)}
        response = self.session.get(url, headers=headers, timeout=(3, 8), allow_redirects=False)
        require(response.status_code == expected, "RAW_DELETE_RECEIPT_STATUS_" + str(response.status_code))
        return response.json()

    def requests(self):
        return self.sql("SELECT count(*) FROM trading_deletion_requests;")

    def assert_receipt(self, receipt, request_id, state):
        require(receipt["id"] == str(request_id) and receipt["targetId"] == ARTIFACT
                and receipt["targetType"] == "TRADING_SOURCE_ARTIFACT" and receipt["requestedScope"] == "RAW_ONLY"
                and receipt["state"] == state and receipt["affectedResources"] == EXPECTED_COUNTS,
                "RAW_DELETE_RECEIPT_DRIFT")
        require(receipt["primaryPurgeStatus"] == "NOT_APPLICABLE" and receipt["backupPurgeStatus"] == "NOT_APPLICABLE"
                and receipt.get("backupPurgeDueAt") is None, "RAW_DELETE_NOT_APPLICABLE_PROJECTION_DRIFT")

    # -- scenarios ------------------------------------------------------------------------------------------

    def fixture_boundaries(self):
        columns = " AND ".join(f"NOT {name}" for name in PERMISSION_COLUMNS)
        require(self.sql(f"SELECT artifact_delete_allowed AND {columns} FROM auth_authority_callers "
                         "WHERE caller_id='core-api';") == "t", "RAW_DELETE_PERMISSION_FIXTURE_DRIFT")
        require(self.go_config["callers"][0]["deleteArtifactAllowed"] is True
                and not any(self.go_config["callers"][0].get(name) for name in (
                    "readAllowed", "deleteAccountAllowed", "deleteBookAllowed")), "RAW_DELETE_GO_CALLER_DRIFT")
        require(self.settings["refinvest.trading-review.deletion-enabled"] is False
                and self.settings["trading-review.owner-query-proxy.enabled"] is False
                and "trading-review.account-delete-proxy.enabled" not in self.settings
                and "trading-review.book-delete-proxy.enabled" not in self.settings, "RAW_DELETE_CORE_SELECTION_DRIFT")
        self.evidence["permissionFixture"] = {
            "coreApiArtifactDeleteAllowed": True, "otherCoreApiPermissionsGranted": False,
            "goCallerDeleteArtifactAllowedOnly": True, "coreDeletionWorkerEnabled": False,
        }

    def admit(self):
        self.public_delete(csrf=False, status=403)
        self.public_delete(member=OTHER_MEMBER, status=404)
        require(self.requests() == "0", "DENIED_RAW_DELETE_CREATED_REQUEST")
        require(self.sql(f"SELECT retention_status FROM trading_source_artifacts WHERE id={ARTIFACT};") == "ACTIVE",
                "DENIED_RAW_DELETE_CHANGED_ARTIFACT")
        self.mark("missing_csrf_and_foreign_artifact_create_no_request")

        accepted = self.public_delete().json()
        identifier = accepted["id"]
        require(type(identifier) is str and identifier.isascii() and identifier.isdecimal(), "INVALID_RAW_DELETION_ID")
        request_id = int(identifier)
        require(0 < request_id <= 2**63 - 1, "INVALID_RAW_DELETION_ID")
        self.assert_receipt(accepted, request_id, "REQUESTED")
        self.evidence["acceptedReceiptFields"] = sorted(accepted)
        require(self.requests() == "1" and self.sql(f"""
SELECT count(*) FROM trading_raw_artifact_deletion_details WHERE request_id={request_id};""") == "1",
                "GO_RAW_DELETE_ADMISSION_NOT_USED")
        require(self.sql(f"""
SELECT count(*) FROM trading_deletion_requests
WHERE id={request_id} AND owner_member_id={MEMBER} AND target_type='TRADING_SOURCE_ARTIFACT'
    AND target_id={ARTIFACT};""") == "1", "RAW_DELETE_REQUEST_ROW_DRIFT")
        require(self.sql(f"SELECT retention_status FROM trading_source_artifacts WHERE id={ARTIFACT};") == "DELETION_PENDING"
                and self.sql(f"SELECT retention_status FROM trading_source_artifacts WHERE id={SIBLING_ARTIFACT};") == "ACTIVE",
                "RAW_DELETE_ARTIFACT_STATE_DRIFT")
        self.assert_receipt(self.status(request_id), request_id, "REQUESTED")
        self.status(request_id, expected=404, member=OTHER_MEMBER)
        self.mark("accepted_raw_only_request_and_status_get_visible_only_to_owner")

        replay = self.public_delete().json()
        self.assert_receipt(replay, request_id, "REQUESTED")
        require(replay["requestedAt"] == accepted["requestedAt"], "RAW_REPLAY_CHANGED_REQUEST_TIME")
        conflict = self.public_delete(SIBLING_ARTIFACT, status=409)
        self.error(conflict, "IDEMPOTENCY_PAYLOAD_CONFLICT", False)
        rebound = self.public_delete(key="fixture.raw-delete.second").json()
        self.assert_receipt(rebound, request_id, "REQUESTED")
        require(rebound["requestedAt"] == accepted["requestedAt"] and self.requests() == "1"
                and self.sql(f"SELECT retention_status FROM trading_source_artifacts WHERE id={SIBLING_ARTIFACT};") == "ACTIVE",
                "RAW_NEW_KEY_CREATED_SECOND_REQUEST")
        self.mark("same_key_replays_receipt_other_target_conflicts_and_new_key_binds_original_request")
        return request_id, accepted

    def member_block(self, request_id):
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        try:
            blocked = self.public_delete(status=403)
            self.error(blocked, "MEMBER_ACCESS_DENIED", False)
            self.error(self.public_delete(key="fixture.raw-delete.blocked", status=403), "MEMBER_ACCESS_DENIED", False)
        finally:
            self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        require(self.requests() == "1", "BLOCKED_MEMBER_CREATED_REQUEST")
        self.assert_receipt(self.public_delete().json(), request_id, "REQUESTED")
        self.mark("member_block_preserves_403_and_creates_nothing_until_restored")

    def wait_for_completion(self, request_id):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            receipt = self.status(request_id)
            require(receipt["state"] != "FAILED", "RAW_DELETE_FAILED")
            if receipt["state"] == "COMPLETED":
                return receipt
            time.sleep(0.25)
        self.evidence["lastReceiptObserved"] = receipt
        self.evidence["stalledRequest"] = self.diagnostics(request_id)
        raise AcceptanceFailure("RAW_DELETE_NOT_COMPLETED")

    def diagnostics(self, request_id):
        """Bounded, secret-free rows that explain a stalled request; recorded only on failure."""
        names = ("trading_deletion_requests", "trading_deletion_checkpoints", "trading_deletion_runtime_tasks",
                 "trading_deletion_object_tasks", "trading_deletion_session_tasks", "trading_raw_artifact_deletion_details")
        key = {"trading_deletion_requests": "id"}
        return {name: self.sql(f"SELECT coalesce(json_agg(to_jsonb(t)), '[]') FROM {name} t "
                               f"WHERE {key.get(name, 'request_id')}={request_id};") for name in names}

    def verify_preservation(self, request_id):
        checks = self.sql(f"""
SELECT (SELECT retention_status FROM trading_source_artifacts WHERE id={ARTIFACT})='DELETED'
   AND (SELECT object_key IS NULL FROM trading_source_artifacts WHERE id={ARTIFACT})
   AND (SELECT retention_status FROM trading_source_artifacts WHERE id={SIBLING_ARTIFACT})='ACTIVE'
   AND (SELECT object_key FROM trading_source_artifacts WHERE id={SIBLING_ARTIFACT})='{SIBLING_LOCATOR}'
   AND EXISTS (SELECT FROM trading_accounts WHERE id=202)
   AND EXISTS (SELECT FROM trading_accounts WHERE id={ACCOUNT})
   AND EXISTS (SELECT FROM trading_books WHERE id=302 AND account_id=202)
   AND EXISTS (SELECT FROM trading_books WHERE id={BOOK})
   AND EXISTS (SELECT FROM trading_import_sessions WHERE id={SESSION_ID})
   AND (SELECT status FROM trading_import_sessions WHERE id={SESSION_ID})='PROCESSING_FAILED'
   AND (SELECT failure_code FROM trading_import_sessions WHERE id={SESSION_ID})='SOURCE_ARTIFACT_DELETED'
   AND (SELECT status FROM trading_normalization_runs WHERE id='{RUN_ID}')='OBSOLETE'
   AND (SELECT count(*) FROM trading_deletion_requests)=1;""")
        require(checks == "t", "RAW_DELETE_PRIMARY_OR_UNRELATED_DATA_MISMATCH")
        require(self.sibling.read_bytes() == b"fixture", "RAW_DELETE_SIBLING_FILE_LOST")

    def deletion_completed(self, request_id, accepted, jobs, foreign_job_id):
        self.start("go-worker", *self.worker_argv)
        receipt = self.wait_for_completion(request_id)
        self.assert_receipt(receipt, request_id, "COMPLETED")
        require(receipt["completedAt"] and receipt["objectPurgeStatus"] == "COMPLETED"
                and receipt["computeRuntimePurgeStatus"] == "COMPLETED", "RAW_TERMINAL_COMPONENT_MISMATCH")
        self.evidence["completedReceiptFields"] = sorted(receipt)
        checkpoints = self.sql(f"SELECT string_agg(component,',' ORDER BY component) FROM trading_deletion_checkpoints "
                               f"WHERE request_id={request_id};")
        require(checkpoints == CHECKPOINTS, "RAW_TERMINAL_CHECKPOINTS_MISSING")
        self.verify_preservation(request_id)
        self.verify_compute_and_raw_absence(str(request_id), jobs, foreign_job_id)
        self.mark("go_raw_worker_proves_compute_copy_object_and_key_absence_while_other_data_survives")

        replay = self.public_delete().json()
        self.assert_receipt(replay, request_id, "COMPLETED")
        require(replay["requestedAt"] == accepted["requestedAt"] and replay["completedAt"] == receipt["completedAt"],
                "RAW_TERMINAL_REPLAY_CHANGED_RECEIPT")
        later = self.public_delete(key="fixture.raw-delete.after-completion").json()
        self.assert_receipt(later, request_id, "COMPLETED")
        require(self.requests() == "1", "RAW_REPLAY_INSERTED_REQUEST")
        self.mark("same_key_and_new_key_return_completed_original_receipt_after_object_purge")

    def restart_go(self, name, config):
        private_write(self.directory / "go-runtime.json", config)
        self.stop(self.go_process)
        self.go_process = self.start(name, [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")

    def internal_failures(self, request_id):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        def other_key():
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            return key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")

        faults = {
            "service_credential_mismatch": lambda config: config["callers"][0].update(
                credentials=[secrets.token_urlsafe(32)]),
            "caller_without_artifact_delete_permission": lambda config: config["callers"][0].update(
                deleteArtifactAllowed=False),
            "delegation_verification_key_mismatch": lambda config: config["keys"][0].update(publicKey=other_key()),
        }
        results = {}
        for name, mutate in faults.items():
            faulty = copy.deepcopy(self.go_config)
            mutate(faulty)
            self.restart_go("go-" + name.replace("_", "-"), faulty)
            try:
                response = self.public_delete(status=502)
                body = response.json()
                require(set(body) == {"code", "message", "traceId", "retryable"} and body["code"] == "UPSTREAM_SERVICE_ERROR",
                        "RAW_DELETE_502_ENVELOPE")
                results[name] = {"publicStatus": 502, "code": body["code"], "retryable": body["retryable"],
                                 "cacheControl": response.headers.get("Cache-Control")}
            finally:
                self.restart_go("go-restored-" + name.replace("_", "-"), self.go_config)
        require(self.requests() == "1", "INTERNAL_FAILURE_CREATED_REQUEST")
        self.assert_receipt(self.public_delete().json(), request_id, "COMPLETED")
        self.evidence["internalFailureMapping"] = results
        self.mark("internal_service_auth_caller_and_delegation_failures_map_to_public_502")

    def scope_isolation(self):
        # Only the Raw-only operation is selected in Go; Account and Book DELETE routes are not mounted.
        statuses = {}
        for route in ("source-artifacts", "accounts", "books"):
            response = self.session.delete(self.go_origin + INTERNAL_PREFIX + route + "/" + ARTIFACT,
                                           headers={"Idempotency-Key": "fixture.scope-probe"}, timeout=(3, 6),
                                           allow_redirects=False)
            statuses[route] = response.status_code
        require(statuses == {"source-artifacts": 401, "accounts": 404, "books": 404}, "RAW_DELETE_SCOPE_ISOLATION_DRIFT")
        require(self.requests() == "1", "SCOPE_PROBE_CREATED_REQUEST")
        self.evidence["goRouteProbeWithoutCredential"] = statuses
        self.mark("only_raw_artifact_delete_scope_is_mounted_and_permitted")

    def scenarios(self):
        self.cache_policy = {}
        self.inspect_beans()
        self.fixture_boundaries()
        self.prepare_worker()
        jobs, foreign_job_id = self.seed_compute_jobs()
        request_id, accepted = self.admit()
        self.member_block(request_id)
        self.deletion_completed(request_id, accepted, jobs, foreign_job_id)
        self.internal_failures(request_id)
        self.scope_isolation()
        self.evidence["cacheControlByPublicStatus"] = {
            status: sorted(value or "<absent>" for value in values) for status, values in sorted(self.cache_policy.items())}
