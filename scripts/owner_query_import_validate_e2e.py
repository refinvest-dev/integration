"""ADR-099 Import validate through ordinary Core and Go, then Core's scheduler and real Compute on Go-admitted Runs.

The Core scheduler observation runs on a disposable schema. It is neither operational activation nor an
ADR-097 single-writer approval.
"""
from __future__ import annotations

import base64
from contextlib import suppress
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4

from book_normalization_deletion_e2e import BookNormalizationAcceptance
from owner_query_e2e import (
    ACCOUNT, BOOK, MEMBER, TRACE_ID, TRACE_PARENT, AcceptanceFailure, free_port, private_write, require,
)
from owner_query_main_e2e import MainServiceAcceptance
from trading_normalization_runtime_config import build as compute_version_set

NODE = 37
OTHER_MEMBER = "9007199254740994"
KEY_VERSION = "fixture-upload"
CORE_OWN_ALIAS = "fixture-core-raw"
FIXTURE_NAME = "common-window-exact-reconciliation"
INSTRUMENT_ID = "BINANCE:USDS_FUTURES:RV3F38_SYNTH_A"
SYMBOL = "RV3F38_SYNTH_A"
TERMS_VERSION = "INTEGRATION_SYNTHETIC_TERMS_V1"
TERMS = [{"instrumentId": INSTRUMENT_ID, "venueSymbol": SYMBOL, "settlementAsset": "USDT", "quantityStep": "0.001",
          "priceTick": "0.01", "contractMultiplier": "1", "settlementPrecision": 8,
          "instrumentTermsVersion": TERMS_VERSION}]
ROLES = {"TRADE_HISTORY": "trade-history.csv", "POSITION_HISTORY": "position-history.csv"}
SESSION_BODY = {"sourceTimezone": "Asia/Seoul", "reviewTimezone": "UTC", "declaredPositionMode": "ONE_WAY"}
VALIDATE_OPERATION = "validateTradingImportSession"
# Each observation owns a Book so that a publication never overlaps another Session's records.
BOOKS = {"kotlin": BOOK, "pending": "402", "live": "403", "separate": "404"}
# Core's own defaults, carried into Go's admission settings under the same meaning.
RETRY_POLICY = {"retryPolicyVersion": "TRADING_NORMALIZATION_RETRY_V1", "maxAttempts": 5, "maxElapsedSeconds": 1800,
                "initialDelaySeconds": 2, "maxDelaySeconds": 60, "jitter": "FULL_JITTER",
                "maxAcceptedPayloadBytes": 52428800}
# The result pairs Go can record on a new Run. A mode that does not set result_version stays on V1.
RESULT_VERSION_PINS = {
    "V1": {"resultSchemaVersion": "TRADING_NORMALIZATION_RESULT_V1",
           "resultHashSpecificationVersion": "TRADING_NORMALIZATION_RESULT_HASH_V1"},
    "V2": {"resultSchemaVersion": "TRADING_NORMALIZATION_RESULT_V2",
           "resultHashSpecificationVersion": "TRADING_NORMALIZATION_RESULT_HASH_V2"}}
TERMINAL_SESSION = ("ACCEPTED", "REJECTED", "PROCESSING_FAILED")


def pin_catalog(version_set_json, terms):
    """A synthetic approved release for the executable Compute pin. It is not a trusted release."""
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = lambda raw: hashlib.sha256(raw).hexdigest()
    profile = "integration-profile-v1"
    policy = {"dataPolicyVersion": "TRADING_DATA_POLICY_V1", "retentionPolicy": "TRADING_RETENTION_V1",
              "maskingPolicyVersion": "SOURCE_EVIDENCE_MASK_V1", "evidenceRetention": "BOOK_LIFECYCLE",
              "deletionPolicyVersion": "TRADING_DELETION_V1"}
    builds = {name: digest(("integration-build:" + name).encode())
              for name in ("producerArtifactSha256", "readerArtifactSha256", "computeArtifactSha256")}
    report = digest(b"integration-support-report-not-executed")
    snapshot = encode({"schemaVersion": 1, "snapshotID": "integration-terms-v1",
                       "scope": {"venue": "BINANCE", "productFamily": "LINEAR_PERPETUAL", "positionMode": "ONE_WAY"},
                       "instruments": terms})
    snapshot_ref = {"snapshotID": "integration-terms-v1", "sha256": digest(snapshot)}
    evidence = encode({"schemaVersion": 1, "evidenceID": "integration-evidence-v1", "profileID": profile,
                       "pinHashSpecificationVersion": "TRADING_IMPORT_NORMALIZATION_PIN_HASH_V1", "policy": policy,
                       "versionSetJSON": version_set_json, "termsSnapshot": snapshot_ref, "buildBindings": builds,
                       "supportReportSha256": report})
    manifest = encode({"schemaVersion": 1, "manifestID": "integration-manifest-v1", "defaultProfileID": profile,
                       "policyBindings": {policy["dataPolicyVersion"]: profile},
                       "profiles": [{"profileID": profile, "policy": policy, "versionSetJSON": version_set_json,
                                     "approvalEvidenceSha256": digest(evidence)}]})
    release = encode({"schemaVersion": 1, "releaseID": "integration-release-v1", "manifestSha256": digest(manifest),
                      "profiles": [{"profileID": profile, "approvalEvidenceSha256": digest(evidence),
                                    "termsSnapshot": snapshot_ref}]})
    approval = {"schemaVersion": 1, "approvalID": "integration-approval-v1", "expectedReleaseSha256": digest(release),
                "buildBindings": builds,
                "approvedBindings": [{"profileID": profile, "policy": policy, "versionSetJSON": version_set_json,
                                      "termsSnapshot": snapshot_ref, "supportReportSha256": report}]}
    return {"artifacts": {digest(raw): raw for raw in (release, manifest, evidence, snapshot)},
            "releaseSha256": digest(release), "approval": approval, "builds": builds}


