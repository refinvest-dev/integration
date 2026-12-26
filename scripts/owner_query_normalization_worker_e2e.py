"""Go Normalization Worker: a Go-admitted Run through real Compute to publication and ACK, without Core's scheduler.

Core Main only relays the public import requests. Go's API serves the single-read raw downloads and Go's Worker
submits, polls, receives, publishes and acknowledges. The run uses a disposable schema; it is neither operational
activation nor an ADR-097 single-writer handover. --result-version selects the result pair Go admits (V1 by default).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from owner_query_e2e import MEMBER, free_port, private_write, require
from owner_query_import_validate_e2e import (
    BOOKS, KEY_VERSION, RESULT_VERSION_PINS, ImportValidateAcceptance, classify,
)

SCHEDULER_SWITCH_ENV = "REFINVEST_TRADING_NORMALIZATION_SCHEDULER_ENABLED"
SCHEDULER_SWITCH = "refinvest.trading-review.normalization.scheduler-enabled"
# Shorter than the 5s defaults so that the observation finishes quickly; no timeout or lease is changed.
WORKER_INTERVALS = {"INTERVAL": "500ms", "POLL_INTERVAL": "500ms"}
# How long a validated Run is watched while neither Core nor a Go Worker may move it.
UNCLAIMED_SECONDS = 5


def core_scheduler_switch(core_path):
    """Whether this Core can turn off only the normalization scheduler."""
    text = (core_path / "app/src/main/resources/application.yaml").read_text(encoding="utf-8-sig")
    return SCHEDULER_SWITCH_ENV in text


def worker_environment(base, *, database_url, address, settings, api_key, mode="normalization",
                       prefix="TRADING_REVIEW_NORMALIZATION_", connections=8):
    """The Worker process gets only its own mode's keys; nothing of the API process is inherited."""
    env = {k: v for k, v in base.items() if not k.upper().startswith(("TRADING_REVIEW_", "REFINVEST_", "PG"))}
    env.update(TRADING_REVIEW_DATABASE_URL=database_url, TRADING_REVIEW_STARTUP_TIMEOUT="15s",
               TRADING_REVIEW_DB_MAX_CONNS=str(connections), TRADING_REVIEW_WORKER_MODE=mode,
               TRADING_REVIEW_WORKER_ADDR=address, REFINVEST_INTERNAL_API_KEY=api_key)
    env.update({prefix + name: value for name, value in settings.items()})
    return env


def result_pair(version):
    pin = RESULT_VERSION_PINS[version]
    return [pin["resultSchemaVersion"], pin["resultHashSpecificationVersion"]]


def published_as(published, version):
    """Whether a published Session's rows carry the selected pair and only V2 has one supplement row per ReviewUnit."""
    pair, units = result_pair(version), published["reviewUnits"]
    rows = units if version == "V2" else 0
    return (published["run"] == pair and published["dispatches"] == [pair] and published["revision"] == pair
            and units > 0 and published["declaredReviewUnits"] == units
            and published["supplementRows"] == rows and published["reviewUnitsWithoutSupplement"] == units - rows
            and published["supplementSections"] == int(version == "V2"))


