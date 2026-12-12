"""Book deletion through Core, Go API and Worker, and a real Compute process."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

from book_normalization_deletion_e2e import (
    ATTEMPT, RUN_ID, SESSION_ID, SOURCE_GENERATION, BookNormalizationAcceptance,
)
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_PARENT, AcceptanceFailure, free_port, private_write, require
from owner_query_main_e2e import MainServiceAcceptance


NODE = 25
ARTIFACT = "9007199254741100"
LOCATOR = "objects/00000000-0000-4000-8000-000000000201"
STORAGE_ID = "00000000-0000-4000-8000-000000000210"
KEY = "fixture.book-delete"
OTHER_MEMBER = "9007199254740994"
COMPONENTS = "COMPUTE_RUNTIME,DERIVED_RESULTS,PRIMARY_DATA,RAW_KEYS,RAW_OBJECTS,TEMPORARY_COPIES"


class BookDeletionAcceptance(MainServiceAcceptance, BookNormalizationAcceptance):
    contract_sync_include_web = False

    def initialize(self):
        super().initialize()
        journal = self.args.go_path / "migrations/tradingrecord/0001_raw_upload_candidates.sql"
        self.sql(f"""
BEGIN;
{journal.read_text(encoding="utf-8-sig")}
CREATE TABLE trading_review_snowflake_nodes (
  node_id smallint PRIMARY KEY CHECK(node_id BETWEEN 0 AND 1023),
  last_millisecond bigint NOT NULL CHECK(last_millisecond BETWEEN -1 AND 2199023255551),
  sequence integer NOT NULL CHECK(sequence BETWEEN 0 AND 4095),
  CHECK(last_millisecond >= 0 OR sequence=0)
);
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0);
INSERT INTO trading_source_artifacts (
    id,import_session_id,artifact_role,content_type,byte_size,content_sha256,dialect_candidate,
    object_key,wrapped_dek,key_version,upload_status,retention_status,uploaded_at,raw_expires_at
) VALUES (
    {ARTIFACT},{SESSION_ID},'TRADE_HISTORY','text/csv',7,repeat('a',64),'fixture',
    '{LOCATOR}',decode('010203','hex'),'fixture','UPLOADED','ACTIVE',now(),now()+interval '1 hour'
);
COMMIT;""")

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, bookDeleteEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, deleteBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.book-delete-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-book-delete", fixtureWriterOnly=True)

    def build(self):
        super().build()
        if self.args.go_worker_binary is None:
            self.args.go_worker_binary = self.directory / ("book-worker.exe" if os.name == "nt" else "book-worker")
            with (self.directory / "go-worker-build.log").open("wb") as log:
                result = subprocess.run(["go", "build", "-o", str(self.args.go_worker_binary), "./cmd/worker"],
                                        cwd=self.args.go_path, stdout=log, stderr=subprocess.STDOUT, timeout=300)
            require(result.returncode == 0, "GO_WORKER_BUILD_FAILED")
        self.evidence["goWorkerBinarySha256"] = hashlib.sha256(self.args.go_worker_binary.read_bytes()).hexdigest()
        for name in (Path(__file__).name, "book_normalization_deletion_e2e.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    def start_services(self):
        api_env = self.go_env
        self.configure_compute({"goCertificate": self.go_config["tlsCertificate"], "goPrivateKey": self.go_config["tlsPrivateKey"]})
        self.go_env = api_env
        super().start_services()

    def prepare_worker(self):
        core = self.directory / "core-raw"
        native = self.directory / "go-raw"
        workspaces = core / "workspaces"
        revisions = self.directory / "revisions"
        for path in (core / "staging", core / "objects", workspaces / "control", workspaces / "data", revisions,
                     native / "objects", native / "go-upload-staging", native / "go-upload-discard", native / "go-upload-locks"):
            path.mkdir(parents=True)
        (native / "go-upload-storage-id").write_text(STORAGE_ID, encoding="ascii")
        self.original = core / LOCATOR
        self.unrelated = native / "objects/00000000-0000-4000-8000-000000000202"
        for path in (self.original, self.unrelated):
            path.write_bytes(b"fixture")
        port = free_port()
        env = dict(self.go_env, TRADING_REVIEW_WORKER_MODE="book-deletion", TRADING_REVIEW_WORKER_ADDR=f"127.0.0.1:{port}",
                   TRADING_REVIEW_BOOK_DELETE_CORE_RAW_ROOT=str(core), TRADING_REVIEW_BOOK_DELETE_GO_RAW_ROOT=str(native),
                   TRADING_REVIEW_BOOK_DELETE_STORAGE_ID=STORAGE_ID, TRADING_REVIEW_BOOK_DELETE_CORE_WORKSPACE_ROOT=str(workspaces),
                   TRADING_REVIEW_BOOK_DELETE_REVISION_ROOT=str(revisions),
                   TRADING_REVIEW_BOOK_DELETE_CORE_TEMP_ROOTS=str(self.directory / "jvm-tmp"),
                   TRADING_REVIEW_BOOK_DELETE_COMPUTE_ORIGIN=self.origin,
                   TRADING_REVIEW_BOOK_DELETE_COMPUTE_CA_FILE=str(self.directory / "root-ca.pem"),
                   TRADING_REVIEW_BOOK_DELETE_POLL_INTERVAL="100ms", REFINVEST_INTERNAL_API_KEY=self.api_key)
        self.worker_argv = [str(self.args.go_worker_binary)], env, f"http://127.0.0.1:{port}/readyz"

    def delete_book(self, status=202, *, csrf=True):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token()
        headers = {"traceparent": TRACE_PARENT, "Idempotency-Key": KEY}
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "BOOK_DELETE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookie += "; XSRF-TOKEN=" + token
        else:
            self.session.cookies.clear()
        headers["Cookie"] = cookie
        response = self.session.delete(self.core_origin + "/trading-books/" + BOOK, headers=headers, timeout=(3, 15),
                                       allow_redirects=False)
        require(response.status_code == status, "BOOK_DELETE_PUBLIC_STATUS_" + str(response.status_code))
        if status == 202:
            require(response.headers.get("Cache-Control") == "no-store", "BOOK_DELETE_CACHE_POLICY")
        return response

    def scenarios(self):
        sys.path[:0] = [str(self.args.compute_path / "src"), str(self.args.compute_path)]
        from refinvest.persistence.postgres.trading_review_jobs import PostgresTradingReviewJobRepository
        from tests.integration.test_postgres_trading_review_jobs import PAYLOAD_KEY, _job

        self.inspect_beans()
        self.prepare_worker()
        jobs = PostgresTradingReviewJobRepository(self.compute_url, PAYLOAD_KEY)
        job = replace(_job("book-deletion-main"), core_normalization_run_id=RUN_ID, core_import_session_id=SESSION_ID,
                      deletion_generation=SOURCE_GENERATION, attempt_token=ATTEMPT)
        foreign = _job("unrelated-normalization")
        jobs.create_idempotently(job, "a" * 64)
        jobs.create_idempotently(foreign, "b" * 64)

        self.delete_book(403, csrf=False)
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "0", "CSRF_FAILURE_CREATED_DELETION")
        accepted = self.delete_book().json()
        request_id = accepted["id"]
        require(type(request_id) is str and request_id.isascii() and request_id.isdecimal() and accepted["state"] == "REQUESTED",
                "BOOK_DELETE_ADMISSION_MISMATCH")
        require(self.sql(f"SELECT count(*) FROM trading_reprocessing_book_deletion_worksets WHERE request_id={int(request_id)};") == "1",
                "GO_BOOK_DELETE_ADMISSION_NOT_USED")
        url = self.core_origin + "/trading-deletion-requests/" + request_id
        foreign_response = self.session.get(url, headers={"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=OTHER_MEMBER)},
                                            timeout=(3, 8))
        require(foreign_response.status_code == 404, "FOREIGN_DELETION_RECEIPT_VISIBLE")
        self.mark("core_jwt_csrf_relays_to_go_and_creates_original_request")

        self.start("go-worker", *self.worker_argv)
        deadline = time.monotonic() + 45
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token()}
        while time.monotonic() < deadline:
            response = self.session.get(url, headers=headers, timeout=(3, 8))
            require(response.status_code == 200, "BOOK_DELETE_RECEIPT_GET_FAILED")
            receipt = response.json()
            require(receipt["state"] != "FAILED", "BOOK_DELETE_FAILED")
            if receipt["state"] == "COMPLETED":
                break
            time.sleep(0.25)
        else:
            raise AcceptanceFailure("BOOK_DELETE_NOT_COMPLETED")

        require(receipt["id"] == request_id and receipt["affectedResources"] == accepted["affectedResources"]
                and receipt["completedAt"] and receipt["backupPurgeStatus"] == "IN_PROGRESS", "TERMINAL_RECEIPT_DRIFT")
        require(all(receipt[name] == "COMPLETED" for name in (
            "primaryPurgeStatus", "objectPurgeStatus", "computeRuntimePurgeStatus")), "INCOMPLETE_TERMINAL_PROJECTION")
        checkpoint = self.sql(f"SELECT string_agg(component,',' ORDER BY component) FROM trading_deletion_checkpoints "
                              f"WHERE request_id={int(request_id)};")
        require(checkpoint == COMPONENTS, "TERMINAL_CHECKPOINTS_MISSING")
        with self.compute_connect() as connection:
            actual = connection.execute("""SELECT d.verified_absent_at IS NOT NULL, NOT EXISTS (
                SELECT 1 FROM trading_review_jobs j WHERE j.core_normalization_run_id=d.core_normalization_run_id)
                FROM trading_normalization_deletions d JOIN trading_normalization_deletion_receipts r USING (core_normalization_run_id)
                WHERE d.core_normalization_run_id=%s AND r.deletion_request_id=%s""", (RUN_ID, request_id)).fetchone()
        require(actual == (True, True) and jobs.get(foreign.job_id) is not None, "COMPUTE_ABSENCE_MISMATCH")
        require(not self.original.exists() and self.unrelated.read_bytes() == b"fixture", "RAW_STORAGE_ABSENCE_MISMATCH")
        require(self.sql(f"SELECT count(*) FROM trading_source_artifacts WHERE id={ARTIFACT};") == "0" and
                self.sql("SELECT count(*) FROM trading_books WHERE id=302;") == "1", "BOOK_DB_ABSENCE_MISMATCH")
        book_parents = self.args.go_path / "migrations/tradingrecord/0002_book_deletion_parents.sql"
        if book_parents.is_file():
            retained = self.sql(f"""
SELECT count(*) FROM trading_book_deletion_parents p
JOIN trading_deletion_requests r ON r.id=p.request_id AND r.deletion_generation=p.deletion_generation
WHERE p.request_id={int(request_id)} AND p.owner_member_id={MEMBER} AND p.account_id={ACCOUNT} AND p.book_id={BOOK}
    AND NOT EXISTS (SELECT 1 FROM trading_books b WHERE b.id=p.book_id);""")
            require(retained == "1", "BOOK_PARENT_NOT_RETAINED_AFTER_PURGE")
            self.mark("book_parent_relation_survives_primary_purge")
        self.mark("worker_calls_real_compute_and_core_reads_committed_terminal_state")
        replay = self.delete_book().json()
        require(replay["id"] == request_id and replay["completedAt"] == receipt["completedAt"] and
                replay["state"] == "COMPLETED", "BOOK_DELETE_REPLAY_CHANGED_RECEIPT")
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "1", "DELETE_REPLAY_INSERTED_REQUEST")
        self.mark("same_delete_key_replays_original_terminal_receipt")