def classify(state):
    """What Core's scheduler made of an admitted Run, from the durable rows alone."""
    if state.get("session") == "ACCEPTED" and state.get("ack") == "ACKNOWLEDGED":
        return "PROCESSED"
    if state.get("session") in ("REJECTED", "PROCESSING_FAILED"):
        return "FAILED"
    return "STALLED"


class ImportValidateAcceptance(MainServiceAcceptance):
    contract_sync_timeout_seconds = 1500
    source_repositories = (*MainServiceAcceptance.source_repositories, "compute", "web")
    compute_schema = None
    result_version = "V1"
    database_url = BookNormalizationAcceptance.database_url
    compute_connect = BookNormalizationAcceptance.compute_connect
    initialize_compute = BookNormalizationAcceptance.initialize_compute

    # -- fixture --------------------------------------------------------------------------------------------

    def initialize(self):
        super().initialize()
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        fixtures = Path(__file__).with_name("fixtures")
        files = [auth / f"member-authority-{name}-candidate.sql"
                 for name in ("import-create", "import-artifact-upload", "import-validate")]
        files += [self.args.go_path / "migrations/tradingrecord/0001_raw_upload_candidates.sql",
                  fixtures / "trading-review-snowflake.sql", fixtures / "import-create-native.sql"]
        books = ",".join(f"({book},{ACCOUNT},{MEMBER},'BINANCE','synthetic {name}','LINEAR_PERPETUAL','ONE_WAY',"
                         "'USDT','UTC','ACTIVE',now(),now())" for name, book in BOOKS.items() if book != BOOK)
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0);
UPDATE auth_authority_callers SET import_create_allowed=TRUE,import_artifact_upload_allowed=TRUE,
    import_validate_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
INSERT INTO trading_books(id,account_id,owner_member_id,venue,display_name,product_family,position_mode,
    settlement_asset,review_timezone,status,created_at,updated_at) VALUES {books};
