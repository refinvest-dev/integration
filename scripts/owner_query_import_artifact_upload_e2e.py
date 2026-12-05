"""Exercise ADR-095 through the ordinary Core and Go mains on an isolated schema."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
from threading import Barrier, Event, Thread
import time
from uuid import uuid4

from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_main_e2e import MainServiceAcceptance


NODE = 37
FIRST_SESSION = 41
SINGLE_SESSION = 42
CONCURRENT_SESSIONS = (43, 44)
FILE_LIMIT = 50 * 1024 * 1024
CONCURRENCY = 2
CHUNK = b"2026-01-01,0001\n" * 4096
KEY_VERSION = "fixture-upload"
OPERATION = "uploadTradingImportArtifact"


def csv_chunks(size):
    while size:
        chunk = CHUNK[:size]
        yield chunk
        size -= len(chunk)


@lru_cache(maxsize=8)
def fixture_digest(size):
    digest = hashlib.sha256()
    for chunk in csv_chunks(size):
        digest.update(chunk)
    return digest.hexdigest()


def multipart(size, *, file_first=False, digest=None, declared_size=None, pause=None):
    boundary = b"--integration-upload-095\r\n"
    metadata = json.dumps({
        "filename": "synthetic.csv", "role": "TRADE_HISTORY", "contentType": "text/csv",
        "byteSize": size if declared_size is None else declared_size,
        "sha256": fixture_digest(size) if digest is None else digest, "dialectCandidate": "AUTO",
    }, separators=(",", ":")).encode()
    metadata_part = boundary + b'Content-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n'
    file_part = boundary + b'Content-Disposition: form-data; name="file"\r\nContent-Type: text/csv\r\n\r\n'
    if not file_first:
        yield metadata_part + metadata + b"\r\n"
    yield file_part
    yield from csv_chunks(size)
    if pause is not None:
        pause()
    yield b"\r\n"
    if file_first:
        yield metadata_part + metadata + b"\r\n"
    yield b"--integration-upload-095--\r\n"


@contextmanager
def sample_rss(core_pid, go_pid):
    import psutil

    processes = {"core": psutil.Process(core_pid), "go": psutil.Process(go_pid)}
    baseline = {name: process.memory_info().rss for name, process in processes.items()}
    peak = dict(baseline)
    stop = Event()
    errors = []
    samples = 1
    started = time.monotonic()
    evidence = {}

    def sample():
        nonlocal samples
        try:
            while not stop.wait(0.02):
                for name, process in processes.items():
                    peak[name] = max(peak[name], process.memory_info().rss)
                samples += 1
        except (OSError, psutil.Error) as error:
            errors.append(error)

    thread = Thread(target=sample, name="upload-rss-sampler")
    thread.start()
    try:
        yield evidence
    finally:
        stop.set()
        thread.join()
    require(not errors and samples > 1, "UPLOAD_RSS_SAMPLER_FAILED")
    evidence.update(samples=samples, durationMs=round((time.monotonic() - started) * 1000),
                    processes={name: {"baselineRssBytes": baseline[name], "sampledPeakRssBytes": peak[name]}
                               for name in processes})


class ImportArtifactUploadAcceptance(MainServiceAcceptance):
    contract_sync_timeout_seconds = 1500
    source_repositories = (*MainServiceAcceptance.source_repositories, "compute", "web")

    def initialize(self):
        super().initialize()
        fence = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-import-artifact-upload-candidate.sql"
        journal = self.args.go_path / "migrations/tradingrecord/0001_raw_upload_candidates.sql"
        snowflake = Path(__file__).with_name("fixtures") / "trading-review-snowflake.sql"
        self.sql(f"""
BEGIN;
{fence.read_text(encoding="utf-8-sig")}
{journal.read_text(encoding="utf-8-sig")}
{snowflake.read_text(encoding="utf-8")}
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0);
UPDATE auth_authority_callers SET import_artifact_upload_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
INSERT INTO trading_books(id,account_id,owner_member_id,venue,display_name,product_family,position_mode,settlement_asset,
                          review_timezone,status,created_at,updated_at)
