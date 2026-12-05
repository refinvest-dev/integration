"""Exercise browser abort, reply loss and Go raw upload recovery on owned fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import time

from owner_query_e2e import MEMBER, TRACE_PARENT, free_port, private_write, require
from owner_query_import_artifact_upload_e2e import FIRST_SESSION, SINGLE_SESSION, OPERATION, ImportArtifactUploadAcceptance, multipart
from owner_query_upload_fault_relay import MEDIA_TYPE, UPSTREAM_READ_TIMEOUT, UploadFaultRelay


JOURNAL = "trading_raw_upload_candidates"
ARTIFACTS = "trading_source_artifacts"
OBJECT_KEY = re.compile(r"objects/([0-9a-f]{64})/([0-9a-f-]{36})")
UPLOAD_BYTES = 64


class ImportArtifactUploadFaultAcceptance(ImportArtifactUploadAcceptance):
    upload_relay = None
    worker_role_owned = False

    def configure(self):
        super().configure()
        self.upload_relay = UploadFaultRelay(self.go_origin, self.directory / "root-ca.pem",
                                             self.directory / "observer-cert.pem", self.directory / "observer-key.pem")
        core_file = self.directory / "core-runtime.json"
        snapshot = json.loads(core_file.read_text(encoding="utf-8"))
        snapshot["goOrigin"] = self.upload_relay.origin
        private_write(core_file, snapshot)
        self.evidence["ownerUploadTransport"] = "Core -> bounded loopback TLS fault hop -> Go Main"

    def build(self):
        super().build()
        if self.args.go_worker_binary is None:
            name = "trading-review-worker.exe" if os.name == "nt" else "trading-review-worker"
            self.args.go_worker_binary = self.directory / name
            with (self.directory / "worker-build.log").open("w", encoding="utf-8") as output:
                built = subprocess.run(["go", "build", "-o", str(self.args.go_worker_binary), "./cmd/worker"],
                                       cwd=self.args.go_path, stdout=output, stderr=subprocess.STDOUT, timeout=300)
            require(built.returncode == 0, "UPLOAD_RECOVERY_WORKER_BUILD_FAILED")
        worker = self.args.go_worker_binary.resolve()
        require(worker.is_file() and worker != self.args.go_binary.resolve(), "UPLOAD_RECOVERY_WORKER_BINARY")
        self.worker_command = [str(worker)]
        self.evidence["goWorkerBinarySha256"] = hashlib.sha256(worker.read_bytes()).hexdigest()
        for name in (Path(__file__).name, "owner_query_upload_fault_relay.py"):
            path = Path(__file__).with_name(name)
            self.evidence["harnessSources"][name] = hashlib.sha256(path.read_bytes()).hexdigest()

    def prepare_worker(self):
        self.worker_role = self.schema + "_upload_recovery"
        password = secrets.token_hex(24)
        expires = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.secrets.add(password)
        self.sql(f"CREATE ROLE {self.worker_role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
                 f"NOBYPASSRLS PASSWORD '{password}' VALID UNTIL '{expires}';", scoped=False)
        self.worker_role_owned = True
        self.sql(f"""
GRANT USAGE ON SCHEMA {self.schema} TO {self.worker_role};
GRANT SELECT (storage_id, object_key, expires_at, discard), UPDATE (expires_at, discard), DELETE
    ON {JOURNAL} TO {self.worker_role};
GRANT SELECT (id, object_key) ON {ARTIFACTS} TO {self.worker_role};
""")
        require(self.sql(f"""
SELECT NOT has_any_column_privilege('{self.worker_role}', '{JOURNAL}', 'INSERT')
   AND NOT has_column_privilege('{self.worker_role}', '{JOURNAL}', 'object_key', 'UPDATE')
   AND NOT has_any_column_privilege('{self.worker_role}', '{ARTIFACTS}', 'INSERT')
   AND NOT has_any_column_privilege('{self.worker_role}', '{ARTIFACTS}', 'UPDATE')
   AND NOT has_table_privilege('{self.worker_role}', '{ARTIFACTS}', 'DELETE');