COMMIT;""")
        self.initialize_compute()

    def keystore(self, key_file, alias, name):
        password = secrets.token_hex(24)
        self.secrets.add(password)
        store = self.directory / name
        source = Path(__file__).with_name("fixtures") / "RawFixtureKeystore.java"
        java = str(self.args.java or shutil.which("java") or "java")
        with (self.directory / (name + ".log")).open("w", encoding="utf-8") as output:
            result = subprocess.run([java, str(source), str(key_file), alias, str(store)],
                                    env=dict(os.environ, REFINVEST_FIXTURE_WRAP_PASSWORD=password),
                                    stdout=output, stderr=subprocess.STDOUT, timeout=60)
        require(result.returncode == 0, "RAW_FIXTURE_KEYSTORE_FAILED")
        return {"refinvest.trading-review.raw.keystore-path": str(store),
                "refinvest.trading-review.raw.keystore-password": password,
                "refinvest.trading-review.raw.key-alias": alias}

    def raw_key(self, name):
        path = self.directory / name
        path.touch(mode=0o600, exist_ok=False)
        key = secrets.token_bytes(32)
        path.write_bytes(key)
        self.secrets.add(base64.b64encode(key).decode("ascii"))
        return path

    def configure(self):
        super().configure()
        # Go and Core keep separate raw roots and keys unless a phase says otherwise.
        self.go_raw = self.directory / "go-raw"
        self.core_raw = self.directory / "core-raw"
        self.go_raw.mkdir(mode=0o700)
        self.core_raw.mkdir(mode=0o700)
        for name in ("objects", "go-upload-staging", "go-upload-discard", "go-upload-locks"):
            (self.go_raw / name).mkdir(mode=0o700)
        storage_id = str(uuid4())
        private_write(self.go_raw / "go-upload-storage-id", storage_id)
        go_key = self.raw_key("go-wrapping-key")
        core_key = self.raw_key("core-wrapping-key")
        own = {"refinvest.trading-review.raw.root": str(self.core_raw),
               **self.keystore(core_key, CORE_OWN_ALIAS, "core-own.p12")}
        shared = {"refinvest.trading-review.raw.root": str(self.go_raw),
                  **self.keystore(go_key, KEY_VERSION, "core-shared.p12")}
        self.raw_settings = {"separate": own, "shared": shared}

        version_set = compute_version_set(self.args.compute_path, INSTRUMENT_ID, TERMS_VERSION)
        version_json = json.dumps(version_set, separators=(",", ":"))
        catalog = pin_catalog(version_json, TERMS)
        pins = self.directory / "import-pins"
        pins.mkdir(mode=0o700)
        for name, raw in catalog["artifacts"].items():
            (pins / (name + ".json")).write_bytes(raw)
        approval = self.directory / "pin-approval.json"
        private_write(approval, catalog["approval"])
        self.go_env.update(TRADING_REVIEW_IMPORT_PIN_DIRECTORY=str(pins),
                           TRADING_REVIEW_IMPORT_PIN_APPROVAL_FILE=str(approval),
                           TRADING_REVIEW_IMPORT_PIN_EXPECTED_RELEASE_SHA256=catalog["releaseSha256"],
                           TRADING_REVIEW_IMPORT_PIN_PREPARE_TIMEOUT="5s", TRADING_REVIEW_WRITE_TIMEOUT="30s")
        self.go_config.update(metadataEnabled=False, importCreateEnabled=True, importArtifactUploadEnabled=True,
                              importValidateEnabled=True, requestTimeout="8s", snowflakeNode=NODE, snowflakeTimeout="2s",
                              importCreateSettings={**catalog["builds"], "replayProbeTimeout": "1s"},
                              importArtifactUploadSettings={"root": str(self.go_raw), "storageId": storage_id,
                                                            "keyFile": str(go_key), "keyVersion": KEY_VERSION,
                                                            "candidateTTL": "2m"},
                              importValidateSettings={**catalog["builds"], **RETRY_POLICY,
                                                      "resultVersionPin": RESULT_VERSION_PINS[self.result_version]})
        self.go_config["callers"][0].update(readAllowed=False, createImportAllowed=True, uploadArtifactAllowed=True,
                                            validateImportAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)

        self.api_key = secrets.token_urlsafe(32)
        self.secrets.add(self.api_key)
        self.compute_port = free_port()
        self.core_env["REFINVEST_INTERNAL_API_KEY"] = self.api_key
        self.settings.update({
            "spring.datasource.hikari.maximum-pool-size": 8,
            "spring.datasource.hikari.connection-timeout": 5000,
            "refinvest.trading-review.version-set-json": version_json,
            "refinvest.trading-review.normalization.instrument-terms-json": json.dumps(TERMS),
            "refinvest.trading-review.grant-base-url": self.core_origin,
            "refinvest.trading-review.raw.orphan-grace-seconds": 3600,
            "refinvest.compute.base-url": f"http://127.0.0.1:{self.compute_port}",
            "refinvest.compute.dispatch-delay": "500", "refinvest.compute.poll-delay": "500",
            "refinvest.compute.result-delay": "500", "refinvest.compute.ack-delay": "500",
        })
        self.core_settings = dict(self.settings)
        self.evidence.update(coreMode="ordinary-main-import-validate", operationalActivation=False,
                             pinCatalog="synthetic release for the executable Compute VersionSet; not an approved release",
                             versionSetHash=version_set["versionSetHash"],
                             authorityHop="Core Main -> Go Main -> local TLS observer -> Core Main")

    # -- processes ------------------------------------------------------------------------------------------

    def start_services(self):
        # Every phase owns its Core selection, so nothing is started up front.
        pass

    def start_core(self, label, *, relay, compute, storage):
        settings = dict(self.core_settings, **self.raw_settings[storage])
        settings.update({"trading-review.owner-query-proxy.enabled": not relay,
                         "trading-review.import-create-proxy.enabled": relay,
                         "trading-review.import-artifact-upload-proxy.enabled": relay,
                         "trading-review.import-validate-proxy.enabled": relay,
                         "refinvest.compute.enabled": compute})
        self.settings = settings
        self.relay_selected = relay
        self.update_core_environment()
        java = str(self.args.java or shutil.which("java") or "java")
        self.core_process = self.start(label, [java, "@" + str(self.directory / "core.args")], self.core_env,
                                       self.core_origin + "/actuator/health")
        self.core_log = self.directory / (self.process_name(self.core_process) + ".log")
        self.assert_selection(relay, compute)

    def process_name(self, process):
        return next(p["name"] for p in self.evidence["processes"] if p["pid"] == process.pid)

    def assert_selection(self, relay, compute):
        response = self.session.get(self.core_origin + "/actuator/beans",
                                    headers={"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token()}, timeout=(3, 8))
        require(response.status_code == 200, "BEAN_OBSERVATION_FAILED")
        names = [bean["type"].rsplit(".", 1)[-1] for context in response.json()["contexts"].values()
                 for bean in context["beans"].values()]
        expected = {"ImportValidateProxyController": int(relay), "ImportValidateProxyHeadersFilter": int(relay),
                    "LegacyTradingImportValidateController": int(not relay),
                    **self.expected_schedulers(compute)}
        observed = {name: sum(n == name for n in names) for name in expected}
        self.evidence.setdefault("beanSelections", []).append({"relay": relay, "compute": compute, **observed})
        require(observed == expected, "CORE_BEAN_SELECTION_DRIFT")

    def start_go(self, name, config=None):
        private_write(self.directory / "go-runtime.json", config or self.go_config)
        self.go_process = self.start(name, [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")

    def restart_go(self, name, config=None):
        self.stop(self.go_process)
        self.start_go(name, config)

    def expected_schedulers(self, compute):
        return {"TradingNormalizationDispatchScheduler": int(compute)}

    def artifact_host(self):
        """The one origin Compute may download the raw files from."""
        return f"127.0.0.1:{self.core_port}"

    def compute_server(self):
        """Compute API origin and, when it serves TLS, its certificate and key files."""
        return f"http://127.0.0.1:{self.compute_port}", []

    def start_compute(self):
        payload_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        identity = secrets.token_urlsafe(48)
        self.secrets.update([payload_key, identity])
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("REFINVEST_", "PG", "PYTHONPATH")) and not k.upper().endswith("_PROXY")}
        env.update(REFINVEST_DATABASE_URL=self.database_url(
                       {"hostaddr": "127.0.0.1", "sslmode": "disable", "options": f"-c search_path={self.compute_schema}"}),
                   REFINVEST_INTERNAL_API_KEY=self.api_key, PYTHONPATH=str(self.args.compute_path / "src"),
                   REFINVEST_TRADING_REVIEW_TZDB_VERSION="integration-pinned-tzdb-v1",
                   REFINVEST_TRADING_IDENTITY_KEY=identity, REFINVEST_TRADING_MASKING_KEY=identity,
                   REFINVEST_TRADING_REVIEW_PAYLOAD_KEY=payload_key, REFINVEST_TRADING_REVIEW_ACTIVE_JOB_LIMIT="20",
                   REFINVEST_TRADING_REVIEW_ARTIFACT_HOSTS=self.artifact_host(),
                   SSL_CERT_FILE=str(self.directory / "root-ca.pem"))
        env.update(self.extra_compute_environment())
        self.compute_env = env
        api = ("import asyncio,os,sys,uvicorn\n"
               "if os.name == 'nt': asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
               "tls = dict(zip(('ssl_certfile','ssl_keyfile'), sys.argv[2:]))\n"
               "uvicorn.run('refinvest.app.main:app',host='127.0.0.1',port=int(sys.argv[1]),loop='none',**tls)")
        origin, tls = self.compute_server()
        self.start("compute-api", [sys.executable, "-B", "-c", api, str(self.compute_port), *tls], env,
                   origin + "/health")
        self.compute_worker = self.start_compute_worker(
            "compute-worker",
            "from refinvest.app.trading_review_worker import trading_review_worker_main; trading_review_worker_main()")

    def extra_compute_environment(self):
        """What a mode adds or replaces for both Compute processes."""
        return {}

    def start_compute_worker(self, name, code):
        for attempt in range(1, 4):
            worker, log = self.spawn(f"{name}-{attempt}", [sys.executable, "-B", "-c", code], self.compute_env)
            time.sleep(3)
            if worker.poll() is None:
                return worker
            # The same intermittent Windows loopback socket failure that start() retries for the servers.
            require(os.name == "nt" and "WinError 10014" in log.read_text(encoding="utf-8", errors="replace"),
                    "COMPUTE_WORKER_EXITED")
        raise AcceptanceFailure("COMPUTE_WORKER_EXITED")

    # -- public helpers -------------------------------------------------------------------------------------

    def public(self, method, path, status, code=None, *, member=MEMBER, csrf=True, key=None, **request):
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        headers = {"traceparent": TRACE_PARENT, "baggage": "private=fixture", "X-Owner-ID": OTHER_MEMBER,
                   **request.pop("headers", {})}
        if key:
            headers["Idempotency-Key"] = key
        self.session.cookies.clear()
        if method != "GET" and csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "VALIDATE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookie += "; XSRF-TOKEN=" + token
        self.session.cookies.clear()
        headers["Cookie"] = cookie
        response = self.session.request(method, self.core_origin + path, headers=headers, timeout=(3, 20),
                                        allow_redirects=False, **request)
        require(response.status_code == status, f"PUBLIC_STATUS_{response.status_code}_EXPECTED_{status}")
        if code:
            body = response.json()
            require(set(body) == {"code", "message", "traceId", "retryable"} and body["code"] == code
                    and body["traceId"] == TRACE_ID and body["retryable"] is (status in (502, 503, 504)),
                    "PUBLIC_ERROR_ENVELOPE_" + str(body.get("code")))
        return response

    def reads_during(self, name, path, change, refusal):
        """Read one public path over and over while change commits: every answer is the whole page or the refusal, and
        after change has returned only the refusal."""
        import requests

        page = self.public("GET", path, 200).json()
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(), "traceparent": TRACE_PARENT}
        reads, stop = [[], []], threading.Event()

        def read(mine):
            with requests.Session() as session:
                session.trust_env, session.verify = False, self.session.verify
                while not stop.is_set():
                    started = time.monotonic()
                    try:
                        response = session.get(self.core_origin + path, headers=headers, timeout=(3, 12))
                        body = response.json()
                        answer = "PAGE" if response.status_code == 200 and body == page else (
                            f"{response.status_code} {body.get('code')}")
                    except (requests.RequestException, ValueError) as error:
                        answer = type(error).__name__
                    mine.append((started, time.monotonic(), answer))

        def wait(enough):
            deadline = time.monotonic() + 30
            while not enough() and time.monotonic() < deadline:
                time.sleep(0.02)

        readers = [threading.Thread(target=read, args=(mine,), daemon=True) for mine in reads]
        for reader in readers:
            reader.start()
        try:
            wait(lambda: all(len(mine) >= 3 for mine in reads))
            began = time.monotonic()
            change()
            changed = time.monotonic()
            wait(lambda: all(sum(started > changed for started, _, _ in mine) >= 3 for mine in reads))
        finally:
            stop.set()
            for reader in readers:
                reader.join(20)
        every = [read for mine in reads for read in mine]
        later = [answer for started, _, answer in every if started > changed]
        self.evidence.setdefault("readsDuring", {})[name] = {
            "answers": {answer: sum(a == answer for _, _, a in every) for answer in sorted({a for _, _, a in every})},
            "overlapping": sum(started < changed and ended > began for started, ended, _ in every), "afterwards": len(later)}
        require(not any(reader.is_alive() for reader in readers), "READER_NOT_STOPPED")
        require({answer for _, _, answer in every} == {"PAGE", refusal}, "ANSWERS_DURING_" + name)
        require(len(later) >= 6 and set(later) == {refusal}, "ANSWERS_AFTER_" + name)

    def import_files(self):
        fixtures = self.args.integration_path / "fixtures/trading-review/binance-usds-v1-raw-v3" / FIXTURE_NAME
        return {role: (fixtures / filename).read_bytes() for role, filename in ROLES.items()}

    def new_session(self, name):
        session = self.public("POST", f"/trading-books/{BOOKS[name]}/imports", 201, key="fixture.create." + name,
                              json=SESSION_BODY).json()
        artifacts = {}
        for role, content in self.import_files().items():
            filename = ROLES[role]
            metadata = json.dumps({"filename": filename, "role": role, "contentType": "text/csv",
                                   "byteSize": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                                   "dialectCandidate": "AUTO"})
            artifacts[role] = self.public(
                "POST", f"/trading-import-sessions/{session['id']}/artifacts", 201,
                key=f"fixture.upload.{name}.{role}",
                files={"metadata": (None, metadata, "application/json"), "file": (filename, content, "text/csv")},
            ).json()["id"]
        return session["id"], artifacts

    def validate(self, session_id, key, status=202, code=None, *, body=None, **request):
        response = self.public("POST", f"/trading-import-sessions/{session_id}/validation", status, code, key=key,
                               json={} if body is None else body, **request)
        policy = ("relay " if self.relay_selected else "kotlin ") + str(status)
        self.cache_policy.setdefault(policy, set()).add(response.headers.get("Cache-Control") or "<absent>")
        if status == 202 and self.relay_selected:
            require(response.headers.get("Cache-Control") == "no-store", "VALIDATE_CACHE_POLICY")
        return response

    # -- durable state --------------------------------------------------------------------------------------

    def rows(self, table, where="TRUE", order="1"):
        return json.loads(self.sql(f"SELECT coalesce(json_agg(to_jsonb(t) ORDER BY {order}), '[]') "
                                   f"FROM {table} t WHERE {where};"))

    def admission_state(self, session_id):
        return self.sql(f"""