SELECT n,{ACCOUNT},{MEMBER},'BINANCE','synthetic upload ' || n,'LINEAR_PERPETUAL','ONE_WAY','USDT','UTC','ACTIVE',now(),now()
FROM generate_series(402,404) n;
INSERT INTO trading_import_sessions(id,trading_book_id,owner_member_id,source_timezone,review_timezone,declared_position_mode,
                                    data_policy_version,retention_policy,masking_policy_version,evidence_retention,
                                    deletion_policy_version,version_set_json,status,created_at,updated_at)
SELECT id,book,{MEMBER},'UTC','UTC','ONE_WAY','fixture','fixture','fixture','BOOK_LIFECYCLE','fixture','{{}}','RECEIVED',now(),now()
FROM (VALUES ({FIRST_SESSION},{BOOK}),({SINGLE_SESSION},402),({CONCURRENT_SESSIONS[0]},403),({CONCURRENT_SESSIONS[1]},404)) sessions(id,book);
COMMIT;
""")

    def configure(self):
        super().configure()
        self.raw_root = self.directory / "upload-raw"
        self.raw_root.mkdir(mode=0o700)
        for name in ("objects", "go-upload-staging", "go-upload-discard", "go-upload-locks"):
            (self.raw_root / name).mkdir(mode=0o700)
        storage_id = str(uuid4())
        private_write(self.raw_root / "go-upload-storage-id", storage_id)
        self.wrapping_key = secrets.token_bytes(32)
        key_file = self.directory / "upload-wrapping-key"
        key_file.touch(mode=0o600, exist_ok=False)
        key_file.write_bytes(self.wrapping_key)

        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.import-artifact-upload-proxy.enabled": True})
        self.update_core_environment()
        core_file = self.directory / "core-runtime.json"
        snapshot = json.loads(core_file.read_text(encoding="utf-8"))
        snapshot.update(requestTimeout="PT55S", maxInFlight=CONCURRENCY)
        private_write(core_file, snapshot)
        self.go_env.update(TRADING_REVIEW_WRITE_TIMEOUT="45s")
        self.go_config.update(metadataEnabled=False, importArtifactUploadEnabled=True,
                              maxInFlight=CONCURRENCY, requestTimeout="40s", snowflakeNode=NODE, snowflakeTimeout="2s",
                              importArtifactUploadSettings={"root": str(self.raw_root), "storageId": storage_id,
                                                            "keyFile": str(key_file), "keyVersion": KEY_VERSION, "candidateTTL": "2m"})
        self.go_config["callers"][0].update(readAllowed=False, uploadArtifactAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.evidence.update(authorityHop="Core Main -> Go Main -> local TLS observer -> Core Main",
                             ownerUploadTransport="direct Core -> Go TLS", maxInFlightPerService=CONCURRENCY)

    def build(self):
        super().build()
        path = Path(__file__)
        self.evidence["harnessSources"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()

    def post(self, session_id, key, body, *, status=201, code=None, member=MEMBER, csrf=True):
        import requests

        headers = {"Content-Type": "multipart/form-data; boundary=integration-upload-095",
                   "Idempotency-Key": key, "traceparent": TRACE_PARENT, "baggage": "private=fixture",
                   "Authorization": "Bearer browser-forged", "X-RefInvest-User-Delegation": "browser-forged",
                   "X-Owner-ID": "9007199254740994"}
        cookies = ["REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)] if member else []
        with requests.Session() as client:
            client.trust_env = False
            client.verify = self.session.verify
            if csrf:
                issued = client.get(self.core_origin + "/auth/csrf", headers={"Cookie": "; ".join(cookies)}, timeout=(3, 6))
                token = issued.cookies.get("XSRF-TOKEN")
                require(issued.status_code == 204 and bool(token), "UPLOAD_CSRF_NOT_ISSUED")
                headers["X-XSRF-TOKEN"] = token
                cookies.append("XSRF-TOKEN=" + token)
            headers["Cookie"] = "; ".join(cookies)
            response = client.post(f"{self.core_origin}/trading-import-sessions/{session_id}/artifacts", data=body,
                                   headers=headers, allow_redirects=False, timeout=(4, 60))
        require(response.status_code == status, "UPLOAD_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "UPLOAD_PUBLIC_CACHE_POLICY")
        result = response.json()
        if code:
            require(set(result) == {"code", "message", "traceId", "retryable"} and result["code"] == code and
                    result["traceId"] == TRACE_ID and result["retryable"] == (status in (502, 503, 504)), "UPLOAD_ERROR_ENVELOPE")
        return result

    def counts(self):
        return self.sql(f"""
