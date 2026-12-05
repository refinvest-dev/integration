"""Verify both outcomes of an unavailable PostgreSQL COMMIT response."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

from owner_query_e2e import MEMBER, require
from owner_query_import_artifact_faults_e2e import ARTIFACTS, JOURNAL, UPLOAD_BYTES, ImportArtifactUploadFaultAcceptance
from owner_query_import_artifact_upload_e2e import FIRST_SESSION, OPERATION, SINGLE_SESSION, ImportArtifactUploadAcceptance, multipart
from owner_query_upload_commit_relay import MARKER, UploadCommitRelay


UNKNOWN_CODE = "UPLOAD_IMPORT_ARTIFACT_OUTCOME_UNKNOWN"
UNKNOWN_MESSAGE = "Artifact 업로드 결과를 확인할 수 없습니다. 같은 키와 입력으로 다시 시도해 주세요."
COMMITTED_KEY = "fixture.commit-reply-lost"
ROLLED_BACK_KEY = "fixture.commit-not-forwarded"


class ImportArtifactCommitAcceptance(ImportArtifactUploadFaultAcceptance):
    db_relay = None

    def initialize(self):
        super().initialize()
        self.sql(f"""
CREATE FUNCTION notify_integration_artifact_registration() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE NOTICE '{MARKER}';
    RETURN NEW;
