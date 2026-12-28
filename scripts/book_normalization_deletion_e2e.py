"""Run the Go Book cancellation step against the real Python Compute API."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

from psycopg import connect, sql

from owner_query_e2e import (
    BOOK, MEMBER, AcceptanceFailure, ServiceAcceptance, free_port, identities, private_write, require,
)
from trading_deletion_migrations import deletion_migrations, relative_names

RUN_ID = "00000000-0000-0000-0000-000000000301"
ATTEMPT = "00000000-0000-0000-0000-000000000401"
OLDER_ATTEMPT = "00000000-0000-0000-0000-000000000403"
SESSION_ID = "9007199254741097"
REQUEST_ID = "9223372036854775805"
SOURCE_GENERATION = 2


class BookNormalizationAcceptance(ServiceAcceptance):
    contract_sync_timeout_seconds = 1500
    contract_sync_include_web = False
    source_repositories = ("context", "core", "compute", "go", "integration")
    compute_schema = None

    def __init__(self, args):
        # Read before anything is built or started, so that a moved Go file ends the run at once.
        try:
            self.go_migrations = deletion_migrations(args.go_path)
        except ValueError as error:
            raise AcceptanceFailure(str(error)) from None
        super().__init__(args)
        self.evidence["goMigrationFiles"] = relative_names(args.go_path, self.go_migrations)

    def database_url(self, parameters):
        user = quote(self.values["POSTGRES_USER"], safe="")
        password = quote(self.values["POSTGRES_PASSWORD"], safe="")
        port = self.pg_env["PGPORT"]
        query = urlencode(parameters, quote_via=quote)
        return f"postgresql://{user}:{password}@127.0.0.1:{port}/refinvest_integration?{query}"

    def compute_connect(self, scoped=True, **kwargs):
        parameters = {"hostaddr": "127.0.0.1", "sslmode": "disable", "connect_timeout": 5}
        if scoped:
            parameters["options"] = f"-c search_path={self.compute_schema}"
        connection = connect(self.database_url(parameters), **kwargs)
        schema = self.compute_schema if scoped else None
        db, current = connection.execute("SELECT current_database(),current_schema()").fetchone()
        if db != "refinvest_integration" or (scoped and current != schema):
            connection.close()
            raise AcceptanceFailure("UNSAFE_COMPUTE_SCHEMA")
        return connection

    def build(self):
        self.checkpoint("GO_FIXTURE_BUILD")
        fixture = self.args.integration_path / "scripts/fixtures/book_normalization_deletion.go"
        virtual = self.args.go_path / "cmd/book-deletion-e2e/main.go"
        require(not virtual.parent.exists(), "GO_FIXTURE_PATH_OCCUPIED")
        overlay = self.directory / "go-overlay.json"
        private_write(overlay, {"Replace": {str(virtual): str(fixture)}})
        self.args.go_binary = self.directory / ("book-worker.exe" if os.name == "nt" else "book-worker")
        command = [self.args.go, "build", "-overlay", str(overlay), "-o", str(self.args.go_binary), "./cmd/book-deletion-e2e"]
        with (self.directory / "go-build.log").open("wb") as log:
            result = subprocess.run(command, cwd=self.args.go_path, stdout=log, stderr=subprocess.STDOUT, timeout=300)
        require(result.returncode == 0, "GO_FIXTURE_BUILD_FAILED")
        self.record_sources()
        self.evidence["harnessSourceSha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.evidence["goFixtureSourceSha256"] = hashlib.sha256(fixture.read_bytes()).hexdigest()
        self.evidence.pop("jvmTemporaryDirectoryIsolated", None)

    def initialize(self):
        self.checkpoint("RECORD_FIXTURE")
        super().initialize()
        core = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-book-delete-candidate.sql"
        ddl = [core, *self.go_migrations]
        self.sql("BEGIN;\n" + "\n".join(p.read_text(encoding="utf-8-sig") for p in ddl) + f"""
UPDATE auth_authority_callers SET book_delete_allowed=true WHERE caller_id='core-api';
INSERT INTO trading_import_sessions
    (id,trading_book_id,owner_member_id,source_timezone,review_timezone,declared_position_mode,data_policy_version,
     retention_policy,masking_policy_version,evidence_retention,deletion_policy_version,version_set_json,status,created_at,updated_at)