SELECT (SELECT count(*) FROM trading_source_artifacts)||':'||
       (SELECT count(*) FROM trading_idempotency WHERE operation_id='{OPERATION}')||':'||
       (SELECT count(*) FROM trading_raw_upload_candidates);
""")

    def check_artifact(self, result, session_id, size, *, authenticate_ciphertext=False):
        artifact_id = result.get("id", "")
        require(isinstance(artifact_id, str) and re.fullmatch(r"[1-9][0-9]{0,18}", artifact_id) is not None and
                0 < int(artifact_id) < (1 << 63) and (int(artifact_id) >> 12) & 1023 == NODE, "UPLOAD_NOT_GO_SNOWFLAKE")
        digest = fixture_digest(size)
        require(result.get("importSessionId") == str(session_id) and result.get("byteSize") == size and
                result.get("sha256") == digest and result.get("filename") is None and result.get("rawReparseAvailable") is True and
                result.get("uploadStatus") == "UPLOADED" and result.get("retentionStatus") == "ACTIVE" and len(result) == 17,
                "UPLOAD_ARTIFACT_PROJECTION")
        row = self.sql(f"""
SELECT a.object_key||'|'||encode(a.wrapped_dek,'hex') FROM trading_source_artifacts a
JOIN trading_import_sessions s ON s.id=a.import_session_id
JOIN trading_idempotency i ON i.resource_id=a.id AND i.owner_member_id=s.owner_member_id AND i.operation_id='{OPERATION}'
WHERE a.id={artifact_id} AND s.id={session_id} AND s.owner_member_id={MEMBER} AND s.version=1
  AND s.status='RECEIVED' AND a.byte_size={size} AND a.content_sha256='{digest}' AND a.key_version='{KEY_VERSION}';