SELECT md5((SELECT to_jsonb(s)::text FROM trading_import_sessions s WHERE id={session_id}))
  ||':'||(SELECT count(*) FROM trading_normalization_runs)
  ||':'||(SELECT count(*) FROM trading_normalization_attempts)
  ||':'||(SELECT count(*) FROM trading_normalization_dispatches)
  ||':'||(SELECT count(*) FROM trading_normalization_audit)
  ||':'||(SELECT count(*) FROM trading_idempotency WHERE operation_id='{VALIDATE_OPERATION}');""")

    def counts(self):
        return self.sql(f"""
SELECT (SELECT count(*) FROM trading_normalization_runs)||':'||
       (SELECT count(*) FROM trading_normalization_dispatches)||':'||
       (SELECT count(*) FROM trading_idempotency WHERE operation_id='{VALIDATE_OPERATION}');""")

    def processing_state(self, session_id):
        return json.loads(self.sql(f"""
SELECT json_build_object(
  'session', s.status, 'sessionFailure', s.failure_code, 'revision', s.created_ledger_revision_id IS NOT NULL,
  'run', r.status, 'runAttempt', r.current_attempt, 'runFailure', r.last_failure_code,
  'computeJob', r.compute_job_id IS NOT NULL,
  'dispatch', (SELECT d.status FROM trading_normalization_dispatches d WHERE d.run_id=r.id ORDER BY d.created_at DESC LIMIT 1),
  'dispatchAttempts', (SELECT d.attempt_count FROM trading_normalization_dispatches d WHERE d.run_id=r.id ORDER BY d.created_at DESC LIMIT 1),
  'dispatchFailure', (SELECT d.last_failure_code FROM trading_normalization_dispatches d WHERE d.run_id=r.id ORDER BY d.created_at DESC LIMIT 1),
  'ack', (SELECT a.status FROM trading_normalization_ack_dispatches a WHERE a.run_id=r.id))