VALUES ({SESSION_ID},{BOOK},{MEMBER},'UTC','Asia/Seoul','ONE_WAY','fixture','fixture','fixture','BOOK_LIFECYCLE',
    'fixture','{{}}','VALIDATING',now(),now());
INSERT INTO trading_normalization_runs
    (id,import_session_id,trading_book_id,owner_member_id,input_fingerprint,logical_key,input_json,target_version_set_json,
     instrument_terms_json,data_policy_version,retry_policy_version,retry_policy_json,deletion_generation,status,current_attempt,
     attempt_token,next_attempt_at,created_at,updated_at,result_schema_version,result_hash_specification_version)
VALUES ('{RUN_ID}',{SESSION_ID},{BOOK},{MEMBER},repeat('a',64),repeat('b',64),'{{}}','{{}}','{{}}','fixture','POLICY_V1','{{}}',
    {SOURCE_GENERATION},'RUNNING',2,'{ATTEMPT}',now(),now(),now(),'TRADING_NORMALIZATION_RESULT_V1',
    'TRADING_NORMALIZATION_RESULT_HASH_V1');
INSERT INTO trading_normalization_attempts(run_id,attempt_number,attempt_token,started_at)
VALUES ('{RUN_ID}',1,'{OLDER_ATTEMPT}',now()),('{RUN_ID}',2,'{ATTEMPT}',now());
COMMIT;""")

        self.initialize_compute()

    def initialize_compute(self):
        self.checkpoint("COMPUTE_FIXTURE")
        candidate = "c" + self.schema
        with self.compute_connect(scoped=False, autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(candidate)))
        self.compute_schema = candidate
        migrations = sorted((self.args.compute_path / "migrations").glob("*.sql"))
        require(any(p.name == "0018_trading_normalization_runtime_deletion.sql" for p in migrations), "COMPUTE_MIGRATION_MISSING")
        with self.compute_connect() as connection:
            for migration in migrations:
                connection.execute(migration.read_text(encoding="utf-8-sig"), prepare=False)
        self.evidence["computeMigrationFiles"] = [p.name for p in migrations]

    def configure_compute(self, material=None):
        self.checkpoint("COMPUTE_HTTPS")
        if material is None:
            material = identities(self.directory)
        cert = self.directory / "compute.pem"
        key = self.directory / "compute-key.pem"
        private_write(cert, material["goCertificate"])
        private_write(key, material["goPrivateKey"])
        self.api_key = secrets.token_urlsafe(32)
        self.secrets.add(self.api_key)
        self.compute_url = self.database_url({"hostaddr": "127.0.0.1", "sslmode": "disable",
                                             "options": f"-c search_path={self.compute_schema}"})
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("REFINVEST_", "PG", "PYTHONPATH"))}
        env.update(REFINVEST_DATABASE_URL=self.compute_url, REFINVEST_INTERNAL_API_KEY=self.api_key,
                   PYTHONPATH=str(self.args.compute_path / "src"))
        port = free_port()
        self.origin = f"https://127.0.0.1:{port}"
        code = ("import asyncio,os,sys,uvicorn\n"
                "if os.name == 'nt': asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
                "uvicorn.run('refinvest.app.main:app',host='127.0.0.1',port=int(sys.argv[1]),loop='none',"
                " ssl_certfile=sys.argv[2],ssl_keyfile=sys.argv[3])")
        process, _ = self.spawn("compute-api", [sys.executable, "-B", "-c", code, str(port), str(cert), str(key)], env)
        ca = self.directory / "root-ca.pem"
        probe = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context(cafile=ca)))
        deadline = time.monotonic() + 35
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with probe.open(self.origin + "/health", timeout=2) as response:
                    if response.status == 200:
                        break
            except (URLError, OSError):
                pass
            time.sleep(0.2)
        else:
            raise AcceptanceFailure("COMPUTE_HTTPS_START_FAILED")
        self.go_env = dict(env, TRADING_REVIEW_DATABASE_URL=self.database_url({
            "sslmode": "disable", "search_path": self.schema,
        }), FIXTURE_COMPUTE_ORIGIN=self.origin, FIXTURE_COMPUTE_CA=str(ca))

    def worker(self, action):
        process, log = self.spawn(f"go-{action}-{len(self.children)}", [str(self.args.go_binary), action], self.go_env)
        require(process.wait(timeout=20) == 0, "GO_WORKER_FIXTURE_FAILED")
        return json.loads(log.read_text(encoding="utf-8"))

    def record_state(self):
        return json.loads(self.sql(f"""