""")
        key, sep, wrap = row.partition("|")
        require(bool(sep) and re.fullmatch(r"objects/[a-f0-9]{64}/[a-f0-9-]{36}", key) is not None and len(wrap) == 120,
                "UPLOAD_DESCRIPTOR_INCONSISTENT")
        target = self.raw_root / key
        require(target.stat().st_size == size + 32, "UPLOAD_CIPHERTEXT_SIZE")
        with target.open("rb") as stream:
            require(stream.read(4) == b"RIA1", "UPLOAD_CIPHERTEXT_FORMAT")
            if authenticate_ciphertext:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM

                envelope = bytes.fromhex(wrap)
                aad = artifact_id.encode("ascii")
                dek = AESGCM(self.wrapping_key).decrypt(envelope[:12], envelope[12:], aad)
                encrypted = stream.read(size + 29)
                plaintext = AESGCM(dek).decrypt(encrypted[:12], encrypted[12:], aad)
                require(hashlib.sha256(plaintext).hexdigest() == digest, "UPLOAD_CIPHERTEXT_AUTHENTICATION")

    def scenarios(self):
        self.inspect_beans()
        size = 64
        body = b"".join(multipart(size))
        self.post(FIRST_SESSION, "fixture.jwt", body, member=None, status=401, code="AUTHENTICATION_REQUIRED")
        self.post(FIRST_SESSION, "fixture.csrf", body, csrf=False, status=403, code="CSRF_VALIDATION_FAILED")
        require(not self.observations() and self.counts() == "0:0:0", "REJECTED_BROWSER_REACHED_UPLOAD")
        self.mark("browser_jwt_and_csrf_before_upload")

        self.post(FIRST_SESSION, "fixture.foreign", body, member="9007199254740994", status=404, code="RESOURCE_NOT_FOUND")
        self.post(FIRST_SESSION, "fixture.checksum", b"".join(multipart(size, digest="0" * 64)), status=422, code="CHECKSUM_MISMATCH")
        require(self.counts() == "0:0:0", "REJECTED_UPLOAD_PERSISTED")
        self.mark("foreign_session_and_bad_checksum_do_not_register")

        result = self.post(FIRST_SESSION, "fixture.original", b"".join(multipart(size, file_first=True)))
        self.check_artifact(result, FIRST_SESSION, size, authenticate_ciphertext=True)
        replay = self.post(FIRST_SESSION, "fixture.original", body, status=200)
        require(replay == result and self.counts() == "1:1:0", "UPLOAD_REPLAY_DUPLICATED_WRITES")
        self.mark("registered_ria1_artifact_and_same_key_replay_across_part_orders")

        self.sql("UPDATE auth_authority_callers SET import_artifact_upload_allowed=FALSE,revision=revision+1 WHERE caller_id='core-api';")
        self.post(FIRST_SESSION, "fixture.original", body, status=403, code="MEMBER_ACCESS_DENIED")
        self.sql("UPDATE auth_authority_callers SET import_artifact_upload_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        require(self.counts() == "1:1:0", "DENIED_UPLOAD_CHANGED_STATE")
        self.mark("current_dedicated_authority_precedes_replay")

        self.measure_uploads()
        records = self.observations()
        require(len(records) == 9 and all(
            row["parent"].startswith("00-" + TRACE_ID + "-") and row["parent"] != TRACE_PARENT and
            not row["baggagePresent"] for row in records), "UPLOAD_AUTHORITY_TRACE_OR_COUNT")
        self.mark("authority_check_count_and_trace_propagation")

    def measure_uploads(self):
        fixture_digest(FILE_LIMIT)
        with sample_rss(self.core_process.pid, self.go_process.pid) as single:
            result = self.post(SINGLE_SESSION, "fixture.max-single", multipart(FILE_LIMIT))
        self.check_artifact(result, SINGLE_SESSION, FILE_LIMIT)
        self.mark("max_file_chunked_upload")

        arrived = Barrier(CONCURRENCY + 1, timeout=25)
        release = Event()

        def pause():
            arrived.wait()
            require(release.wait(10), "UPLOAD_FINAL_BOUNDARY_PAUSE_TIMEOUT")

        def upload(session_id):
            return self.post(session_id, f"fixture.max-concurrent-{session_id}",
                             multipart(FILE_LIMIT, file_first=True, pause=pause))

        with sample_rss(self.core_process.pid, self.go_process.pid) as parallel, ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            results = [pool.submit(upload, session_id) for session_id in CONCURRENT_SESSIONS]
            try:
                arrived.wait()
                # Both clients withhold the final part after sending their 50 MiB files.
                time.sleep(0.5)
                self.post(FIRST_SESSION, "fixture.busy", b"".join(multipart(64)), status=503, code="TRADING_REVIEW_UNAVAILABLE")
            finally:
                release.set()
            responses = [result.result(timeout=60) for result in results]
        for response, session_id in zip(responses, CONCURRENT_SESSIONS):
            self.check_artifact(response, session_id, FILE_LIMIT)
        require(self.counts() == "4:4:0", "CONCURRENT_UPLOAD_PERSISTENCE_COUNT")
        self.evidence["uploadMemory"] = {"metric": "sampled process RSS", "sampleIntervalMs": 20,
                                         "fileBytes": FILE_LIMIT, "single": single, "parallel": parallel}
        self.mark("two_max_files_overlap_and_commit_with_sampled_rss")

        self.post(SINGLE_SESSION, "fixture.above-limit", multipart(FILE_LIMIT + 1, declared_size=FILE_LIMIT, digest="a" * 64),
                  status=413, code="FILE_TOO_LARGE")
        require(self.counts() == "4:4:0", "ABOVE_LIMIT_UPLOAD_PERSISTED")
        self.mark("actual_file_over_limit_is_rejected")

    def cleanup(self):
        super().cleanup()
        root = getattr(self, "raw_root", None)
        if root is not None and root.is_dir():
            require(root.resolve() == self.directory.resolve() / "upload-raw" and self.evidence.get("ownedSchemaRemoved"),
                    "UPLOAD_STORAGE_CLEANUP_SCOPE")
            shutil.rmtree(root)
            self.evidence["ownedRawStorageRemoved"] = True
            private_write(self.directory / "evidence.json", self.evidence)