class NormalizationWorkerAcceptance(ImportValidateAcceptance):
    def configure(self):
        self.result_version = self.args.result_version
        super().configure()
        self.core_switch = core_scheduler_switch(self.args.core_path)
        self.grant_secret = self.raw_key("grant-secret")
        self.workspace = self.directory / "go-workspace"
        for path in (self.workspace, self.workspace / "control", self.workspace / "data"):
            path.mkdir(mode=0o700)
        self.compute_origin = f"https://127.0.0.1:{self.compute_port}"
        self.worker_port = free_port()
        upload = self.go_config["importArtifactUploadSettings"]
        self.go_config.update(normalizationArtifactGrantsEnabled=True, normalizationArtifactGrantSettings={
            "root": str(self.go_raw), "storageId": upload["storageId"], "keyFile": upload["keyFile"],
            "keyVersion": KEY_VERSION, "secretFile": str(self.grant_secret), "baseURL": self.go_origin,
            "maxConcurrent": 2, "downloadTimeout": "5s"})
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.worker_settings = {
            "WORKSPACE_ROOT": str(self.workspace), "RAW_ROOT": str(self.go_raw), "STORAGE_ID": upload["storageId"],
            "KEY_FILE": upload["keyFile"], "KEY_VERSION": KEY_VERSION, "GRANT_SECRET_FILE": str(self.grant_secret),
            "GRANT_BASE_URL": self.go_origin, "COMPUTE_ORIGIN": self.compute_origin,
            "COMPUTE_CA_FILE": str(self.directory / "root-ca.pem"), **WORKER_INTERVALS}
        self.core_settings["refinvest.compute.base-url"] = self.compute_origin
        if self.core_switch:
            self.core_settings[SCHEDULER_SWITCH] = False
        self.evidence.update(
            coreMode="ordinary-main-go-normalization-worker",
            coreNormalizationScheduler=SCHEDULER_SWITCH + "=false" if self.core_switch else
            "refinvest.compute.enabled=false (this Core has no normalization-only switch; Backtest dispatch is off too)",
            goWorkerNonDefaultSettings=WORKER_INTERVALS,
            resultVersionPin=RESULT_VERSION_PINS[self.result_version])

    def build(self):
        super().build()
        if self.args.go_worker_binary is None:
            self.args.go_worker_binary = self.directory / (
                "trading-review-worker.exe" if os.name == "nt" else "trading-review-worker")
            with (self.directory / "go-worker-build.log").open("w", encoding="utf-8") as output:
                result = subprocess.run(["go", "build", "-o", str(self.args.go_worker_binary), "./cmd/worker"],
                                        cwd=self.args.go_path, stdout=output, stderr=subprocess.STDOUT, timeout=300)
            require(result.returncode == 0, "GO_WORKER_BUILD_FAILED")
        require(self.args.go_worker_binary.is_file(), "GO_WORKER_BINARY_MISSING")
        self.evidence["goWorkerBinarySha256"] = hashlib.sha256(self.args.go_worker_binary.read_bytes()).hexdigest()
        for name in (Path(__file__).name, "owner_query_import_validate_e2e.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    # -- processes ------------------------------------------------------------------------------------------

    def expected_schedulers(self, compute):
        # With the switch Core keeps compute enabled, so its Backtest scheduler must still be there.
        return {"TradingNormalizationDispatchScheduler": 0, "ComputeDispatchScheduler": int(compute)}

    def artifact_host(self):
        return f"127.0.0.1:{self.go_port}"

    def compute_server(self):
        # The Go server identity is a 127.0.0.1 certificate of the fixture CA; Compute reuses it.
        return self.compute_origin, [str(self.directory / "observer-cert.pem"), str(self.directory / "observer-key.pem")]

    def start_go_worker(self):
        env = worker_environment(self.go_env, database_url=self.go_env["TRADING_REVIEW_DATABASE_URL"],
                                 address=f"127.0.0.1:{self.worker_port}", settings=self.worker_settings,
                                 api_key=self.api_key)
        self.worker_ready = f"http://127.0.0.1:{self.worker_port}/readyz"
        self.go_worker = self.start("go-worker", [str(self.args.go_worker_binary)], env, self.worker_ready)

    def log_problems(self, process):
        lines = (self.directory / (self.process_name(process) + ".log")).read_text(
            encoding="utf-8", errors="replace").splitlines()
        return [re.sub(r"artifact-grants/[A-Za-z0-9._-]+", "artifact-grants/<redacted>", line)[:400]
                for line in lines if re.search(r'"level":"(WARN|ERROR)"| (WARN|ERROR) |panic', line)][:20]

    # -- durable state --------------------------------------------------------------------------------------

    def run_id(self, session_id):
        return self.sql(f"SELECT id FROM trading_normalization_runs WHERE import_session_id={session_id};")

    def grants(self, session_id):
        return json.loads(self.sql(f"""
SELECT coalesce(json_object_agg(artifact_role, json_build_object('issued', issued, 'consumed', consumed)), '{{}}')
FROM (SELECT artifact_role, count(*) issued, count(consumed_at) consumed FROM trading_artifact_read_grants
      WHERE session_id={session_id} GROUP BY artifact_role) g;"""))

    def compute_acknowledgements(self, run_id):
        with self.compute_connect() as connection:
            rows = connection.execute(
                "SELECT p.acknowledgement_disposition, p.acknowledged_at IS NOT NULL "
                "FROM trading_review_terminal_payloads p JOIN trading_review_jobs j USING (job_id) "
                "WHERE j.core_normalization_run_id=%s", (run_id,)).fetchall()
        return [{"disposition": row[0], "acknowledged": row[1]} for row in rows]

    def compute_result_pairs(self, run_id):
        with self.compute_connect() as connection:
            return [list(row) for row in connection.execute(
                "SELECT result_schema_version, result_hash_specification_version "
                "FROM trading_review_jobs WHERE core_normalization_run_id=%s", (run_id,)).fetchall()]

    def published_result(self, session_id):
        """The pair on each durable row of this Session and the ReviewUnit and supplement rows of its Revision."""
        return json.loads(self.sql(f"""
SELECT json_build_object(
  'run', json_build_array(r.result_schema_version, r.result_hash_specification_version),
  'dispatches', (SELECT json_agg(json_build_array(d.result_schema_version, d.result_hash_specification_version))
                 FROM trading_normalization_dispatches d WHERE d.run_id=r.id),
  'revision', json_build_array(v.result_schema_version, v.result_hash_specification_version),
  'declaredReviewUnits', v.counts_json->'reviewUnitCount',
  'reviewUnits', (SELECT count(*) FROM trading_ledger_review_units u WHERE u.revision_id=v.id),
  'supplementRows', (SELECT count(*) FROM trading_ledger_analytics_supplement s WHERE s.revision_id=v.id),
  'reviewUnitsWithoutSupplement', (SELECT count(*) FROM trading_ledger_review_units u WHERE u.revision_id=v.id
      AND NOT EXISTS (SELECT 1 FROM trading_ledger_analytics_supplement s
                      WHERE s.revision_id=u.revision_id AND s.review_unit_id=u.review_unit_id)),
  'supplementSections', (SELECT count(*) FROM jsonb_array_elements(v.section_digests_json) d
                         WHERE d->>'sectionType'='ANALYTICS_INPUT_SUPPLEMENT'))
FROM trading_normalization_runs r JOIN trading_ledger_revisions v ON v.run_id=r.id
WHERE r.import_session_id={session_id};"""))

    def go_worker_database_role(self):
        """The Worker logs in with the role that built the disposable schema; record how much that role can do."""
        return json.loads(self.sql("""
SELECT json_build_object('superuser', r.rolsuper, 'bypassRowSecurity', r.rolbypassrls,
  'ownsSupplementTable', t.relowner=r.oid)
FROM pg_roles r, pg_class t
WHERE r.rolname=current_user AND t.oid='trading_ledger_analytics_supplement'::regclass;"""))

    def spool_files(self):
        return [p.relative_to(self.workspace).as_posix() for p in (self.workspace / "data").rglob("*") if p.is_file()]

    # -- scenarios ------------------------------------------------------------------------------------------

    def unclaimed_without_worker(self, session_id):
        """Core runs with its scheduler off and Compute is reachable: nothing may submit the Go-admitted Run."""
        before = self.processing_state(session_id)
        time.sleep(UNCLAIMED_SECONDS)
        after = self.processing_state(session_id)
        observed = {"watchedSeconds": UNCLAIMED_SECONDS, "state": after, "grants": self.grants(session_id),
                    "computeJobs": self.compute_jobs(self.run_id(session_id))}
        self.evidence["beforeWorker"] = observed
        require(before == after and after["run"] == "DISPATCH_PENDING" and after["dispatch"] == "PENDING"
                and after["dispatchAttempts"] == 0 and observed["grants"] == {} and observed["computeJobs"] == [],
                "RUN_MOVED_WITHOUT_GO_WORKER")
        self.mark("without_the_go_worker_the_admitted_run_is_never_claimed_or_submitted")

    def processed(self, label, book, session_id, key):
        observation = self.observe(session_id)
        run_id = self.run_id(session_id)
        observation["grants"] = self.grants(session_id)
        observation["computeAcknowledgements"] = self.compute_acknowledgements(run_id)
        self.evidence.setdefault("processed", {})[label] = observation
        self.checkpoint()
        require(classify(observation["final"]) == "PROCESSED", label + "_" + observation["conclusion"])
        final = observation["final"]
        require(final["run"] == "PUBLISHED" and final["revision"] and final["computeJob"] and final["runAttempt"] == 1,
                label + "_FINAL_STATE")
        require([job.get("status") for job in observation["computeJobs"]] == ["COMPLETED"], label + "_COMPUTE_JOB")
        # Core's separate raw store never held these files, so the consumed grants are downloads from the Go API.
        require(observation["grants"] == {role: {"issued": 1, "consumed": 1}
                                          for role in ("TRADE_HISTORY", "POSITION_HISTORY")}, label + "_GRANTS")
        require(observation["computeAcknowledgements"] == [{"disposition": "PERSISTED", "acknowledged": True}],
                label + "_COMPUTE_ACK")
        records = int(self.sql(f"SELECT count(*) FROM trading_records WHERE trading_book_id={BOOKS[book]};"))
        require(records > 0, label + "_NO_RECORDS")
        observation["tradingRecords"] = records
        observation["computeResultPairs"] = self.compute_result_pairs(run_id)
        observation["publishedResult"] = self.published_result(session_id)
        self.checkpoint()
        require(observation["computeResultPairs"] == [result_pair(self.result_version)], label + "_COMPUTE_RESULT_PAIR")
        require(published_as(observation["publishedResult"], self.result_version), label + "_PUBLISHED_RESULT_PAIR")
        self.assert_published(session_id, key)

    def cleaned(self):
        self.await_sql("SELECT count(*) FROM trading_normalization_result_staging;", "0", "STAGING_NOT_CLEANED", seconds=30)
        deadline = time.monotonic() + 30
        while self.spool_files() and time.monotonic() < deadline:
            time.sleep(0.2)
        require(self.spool_files() == [], "SPOOL_NOT_CLEANED")
        self.mark("worker_removes_the_staging_rows_and_spool_files_of_published_runs")

    def scenarios(self):
        self.cache_policy = {}
        self.evidence["goWorkerDatabaseRole"] = self.go_worker_database_role()
        self.start_core("core-scheduler-off", relay=True, compute=self.core_switch, storage="separate")
        self.start_go("go")
        session_id, _ = self.new_session("pending")
        self.validate(session_id, "fixture.validate.pending")
        self.start_compute()
        self.unclaimed_without_worker(session_id)

        self.start_go_worker()
        self.processed("pending", "pending", session_id, "fixture.validate.pending")
        self.mark("go_worker_publishes_a_run_admitted_before_it_started_and_compute_is_acknowledged")

        live_session, _ = self.new_session("live")
        self.validate(live_session, "fixture.validate.live")
        self.processed("live", "live", live_session, "fixture.validate.live")
        self.mark("go_worker_processes_a_run_admitted_while_it_runs")
        rows = int(self.sql("SELECT count(*) FROM trading_ledger_analytics_supplement;"))
        units = sum(o["publishedResult"]["reviewUnits"] for o in self.evidence["processed"].values())
        require(rows == (units if self.result_version == "V2" else 0), "SUPPLEMENT_TABLE_ROWS")
        self.mark("v2_publishes_one_supplement_row_per_review_unit" if self.result_version == "V2"
                  else "v1_publishes_no_supplement_rows")
        self.cleaned()

        response = self.session.get(self.worker_ready, timeout=(2, 3))
        require(response.status_code == 200 and self.go_worker.poll() is None, "GO_WORKER_NOT_READY")
        require(self.compute_worker.poll() is None, "COMPUTE_WORKER_EXITED")
        self.mark("go_worker_is_ready_after_both_runs")
        self.evidence["goWorkerLogProblems"] = self.log_problems(self.go_worker)
        self.evidence["goApiLogProblems"] = self.log_problems(self.go_process)
        require(self.sql(f"SELECT count(*) FROM trading_normalization_runs WHERE owner_member_id<>{MEMBER};") == "0",
                "UNEXPECTED_RUN_OWNER")
        self.evidence["cacheControlByPublicStatus"] = {
            status: sorted(values) for status, values in sorted(self.cache_policy.items())}

    def cleanup(self):
        result = self.evidence["result"]
        super().cleanup()
        secret = getattr(self, "grant_secret", None)
        if secret is not None and secret.is_file():
            secret.unlink()
            self.evidence["ownedRawStorageAndKeysRemoved"].append(secret.name)
        self.evidence["result"] = result
        self.checkpoint()