""") == "t", "UPLOAD_WORKER_ROLE_HAS_WRITE_GRANTS")
        host = self.pg_env["PGHOST"]
        address = "[" + host + "]" if ":" in host else host
        url = (f"postgres://{self.worker_role}:{password}@{address}:{self.pg_env['PGPORT']}/refinvest_integration"
               f"?sslmode=disable&search_path={self.schema}")
        self.secrets.add(url)
        port = free_port()
        require(port not in {self.core_port, self.go_port}, "UPLOAD_WORKER_PORT_COLLISION")
        self.worker_origin = f"http://127.0.0.1:{port}"
        self.worker_env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("TRADING_REVIEW_", "PG"))}
        self.worker_env.update(TRADING_REVIEW_DATABASE_URL=url, TRADING_REVIEW_WORKER_ADDR=f"127.0.0.1:{port}",
                               TRADING_REVIEW_WORKER_MODE="raw-upload-recovery", TRADING_REVIEW_DB_MAX_CONNS="2",
                               TRADING_REVIEW_RAW_RECOVERY_ROOT=str(self.raw_root),
                               TRADING_REVIEW_RAW_RECOVERY_STORAGE_ID=self.go_config["importArtifactUploadSettings"]["storageId"],
                               TRADING_REVIEW_RAW_RECOVERY_INTERVAL="500ms", TRADING_REVIEW_RAW_RECOVERY_BATCH_SIZE="1",
                               TRADING_REVIEW_STARTUP_TIMEOUT="15s")

    @contextmanager
    def fence_registration(self):
        label = self.schema + "-upload-registration-fixture"
        env = dict(self.pg_env, PGOPTIONS="-c search_path=" + self.schema, PGAPPNAME=label)
        lock = ("BEGIN; LOCK TABLE trading_idempotency IN ACCESS EXCLUSIVE MODE; "
                "SELECT pg_sleep(35); ROLLBACK;")
        process, _ = self.spawn("registration-fence", [self.psql, "-X", "-w", "-v", "ON_ERROR_STOP=1", "-c", lock], env)
        held = ("FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
                "WHERE l.relation='trading_idempotency'::regclass AND l.mode='AccessExclusiveLock' "
                f"AND l.granted AND a.application_name='{label}'")
        try:
            self.await_sql("SELECT count(*) " + held + ";", "1", "UPLOAD_REGISTRATION_FENCE_NOT_HELD")
            yield
        finally:
            self.sql("SELECT pg_cancel_backend(l.pid) " + held + ";")
            self.stop(process)
            self.await_sql("SELECT count(*) " + held + ";", "0", "UPLOAD_REGISTRATION_FENCE_STILL_HELD")

    def staged_files(self, object_key):
        key = OBJECT_KEY.fullmatch(object_key)
        require(key is not None, "UPLOAD_INVALID_RECOVERY_OBJECT_KEY")
        slot, leaf = key.groups()
        return [self.raw_root / object_key, *(self.raw_root / directory / f"{slot}-{leaf}"
                                             for directory in ("go-upload-staging", "go-upload-discard"))]

    def abort_partial_request(self, body):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token()
        issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
        token = issued.cookies.get("XSRF-TOKEN")
        require(issued.status_code == 204 and bool(token), "UPLOAD_ABORT_CSRF_NOT_ISSUED")
        context = ssl.create_default_context(cafile=str(self.directory / "root-ca.pem"))
        connection = HTTPSConnection("127.0.0.1", self.core_port, timeout=6, context=context)
        try:
            connection.request("POST", f"/trading-import-sessions/{FIRST_SESSION}/artifacts", body=body[:-32], headers={
                "Content-Length": str(len(body)), "Content-Type": MEDIA_TYPE, "Cookie": cookie + "; XSRF-TOKEN=" + token,
                "X-XSRF-TOKEN": token, "Idempotency-Key": "fixture.browser-abort", "traceparent": TRACE_PARENT,
            })
            require(self.upload_relay.wait_event(1, "prefix-forwarded"), "UPLOAD_ABORT_PREFIX_NOT_FORWARDED")
            deadline = time.monotonic() + 4
            while not self.observations() and time.monotonic() < deadline:
                time.sleep(0.05)
            require(len(self.observations()) == 1, "UPLOAD_ABORT_DID_NOT_REACH_GO_AUTHORITY")
        finally:
            connection.close()
        require(self.upload_relay.wait_event(1, "request-aborted") and self.upload_relay.wait_event(1, "transport-ended"),
                "UPLOAD_ABORT_NOT_PROPAGATED")
        require(self.counts() == "0:0:0" and not any(self.raw_root.joinpath("objects").rglob("*")), "PARTIAL_UPLOAD_PERSISTED")
        self.mark("partial_browser_disconnect_ended_upstream_without_registration_or_candidate")

    def recover_lost_reply(self, body):
        self.upload_relay.arm_response_loss()
        self.post(FIRST_SESSION, "fixture.reply-lost", body, status=502, code="UPSTREAM_SERVICE_ERROR")
        observed = self.upload_relay.snapshot()
        require(observed["started"] == 2 and {"request": 2, "event": "response-dropped", "status": 201} in observed["events"],
                "UPLOAD_SUCCESS_RESPONSE_NOT_DROPPED_OR_RETRIED")
        artifact_id = self.sql(f"SELECT resource_id FROM trading_idempotency WHERE owner_member_id={MEMBER} "
                               f"AND operation_id='{OPERATION}' AND request_key='fixture.reply-lost';")
        require(self.counts() == "1:1:0", "UPLOAD_LOST_REPLY_DID_NOT_COMMIT_ONCE")
        result = self.post(FIRST_SESSION, "fixture.reply-lost", body, status=200)
        require(result["id"] == artifact_id and self.counts() == "1:1:0", "UPLOAD_LOST_REPLY_REPLAY_DID_NOT_BIND_ORIGINAL")
        self.check_artifact(result, FIRST_SESSION, UPLOAD_BYTES, authenticate_ciphertext=True)
        self.mark("dropped_go_201_recovered_same_artifact_without_automatic_retry")
        return result

    def interrupt_before_commit(self, body):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.fence_registration():
                pending = pool.submit(self.post, SINGLE_SESSION, "fixture.crashed", body,
                                      status=502, code="UPSTREAM_SERVICE_ERROR")
                self.await_sql("SELECT count(*) FROM pg_locks WHERE relation='trading_idempotency'::regclass "
                               "AND NOT granted;", "1", "UPLOAD_REGISTRATION_NOT_BLOCKED", seconds=10)
                row = self.sql(f"SELECT artifact_id||'|'||object_key FROM {JOURNAL} "
                               f"WHERE import_session_id={SINGLE_SESSION} AND NOT discard AND expires_at>now();")
                orphan_id, sep, key = row.partition("|")
                require(bool(sep) and re.fullmatch(r"[1-9][0-9]{0,18}", orphan_id) is not None, "UPLOAD_DURABLE_ORPHAN_NOT_FOUND")
                orphan = self.staged_files(key)
                with orphan[0].open("rb") as raw:
                    require(orphan[0].stat().st_size == UPLOAD_BYTES + 32 and raw.read(4) == b"RIA1",
                            "UPLOAD_CRASH_CANDIDATE_NOT_PUBLISHED_TO_FILESYSTEM")
                self.stop(self.go_process)
                require(self.go_process.poll() is not None, "UPLOAD_GO_API_NOT_STOPPED")
            pending.result(timeout=UPSTREAM_READ_TIMEOUT + 10)
        require(self.counts() == "1:1:1" and orphan[0].is_file() and self.upload_relay.snapshot()["started"] == 4,
                "UPLOAD_CRASH_DID_NOT_PRESERVE_ONLY_THE_ORPHAN")
        self.mark("forced_api_stop_before_registration_commit_left_a_real_unadopted_candidate")
        return orphan_id, orphan

    def recover_candidate(self, orphan_id, orphan, published):
        self.prepare_worker()
        self.start("raw-upload-recovery", self.worker_command, self.worker_env, self.worker_origin + "/readyz")
        require(self.counts() == "1:1:1" and orphan[0].is_file(), "UPLOAD_RECOVERY_REMOVED_A_LIVE_RESERVATION")
        self.mark("ready_recovery_worker_kept_candidate_before_expiry")
        changed = self.sql(f"""
