"""Explicit retry of a failed ImportSession (ADR-110): browser request, Core relay, Go admission, Worker and real Compute.

The first Runs fail because the real Compute has room for one job, which a third Session holds, until the Go Worker has used
up its attempts. Compute gets more room and its worker only after the retry was admitted, so the published Revision can come
from the retried Run alone.
The run uses a disposable schema and turns on settings that are off by default; it is not an operational activation.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
from pathlib import Path
import secrets
import time

import owner_query_contract as contract
from owner_query_e2e import MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_import_validate_e2e import BOOKS, OTHER_MEMBER
from owner_query_normalization_worker_e2e import NormalizationWorkerAcceptance

OPERATION = "retryTradingImportSession"
SETTING = "trading-review.import-retry-proxy.enabled"
ABSENT = "1"
MAX_ATTEMPTS = 5
# Compute reads the job of its first start with the second one's keys.
COMPUTE_KEYS = ("REFINVEST_TRADING_IDENTITY_KEY", "REFINVEST_TRADING_MASKING_KEY", "REFINVEST_TRADING_REVIEW_PAYLOAD_KEY")
# What a retry must take over from the failed Run.
SAME_INPUT = ("input_json", "input_identity_json", "input_fingerprint", "target_version_set_json", "instrument_terms_json",
              "data_policy_version", "result_schema_version", "result_hash_specification_version", "deletion_generation")


def one_run(answers):
    """Whether concurrent answers all show the Session that one admitted Run is validating."""
    return len(answers) > 1 and all(status == 202 and state == "VALIDATING" for _, status, state in answers)


class ImportRetryAcceptance(NormalizationWorkerAcceptance):
    retry_selected = False
    compute_room = 1
    compute_keys = {}

    # -- fixture --------------------------------------------------------------------------------------------

    def initialize(self):
        super().initialize()
        candidate = (self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
                     / "member-authority-import-retry-candidate.sql")
        self.sql("BEGIN;\n" + candidate.read_text(encoding="utf-8-sig") + """
UPDATE auth_authority_callers SET import_retry_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
COMMIT;""")

    def configure(self):
        super().configure()
        self.go_config["importRetryEnabled"] = True
        self.go_config["callers"][0]["retryImportAllowed"] = True
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.schema_of_success = contract.read_schemas(self.args.context_path, {OPERATION: 202})[OPERATION]
        self.evidence["coreMode"] = "ordinary-main-go-import-retry"

    def build(self):
        super().build()
        for name in (Path(__file__).name, "owner_query_contract.py", "owner_query_normalization_worker_e2e.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    # -- processes ------------------------------------------------------------------------------------------

    def start_core(self, label, *, retry, **selection):
        self.retry_selected = retry
        self.core_settings[SETTING] = retry
        super().start_core(label, **selection)

    def expected_schedulers(self, compute):
        selected = int(self.retry_selected)
        return {**super().expected_schedulers(compute), "ImportRetryProxyController": selected,
                "ImportRetryProxyHeadersFilter": selected, "LegacyTradingImportRetryController": 1 - selected}

    def extra_compute_environment(self):
        return {**self.compute_keys, "REFINVEST_TRADING_REVIEW_ACTIVE_JOB_LIMIT": str(self.compute_room),
                # Compute asks for 30s by default, which only makes the refused attempts slower.
                "REFINVEST_TRADING_REVIEW_CAPACITY_RETRY_AFTER_SECONDS": "1"}

    def start_compute(self):
        self.compute_api = len(self.children)
        super().start_compute()

    def start_compute_worker(self, name, code):
        # Without its worker the full Compute keeps the one job it accepted.
        return super().start_compute_worker(name, code) if self.compute_room > 1 else None

    def enlarge_compute(self, room):
        """Compute reads its job limit when it starts."""
        self.stop(self.children[self.compute_api])
        self.compute_keys = {name: self.compute_env[name] for name in COMPUTE_KEYS}
        self.compute_room = room
        self.start_compute()

    # -- public requests ------------------------------------------------------------------------------------

    def retry(self, session_id, key, status=202, code=None, **request):
        response = self.public("POST", f"/trading-import-sessions/{session_id}/retry", status, code, key=key, **request)
        require(response.headers.get("Cache-Control") == "no-store", "RETRY_CACHE_POLICY")
        if status == 202:
            body = response.json()
            problems = contract.problems(self.schema_of_success, body)
            self.evidence.setdefault("contractProblems", []).extend(problems[:5])
            require(problems == [] and body["id"] == session_id, "RETRY_RESPONSE_DIFFERS_FROM_CONTRACT")
        return response

    def refused(self, name, session_id, status, code, *, key="fixture.retry.refused", **request):
        before = self.retry_state(session_id)
        self.retry(session_id, key, status, code, **request)
        require(self.retry_state(session_id) == before, "REFUSED_RETRY_CHANGED_STATE_" + name)

    def needs_upload(self, name, session_id, code):
        """The 410 that also tells the owner what to do and when it was decided."""
        before = self.retry_state(session_id)
        body = self.retry(session_id, "fixture.retry." + name, 410).json()
        require(set(body) == {"code", "message", "traceId", "retryable", "userAction", "occurredAt"} and body["code"] == code
                and body["userAction"] == "REUPLOAD_REQUIRED" and body["retryable"] is False and body["traceId"] == TRACE_ID,
                "RETRY_GUIDANCE_" + name)
        require(self.retry_state(session_id) == before, "REFUSED_RETRY_CHANGED_STATE_" + name)

    # -- durable state --------------------------------------------------------------------------------------

    def retry_state(self, session_id):
        return self.sql(f"""
