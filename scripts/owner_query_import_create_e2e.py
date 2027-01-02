"""Exercise the ADR-091 relay through ordinary Core and Go on a disposable schema."""
import hashlib
import json
from pathlib import Path

from owner_query_e2e import BOOK, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_fleet_relay import FleetRelay
from owner_query_main_e2e import MainServiceAcceptance

NODE = 37
BODY = {"sourceTimezone": "Asia/Seoul", "reviewTimezone": "UTC", "declaredPositionMode": "ONE_WAY",
        "clientRequestReference": "  import 😀  "}


class ImportCreateAcceptance(MainServiceAcceptance):
    relay = None
    import_relay_role = "import-create"
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        super().initialize()
        fence = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-import-create-candidate.sql"
        migrations = self.args.go_path / "migrations"
        nodes = migrations / "platform/0001_snowflake_nodes.sql"
        pins = migrations / "tradingrecord/0013_import_pin_origins.sql"
        self.sql(f"""
BEGIN;
{fence.read_text(encoding="utf-8-sig")}
UPDATE auth_authority_callers SET import_create_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
{nodes.read_text(encoding="utf-8-sig")}
{pins.read_text(encoding="utf-8-sig")}
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0);
COMMIT;
""")

    def configure(self):
        super().configure()
        self.relay = FleetRelay(self.import_relay_role, self.directory / "root-ca.pem", self.directory / "observer-cert.pem",
                                self.directory / "observer-key.pem")
        self.relay.targets.register("go-a", self.go_origin)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False, "trading-review.import-create-proxy.enabled": True})
        self.update_core_environment()
        core = self.directory / "core-runtime.json"
        snapshot = json.loads(core.read_text(encoding="utf-8"))
        snapshot["goOrigin"] = self.relay.origin
        private_write(core, snapshot)

        sample = self.args.go_path / "scripts/testdata/import-pin-supply"
        artifacts = self.directory / "import-pins"
        artifacts.mkdir(mode=0o700)
        for kind in ("release", "manifest", "evidence", "terms"):
            content = (sample / (kind + ".json")).read_bytes()
            (artifacts / (hashlib.sha256(content).hexdigest() + ".json")).write_bytes(content)
        evidence = json.loads((sample / "evidence.json").read_bytes())
        expected = json.loads((sample / "expected.json").read_bytes())
        approval = self.directory / "pin-approval.json"
        binding = {key: evidence[key] for key in ("profileID", "policy", "versionSetJSON", "termsSnapshot", "supportReportSha256")}
        private_write(approval, {"schemaVersion": 1, "approvalID": "synthetic-integration-v1", "expectedReleaseSha256": expected["releaseSha256"],
                                 "buildBindings": evidence["buildBindings"], "approvedBindings": [binding]})
        self.go_env.update(TRADING_REVIEW_IMPORT_PIN_DIRECTORY=str(artifacts), TRADING_REVIEW_IMPORT_PIN_APPROVAL_FILE=str(approval),
                           TRADING_REVIEW_IMPORT_PIN_EXPECTED_RELEASE_SHA256=expected["releaseSha256"], TRADING_REVIEW_IMPORT_PIN_PREPARE_TIMEOUT="5s")
        self.go_config.update(metadataEnabled=False, importCreateEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s",
                              importCreateSettings={**expected["actualBuilds"], "replayProbeTimeout": "1s"})
        self.go_config["callers"][0].update(readAllowed=False, createImportAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)

    def post(self, key, *, body=None, status=201, code=None, authenticate=True, csrf=True, parent=BOOK):
        headers = {"Content-Type": "application/json", "Idempotency-Key": key, "traceparent": TRACE_PARENT,
                   "X-Owner-ID": "9007199254740994", "baggage": "private=fixture", "Authorization": "Bearer browser-forged",
                   "X-RefInvest-User-Delegation": "browser-forged"}
        cookies = ["REFINVEST_ACCESS_TOKEN=" + self.browser_token()] if authenticate else []
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": "; ".join(cookies)}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "IMPORT_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookies.append("XSRF-TOKEN=" + token)
        headers["Cookie"] = "; ".join(cookies)
        wire = json.dumps(BODY, ensure_ascii=False).encode("utf-8") if body is None else body
        response = self.session.post(f"{self.core_origin}/trading-books/{parent}/imports", data=wire, headers=headers,
                                     allow_redirects=False, timeout=(3, 15))
        require(response.status_code == status, "IMPORT_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "IMPORT_PUBLIC_CACHE_POLICY")
        if code:
            error = response.json()
            require(set(error) == {"code", "message", "traceId", "retryable"} and error["code"] == code and
                    error["traceId"] == TRACE_ID and error["retryable"] == (status in (502, 503, 504)), "IMPORT_ERROR_ENVELOPE")
        return response

    def scenarios(self):
        self.relay.targets.confirm("go-a")
        self.relay.targets.select("go-a")
        self.inspect_beans()
        probe = self.relay.import_probe

        self.post("fixture.csrf", csrf=False, status=403, code="CSRF_VALIDATION_FAILED")
        self.post("fixture.auth", authenticate=False, status=401, code="AUTHENTICATION_REQUIRED")
        self.post("fixture.strict", body=json.dumps(dict(BODY, clientRequestReference="😀" * 101), ensure_ascii=False).encode(),
                  status=400, code="REQUEST_INVALID")
        require(probe.started_requests() == 0, "REJECTED_IMPORT_REACHED_GO")
        self.mark("browser_auth_csrf_and_input_rejected_before_go")

        key = "fixture.import-create"
        probe.arm_drop()
        self.post(key, status=502, code="UPSTREAM_SERVICE_ERROR")
        first = probe.snapshot()
        require(probe.started_requests() == 1 and len(first) == 1 and first[0]["replyDropped"] and first[0]["upstreamStatus"] == 201,
                "CORE_IMPORT_RETRIED_OR_DID_NOT_COMMIT")
        identity = self.sql("SELECT resource_id FROM trading_idempotency WHERE operation_id='createTradingImportSession';")
        require(identity.isascii() and identity.isdecimal() and 0 < int(identity) < (1 << 63) and (int(identity) >> 12) & 1023 == NODE,
                "GO_IMPORT_ID_NOT_DURABLE_SNOWFLAKE")
        require(self.sql(f"SELECT count(*) FROM trading_import_sessions WHERE id={identity} AND owner_member_id={MEMBER} AND trading_book_id={BOOK};") == "1",
                "IMPORT_OWNER_OR_BOOK_MISMATCH")
        self.mark("go_commit_response_lost_without_core_retry_or_fallback")

        self.sql(f"UPDATE trading_import_sessions SET status='VALIDATING',validation_started_at=created_at WHERE id={identity};")
        response = self.post(key)
        data = response.json()
        records = probe.snapshot()
        require(probe.started_requests() == 2 and len(records) == 2 and
                records[0]["keySha256"] == records[1]["keySha256"] == hashlib.sha256(key.encode()).hexdigest() and
                records[0]["requestSha256"] == records[1]["requestSha256"] and not records[1]["replyDropped"] and
                records[1]["responseSha256"] == hashlib.sha256(response.content).hexdigest(), "IMPORT_RELAY_CHANGED_WIRE_OR_RETRIED")
        require(all(record["traceparent"].startswith("00-" + TRACE_ID + "-") and record["traceparent"] != TRACE_PARENT and
                    not record["baggagePresent"] and not record["ownerHeaderPresent"] for record in records), "IMPORT_RELAY_LEAKED_CALLER_INPUT")
        require(data["id"] == identity and data["tradingBookId"] == BOOK and data["status"] == "VALIDATING" and len(data) == 22,
                "IMPORT_REPLAY_DID_NOT_RETURN_CURRENT_ORIGINAL_SESSION")
        require(self.sql("SELECT (SELECT count(*) FROM trading_import_sessions)||':'||(SELECT count(*) FROM trading_idempotency)||':'||"
                         "(SELECT count(*) FROM trading_import_pin_origins)||':'||(SELECT count(*) FROM trading_import_pin_artifacts);") == "1:1:1:3",
                "IMPORT_REPLAY_DUPLICATED_WRITES")
        self.mark("same_key_recovers_current_original_session_and_preserves_go_bytes")

        self.post("fixture.foreign", parent="302", status=404, code="RESOURCE_NOT_FOUND")
        self.post("fixture.version", body=json.dumps(dict(BODY, dataPolicyVersion="unsupported-fixture")).encode(), status=422, code="VERSION_UNAVAILABLE")
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.post(key, status=403, code="MEMBER_ACCESS_DENIED")
        require(len(self.observations()) == 5, "IMPORT_CALLBACK_COUNT")
        self.mark("foreign_parent_unsupported_pin_and_current_member_denial")

        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        self.trigger_shutdown()
        require(self.core_process.wait(timeout=15) == 0, "IMPORT_CORE_SHUTDOWN_FAILED")
        self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE application_name='{self.schema}-core';",
                       "0", "IMPORT_CORE_PRIMARY_NOT_CLOSED")
        self.mark("core_graceful_shutdown_released_primary_connections")

    def cleanup(self):
        try:
            if self.relay is not None:
                probe = self.relay.import_probe
                self.evidence["importRelay"] = {
                    "started": probe.started_requests(),
                    "statuses": [record["upstreamStatus"] for record in probe.snapshot()],
                    "dropped": sum(record["replyDropped"] for record in probe.snapshot()),
                    "transport": self.relay.failure_observations(),
                }
                self.relay.close()
                self.evidence["importRelayStopped"] = True
        finally:
            super().cleanup()