WITH expired AS (
    UPDATE {JOURNAL} SET expires_at=now()-interval '1 second'
    WHERE artifact_id={orphan_id} AND storage_id='{self.worker_env['TRADING_REVIEW_RAW_RECOVERY_STORAGE_ID']}' AND NOT discard
    RETURNING artifact_id
)
SELECT artifact_id FROM expired;
""")
        require(changed == orphan_id, "UPLOAD_FIXTURE_COULD_NOT_ADVANCE_ORPHAN_EXPIRY")
        self.await_sql(f"SELECT count(*) FROM {JOURNAL} WHERE artifact_id={orphan_id};",
                       "0", "UPLOAD_RECOVERY_DID_NOT_CLEAR_JOURNAL", seconds=12)
        require(not any(path.exists() for path in orphan) and self.counts() == "1:1:0", "UPLOAD_RECOVERY_FILES_OR_REFERENCES_CHANGED")
        self.check_artifact(published, FIRST_SESSION, UPLOAD_BYTES, authenticate_ciphertext=True)
        self.mark("worker_removed_due_file_and_candidate_and_preserved_committed_artifact")

    def scenarios(self):
        self.inspect_beans()
        body = b"".join(multipart(UPLOAD_BYTES))
        self.abort_partial_request(body)
        published = self.recover_lost_reply(body)
        orphan_id, orphan = self.interrupt_before_commit(body)
        self.recover_candidate(orphan_id, orphan, published)

        self.go_process = self.start("go-restarted", [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")
        created = self.post(SINGLE_SESSION, "fixture.crashed", body)
        require(created["id"] != orphan_id and self.counts() == "2:2:0", "UPLOAD_RETRY_ADOPTED_REMOVED_CANDIDATE")
        self.check_artifact(created, SINGLE_SESSION, UPLOAD_BYTES, authenticate_ciphertext=True)
        require(self.post(SINGLE_SESSION, "fixture.crashed", body, status=200) == created and self.counts() == "2:2:0" and
                self.upload_relay.snapshot()["started"] == 6, "UPLOAD_RESTART_REPLAY_DUPLICATED_REQUEST_OR_WRITES")
        self.mark("same_key_created_after_api_restart_and_replayed_with_worker_running")

    def cleanup(self):
        try:
            if self.upload_relay is not None:
                self.upload_relay.close()
                self.evidence["uploadFaultRelay"] = self.upload_relay.snapshot()
        finally:
            try:
                super().cleanup()
            finally:
                if self.worker_role_owned and self.evidence.get("ownedSchemaRemoved") and self.evidence["ownedProcessesStopped"]:
                    self.sql(f"DROP ROLE {self.worker_role};", scoped=False)
                    self.evidence["ownedWorkerRoleRemoved"] = True
                    private_write(self.directory / "evidence.json", self.evidence)
