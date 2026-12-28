"""Analysis from the browser's request to the stored result: Core relay, Go API and Worker, real Compute.

The trades are imported and normalized by the same processes first, because an analysis needs a Revision of normalization
result V2. The run uses a disposable schema and turns on settings that are off by default; it is not an operational
activation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import NamedTuple

from owner_query_e2e import MEMBER, TRACE_ID, TRACE_PARENT, free_port, private_write, require
from owner_query_import_validate_e2e import (
    BOOKS, KEY_VERSION, NODE, OTHER_MEMBER, RESULT_VERSION_PINS, SYMBOL,
)
from owner_query_normalization_worker_e2e import NormalizationWorkerAcceptance, worker_environment
import trading_analysis_fixture as fixture

# The Worker allocates result IDs from its own node, so an ID tells which process made it.
RESULT_NODE = 38
# Exactly the trades of the analysis period, so the limit itself is still accepted. It is not the recommended value.
MAX_TRADES = 9
WORKER_PREFIX = "TRADING_REVIEW_ANALYSIS_WORKER_"
WORKER_INTERVALS = {"INTERVAL": "500ms", "POLL_INTERVAL": "500ms"}
# How long a Run is watched while the process that would move it is missing.
IDLE_SECONDS = 5
REENTRY, EXPOSURE, HOLDING = METRICS = (
    "ENTRY_WITHIN_WINDOW_AFTER_LOSS", "INITIAL_EXPOSURE_CHANGE_AFTER_LOSS", "WIN_LOSS_HOLDING_DURATION_DIFFERENCE")


class Operation(NamedTuple):
    operation_id: str
    method: str
    path: str
    setting: str
    column: str
    permission: str
    controller: str


EVIDENCE = "getReviewUnitEvidence"
OPERATIONS = {operation.operation_id: operation for operation in (
    Operation("runTradingAnalysis", "POST", "/ledger-revisions/{revision}/analyses", "analysis-admit-proxy",
              "analysis_admit_allowed", "admitAnalysisAllowed", "AnalysisAdmitProxyController"),
    Operation("pollTradingAnalysisStatus", "GET", "/trading-analysis-runs/{run}", "analysis-run-read-proxy",
              "analysis_run_read_allowed", "getAnalysisRunAllowed", "AnalysisRunReadProxyController"),
    Operation("listTradingAnalysisRuns", "GET", "/trading-books/{book}/analysis-runs", "analysis-runs-list-proxy",
              "analysis_runs_list_allowed", "listAnalysisRunsAllowed", "AnalysisRunsListProxyController"),
    Operation("getTradingReview", "GET", "/trading-analysis-runs/{run}/review", "analysis-review-read-proxy",
              "analysis_review_read_allowed", "getAnalysisReviewAllowed", "AnalysisReviewReadProxyController"),
    Operation("getBehaviorMetric", "GET", "/trading-analysis-runs/{run}/metrics/{metric}", "analysis-metric-read-proxy",
              "analysis_metric_read_allowed", "getAnalysisMetricAllowed", "AnalysisMetricReadProxyController"),
    Operation("listExposureChangePairs", "GET", "/trading-analysis-runs/{run}/metrics/{metric}/pairs",
              "analysis-metric-pairs-list-proxy", "analysis_metric_pairs_list_allowed", "listAnalysisPairsAllowed",
              "AnalysisMetricPairsListProxyController"),
    Operation("listReviewUnits", "GET", "/trading-analysis-runs/{run}/review-units", "analysis-review-units-list-proxy",
              "analysis_review_units_list_allowed", "listAnalysisUnitsAllowed", "AnalysisReviewUnitsListProxyController"),
    Operation("getReviewUnit", "GET", "/trading-analysis-runs/{run}/review-units/{unit}",
              "analysis-review-unit-read-proxy", "analysis_review_unit_read_allowed", "getAnalysisUnitAllowed",
              "AnalysisReviewUnitReadProxyController"),
    Operation(EVIDENCE, "GET", "/trading-analysis-runs/{run}/review-units/{unit}/evidence",
              "analysis-review-unit-evidence-read-proxy", "analysis_review_unit_evidence_read_allowed",
              "getAnalysisUnitEvidenceAllowed", "AnalysisReviewUnitEvidenceReadProxyController"),
)}
ADMIT = "runTradingAnalysis"
RESULT_READS = ("getTradingReview", "getBehaviorMetric", "listExposureChangePairs", "listReviewUnits", "getReviewUnit",
                EVIDENCE)
ROLES = ("SUBJECT", "COMPARISON", "EXCLUDED", "RELATION_CANDIDATE", "RELATED_ENTRY", "PRIOR_BASELINE",
         "SELECTION_BOUNDARY")


def analysis_config(period=fixture.PERIOD, timezone="UTC"):
    return {"schemaVersion": 1, "analysisPeriod": period, "reviewTimezone": timezone, "outcomeBasis": "NET_TRADING_PNL",
            "fundingTreatment": "EXCLUDED", "eligibleReviewUnitPolicy": "COMPLETE_AND_RECONCILED_ONLY",
            "reversalTreatment": "SEPARATE", "reentryWindow": "PT30M",
            "baselinePolicy": "PRIOR_PERIOD_SAME_INSTRUMENT_DIRECTION", "metricMinimums": fixture.METRIC_MINIMUMS,
            "findingMinimums": fixture.FINDING_MINIMUMS}


def json_schema(node):
    """An OpenAPI 3.0 schema as JSON Schema, where null is a type of its own."""
    if isinstance(node, list):
        return [json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    converted = {name: json_schema(value) for name, value in node.items() if name != "nullable"}
    return {"anyOf": [converted, {"type": "null"}]} if node.get("nullable") is True else converted


def response_schemas(document):
    """The success schema of each analysis operation in the public contract."""
    components = json_schema(document["components"])
    schemas = {}
    for path in document["paths"].values():
        for operation in path.values():
            name = operation.get("operationId") if isinstance(operation, dict) else None
            if name in OPERATIONS:
                success = "202" if name == ADMIT else "200"
                schema = operation["responses"][success]["content"]["application/json"]["schema"]
                schemas[name] = {**json_schema(schema), "components": components}
    require(set(schemas) == set(OPERATIONS), "CONTRACT_OPERATION_MISSING")
    return schemas


def finished(state):
    """Whether nothing is left to do for a Run: its result is published and acknowledged, or it failed."""
    return state["run"] == "FAILED" or (state["run"] == "COMPLETED" and state["ack"] == "ACKED")


class AnalysisAcceptance(NormalizationWorkerAcceptance):
    analysis_selected = False

    # -- fixture --------------------------------------------------------------------------------------------

    def import_files(self):
        return fixture.import_files(SYMBOL)

    def initialize(self):
        super().initialize()
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        go = self.args.go_path / "migrations"
        analysis = sorted((go / "analysis").glob("*.sql"))
        require(any(path.name.startswith("0015_") for path in analysis), "ANALYSIS_MIGRATION_MISSING")
        # The Record guard precedes the Run catalog that uses it; the pointer of the latest analysis comes last.
        files = [auth / "member-authority-analysis-admit-candidate.sql",
                 go / "tradingrecord/0011_run_identity_guard.sql", *analysis,
                 go / "tradingrecord/0012_latest_analysis_run.sql",
                 # The two public deletions that change what the evidence may show.
                 auth / "member-authority-source-artifact-delete-candidate.sql",
                 auth / "member-authority-book-delete-candidate.sql",
                 go / "tradingrecord/0002_book_deletion_parents.sql",
                 go / "tradingrecord/0008_raw_artifact_deletion_details.sql",
                 go / "tradingrecord/0009_raw_deletion_normalization_inventory.sql",
                 go / "tradingrecord/0010_import_session_deletion.sql",
                 # Not a migration of Go yet: the deletion of a Book also lists the runs of a later reprocessing.
                 self.args.go_path / "engineering/sql/book-deletion-inventory/reprocessing.sql"]
        columns = ",".join(f"{operation.column}=TRUE" for operation in OPERATIONS.values())
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
INSERT INTO trading_review_snowflake_nodes VALUES ({RESULT_NODE},-1,0);
UPDATE auth_authority_callers SET {columns},artifact_delete_allowed=TRUE,book_delete_allowed=TRUE,
    revision=revision+1 WHERE caller_id='core-api';
COMMIT;""")
        self.evidence["analysisMigrationFiles"] = [path.name for path in files]

    def configure(self):
        vectors = self.args.integration_path / "fixtures/trading-review/analysis-admission-v1/analysis-admission-keys-v1.json"
        self.version_set = json.loads(vectors.read_text(encoding="utf-8-sig"))["analyticsVersionSet"]["value"]
        super().configure()
        self.input_root = self.directory / "analysis-input"
        self.input_root.mkdir(mode=0o700)
        self.input_key = self.raw_key("analysis-input-key")
        self.input_secret = self.raw_key("analysis-grant-secret")
        version_file = self.directory / "analytics-version-set.json"
        private_write(version_file, self.version_set)
        self.go_env.update(TRADING_REVIEW_ANALYSIS_VERSION_SET_FILE=str(version_file),
                           TRADING_REVIEW_ANALYSIS_TIMEZONE_DATABASE_VERSION="2025a",
                           TRADING_REVIEW_ANALYSIS_MAX_TRADES=str(MAX_TRADES))
        self.go_config.update(
            analysisReadEnabled=True, analysisAdmissionEnabled=True, analysisInputGrantsEnabled=True,
            importArtifactDeleteEnabled=True, bookDeleteEnabled=True,
            analysisInputGrantSettings={"root": str(self.input_root), "keyFile": str(self.input_key),
                                        "keyVersion": KEY_VERSION, "secretFile": str(self.input_secret),
                                        "baseURL": self.go_origin, "maxConcurrent": 2, "downloadTimeout": "5s"})
        self.go_config["callers"][0].update({operation.permission: True for operation in OPERATIONS.values()},
                                            deleteArtifactAllowed=True, deleteBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.analysis_port = free_port()
        self.analysis_worker_settings = {
            "INPUT_ROOT": str(self.input_root), "WORKSPACE_ROOT": str(self.workspace), "KEY_FILE": str(self.input_key),
            "KEY_VERSION": KEY_VERSION, "GRANT_SECRET_FILE": str(self.input_secret), "GRANT_BASE_URL": self.go_origin,
            "COMPUTE_ORIGIN": self.compute_origin, "COMPUTE_CA_FILE": str(self.directory / "root-ca.pem"),
            "SNOWFLAKE_NODE": str(RESULT_NODE), **WORKER_INTERVALS}
        for name in ("staging", "objects", "workspaces/control", "workspaces/data"):
            (self.core_raw / name).mkdir(parents=True, exist_ok=True)
        self.raw_worker_settings = {
            "CORE_RAW_ROOT": str(self.core_raw), "GO_RAW_ROOT": str(self.go_raw),
            "STORAGE_ID": self.go_config["importArtifactUploadSettings"]["storageId"],
            "CORE_WORKSPACE_ROOT": str(self.core_raw / "workspaces"), "COMPUTE_ORIGIN": self.compute_origin,
            "COMPUTE_CA_FILE": str(self.directory / "root-ca.pem"), "POLL_INTERVAL": "500ms"}
        self.core_settings.update({"trading-review.import-artifact-delete-proxy.enabled": True,
                                   "trading-review.book-delete-proxy.enabled": True})
        self.schemas = self.contract_schemas()
        self.evidence.update(
            coreMode="ordinary-main-go-analysis",
            analyticsVersionSet="value of the fixed admission vector; not an approved set",
            analyticsVersionSetHash=self.version_set["versionSetHash"], maxTradesOfThisRun=MAX_TRADES)
        self.evidence.pop("resultVersionPin")

    def contract_schemas(self):
        import yaml

        document = yaml.safe_load((self.args.context_path / "openapi/core-api.yaml").read_text(encoding="utf-8-sig"))
        return response_schemas(document)

    def build(self):
        super().build()
        for name in (Path(__file__).name, "trading_analysis_fixture.py", "owner_query_normalization_worker_e2e.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    # -- processes ------------------------------------------------------------------------------------------

    def start_core(self, label, *, analysis, **selection):
        self.analysis_selected = analysis
        self.core_settings.update(
            {f"trading-review.{operation.setting}.enabled": analysis for operation in OPERATIONS.values()})
        super().start_core(label, **selection)

    def expected_schedulers(self, compute):
        selected = int(self.analysis_selected)
        return {**super().expected_schedulers(compute), "AnalysisProxyHeadersFilter": selected,
                **{operation.controller: selected for operation in OPERATIONS.values()}}

    def extra_compute_environment(self):
        return {"REFINVEST_TRADING_ANALYTICS_IMPLEMENTATION_DIGEST": self.version_set["implementationDigest"],
                "REFINVEST_TRADING_IDENTITY_KEY": fixture.IDENTITY_KEY}

    def start_analysis_worker(self):
        env = worker_environment(self.go_env, database_url=self.go_env["TRADING_REVIEW_DATABASE_URL"],
                                 address=f"127.0.0.1:{self.analysis_port}", settings=self.analysis_worker_settings,
                                 api_key=self.api_key, mode="analysis", prefix=WORKER_PREFIX, connections=9)
        self.analysis_ready = f"http://127.0.0.1:{self.analysis_port}/readyz"
        self.analysis_worker = self.start("go-analysis-worker", [str(self.args.go_worker_binary)], env, self.analysis_ready)

    def start_analytics_worker(self):
        self.analytics_worker = self.start_compute_worker(
            "compute-analytics-worker",
            "from refinvest.app.trading_analytics_worker import trading_analytics_worker_main; trading_analytics_worker_main()")

    def start_raw_deletion_worker(self):
        port = free_port()
        env = worker_environment(self.go_env, database_url=self.go_env["TRADING_REVIEW_DATABASE_URL"],
                                 address=f"127.0.0.1:{port}", settings=self.raw_worker_settings, api_key=self.api_key,
                                 mode="raw-artifact-deletion", prefix="TRADING_REVIEW_RAW_ARTIFACT_DELETE_")
        self.raw_worker = self.start("go-raw-deletion-worker", [str(self.args.go_worker_binary)], env,
                                     f"http://127.0.0.1:{port}/readyz")

    # -- public requests ------------------------------------------------------------------------------------

    def path(self, name, **identifiers):
        return OPERATIONS[name].path.format(**{**self.identifiers, **identifiers})

    def call(self, name, status=None, code=None, *, query="", **request):
        """One relayed operation. A success has the shape of the public contract."""
        operation = OPERATIONS[name]
        identifiers = {key: request.pop(key) for key in ("run", "metric", "unit", "book", "revision") if key in request}
        if name == ADMIT:
            request = {"key": "fixture.analysis.rejected", "json": {"analysisConfig": analysis_config()}, **request}
        success = 202 if name == ADMIT else 200
        response = self.public(operation.method, self.path(name, **identifiers) + query, status or success, code, **request)
        require(response.headers.get("Cache-Control") == "no-store", "ANALYSIS_CACHE_POLICY_" + name)
        if response.status_code == success:
            self.assert_contract(name, response.json())
        return response

    def assert_contract(self, name, body):
        from jsonschema import Draft202012Validator

        problems = [f"{'/'.join(map(str, error.absolute_path))}: {error.validator}"
                    for error in Draft202012Validator(self.schemas[name]).iter_errors(body)]
        self.evidence.setdefault("contractProblems", {}).setdefault(name, []).extend(problems[:5])
        require(problems == [], "RESPONSE_DIFFERS_FROM_CONTRACT_" + name)

    def admit(self, key, config, **options):
        return self.call(ADMIT, key=key, json={"analysisConfig": config, **options}).json()

    # -- durable state --------------------------------------------------------------------------------------

    def analysis_rows(self):
        """Everything an admission may write, so that a refused request can be shown to write nothing."""
        return self.sql("""
SELECT concat_ws(':', (SELECT count(*) FROM trading_analysis_run_identities), (SELECT count(*) FROM trading_analysis_runs),
  (SELECT count(*) FROM trading_analysis_dispatches), (SELECT count(*) FROM trading_analysis_run_keys),
  (SELECT count(*) FROM trading_analysis_results), (SELECT md5(coalesce(string_agg(r::text, '|' ORDER BY r.id), ''))
   FROM trading_analysis_runs r));""")

    def run_state(self, run):
        return json.loads(self.sql(f"""
SELECT json_build_object('run', r.status, 'stage', r.progress_stage, 'failure', r.failure_code, 'dispatch', d.status,
  'lastFailure', d.last_failure_code, 'inputsBound', (SELECT count(*) FROM trading_analysis_input_bindings b WHERE b.run_id=r.id),
  'job', d.job_id IS NOT NULL, 'result', (SELECT s.status FROM trading_analysis_results s WHERE s.run_id=r.id),
  'ack', (SELECT a.status FROM trading_analysis_result_acks a WHERE a.run_id=r.id))
FROM trading_analysis_runs r JOIN trading_analysis_dispatches d ON d.run_id=r.id WHERE r.id={run};"""))

    def watch(self, run, done, seconds=120):
        """Read the Run's rows until done; returns the last state and every distinct one on the way."""
        started, timeline = time.monotonic(), []
        while True:
            state = self.run_state(run)
            if not timeline or {k: v for k, v in timeline[-1].items() if k != "afterMs"} != state:
                timeline.append({"afterMs": round((time.monotonic() - started) * 1000), **state})
            if done(state) or time.monotonic() - started > seconds:
                return state, timeline
            time.sleep(0.2)

    def input_grants(self, run):
        return json.loads(self.sql(f"""
SELECT coalesce(json_object_agg(role, json_build_object('issued', issued, 'consumed', consumed)), '{{}}')
FROM (SELECT role, count(*) issued, count(consumed_at) consumed FROM trading_analysis_input_grants
      WHERE run_id={run} GROUP BY role) g;"""))

    def analytics_job(self, run):
        with self.compute_connect() as connection:
            rows = connection.execute(
                "SELECT j.status, j.attempt_number, j.result_hash, p.payload_sha256, p.acknowledged_at IS NOT NULL "
                "FROM trading_analytics_jobs j LEFT JOIN trading_analytics_payloads p ON p.payload_id=j.terminal_payload_id "
                "WHERE j.core_analysis_run_id=%s", (str(run),)).fetchall()
        return [dict(zip(("status", "attempts", "resultHash", "payloadSha256", "acknowledged"), row)) for row in rows]

    def latest_analysis(self):
        return self.sql(f"SELECT latest_analysis_run_id FROM trading_books WHERE id={self.identifiers['book']};")

    # -- scenarios ------------------------------------------------------------------------------------------

    def unselected(self):
        """Go serves the nine operations, but this Core does not relay them."""
        hops = len(self.observations())
        for name, operation in OPERATIONS.items():
            request = {"key": "fixture.analysis.unselected", "json": {"analysisConfig": analysis_config()}} if name == ADMIT else {}
            self.public(operation.method, self.path(name), 404, **request)
        require(len(self.observations()) == hops, "UNSELECTED_RELAY_REACHED_GO")
        self.mark("core_without_the_nine_settings_serves_none_of_the_operations")

    def imported(self, label, version):
        """Import the trades into a Book of their own and publish them with the given normalization result version."""
        self.result_version = version
        self.go_config["importValidateSettings"]["resultVersionPin"] = RESULT_VERSION_PINS[version]
        self.restart_go("go-normalization-" + version.lower())
        session, self.artifacts = self.new_session(label)
        self.validate(session, "fixture.validate." + label)
        self.processed(label, label, session, "fixture.validate." + label)
        units = self.evidence["processed"][label]["publishedResult"]["reviewUnits"]
        require(units == len(fixture.TRADES), "IMPORTED_REVIEW_UNITS_" + str(units))
        return self.public("GET", f"/trading-import-sessions/{session}", 200).json()["createdLedgerRevisionId"]

    def refusals_before_a_run(self, v1_revision):
        before = self.analysis_rows()
        require(before.startswith("0:0:0:0:0:"), "ANALYSIS_ROWS_BEFORE_ADMISSION")
        self.call(ADMIT, 403, "CSRF_VALIDATION_FAILED", csrf=False)
        self.call(ADMIT, 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER)
        self.call(ADMIT, 404, "RESOURCE_NOT_FOUND", revision="00000000-0000-4000-8000-000000000999")
        self.mark("missing_csrf_foreign_member_and_absent_revision_admit_nothing")
        self.call(ADMIT, 422, "ANALYTICS_INPUT_UNAVAILABLE", revision=v1_revision)
        self.mark("a_revision_of_normalization_result_v1_cannot_be_analysed")
        body = {"analysisConfig": analysis_config(fixture.WIDER_PERIOD)}
        message = self.call(ADMIT, 422, "ANALYSIS_TRADE_COUNT_EXCEEDED", json=body).json()["message"]
        require("10건" in message and "9건" in message, "TRADE_LIMIT_MESSAGE")
        self.mark("a_period_with_more_trades_than_the_limit_is_refused_with_both_numbers")
        require(self.analysis_rows() == before, "REFUSED_ADMISSION_WROTE_ROWS")

    def not_available(self, run):
        """The six result reads of a Run in progress."""
        for name in RESULT_READS:
            body = self.call(name, 409, run=run).json()
            require(set(body) == {"code", "message", "traceId", "retryable"} and body["code"] == "RESULT_NOT_AVAILABLE"
                    and body["retryable"] is True and body["traceId"] == TRACE_ID, "RESULT_NOT_AVAILABLE_" + name)

    def admission(self):
        run = self.admit("fixture.analysis.first", analysis_config())
        self.identifiers["run"] = run["id"]
        require(run["status"] == "PENDING" and run["progressStage"] == "QUEUED"
                and run["ledgerRevisionId"] == self.identifiers["revision"]
                and run["tradingBookId"] == self.identifiers["book"]
                and run["analyticsVersionSet"] == self.version_set
                and run["analysisConfig"]["timezoneDatabaseVersion"] == "2025a", "ADMITTED_RUN")
        require(int(run["id"]) >> 12 & 1023 == NODE, "RUN_ID_NODE")
        self.mark("core_relays_an_admission_and_go_creates_one_pending_run")

        before = self.run_state(run["id"])
        time.sleep(IDLE_SECONDS)
        require(self.run_state(run["id"]) == before and before["dispatch"] == "PENDING"
                and self.analytics_job(run["id"]) == [] and self.input_grants(run["id"]) == {},
                "RUN_MOVED_WITHOUT_ANALYSIS_WORKER")
        self.not_available(run["id"])
        self.mark("without_the_go_analysis_worker_the_run_waits_and_its_result_is_not_available")
        return run["id"]

    def submitted(self, run):
        """The Go Worker prepares the inputs and creates the job while no Compute process calculates."""
        self.start_analysis_worker()
        state, timeline = self.watch(run, lambda s: s["run"] == "FAILED" or s["job"])
        self.evidence["submitted"] = {"state": state, "timeline": timeline}
        require(state["job"] and state["dispatch"] == "SUBMITTED" and state["inputsBound"] == 1,
                "RUN_NOT_SUBMITTED_" + str(state["lastFailure"]))
        time.sleep(IDLE_SECONDS)
        job = self.analytics_job(run)
        public = self.call("pollTradingAnalysisStatus", run=run).json()
        self.evidence["submitted"].update(job=job, publicStatus=public["status"], publicStage=public["progressStage"])
        require([row["status"] for row in job] == ["PENDING"] and public["status"] == "RUNNING", "SUBMITTED_JOB_STATE")
        self.not_available(run)
        self.mark("the_go_analysis_worker_prepares_the_inputs_and_creates_one_compute_job")

    def completed(self, label, run):
        state, timeline = self.watch(run, finished)
        job, grants = self.analytics_job(run), self.input_grants(run)
        stored = json.loads(self.sql(f"SELECT row_to_json(r) FROM (SELECT result_id::text, status, payload_sha256, result_hash, "
                                     f"evidence_hash FROM trading_analysis_results WHERE run_id={run}) r;") or "{}")
        self.evidence.setdefault("completed", {})[label] = {"state": state, "timeline": timeline, "job": job,
                                                            "inputGrants": grants, "stored": stored}
        self.checkpoint()
        require(state["run"] == "COMPLETED" and state["result"] == "PUBLISHED" and state["ack"] == "ACKED",
                f"ANALYSIS_{label}_{state['run']}_{state['failure'] or state['lastFailure']}")
        require(len(job) == 1 and job[0]["status"] == "COMPLETED" and job[0]["attempts"] == 1 and job[0]["acknowledged"],
                "ANALYTICS_JOB_" + label)
        require(grants == {role: {"issued": 1, "consumed": 1} for role in ("ledgerRevisionContent", "reconciliationManifest")},
                "ANALYSIS_INPUT_GRANTS_" + label)
        # What Go stored is the payload Compute kept, byte for byte.
        content = self.sql(f"SELECT encode(sha256(string_agg(content, ''::bytea ORDER BY ordinal)), 'hex') "
                           f"FROM trading_analysis_result_chunks WHERE run_id={run};")
        require(content == stored["payload_sha256"] == job[0]["payloadSha256"]
                and stored["result_hash"] == job[0]["resultHash"], "STORED_PAYLOAD_" + label)
        public = self.call("pollTradingAnalysisStatus", run=run).json()
        require(public["status"] == "COMPLETED" and public["progressStage"] == "TERMINAL"
                and public["resultId"] == stored["result_id"] and public["resultHash"] == stored["result_hash"]
                and public["evidenceHash"] == stored["evidence_hash"], "PUBLIC_COMPLETED_RUN_" + label)
        require(int(public["resultId"]) >> 12 & 1023 == RESULT_NODE, "RESULT_ID_NODE")
        return public

    def pages(self, name, size, **request):
        """Every item of a list, a page at a time, and its total."""
        items, page = [], 0
        while True:
            query = "&".join([*request.get("filters", ()), f"page={page}", f"size={size}"])
            body = self.call(name, query="?" + query).json()
            require(body["page"] == page and body["size"] == size, "PAGE_ECHO_" + name)
            items += body["items"]
            page += 1
            if page * size >= body["total"]:
                require(len(items) == body["total"], "PAGE_ITEMS_" + name)
                return items

    def review(self, run):
        review = self.call("getTradingReview").json()
        require(review["analysisRunId"] == run["id"] and review["resultHash"] == run["resultHash"]
                and review["evidenceHash"] == run["evidenceHash"] and review["createdAt"] == run["completedAt"]
                and review["analysisConfig"] == run["analysisConfig"] and review["findings"] == []
                and review["ledgerRevisionId"] == self.identifiers["revision"], "PUBLIC_REVIEW")
        metrics = {metric["id"]: metric for metric in review["metrics"]}
        require([metric["id"] for metric in review["metrics"]] == list(METRICS), "REVIEW_METRICS")
        expected = {REENTRY: (fixture.REENTRY, "ELIGIBLE"), EXPOSURE: (fixture.EXPOSURE, "INELIGIBLE_SAMPLE"),
                    HOLDING: (fixture.HOLDING, "ELIGIBLE")}
        self.evidence["metrics"] = {name: metric["values"] for name, metric in metrics.items()}
        for name, (values, eligibility) in expected.items():
            require(self.call("getBehaviorMetric", metric=name).json() == metrics[name], "METRIC_DIFFERS_FROM_REVIEW_" + name)
            wrong = fixture.differences(metrics[name]["values"], values)
            self.evidence.setdefault("metricDifferences", {})[name] = wrong
            require(wrong == [], "METRIC_VALUES_" + name)
            require(metrics[name]["status"] == "AVAILABLE" and metrics[name]["findingEligibility"] == eligibility,
                    "METRIC_STATUS_" + name)
        self.mark("review_and_the_three_metrics_have_the_values_worked_out_by_hand")

    def units(self):
        units = self.pages("listReviewUnits", 4)
        identifiers = [unit["id"] for unit in units]
        labels = {unit["id"]: fixture.label_of(unit) for unit in units}
        require(identifiers == sorted(identifiers) and
                sorted(labels.values()) == sorted(set(fixture.TRADES) - {fixture.OUTSIDE}), "REVIEW_UNIT_SET")
        wrong = [problem for unit in units for problem in fixture.unit_differences(unit)]
        self.evidence["reviewUnitDifferences"] = wrong
        require(wrong == [], "REVIEW_UNIT_FACTS")
        for unit in units:
            require(self.call("getReviewUnit", unit=unit["id"]).json() == unit, "REVIEW_UNIT_DIFFERS_FROM_LIST")
        subjects = self.pages("listReviewUnits", 20, filters=("metricId=" + REENTRY, "membershipRole=SUBJECT"))
        require({labels[unit["id"]] for unit in subjects} == fixture.LOSSES, "REENTRY_SUBJECTS")
        outside = self.sql(f"SELECT string_agg(review_unit_id, ',') FROM trading_ledger_review_units "
                           f"WHERE revision_id='{self.identifiers['revision']}' AND NOT review_unit_id = "
                           f"ANY(string_to_array('{','.join(identifiers)}', ','));")
        require(outside and "," not in outside, "REVIEW_UNIT_OUTSIDE_THE_PERIOD")
        self.call("getReviewUnit", 404, "RESOURCE_NOT_FOUND", unit=outside)
        first = json.loads(self.sql(
            f"SELECT json_object_agg(review_unit_id, action) FROM (SELECT DISTINCT ON (review_unit_id) review_unit_id, "
            f"allocation_json->>'action' AS action FROM trading_ledger_allocations "
            f"WHERE revision_id='{self.identifiers['revision']}' ORDER BY review_unit_id, allocation_id COLLATE \"C\") a;"))
        stored = {labels[unit]: action for unit, action in first.items() if unit in labels}
        self.evidence["firstStoredAllocation"] = stored
        # Without this the Metrics could be right by luck while Compute takes the first stored allocation for the opening.
        require({stored[entry] for _, entry in fixture.PAIRS} == {"CLOSE"}, "RELATED_ENTRIES_STORED_OPENING_FIRST")
        self.mark("review_units_are_the_nine_trades_of_the_period_and_the_tenth_is_not_found")
        self.identifiers["unit"] = identifiers[0]
        return labels

    def pairs(self, run, labels):
        pairs = self.pages("listExposureChangePairs", 2)
        observed = {(labels[pair["lossId"]], labels[pair["entryId"]]): pair for pair in pairs}
        wrong = {"/".join(key): fixture.differences(observed.get(key, {}), values) for key, values in fixture.PAIRS.items()}
        self.evidence["pairs"] = {"/".join(key): pair for key, pair in observed.items()}
        self.evidence["pairDifferences"] = wrong
        require(set(observed) == set(fixture.PAIRS) and not any(wrong.values()), "PAIR_VALUES")
        keys = [(pair["lossId"], pair["entryId"], pair["currency"]) for pair in pairs]
        require(keys == sorted(keys), "PAIR_ORDER")
        stored = json.loads(self.sql(f"SELECT json_agg(pair_json::json ORDER BY ordinal) FROM trading_analysis_result_pairs "
                                     f"WHERE run_id={run};"))
        require(stored == pairs, "PAIRS_DIFFER_FROM_THE_STORED_ROWS")
        self.call("listExposureChangePairs", 400, "REQUEST_INVALID", metric=HOLDING)
        self.mark("pairs_have_the_values_worked_out_by_hand_page_by_page")

    # -- evidence -------------------------------------------------------------------------------------------

    def unit_evidence(self, unit, size):
        """The whole evidence of a review unit, read a page of allocations at a time."""
        whole, page = None, 0
        while True:
            response = self.call(EVIDENCE, unit=unit, query=f"?page={page}&size={size}")
            require(not any(text in response.text for text in self.withheld), "EVIDENCE_SHOWS_A_WITHHELD_VALUE")
            body = response.json()
            require((body["page"], body["size"], body["total"]) == (page, size, 2)
                    and len(body["items"]) == min(size, 2 - page * size), "EVIDENCE_PAGE")
            items = body["items"]
            around = {name: value for name, value in body.items() if name not in ("items", "page", "size")}
            require(whole is None or {**whole, "items": None} == {**around, "items": None}, "EVIDENCE_AROUND_THE_PAGES")
            whole = {**around, "items": (whole["items"] if whole else []) + items}
            page += 1
            if page * size >= body["total"]:
                return whole

    def all_evidence(self, labels, raw):
        """The evidence of every unit, compared with the uploaded rows; raw is the state of each uploaded file."""
        found = {unit: self.unit_evidence(unit, 100) for unit in labels}
        wrong = [problem for unit, label in labels.items()
                 for problem in fixture.evidence_differences(label, found[unit], self.uploaded, self.artifacts, raw)]
        self.evidence.setdefault("evidenceDifferences", []).append(wrong)
        require(wrong == [], "EVIDENCE_DIFFERS_FROM_THE_UPLOADED_ROWS")
        return found

    def drill_down(self, run, labels):
        """Every trade of the result down to the CSV rows it came from."""
        self.uploaded = self.import_files()
        rows = {role: fixture.source_rows(content) for role, content in self.uploaded.items()}
        stored = self.sql("SELECT string_agg(object_key, ',') FROM trading_source_artifacts;").split(",")
        self.withheld = [value for row in rows["TRADE_HISTORY"] for name, value in row.cells.items()
                         if name in fixture.WITHHELD] + stored
        found = self.all_evidence(labels, {role: ("AVAILABLE", True) for role in self.uploaded})
        retained = [row for evidence in found.values() for row in fixture.snapshots(evidence)]
        outside = {row.number for name, row in fixture.rows_of(fixture.OUTSIDE, self.uploaded).items() if name != "POSITION"}
        expected = [("TRADE_HISTORY", row.number) for row in rows["TRADE_HISTORY"] if row.number not in outside] + [
            ("POSITION_HISTORY", row.number) for row in rows["POSITION_HISTORY"][:-1]]
        require(sorted((row["artifactRole"], row["sourceRowNumber"]) for row in retained) == sorted(expected),
                "EVIDENCE_ROWS_OF_THE_PERIOD")
        aliases = [row[name] for row in retained for name in ("maskedTradeId", "maskedOrderId") if row[name]]
        require(len(set(aliases)) == len(aliases) == 4 * len(labels), "MASKED_IDS_ARE_NOT_ONE_TO_ONE")
        # Context defines one of the two hashes. Which one is sent is recorded, and it must be the same for every row.
        by_number = {(role, row.number): row for role in rows for row in rows[role]}
        kinds = {kind for row in retained for kind, value in fixture.row_hashes(
            by_number[row["artifactRole"], row["sourceRowNumber"]], row["dialect"]).items() if value == row["sourceRowHash"]}
        self.evidence["sourceRowHashOf"] = sorted(kinds)
        require(len(kinds) == 1, "SOURCE_ROW_HASH_DEFINITION")
        self.evidence["evidenceExample"] = found[self.identifiers["unit"]]
        self.mark("evidence_leads_each_of_the_nine_trades_to_its_own_uploaded_rows")

        for unit, evidence in found.items():
            require(evidence["analysisRunId"] == run and evidence["reviewUnitId"] == unit
                    and evidence["ledgerRevisionId"] == self.identifiers["revision"], "EVIDENCE_IDENTITY")
            identifiers = [item["allocationId"] for item in evidence["items"]]
            require(identifiers == sorted(identifiers), "EVIDENCE_ORDER")
            require(self.unit_evidence(unit, 1) == evidence, "EVIDENCE_DEPENDS_ON_THE_PAGE_SIZE")
        unit, evidence = next(iter(found.items()))
        beyond = self.call(EVIDENCE, unit=unit, query="?page=2&size=1").json()
        require(beyond == {**evidence, "items": [], "page": 2, "size": 1}, "EVIDENCE_BEYOND_THE_LAST_PAGE")
        require(self.call(EVIDENCE, unit=unit).json() == {**evidence, "page": 0, "size": 20}, "EVIDENCE_DEFAULT_PAGE")
        for query in ("?page=-1", "?size=101", "?metricId=" + REENTRY):
            self.call(EVIDENCE, 400, "REQUEST_INVALID", unit=unit, query=query)
        self.mark("evidence_pages_hold_whole_allocations_and_repeat_the_values_around_them")

        roles = {unit: set() for unit in labels}
        for metric in METRICS:
            for role in ROLES:
                listed = {item["id"] for item in self.pages("listReviewUnits", 20, filters=("metricId=" + metric,
                                                                                         "membershipRole=" + role))}
                for unit in listed:
                    roles[unit].add((metric, role))
                expected = fixture.MEMBERS.get((metric, role))
                require(expected is None or {labels[unit] for unit in listed} == expected, f"MEMBERS_{metric}_{role}")
        for unit, evidence in found.items():
            members = evidence["memberships"]
            require({(member["metricId"], member["role"]) for member in members} == roles[unit]
                    and all((member["exclusionReason"] is not None) == (member["role"] == "EXCLUDED") for member in members
                            if member["role"] in ("SUBJECT", "EXCLUDED")), "EVIDENCE_MEMBERSHIPS_" + labels[unit])
        self.mark("evidence_names_every_role_the_filtered_lists_give_the_trade")
        outside_unit = self.sql(f"SELECT review_unit_id FROM trading_ledger_review_units WHERE revision_id="
                                f"'{self.identifiers['revision']}' AND NOT review_unit_id = "
                                f"ANY(string_to_array('{','.join(labels)}', ','));")
        self.call(EVIDENCE, 404, "RESOURCE_NOT_FOUND", unit=outside_unit)
        self.mark("evidence_of_the_trade_outside_the_period_is_not_found")
        return found

    def raw_deletion(self, labels, before):
        """The owner deletes the uploaded fills: what was kept of them stays, and says that the file is gone."""
        artifact = self.artifacts["TRADE_HISTORY"]
        locator = self.sql(f"SELECT object_key FROM trading_source_artifacts WHERE id={artifact};")
        stored = self.go_raw / locator
        require(locator and stored.is_file(), "UPLOADED_FILE_NOT_STORED")
        request = self.public("DELETE", "/trading-source-artifacts/" + artifact, 202, key="fixture.raw-delete").json()
        position = ("AVAILABLE", True)
        pending = self.all_evidence(labels, {"TRADE_HISTORY": ("AVAILABLE", False), "POSITION_HISTORY": position})
        require(stored.is_file(), "UPLOADED_FILE_GONE_BEFORE_THE_WORKER")
        self.start_raw_deletion_worker()
        deadline = time.monotonic() + 60
        while request["state"] not in ("COMPLETED", "FAILED") and time.monotonic() < deadline:
            time.sleep(0.25)
            request = self.public("GET", "/trading-deletion-requests/" + request["id"], 200).json()
        self.evidence["rawDeletion"] = {name: request[name] for name in ("state", "requestedScope", "objectPurgeStatus")}
        require(request["state"] == "COMPLETED" and not stored.exists(), "UPLOADED_FILE_NOT_DELETED")
        after = self.all_evidence(labels, {"TRADE_HISTORY": ("DELETED", False), "POSITION_HISTORY": position})
        kept = [fixture.without_raw_state(found) for found in (before, pending, after)]
        require(kept[0] == kept[1] == kept[2], "EVIDENCE_CHANGED_WITH_THE_RAW_FILE")
        self.mark("evidence_survives_the_deletion_of_the_uploaded_file_and_says_it_is_gone")

    def reads_during(self, name, change, refusal):
        """Read one evidence page over and over while change commits: every answer is the whole page or the refusal, and
        after change has returned only the refusal."""
        import requests

        path = self.path(EVIDENCE)
        page = self.call(EVIDENCE).json()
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

    def races(self):
        block = "UPDATE auth_member_access SET allowed={},revision=revision+1 WHERE member_id=" + MEMBER + ";"
        try:
            self.reads_during("MEMBER_BLOCK", lambda: self.sql(block.format("FALSE")), "403 MEMBER_ACCESS_DENIED")
        finally:
            self.sql(block.format("TRUE"))
        self.call(EVIDENCE)
        self.mark("a_member_blocked_during_reads_gets_whole_pages_before_and_none_after")
        self.reads_during("BOOK_DELETION", lambda: self.public(
            "DELETE", "/trading-books/" + self.identifiers["book"], 202, key="fixture.book-delete"), "410 RESOURCE_DELETED")
        for name in RESULT_READS:
            self.call(name, 410, "RESOURCE_DELETED")
        self.mark("a_book_deleted_during_reads_gives_whole_pages_before_and_none_after")

    def replays(self, run):
        before = self.analysis_rows()
        same = self.admit("fixture.analysis.first", analysis_config())
        offset = self.admit("fixture.analysis.first", analysis_config(fixture.PERIOD_WITH_OFFSET), publishAsLatest=True)
        require(same == offset == run, "REPLAY_IS_NOT_THE_COMPLETED_RUN")
        self.call(ADMIT, 409, "IDEMPOTENCY_PAYLOAD_CONFLICT", key="fixture.analysis.first",
                  json={"analysisConfig": analysis_config(timezone="Asia/Seoul")})
        require(self.analysis_rows() == before, "REPLAY_WROTE_ROWS")
        self.mark("the_same_key_returns_the_run_and_another_request_with_it_conflicts")
        joined = self.admit("fixture.analysis.joined", analysis_config())
        require(joined == run and self.sql("SELECT count(*) FROM trading_analysis_runs;") == "1", "NEW_KEY_DID_NOT_JOIN")
        self.mark("a_new_key_with_the_same_analysis_joins_the_completed_run")

    def second_run(self, first):
        require(self.latest_analysis() == first["id"], "LATEST_ANALYSIS_AFTER_FIRST")
        admitted = self.admit("fixture.analysis.second", analysis_config(timezone="Asia/Seoul"), publishAsLatest=False)
        require(admitted["id"] != first["id"], "SECOND_RUN_JOINED_THE_FIRST")
        second = self.completed("second", admitted["id"])
        require(self.latest_analysis() == first["id"], "LATEST_ANALYSIS_MOVED")
        runs = self.pages("listTradingAnalysisRuns", 1)
        require(runs == [second, first], "RUN_LIST")
        self.mark("a_second_run_admitted_while_the_workers_run_completes_and_keeps_the_latest_analysis")

    def access(self):
        """Who may call each operation, checked after a result exists so that every one could answer."""
        before = self.analysis_rows()
        replay = {"key": "fixture.analysis.first", "json": {"analysisConfig": analysis_config()}}
        arguments = {name: replay if name == ADMIT else {} for name in OPERATIONS}
        for name, operation in OPERATIONS.items():
            if name != ADMIT:
                self.request(self.path(name), 401, "AUTHENTICATION_REQUIRED", authenticate=False)
            self.call(name, 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER, **arguments[name])
        self.mark("unauthenticated_reads_are_401_and_another_member_finds_nothing")

        names = list(OPERATIONS)
        for name, following in zip(names, names[1:] + names[:1]):
            column = OPERATIONS[name].column
            self.sql(f"UPDATE auth_authority_callers SET {column}=FALSE,revision=revision+1 WHERE caller_id='core-api';")
            try:
                self.call(name, 403, "MEMBER_ACCESS_DENIED", **arguments[name])
                self.call(following, **arguments[following])
            finally:
                self.sql(f"UPDATE auth_authority_callers SET {column}=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.mark("core_authority_is_decided_for_each_operation_alone")

        for label, denied in (("even", names[::2]), ("odd", names[1::2])):
            config = copy.deepcopy(self.go_config)
            config["callers"][0].update({OPERATIONS[name].permission: False for name in denied})
            self.restart_go("go-denies-" + label, config)
            for name in names:
                expected = (502, "UPSTREAM_SERVICE_ERROR") if name in denied else (None, None)
                self.call(name, *expected, **arguments[name])
        self.mark("go_caller_permission_is_decided_for_each_operation_alone")

        self.stop(self.go_process)
        for name in names:
            self.call(name, 502, "UPSTREAM_SERVICE_ERROR", **arguments[name])
        self.start_go("go-after-outage")
        for name in names:
            self.call(name, **arguments[name])
        require(self.analysis_rows() == before, "ACCESS_CHECKS_WROTE_ROWS")
        self.mark("an_absent_go_api_is_502_for_every_operation_and_all_recover")

    def quiet(self):
        """Every process is still there, and no Go process wrote a credential to its log."""
        for ready, process in ((self.worker_ready, self.go_worker), (self.analysis_ready, self.analysis_worker)):
            response = self.session.get(ready, timeout=(2, 3))
            require(response.status_code == 200 and process.poll() is None, "GO_WORKER_NOT_READY")
        require(self.compute_worker.poll() is None and self.analytics_worker.poll() is None, "COMPUTE_WORKER_EXITED")
        self.evidence["goAnalysisWorkerLogProblems"] = self.log_problems(self.analysis_worker)
        self.evidence["goApiLogProblems"] = self.log_problems(self.go_process)
        self.evidence["coreLogProblems"] = self.core_problems()
        for log in self.directory.glob("go*.log"):
            text = log.read_text(encoding="utf-8", errors="replace")
            require(not any(secret in text for secret in self.secrets)
                    and re.search(r"-grants/[A-Za-z0-9_-]{16}", text) is None, "CREDENTIAL_IN_LOG_" + log.stem)
        hops = self.observations()
        require(all(hop["parent"].startswith("00-" + TRACE_ID + "-") and hop["parent"] != TRACE_PARENT
                    and not hop["baggagePresent"] for hop in hops), "TRACE_PROPAGATION")
        self.evidence["authorityHops"] = len(hops)
        require(self.sql(f"SELECT count(*) FROM trading_analysis_runs WHERE owner_member_id<>{MEMBER};") == "0",
                "UNEXPECTED_RUN_OWNER")
        self.mark("workers_stay_ready_and_go_logs_hold_no_credential")

    def scenarios(self):
        self.cache_policy = {}
        self.identifiers = {"revision": "00000000-0000-4000-8000-000000000999", "run": "1", "book": BOOKS["live"],
                            "metric": EXPOSURE, "unit": "unit"}
        self.start_core("core-analysis-unselected", relay=True, compute=self.core_switch, storage="separate", analysis=False)
        self.start_go("go")
        self.unselected()
        self.stop(self.core_process)
        self.start_core("core-analysis-selected", relay=True, compute=self.core_switch, storage="separate", analysis=True)

        self.start_compute()
        self.start_go_worker()
        v1_revision = self.imported("pending", "V1")
        self.identifiers["revision"] = self.imported("live", "V2")
        self.mark("the_trades_are_imported_and_normalized_with_result_v1_and_v2")

        self.refusals_before_a_run(v1_revision)
        run = self.admission()
        self.submitted(run)
        self.start_analytics_worker()
        first = self.completed("first", run)
        self.mark("compute_calculates_and_go_publishes_and_acknowledges_the_result")
        self.review(first)
        labels = self.units()
        self.pairs(run, labels)
        evidence = self.drill_down(run, labels)
        self.replays(first)
        self.second_run(first)
        self.access()
        self.raw_deletion(labels, evidence)
        self.races()
        self.quiet()

    def cleanup(self):
        result = self.evidence["result"]
        super().cleanup()
        root = getattr(self, "input_root", None)
        if root is not None and root.is_dir():
            require(root.resolve().parent == self.directory.resolve() and self.evidence.get("ownedSchemaRemoved"),
                    "ANALYSIS_INPUT_CLEANUP_SCOPE")
            target = str(root.resolve())
            shutil.rmtree("\\\\?\\" + target if os.name == "nt" else target)
            self.evidence["ownedRawStorageAndKeysRemoved"].append(root.name)
        for name in ("input_key", "input_secret"):
            path = getattr(self, name, None)
            if path is not None and path.is_file():
                path.unlink()
                self.evidence["ownedRawStorageAndKeysRemoved"].append(path.name)
        self.evidence["result"] = result
        self.checkpoint()
