"""Shared non-production subtree deletion fixture and service launch."""
from __future__ import annotations

from datetime import datetime
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys

from book_normalization_deletion_e2e import (
    ATTEMPT, RUN_ID, SESSION_ID, SOURCE_GENERATION, BookNormalizationAcceptance,
)
from owner_query_e2e import MEMBER, TRACE_PARENT, free_port, private_write, require
from owner_query_main_e2e import MainServiceAcceptance


NODE = 25
ARTIFACT = "9007199254741100"
LOCATOR = "objects/00000000-0000-4000-8000-000000000201"
STORAGE_ID = "00000000-0000-4000-8000-000000000210"
OTHER_MEMBER = "9007199254740994"
COMPONENTS = "COMPUTE_RUNTIME,DERIVED_RESULTS,PRIMARY_DATA,RAW_KEYS,RAW_OBJECTS,TEMPORARY_COPIES"


def same_instant(go_replay, core_status):
    """Go writes the replay and Core writes the status GET, so the same instant can differ in trailing zeros."""
    return datetime.fromisoformat(go_replay) == datetime.fromisoformat(core_status)


class SubtreeDeletionAcceptance(MainServiceAcceptance, BookNormalizationAcceptance):
    contract_sync_include_web = False

    def initialize(self):
        super().initialize()
        self.sql(f"""
BEGIN;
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

    def build(self):
        super().build()
        if self.args.go_worker_binary is None:
            self.args.go_worker_binary = self.directory / (self.worker_mode + (".exe" if os.name == "nt" else ""))
            with (self.directory / "go-worker-build.log").open("wb") as log:
                result = subprocess.run(["go", "build", "-o", str(self.args.go_worker_binary), "./cmd/worker"],
                                        cwd=self.args.go_path, stdout=log, stderr=subprocess.STDOUT, timeout=300)
            require(result.returncode == 0, "GO_WORKER_BUILD_FAILED")
        self.evidence["goWorkerBinarySha256"] = hashlib.sha256(self.args.go_worker_binary.read_bytes()).hexdigest()
        for name in (Path(__file__).name, self.scenario_source, "book_normalization_deletion_e2e.py",
                     "trading_deletion_migrations.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    def start_services(self):
        api_env = self.go_env
        self.configure_compute({"goCertificate": self.go_config["tlsCertificate"], "goPrivateKey": self.go_config["tlsPrivateKey"]})
        self.go_env = api_env
        super().start_services()

    def prepare_worker(self):
        self.prepare_worker_storage()
        self.worker_argv = self.worker_launch(self.worker_mode, self.worker_prefix)

    def prepare_worker_storage(self):
        core = self.directory / "core-raw"
        native = self.directory / "go-raw"
        workspaces = core / "workspaces"
        revisions = self.directory / "revisions"
        for path in (core / "staging", core / "objects", workspaces / "control", workspaces / "data", revisions,
                     self.directory / "analysis-input",
                     native / "objects", native / "go-upload-staging", native / "go-upload-discard", native / "go-upload-locks"):
            path.mkdir(parents=True)
        (native / "go-upload-storage-id").write_text(STORAGE_ID, encoding="ascii")
        self.original = core / LOCATOR
        self.unrelated = native / "objects/00000000-0000-4000-8000-000000000202"
        for path in (self.original, self.unrelated):
            path.write_bytes(b"fixture")
    def worker_launch(self, mode, prefix):
        core = self.directory / "core-raw"
        native = self.directory / "go-raw"
        workspaces = core / "workspaces"
        revisions = self.directory / "revisions"
        port = free_port()
        storage_and_compute = {
            "CORE_RAW_ROOT": str(core), "GO_RAW_ROOT": str(native), "STORAGE_ID": STORAGE_ID,
            "CORE_WORKSPACE_ROOT": str(workspaces), "REVISION_ROOT": str(revisions),
            "ANALYSIS_INPUT_ROOT": str(self.directory / "analysis-input"),
            "CORE_TEMP_ROOTS": str(self.directory / "jvm-tmp"), "COMPUTE_ORIGIN": self.origin,
            "COMPUTE_CA_FILE": str(self.directory / "root-ca.pem"), "POLL_INTERVAL": "100ms",
        }
        env = dict(self.go_env, TRADING_REVIEW_WORKER_MODE=mode,
                   TRADING_REVIEW_WORKER_ADDR=f"127.0.0.1:{port}", REFINVEST_INTERNAL_API_KEY=self.api_key)
        env.update({prefix + name: value for name, value in storage_and_compute.items()})
        return [str(self.args.go_worker_binary)], env, f"http://127.0.0.1:{port}/readyz"

    def delete_subtree(self, status=202, *, csrf=True, member=MEMBER):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        headers = {"traceparent": TRACE_PARENT, "Idempotency-Key": self.delete_key}
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "SUBTREE_DELETE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookie += "; XSRF-TOKEN=" + token
        else:
            self.session.cookies.clear()
        headers["Cookie"] = cookie
        response = self.session.delete(self.core_origin + self.delete_path, headers=headers, timeout=(3, 15),
                                       allow_redirects=False)
        require(response.status_code == status, "SUBTREE_DELETE_PUBLIC_STATUS_" + str(response.status_code))
        if status == 202:
            require(response.headers.get("Cache-Control") == "no-store", "SUBTREE_DELETE_CACHE_POLICY")
        return response

    def seed_compute_jobs(self):
        sys.path[:0] = [str(self.args.compute_path / "src"), str(self.args.compute_path)]
        from refinvest.persistence.postgres.trading_review_jobs import PostgresTradingReviewJobRepository
        from tests.integration.test_postgres_trading_review_jobs import PAYLOAD_KEY, _job

        jobs = PostgresTradingReviewJobRepository(self.compute_url, PAYLOAD_KEY)
        job = replace(_job(self.worker_mode + "-main"), core_normalization_run_id=RUN_ID, core_import_session_id=SESSION_ID,
                      deletion_generation=SOURCE_GENERATION, attempt_token=ATTEMPT)
        foreign = _job("unrelated-normalization")
        jobs.create_idempotently(job, "a" * 64)
        jobs.create_idempotently(foreign, "b" * 64)
        return jobs, foreign.job_id

    def verify_compute_and_raw_absence(self, request_id, jobs, foreign_job_id):
        with self.compute_connect() as connection:
            actual = connection.execute("""SELECT d.verified_absent_at IS NOT NULL, NOT EXISTS (
                SELECT 1 FROM trading_review_jobs j WHERE j.core_normalization_run_id=d.core_normalization_run_id)
                FROM trading_normalization_deletions d JOIN trading_normalization_deletion_receipts r USING (core_normalization_run_id)
                WHERE d.core_normalization_run_id=%s AND r.deletion_request_id=%s""", (RUN_ID, request_id)).fetchone()
        require(actual == (True, True) and jobs.get(foreign_job_id) is not None, "COMPUTE_ABSENCE_MISMATCH")
        require(not self.original.exists() and self.unrelated.read_bytes() == b"fixture", "RAW_STORAGE_ABSENCE_MISMATCH")