SELECT (SELECT md5(to_jsonb(s)::text) FROM trading_import_sessions s WHERE id={session_id})
  ||':'||(SELECT count(*) FROM trading_normalization_runs)||':'||(SELECT count(*) FROM trading_normalization_attempts)
  ||':'||(SELECT count(*) FROM trading_normalization_dispatches)||':'||(SELECT count(*) FROM trading_normalization_audit)
  ||':'||(SELECT count(*) FROM trading_idempotency WHERE operation_id='{OPERATION}');""")

    def runs(self, session_id):
        return self.rows("trading_normalization_runs", f"import_session_id={session_id}", "t.created_at")

    def session_row(self, session_id):
        return self.rows("trading_import_sessions", f"id={session_id}")[0]

    def await_session(self, session_id, status, seconds):
        self.await_sql(f"SELECT status FROM trading_import_sessions WHERE id={session_id};", status,
                       "SESSION_NOT_" + status, seconds=seconds)

    # -- scenarios ------------------------------------------------------------------------------------------

    def failed_sessions(self):
        """Two Sessions whose Runs fail in the Go Worker because another job fills Compute."""
        first, _ = self.new_session("pending")
        self.refused("received", first, 409, "RESOURCE_STATE_CONFLICT")
        holder, _ = self.new_session("separate")
        self.validate(holder, "fixture.validate.separate")
        self.start_compute()
        self.start_go_worker()
        self.await_sql(f"SELECT status FROM trading_normalization_runs WHERE import_session_id={holder};", "SUBMITTED",
                       "COMPUTE_NOT_FILLED", seconds=30)
        self.validate(first, "fixture.validate.pending")
        body = self.retry(first, "fixture.retry.joined").json()
        require(body["status"] == "VALIDATING" and len(self.runs(first)) == 1, "RETRY_DURING_VALIDATION_MADE_A_RUN")
        self.mark("a_received_session_is_refused_and_one_being_validated_is_returned_without_a_run")

        second, _ = self.new_session("live")
        self.validate(second, "fixture.validate.live")
        failures = {}
        for session_id in (first, second):
            self.await_session(session_id, "PROCESSING_FAILED", 150)
            row, runs = self.session_row(session_id), self.runs(session_id)
            dispatch = self.rows("trading_normalization_dispatches", f"run_id='{runs[0]['id']}'")[0]
            failures[session_id] = {"code": row["failure_code"], "retryable": row["failure_retryable"],
                                    "dispatchAttempts": dispatch["attempt_count"]}
            require(row["failure_retryable"] is True and dispatch["attempt_count"] == MAX_ATTEMPTS
                    and [run["status"] for run in runs] == ["TERMINAL_FAILURE"], "FIRST_RUN_FAILURE")
        self.stop(self.go_worker)
        self.evidence["firstFailures"] = list(failures.values())
        self.mark("a_full_compute_uses_up_the_attempts_and_both_sessions_fail_retryably")
        return first, second

    def rejections(self, session_id):
        self.refused("missing_csrf", session_id, 403, "CSRF_VALIDATION_FAILED", csrf=False)
        self.refused("foreign_member", session_id, 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER)
        self.public("POST", f"/trading-import-sessions/{ABSENT}/retry", 404, "RESOURCE_NOT_FOUND", key="fixture.retry.absent")
        hops = len(self.observations())
        self.refused("body", session_id, 400, "REQUEST_INVALID", json={})
        self.refused("query", session_id, 400, "REQUEST_INVALID", params={"force": "true"})
        self.public("POST", f"/trading-import-sessions/0{session_id}/retry", 400, "REQUEST_INVALID", key="fixture.retry.spelling")
        require(len(self.observations()) == hops, "INVALID_RETRY_REACHED_GO")
        self.mark("csrf_foreign_absent_and_malformed_retries_admit_nothing")

        member = f"auth_member_access SET allowed=%s,revision=revision+1 WHERE member_id={MEMBER};"
        caller = "auth_authority_callers SET import_retry_allowed=%s,revision=revision+1 WHERE caller_id='core-api';"
        for name, change in {"member_blocked": member, "caller_grant_revoked": caller}.items():
            self.sql("UPDATE " + change % "FALSE")
            try:
                self.refused(name, session_id, 403, "MEMBER_ACCESS_DENIED")
            finally:
                self.sql("UPDATE " + change % "TRUE")
        self.mark("a_blocked_member_and_a_revoked_retry_grant_are_403_and_admit_nothing")

        faults = {
            "service-credential": lambda c: c["callers"][0].update(credentials=[secrets.token_urlsafe(32)]),
            "retry-permission": lambda c: c["callers"][0].update(retryImportAllowed=False),
        }
        for name, mutate in faults.items():
            faulty = copy.deepcopy(self.go_config)
            mutate(faulty)
            self.restart_go("go-without-" + name, faulty)
            self.refused(name, session_id, 502, "UPSTREAM_SERVICE_ERROR")
        self.stop(self.go_process)
        self.refused("go_unavailable", session_id, 502, "UPSTREAM_SERVICE_ERROR")
        self.start_go("go-after-outage")
        self.mark("internal_refusals_and_an_absent_go_api_are_502_without_a_kotlin_fallback")

    def concurrent(self, session_id):
        """Two keys, each sent three times at once."""
        import requests

        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token()
        issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
        token = issued.cookies.get("XSRF-TOKEN")
        headers = {"Cookie": cookie + "; XSRF-TOKEN=" + token, "X-XSRF-TOKEN": token, "traceparent": TRACE_PARENT}

        def send(number):
            key = f"fixture.retry.{number % 2}"
            response = requests.post(self.core_origin + f"/trading-import-sessions/{session_id}/retry", timeout=(3, 20),
                                     headers={**headers, "Idempotency-Key": key}, verify=self.session.verify,
                                     proxies={"http": "", "https": ""})
            body = response.json()
            return key, response.status_code, body.get("status") or body.get("code")

        with ThreadPoolExecutor(6) as pool:
            answers = list(pool.map(send, range(6)))
        self.evidence["concurrentAnswers"] = sorted(answers)
        require(one_run(answers), "CONCURRENT_RETRY_ANSWERS")
        runs = self.runs(session_id)
        require(len(runs) == 2, "CONCURRENT_RETRY_RUNS")
        failed, retried = runs
        require(failed["status"] == "TERMINAL_FAILURE" and retried["status"] == "DISPATCH_PENDING"
                and retried["retry_of_run_id"] == failed["id"] and retried["current_attempt"] == 1
                and retried["compute_job_id"] is None and retried["attempt_token"] != failed["attempt_token"], "RETRIED_RUN")
        changed = [name for name in SAME_INPUT if failed[name] != retried[name]]
        require(changed == [], "RETRY_CHANGED_THE_INPUT " + ",".join(changed))
        row = self.session_row(session_id)
        require(row["active_normalization_run_id"] == retried["id"] and row["failure_code"] is None
                and row["failure_retryable"] is None, "RETRIED_SESSION")
        audit = [event["event"] for event in self.rows("trading_normalization_audit", f"run_id='{retried['id']}'", "t.id")]
        require(audit == ["EXPLICIT_RETRY"], "RETRY_AUDIT")
        self.mark("concurrent_retries_with_two_keys_make_one_run_of_the_same_input")
        return retried["id"]

    def published(self, session_id, run_id):
        self.enlarge_compute(room=20)
        self.start_go_worker()
        deadline = time.monotonic() + 150
        while self.session_row(session_id)["status"] == "VALIDATING" and time.monotonic() < deadline:
            time.sleep(0.5)
        self.await_sql(f"SELECT status FROM trading_normalization_ack_dispatches WHERE run_id='{run_id}';", "ACKNOWLEDGED",
                       "RETRIED_RUN_NOT_ACKNOWLEDGED", seconds=30)
        failed, retried = self.runs(session_id)
        row = self.session_row(session_id)
        revisions = [r["run_id"] for r in self.rows("trading_ledger_revisions", f"trading_book_id={BOOKS['pending']}")]
        jobs = {name: self.compute_jobs(run["id"]) for name, run in (("failed", failed), ("retried", retried))}
        self.evidence["afterRetry"] = {"session": row["status"], "runs": [failed["status"], retried["status"]],
                                       "computeJobs": jobs, "grants": self.grants(session_id)}
        require(row["status"] == "ACCEPTED" and row["created_ledger_revision_id"] is not None
                and [failed["status"], retried["status"]] == ["TERMINAL_FAILURE", "PUBLISHED"], "RETRIED_RUN_NOT_PUBLISHED")
        require(revisions == [run_id] and jobs["failed"] == [] and [job["status"] for job in jobs["retried"]] == ["COMPLETED"],
                "REVISION_SOURCE")
        self.mark("the_go_worker_and_real_compute_publish_the_retried_run_and_only_that_run")

        for key in ("fixture.retry.0", "fixture.retry.1"):
            require(self.retry(session_id, key).json()["status"] == "ACCEPTED", "REPLAY_AFTER_PUBLICATION")
        self.refused("accepted", session_id, 409, "RESOURCE_STATE_CONFLICT", key="fixture.retry.new")
        require(len(self.runs(session_id)) == 2, "REPLAY_MADE_A_RUN")
        self.mark("both_keys_replay_the_accepted_session_and_a_new_key_is_refused")

    def raw_is_gone(self, session_id):
        artifacts = f"UPDATE trading_source_artifacts SET %s WHERE import_session_id={session_id};"
        self.sql(artifacts % "retention_status='DELETED',object_key=NULL,wrapped_dek=NULL")
        self.needs_upload("deleted", session_id, "SOURCE_ARTIFACT_DELETED")
        self.sql(artifacts % "raw_expires_at=now()-interval '1 second'")
        self.needs_upload("expired", session_id, "SOURCE_ARTIFACT_EXPIRED")
        self.mark("a_failed_session_without_its_raw_files_is_410_and_asks_for_another_upload")

    def scenarios(self):
        self.cache_policy = {}
        self.start_core("core-retry-unselected", retry=False, relay=True, compute=self.core_switch, storage="separate")
        self.stop(self.core_process)
        self.start_core("core-retry-selected", retry=True, relay=True, compute=self.core_switch, storage="separate")
        self.mark("the_retry_relay_is_selected_by_its_own_setting_and_replaces_the_kotlin_controller")
        self.start_go("go")
        first, second = self.failed_sessions()
        self.rejections(first)
        run_id = self.concurrent(first)
        self.published(first, run_id)
        self.raw_is_gone(second)
        problems = self.log_problems(self.go_process)
        self.evidence["goApiLogProblems"], self.evidence["goWorkerLogProblems"] = problems, self.log_problems(self.go_worker)
        self.evidence["coreLogProblems"] = self.core_problems()