END;
$$;
CREATE TRIGGER integration_artifact_registration
AFTER INSERT ON {ARTIFACTS} FOR EACH ROW EXECUTE FUNCTION notify_integration_artifact_registration();
""")

    def configure(self):
        ImportArtifactUploadAcceptance.configure(self)
        direct = urlsplit(self.go_env["TRADING_REVIEW_DATABASE_URL"])
        require(direct.path == "/refinvest_integration" and direct.port is not None, "UPLOAD_COMMIT_UNSAFE_DATABASE")
        host = "127.0.0.1" if direct.hostname == "localhost" else direct.hostname
        self.db_relay = UploadCommitRelay(host, direct.port, self.schema)
        connection = urlunsplit(direct._replace(netloc=direct.netloc.rsplit("@", 1)[0] + f"@127.0.0.1:{self.db_relay.port}",
                                               query=direct.query + "&client_min_messages=notice"))
        self.secrets.add(connection)
        self.go_env["TRADING_REVIEW_DATABASE_URL"] = connection
        self.evidence["databaseHop"] = "Go API through loopback PostgreSQL commit fault relay; observer and Worker direct"

    def build(self):
        super().build()
        for name in (Path(__file__).name, "owner_query_upload_commit_relay.py"):
            path = Path(__file__).with_name(name)
            self.evidence["harnessSources"][name] = hashlib.sha256(path.read_bytes()).hexdigest()

    def resource_for(self, key):
        return self.sql(f"SELECT resource_id FROM trading_idempotency WHERE owner_member_id={MEMBER} "
                        f"AND operation_id='{OPERATION}' AND request_key='{key}';")

    def pending_candidate(self, session_id):
        row = self.sql(f"SELECT artifact_id||'|'||object_key FROM {JOURNAL} "
                       f"WHERE import_session_id={session_id} AND NOT discard AND expires_at>now();")
        artifact_id, sep, object_key = row.partition("|")
        require(bool(sep) and re.fullmatch(r"[1-9][0-9]{0,18}", artifact_id) is not None, "UPLOAD_COMMIT_NO_PENDING_CANDIDATE")
        paths = self.staged_files(object_key)
        with paths[0].open("rb") as raw:
            require(paths[0].stat().st_size == UPLOAD_BYTES + 32 and raw.read(4) == b"RIA1",
                    "UPLOAD_COMMIT_NO_PENDING_CIPHERTEXT")
        return artifact_id, paths

    def post_uncertain(self, session_id, key, body, mode, before, expected):
        fault = self.db_relay.arm(mode)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.post, session_id, key, body, status=503, code=UNKNOWN_CODE)
            try:
                require(fault.reached.wait(10), "UPLOAD_REGISTRATION_COMMIT_NOT_INTERCEPTED")
                require(type(fault.backend_pid) is int and fault.backend_pid > 0, "UPLOAD_COMMIT_BACKEND_PID_MISSING")
                require(self.resource_for(key) == "" and self.counts() == before and not pending.done(),
                        "UPLOAD_UNCOMMITTED_REGISTRATION_ALREADY_VISIBLE")
                candidate, paths = self.pending_candidate(session_id)
            finally:
                fault.release.set()
            require(fault.finished.wait(8) and fault.outcome == expected, "UPLOAD_COMMIT_FAULT_NOT_APPLIED")
            require(pending.result(timeout=18).get("message") == UNKNOWN_MESSAGE, "UPLOAD_COMMIT_UNKNOWN_MESSAGE_CHANGED")

        self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE pid={fault.backend_pid};", "0",
                       "UPLOAD_COMMIT_BACKEND_STILL_CONNECTED", seconds=8)
        self.evidence.setdefault("commitFaults", []).append({
            "outcome": fault.outcome, "observedOriginalKeyBeforeCommit": False, "publicStatus": 503, "publicCode": UNKNOWN_CODE,
        })
        return candidate, paths

    def scenarios(self):
        self.inspect_beans()
        body = b"".join(multipart(UPLOAD_BYTES))
        committed_id, committed_files = self.post_uncertain(
            FIRST_SESSION, COMMITTED_KEY, body, "commit", "0:0:1", "committed_reply_suppressed",
        )
        require(self.counts() == "1:1:0" and self.resource_for(COMMITTED_KEY) == committed_id,
                "UPLOAD_SUPPRESSED_REPLY_COMMIT_NOT_PERSISTED")
        self.mark("one_invisibility_probe_before_commit_did_not_prevent_later_commit_and_public_unknown")
        committed = self.post(FIRST_SESSION, COMMITTED_KEY, body, status=200)
        require(committed["id"] == committed_id and self.counts() == "1:1:0", "UPLOAD_UNKNOWN_REPLAY_LOST_COMMITTED_ID")
        self.check_artifact(committed, FIRST_SESSION, UPLOAD_BYTES, authenticate_ciphertext=True)
        self.mark("committed_but_unknown_same_key_returned_existing_verified_artifact")

        orphan_id, orphan = self.post_uncertain(
            SINGLE_SESSION, ROLLED_BACK_KEY, body, "rollback", "1:1:1", "commit_not_forwarded",
        )
        require(self.resource_for(ROLLED_BACK_KEY) == "" and self.counts() == "1:1:1" and orphan[0].is_file(),
                "UPLOAD_UNKNOWN_ROLLBACK_DELETED_UNRESOLVED_CANDIDATE_OR_WROTE_RESULT")
        self.mark("disconnected_unforwarded_commit_rolled_back_and_retained_candidate_for_worker")
        self.recover_candidate(orphan_id, orphan, committed)
        require(committed_files[0].is_file(), "UPLOAD_WORKER_REMOVED_COMMITTED_CIPHERTEXT")

        created = self.post(SINGLE_SESSION, ROLLED_BACK_KEY, body)
        require(created["id"] != orphan_id and self.resource_for(ROLLED_BACK_KEY) == created["id"] and self.counts() == "2:2:0",
                "UPLOAD_UNKNOWN_ROLLBACK_RETRY_DID_NOT_CREATE_ONE_FRESH_ARTIFACT")
        self.check_artifact(created, SINGLE_SESSION, UPLOAD_BYTES, authenticate_ciphertext=True)
        require(self.post(SINGLE_SESSION, ROLLED_BACK_KEY, body, status=200) == created and
                self.counts() == "2:2:0" and len(self.observations()) == 5, "UPLOAD_UNKNOWN_RETRY_DUPLICATED_WRITES_OR_AUTHORITY_CALLS")
        self.mark("rolled_back_same_key_created_once_and_then_replayed")

    def cleanup(self):
        try:
            if self.db_relay is not None:
                self.db_relay.close()
                self.evidence["databaseFaultRelayStopped"] = True
        finally:
            super().cleanup()