SELECT json_build_object('state',state,'version',version,'attempts',attempt_count,
 'claimed',execution_lease_token IS NOT NULL OR execution_lease_expires_at IS NOT NULL,
 'retrySeconds',CASE WHEN isfinite(next_attempt_at) THEN EXTRACT(epoch FROM next_attempt_at-updated_at) ELSE NULL END,
 'tasks',(SELECT count(*) FROM trading_deletion_runtime_tasks WHERE request_id={REQUEST_ID}),
 'verified',(SELECT count(*) FROM trading_deletion_runtime_tasks WHERE request_id={REQUEST_ID} AND verified_at IS NOT NULL),
 'checkpoint',(SELECT count(*) FROM trading_deletion_checkpoints WHERE request_id={REQUEST_ID}))
FROM trading_deletion_requests WHERE id={REQUEST_ID}"""))

    def scenarios(self):
        from refinvest.adapters.normalization.process_identity import process_identity
        from refinvest.application.trading_review_jobs import TradingReviewJobStateConflict
        from refinvest.persistence.postgres.trading_review_jobs import PostgresTradingReviewJobRepository
        from tests.integration.test_postgres_trading_review_jobs import PAYLOAD_KEY, _job

        self.checkpoint("LIVE_COMPUTE_EXECUTION")
        jobs = PostgresTradingReviewJobRepository(self.compute_url, PAYLOAD_KEY)
        job = replace(_job("book-deletion-e2e"), core_normalization_run_id=RUN_ID, core_import_session_id=SESSION_ID,
                      deletion_generation=SOURCE_GENERATION, attempt_token=ATTEMPT)
        jobs.create_idempotently(job, "a" * 64)
        claim = jobs.claim_next("fixture-worker", timedelta(seconds=60))
        require(claim is not None and claim.job_id == job.job_id, "COMPUTE_CLAIM_FAILED")
        child, _ = self.spawn("owned-normalization-child", [sys.executable, "-c", "import time; time.sleep(120)"], self.go_env)
        identity = process_identity(child.pid)
        require(identity is not None and jobs.bind_process(claim, child.pid, identity), "COMPUTE_CHILD_NOT_BOUND")
        with self.compute_connect() as connection:
            connection.execute("UPDATE trading_review_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE job_id=%s", (job.job_id,))
        foreign = _job("unrelated-normalization")
        jobs.create_idempotently(foreign, "b" * 64)

        self.checkpoint("GO_PENDING")
        receipt = self.worker("admit")
        require(receipt["ID"] == int(REQUEST_ID) and receipt["Generation"] == 1 and receipt["State"] == "REQUESTED",
                "GO_ADMISSION_MISMATCH")
        pending = self.worker("step")
        record = self.record_state()
        require(pending == {"state": "PENDING", "retryAfterSeconds": 5} and record == {
            "state": "CANCELLING_JOBS", "version": 2, "attempts": 0, "claimed": False,
            "retrySeconds": 5, "tasks": 2, "verified": 0, "checkpoint": 0,
        }, "PENDING_PERSISTENCE_MISMATCH")
        with self.compute_connect() as connection:
            row = connection.execute("""SELECT j.cancellation_requested,d.verified_absent_at IS NULL,
                d.core_import_session_id,d.source_deletion_generation,r.deletion_generation
                FROM trading_review_jobs j JOIN trading_normalization_deletions d USING (core_normalization_run_id)
                JOIN trading_normalization_deletion_receipts r USING (core_normalization_run_id)
                WHERE j.job_id=%s AND r.deletion_request_id=%s""", (job.job_id, REQUEST_ID)).fetchone()
        require(row == (True, True, SESSION_ID, SOURCE_GENERATION, 1) and child.poll() is None, "LIVE_COMPUTE_FENCE_MISMATCH")
        self.evidence["pending"] = {**record, "computeCancellationRequested": True, "computeChildAlive": True}
        self.mark("live_compute_child_remains_pending_with_durable_retry")

        self.stop(child)
        jobs.release_execution(claim)
        self.checkpoint("GO_ABSENT")
        deadline = time.monotonic() + 12
        outcome = self.worker("step")
        while outcome == {"state": "NOT_DUE", "retryAfterSeconds": 0}:
            require(time.monotonic() < deadline, "GO_RETRY_DID_NOT_BECOME_DUE")
            time.sleep(0.3)
            outcome = self.worker("step")
        require(outcome == {"state": "ABSENT", "retryAfterSeconds": 0}, "ABSENT_RESULT_MISMATCH")
        record = self.record_state()
        require(record["state"] == "CANCELLING_JOBS" and record["version"] == 3 and not record["claimed"]
                and record["attempts"] == 0 and record["tasks"] == record["verified"] == 2 and record["checkpoint"] == 0,
                "ABSENT_PERSISTENCE_MISMATCH")
        with self.compute_connect() as connection:
            row = connection.execute("""SELECT verified_absent_at IS NOT NULL, NOT EXISTS
                (SELECT 1 FROM trading_review_jobs WHERE core_normalization_run_id=%s)
                FROM trading_normalization_deletions WHERE core_normalization_run_id=%s""", (RUN_ID, RUN_ID)).fetchone()
        require(row == (True, True) and jobs.get(foreign.job_id) is not None, "COMPUTE_ABSENCE_MISMATCH")
        self.evidence["absent"] = {**record, "computeJobRemoved": True, "unrelatedComputeJobRetained": True}
        self.mark("confirmed_compute_absence_updates_only_the_two_run_tasks")

        require(self.worker("step") == {"state": "NO_WORK", "retryAfterSeconds": 0}, "VERIFIED_RUN_REPLANNED")
        try:
            jobs.create_idempotently(job, "a" * 64)
        except TradingReviewJobStateConflict:
            self.mark("compute_tombstone_rejects_late_create_and_go_skips_confirmed_run")
        else:
            raise AcceptanceFailure("COMPUTE_LATE_CREATE_NOT_FENCED")

    def cleanup(self):
        result = self.evidence["result"]
        self.evidence["result"] = "CLEANUP"
        super().cleanup()
        if self.compute_schema is not None:
            require(re.fullmatch(r"ctnorm_[0-9a-f]{12}", self.compute_schema), "UNSAFE_COMPUTE_CLEANUP_SCHEMA")
            with self.compute_connect(scoped=False, autocommit=True) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.compute_schema)))
            self.evidence["computeSchemaRemoved"] = True
        self.evidence["result"] = result
        self.checkpoint()


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context-path", type=Path, default=root.parent / "context")
    parser.add_argument("--core-path", type=Path, default=root.parent / "api/refinvest")
    parser.add_argument("--compute-path", type=Path, default=root.parent / "compute-api/refinvest")
    parser.add_argument("--go-path", type=Path, default=root.parent / "trading-review-api/trading-review-api")
    parser.add_argument("--environment-file", type=Path, default=root / ".env.local")
    parser.add_argument("--go", default="go")
    args = parser.parse_args()
    for name in ("context_path", "core_path", "compute_path", "go_path", "environment_file"):
        setattr(args, name, getattr(args, name).resolve())
    args.integration_path = root
    args.web_path = root.parent / "web/web"
    args.output_root = root / ".integration-data/book-normalization-deletion"
    args.go_port = args.core_port = args.psql = None
    sys.path[:0] = [str(args.compute_path / "src"), str(args.compute_path)]
    trial = BookNormalizationAcceptance(args)
    try:
        trial.build()
        trial.checkpoint("CONTRACT_SYNC")
        trial.sync()
        trial.initialize()
        trial.configure_compute()
        trial.scenarios()
        trial.evidence["result"] = "PASS"
    except Exception as error:
        trial.evidence["result"] = "FAIL"
        trial.evidence["failure"] = str(error) if isinstance(error, AcceptanceFailure) else type(error).__name__
    finally:
        try:
            trial.cleanup()
        except Exception:
            trial.evidence["result"] = "FAIL"
            trial.evidence["cleanupFailure"] = True
            trial.checkpoint()
    print(json.dumps({key: trial.evidence.get(key) for key in ("result", "phase", "failure", "scenarios",
                                                                "ownedSchemaRemoved", "computeSchemaRemoved")}))
    print(trial.directory / "evidence.json")
    return int(trial.evidence["result"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
