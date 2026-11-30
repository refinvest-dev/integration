"""Run the selected CreateAccount route through the ordinary Core and Go entrypoints."""
import hashlib
import json
from pathlib import Path

from owner_query_e2e import MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_main_e2e import MainServiceAcceptance

PATH = "/trading-accounts"
NODE = 23
BODY = {"venue": "BINANCE", "displayName": "  신규 계정 😀  "}


class AccountCreateAcceptance(MainServiceAcceptance):
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        super().initialize()
        source = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-account-create-candidate.sql"
        self.sql(f"""
BEGIN;
{source.read_text(encoding="utf-8-sig")}
UPDATE auth_authority_callers SET account_create_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
CREATE TABLE trading_review_snowflake_nodes(
  node_id smallint PRIMARY KEY CHECK(node_id BETWEEN 0 AND 1023),
  last_millisecond bigint NOT NULL CHECK(last_millisecond BETWEEN -1 AND 2199023255551),
  sequence integer NOT NULL CHECK(sequence BETWEEN 0 AND 4095),
  CHECK(last_millisecond >= 0 OR sequence=0)
);
INSERT INTO trading_review_snowflake_nodes VALUES({NODE},-1,0);
COMMIT;
""")
        self.evidence["memberFenceSourceSha256"] = hashlib.sha256(source.read_bytes()).hexdigest()

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, accountCreateEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, createAccountAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.account-create-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-account-create", snowflakeNode=NODE,
                             topology="Core Main -> Go Main -> TLS observer -> Core Main",
                             fixtureWriterOnly=True)

    def record_sources(self):
        super().record_sources()
        source = Path(__file__)
        self.evidence["accountCreateHarnessSha256"] = hashlib.sha256(source.read_bytes()).hexdigest()

    def post(self, key, *, body=BODY, status=201, code=None, authenticate=True, csrf=True):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json", "traceparent": TRACE_PARENT, "Idempotency-Key": key,
            "baggage": "private=must-not-propagate", "X-Owner-ID": "9007199254740994",
            "X-RefInvest-User-Delegation": "browser-forged", "Authorization": "Bearer browser-forged",
        }
        cookies = ["REFINVEST_ACCESS_TOKEN=" + self.browser_token()] if authenticate else []
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf",
                                      headers={"Cookie": "; ".join(cookies)}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "ACCOUNT_CREATE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookies.append("XSRF-TOKEN=" + token)
        headers["Cookie"] = "; ".join(cookies)
        response = self.session.post(self.core_origin + PATH, data=raw, headers=headers,
                                     allow_redirects=False, timeout=(3, 15))
        require(response.status_code == status, "ACCOUNT_CREATE_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "ACCOUNT_CREATE_CACHE_POLICY")
        if code:
            error = response.json()
            require(set(error) == {"code", "message", "traceId", "retryable"} and
                    error["code"] == code and error["traceId"] == TRACE_ID, "ACCOUNT_CREATE_ERROR_CONTRACT")
        return response

    def count_mappings(self):
        return self.sql("SELECT count(*) FROM trading_idempotency WHERE operation_id='createTradingAccount';")

    def allocated_id(self):
        return self.sql("SELECT (last_millisecond<<22)|(node_id::bigint<<12)|sequence::bigint "
                        f"FROM trading_review_snowflake_nodes WHERE node_id={NODE};")

    def scenarios(self):
        self.inspect_beans()
        self.post("security-off", csrf=False, status=403)
        self.post("security-off", authenticate=False, status=401)
        require(self.count_mappings() == "0" and not self.observations(), "UNAUTHENTICATED_WRITE_REACHED_GO")
        self.mark("browser_login_csrf_and_no_store")

        created = self.post("fixture.same-key").json()
        identity = created["id"]
        require(type(identity) is str and identity.isascii() and identity.isdecimal() and not identity.startswith("0") and
                0 < int(identity) <= (1 << 63)-1 and identity == self.allocated_id(), "ACCOUNT_CREATE_DURABLE_SNOWFLAKE")
        require(set(created) == {"id", "venue", "displayName", "status", "createdAt"} and
                created["displayName"] == BODY["displayName"] and created["status"] == "ACTIVE",
                "ACCOUNT_CREATE_DTO_OR_INPUT")
        require(self.sql("SELECT count(*) FROM trading_accounts a JOIN trading_idempotency i ON i.resource_id=a.id "
                         f"WHERE a.id={identity} AND a.owner_member_id={MEMBER} AND i.owner_member_id={MEMBER} "
                         "AND i.operation_id='createTradingAccount' AND i.request_key='fixture.same-key';") == "1",
                "ACCOUNT_CREATE_OWNER_OR_MAPPING")
        self.mark("ordinary_mains_created_with_member_revision_and_durable_snowflake")

        self.sql(f"UPDATE trading_accounts SET status='ARCHIVED' WHERE id={identity};")
        recovered = self.post("fixture.same-key").json()
        require(recovered == dict(created, status="ARCHIVED") and self.allocated_id() == identity,
                "ACCOUNT_CREATE_REPLAY_ALLOCATED_OR_DRIFTED")
        self.post("fixture.same-key", body=dict(BODY, displayName="changed"), status=409, code="IDEMPOTENCY_PAYLOAD_CONFLICT")
        self.mark("replay_current_metadata_and_key_conflict")

        self.sql("UPDATE auth_authority_callers SET account_create_allowed=FALSE,revision=revision+1 WHERE caller_id='core-api';")
        self.post("fixture.denied", status=403, code="MEMBER_ACCESS_DENIED")
        self.sql("UPDATE auth_authority_callers SET account_create_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.post("fixture.same-key", status=403, code="MEMBER_ACCESS_DENIED")
        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        require(self.count_mappings() == "1" and self.allocated_id() == identity, "DENIAL_CAUSED_WRITE_OR_FALLBACK")
        self.mark("deny_write_operation_and_member_revocation_without_legacy_fallback")

        # Only this disposable namespace owns the prepared allocator row.
        self.sql(f"DELETE FROM trading_review_snowflake_nodes WHERE node_id={NODE};")
        require(self.post("fixture.same-key").json() == recovered, "REPLAY_REQUIRED_ALLOCATOR")
        self.post("fixture.no-allocator", status=503, code="TRADING_REVIEW_UNAVAILABLE")
        require(self.count_mappings() == "1" and self.allocated_id() == "", "ALLOCATOR_AUTO_PROVISIONED_OR_CLAIM_PERSISTED")
        self.mark("missing_allocator_preserves_replay_and_rejects_new_write")

        self.sql(f"UPDATE trading_accounts SET status='DELETION_PENDING',deletion_generation=1 WHERE id={identity};")
        self.post("fixture.same-key", body=dict(BODY, displayName="changed"), status=410, code="RESOURCE_DELETED")
        self.mark("current_deletion_precedes_fingerprint_conflict")

        observations = self.observations()
        require(len(observations) == 8 and all(r["parent"].startswith("00-" + TRACE_ID + "-") and
                r["parent"] != TRACE_PARENT and not r["baggagePresent"] for r in observations),
                "ACCOUNT_CREATE_AUTHORITY_CALLS_OR_TRACE")
        require(self.count_mappings() == "1" and self.sql("SELECT count(*) FROM trading_accounts;") == "3",
                "ACCOUNT_CREATE_DUPLICATE_OR_FALLBACK")
        self.mark("authority_checked_once_per_request_with_child_trace")

        self.trigger_shutdown()
        require(self.core_process.wait(timeout=15) == 0, "ACCOUNT_CREATE_CORE_SHUTDOWN_FAILED")
        self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE application_name='{self.schema}-core';",
                       "0", "ACCOUNT_CREATE_CORE_PRIMARY_NOT_CLOSED")
        self.mark("ordinary_core_graceful_shutdown_released_primary_connections")