FROM trading_import_sessions s JOIN trading_normalization_runs r ON r.import_session_id=s.id
WHERE s.id={session_id};"""))

    def observe(self, session_id, seconds=150):
        """Watch Core's scheduler without touching a row; returns every distinct durable state it passed."""
        started = time.monotonic()
        timeline, state = [], None
        while time.monotonic() - started < seconds:
            current = self.processing_state(session_id)
            if current != state:
                state = current
                timeline.append({"afterMs": round((time.monotonic() - started) * 1000), **current})
            if classify(current) != "STALLED":
                break
            time.sleep(0.2)
        conclusion = classify(state)
        run_id = self.sql(f"SELECT id FROM trading_normalization_runs WHERE import_session_id={session_id};")
        audit = [(row["event"], row["safe_failure_code"]) for row in
                 self.rows("trading_normalization_audit", f"run_id='{run_id}'", "t.id")]
        result = {"conclusion": conclusion, "final": state, "timeline": timeline, "audit": audit,
                  "computeJobs": self.compute_jobs(run_id), "coreLogProblems": self.core_problems()}
        if conclusion != "PROCESSED":
            result["grants"] = self.sql(f"SELECT count(*)||':'||count(consumed_at) FROM trading_artifact_read_grants "
                                        f"WHERE session_id={session_id};")
        return result

    def compute_jobs(self, run_id):
        with self.compute_connect() as connection:
            return [row[0] for row in connection.execute(
                "SELECT to_jsonb(j) - ARRAY(SELECT key FROM jsonb_object_keys(to_jsonb(j)) key "
                "WHERE key NOT IN ('status','failure_code','failure_stage','attempt_count','attempt_number')) "
                "FROM trading_review_jobs j WHERE core_normalization_run_id=%s", (run_id,)).fetchall()]

    def core_problems(self):
        lines = self.core_log.read_text(encoding="utf-8", errors="replace").splitlines()
        return [re.sub(r"artifact-grants/[A-Za-z0-9._-]+", "artifact-grants/<redacted>", line)[:400]
                for line in lines if re.search(r" (ERROR|WARN) |Exception", line)][:20]

    # -- scenarios ------------------------------------------------------------------------------------------

    def unselected_control(self):
        """Relay off: Go is not even running, so a 202 and a publication can only come from the Kotlin path."""
        self.start_core("core-unselected", relay=False, compute=True, storage="separate")
        session_id, _ = self.new_session("kotlin")
        response = self.validate(session_id, "fixture.validate.kotlin")
        require(response.json()["id"] == session_id, "KOTLIN_VALIDATE_WRONG_SESSION")
        observation = self.observe(session_id)
        self.evidence["kotlinControl"] = observation
        require(observation["conclusion"] == "PROCESSED", "KOTLIN_CONTROL_NOT_PROCESSED")
        replay = self.validate(session_id, "fixture.validate.kotlin")
        require(replay.json()["status"] == "ACCEPTED", "KOTLIN_REPLAY_NOT_TERMINAL")
        self.kotlin_session = session_id
        self.mark("unselected_core_uses_only_the_kotlin_path_and_completes_with_real_compute")
        self.stop(self.core_process)

    def rejections(self, session_id):
        key = "fixture.validate.pending"
        before = self.admission_state(session_id)
        results = {}

        def rejected(name, status, code, **request):
            response = self.validate(session_id, request.pop("key", key), status, code, **request)
            require(self.admission_state(session_id) == before, "REJECTED_VALIDATE_CHANGED_STATE_" + name)
            results[name] = {"publicStatus": status, "code": code,
                             "cacheControl": response.headers.get("Cache-Control")}

        rejected("missing_csrf", 403, "CSRF_VALIDATION_FAILED", csrf=False)
        rejected("foreign_member", 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER)
        self.validate("1", key, 404, "RESOURCE_NOT_FOUND")
        results["absent_session"] = {"publicStatus": 404, "code": "RESOURCE_NOT_FOUND"}
        self.mark("csrf_foreign_and_absent_session_admit_nothing")

        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        try:
            rejected("member_blocked", 403, "MEMBER_ACCESS_DENIED")
        finally:
            self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        self.mark("member_block_is_403_and_admits_nothing")

        self.sql("UPDATE auth_authority_callers SET import_validate_allowed=FALSE,revision=revision+1 WHERE caller_id='core-api';")
        try:
            rejected("core_auth_import_validate_allowed_revoked", 403, "MEMBER_ACCESS_DENIED")
        finally:
            self.sql("UPDATE auth_authority_callers SET import_validate_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.mark("revoked_core_caller_grant_is_403_and_admits_nothing")

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        other = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        faults = {
            "service_credential_mismatch": lambda c: c["callers"][0].update(credentials=[secrets.token_urlsafe(32)]),
            "go_caller_without_validate_import_permission": lambda c: c["callers"][0].update(validateImportAllowed=False),
            "delegation_verification_key_mismatch": lambda c: c["keys"][0].update(publicKey=other),
        }
        for name, mutate in faults.items():
            faulty = copy.deepcopy(self.go_config)
            mutate(faulty)
            self.restart_go("go-" + name.replace("_", "-"), faulty)
            try:
                rejected(name, 502, "UPSTREAM_SERVICE_ERROR")
            finally:
                self.restart_go("go-restored-" + name.replace("_", "-"))
        self.mark("internal_credential_caller_and_delegation_failures_are_502_and_admit_nothing")

        self.stop(self.go_process)
        try:
            rejected("go_unavailable", 502, "UPSTREAM_SERVICE_ERROR")
        finally:
            self.start_go("go-after-outage")
        self.mark("selected_relay_never_falls_back_to_kotlin_admission_when_go_is_down")
        self.evidence["rejections"] = results

    def stored_admission(self, session_id, artifacts, version_at_receive):
        run = self.rows("trading_normalization_runs", f"import_session_id={session_id}")
        require(len(run) == 1, "GO_RUN_COUNT")
        run = run[0]
        dispatches = self.rows("trading_normalization_dispatches", f"run_id='{run['id']}'")
        attempts = self.rows("trading_normalization_attempts", f"run_id='{run['id']}'")
        session = self.rows("trading_import_sessions", f"id={session_id}")[0]
        audit = [row["event"] for row in self.rows("trading_normalization_audit", f"run_id='{run['id']}'", "t.id")]
        require(run["status"] == "DISPATCH_PENDING" and run["current_attempt"] == 1 and run["version"] == 0
                and run["compute_job_id"] is None and run["started_at"] is None and run["completed_at"] is None
                and run["retry_of_run_id"] is None and str(run["owner_member_id"]) == MEMBER
                and str(run["trading_book_id"]) == BOOKS["pending"]
                and run["result_schema_version"] == "TRADING_NORMALIZATION_RESULT_V1"
                and run["result_hash_specification_version"] == "TRADING_NORMALIZATION_RESULT_HASH_V1",
                "GO_RUN_INITIAL_VALUES")
        stored = {a["role"]: a["artifactId"] for a in run["input_json"]["artifacts"]}
        require(stored == {role: int(identifier) for role, identifier in artifacts.items()}
                and all(type(a["artifactId"]) is int for a in run["input_json"]["artifacts"]), "GO_RUN_ARTIFACT_IDS")
        pin = session["version_set_json"]
        require(run["target_version_set_json"] == (json.loads(pin) if isinstance(pin, str) else pin),
                "GO_RUN_VERSION_PIN")
        require(len(dispatches) == 1 and dispatches[0]["status"] == "PENDING" and dispatches[0]["attempt_count"] == 0
                and dispatches[0]["create_started_at"] is None and dispatches[0]["lease_owner"] is None,
                "GO_DISPATCH_INITIAL_VALUES")
        require(len(attempts) == 1 and attempts[0]["attempt_token"] == run["attempt_token"], "GO_ATTEMPT_INITIAL_VALUES")
        require(session["status"] == "VALIDATING" and session["active_normalization_run_id"] == run["id"]
                and session["validation_started_at"] is not None and session["version"] == version_at_receive + 1,
                "GO_SESSION_TRANSITION")
        require(audit == ["VALIDATION_ADMITTED"], "GO_ADMISSION_AUDIT")
        return {"run": {k: run[k] for k in (
                    "status", "current_attempt", "version", "deletion_generation", "data_policy_version",
                    "retry_policy_version", "retry_policy_json", "result_delivery_policy_json",
                    "result_schema_version", "result_hash_specification_version", "input_json", "input_identity_json")},
                "dispatch": {k: dispatches[0][k] for k in ("status", "attempt_count", "create_started_at")},
                "attempts": len(attempts), "session": {"status": session["status"], "versionIncrement": 1},
                "audit": audit}

    def representation(self, go_session, kotlin_session):
        """Where the Go and Kotlin writers spell the same Run column differently."""
        go, kotlin = (self.rows("trading_normalization_runs", f"import_session_id={s}")[0]
                      for s in (go_session, kotlin_session))
        report = {}
        for column in ("input_json", "input_identity_json", "target_version_set_json", "instrument_terms_json",
                       "retry_policy_json", "result_delivery_policy_json"):
            left, right = go[column], kotlin[column]
            keys = lambda value: sorted(value) if isinstance(value, dict) else None
            report[column] = {"sameTopLevelKeys": keys(left) == keys(right)}
        for column in ("retry_policy_json", "result_delivery_policy_json", "instrument_terms_json",
                       "target_version_set_json"):
            report[column]["sameValue"] = go[column] == kotlin[column]
        return report

    def admission(self):
        session_id, artifacts = self.new_session("pending")
        self.rejections(session_id)

        version = int(self.sql(f"SELECT version FROM trading_import_sessions WHERE id={session_id};"))
        key = "fixture.validate.pending"
        response = self.validate(session_id, key)
        body = response.json()
        require(body["id"] == session_id and body["status"] == "VALIDATING", "GO_VALIDATE_PROJECTION")
        self.evidence["goStoredAdmission"] = self.stored_admission(session_id, artifacts, version)
        self.evidence["representationVsKotlin"] = self.representation(session_id, self.kotlin_session)
        read = self.public("GET", f"/trading-import-sessions/{session_id}", 200).json()
        require(read["status"] == "VALIDATING", "CORE_CANNOT_READ_GO_SESSION")
        self.mark("go_admits_one_run_attempt_dispatch_and_core_reads_the_validating_session")

        counts = self.counts()
        for body_variant in ({}, {"targetVersionSet": None}):
            replay = self.validate(session_id, key, body=body_variant)
            require(replay.json()["id"] == session_id and replay.json()["status"] == "VALIDATING",
                    "REPLAY_PROJECTION")
        require(self.counts() == counts, "REPLAY_WROTE_STATE")
        pin = json.loads(self.sql(f"SELECT version_set_json FROM trading_import_sessions WHERE id={session_id};"))
        self.validate(session_id, key, 409, "IDEMPOTENCY_PAYLOAD_CONFLICT", body={"targetVersionSet": pin})
        self.validate(self.kotlin_session, key, 409, "IDEMPOTENCY_PAYLOAD_CONFLICT")
        require(self.counts() == counts, "CONFLICT_WROTE_STATE")
        self.mark("same_key_replays_and_other_body_or_session_conflicts_without_writes")

        other = self.validate(session_id, "fixture.validate.pending.second")
        require(other.json()["id"] == session_id and other.json()["status"] == "VALIDATING", "NEW_KEY_PROJECTION")
        runs, dispatches, mappings = map(int, self.counts().split(":"))
        require(f"{runs}:{dispatches}:{mappings - 1}" == counts, "NEW_KEY_CREATED_SECOND_RUN")
        different = dict(pin, versionSetHash="0" * 64)
        self.validate(session_id, "fixture.validate.pending.other-pin", 422, "VERSION_UNAVAILABLE",
                      body={"targetVersionSet": different})
        require(self.counts() == f"{runs}:{dispatches}:{mappings}", "UNAVAILABLE_PIN_WROTE_STATE")
        self.mark("new_key_binds_the_active_run_and_a_different_pin_is_422")
        return session_id

    def assert_published(self, session_id, key):
        read = self.public("GET", f"/trading-import-sessions/{session_id}", 200).json()
        require(read["status"] == "ACCEPTED" and read["createdLedgerRevisionId"], "PUBLISHED_PROJECTION")
        require(self.sql(f"SELECT count(*) FROM trading_ledger_revisions WHERE import_session_id={session_id};") == "1",
                "LEDGER_REVISION_COUNT")
        counts = self.counts()
        replay = self.validate(session_id, key)
        require(replay.json()["status"] == "ACCEPTED" and self.counts() == counts, "TERMINAL_REPLAY")
        self.validate(session_id, key + ".after-terminal", 409, "RESOURCE_STATE_CONFLICT")
        require(self.counts() == counts, "TERMINAL_NEW_KEY_WROTE_STATE")

    def scheduler_with_go_storage(self, pending_session):
        """Core's raw root and key alias are pointed at Go's upload storage; no row or code is adjusted."""
        self.stop(self.core_process)
        self.start_core("core-selected-shared-storage", relay=True, compute=True, storage="shared")
        pending = self.observe(pending_session)
        self.evidence["schedulerSharedStorage"] = {"admittedBeforeSchedulerStart": pending}
        self.checkpoint()
        require(pending["conclusion"] == "PROCESSED", "SHARED_STORAGE_PENDING_RUN_" + pending["conclusion"])
        self.assert_published(pending_session, "fixture.validate.pending")
        self.mark("core_scheduler_restores_and_publishes_a_previously_go_admitted_run")

        live_session, _ = self.new_session("live")
        self.validate(live_session, "fixture.validate.live")
        live = self.observe(live_session)
        self.evidence["schedulerSharedStorage"]["admittedWhileSchedulerRuns"] = live
        self.checkpoint()
        require(live["conclusion"] == "PROCESSED", "SHARED_STORAGE_LIVE_RUN_" + live["conclusion"])
        self.assert_published(live_session, "fixture.validate.live")
        self.mark("core_scheduler_processes_a_go_admission_made_while_it_runs")

    def scheduler_with_separate_storage(self):
        """The same path with Core keeping its own raw root and key, as each service is configured by itself."""
        self.stop(self.core_process)
        self.start_core("core-selected-separate-storage", relay=True, compute=True, storage="separate")
        session_id, _ = self.new_session("separate")
        self.validate(session_id, "fixture.validate.separate")
        observation = self.observe(session_id)
        self.evidence["schedulerSeparateStorage"] = observation
        self.checkpoint()
        final = observation["final"]
        require(observation["conclusion"] == "FAILED" and final["session"] == "PROCESSING_FAILED"
                and final["sessionFailure"] == "SOURCE_ARTIFACT_EXPIRED" and final["computeJob"] is False
                and observation["grants"] == "0:0" and observation["computeJobs"] == [],
                "SEPARATE_STORAGE_OUTCOME_CHANGED")
        self.mark("separate_core_raw_storage_fails_a_go_uploaded_run_before_compute_submission")

    def scenarios(self):
        self.cache_policy = {}
        self.start_compute()
        self.unselected_control()
        self.start_core("core-selected-admission", relay=True, compute=False, storage="separate")
        self.start_go("go")
        pending_session = self.admission()
        self.scheduler_with_go_storage(pending_session)
        self.scheduler_with_separate_storage()
        require(self.compute_worker.poll() is None, "COMPUTE_WORKER_EXITED")
        self.evidence["cacheControlByPublicStatus"] = {
            status: sorted(values) for status, values in sorted(self.cache_policy.items())}

    def build(self):
        super().build()
        for name in (Path(__file__).name, "book_normalization_deletion_e2e.py",
                     "trading_normalization_runtime_config.py", "fixtures/RawFixtureKeystore.java",
                     "fixtures/import-create-native.sql"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    def cleanup(self):
        result = self.evidence["result"]
        super().cleanup()
        removed = []
        for name in ("go_raw", "core_raw"):
            root = getattr(self, name, None)
            if root is not None and root.is_dir():
                require(root.resolve().parent == self.directory.resolve() and self.evidence.get("ownedSchemaRemoved"),
                        "RAW_STORAGE_CLEANUP_SCOPE")
                # Core workspace names are long enough to pass the Windows 260 character limit.
                target = str(root.resolve())
                shutil.rmtree("\\\\?\\" + target if os.name == "nt" else target)
                removed.append(root.name)
        for name in ("go-wrapping-key", "core-wrapping-key", "core-own.p12", "core-shared.p12"):
            with suppress(FileNotFoundError):
                (self.directory / name).unlink()
                removed.append(name)
        self.evidence["ownedRawStorageAndKeysRemoved"] = removed
        if self.compute_schema is not None:
            require(re.fullmatch(r"ctnorm_[0-9a-f]{12}", self.compute_schema), "UNSAFE_COMPUTE_CLEANUP_SCHEMA")
            from psycopg import sql

            with self.compute_connect(scoped=False, autocommit=True) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.compute_schema)))
            self.evidence["computeSchemaRemoved"] = True
        self.evidence["result"] = result
        self.checkpoint()
