"""Run the Book creation relay through ordinary Core and Go entrypoints."""
import hashlib
import json
from pathlib import Path

from owner_query_e2e import ACCOUNT, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_main_e2e import MainServiceAcceptance

NODE = 24
BODY = {"displayName": "  신규 Book 😀  ", "productFamily": "LINEAR_PERPETUAL", "positionMode": "ONE_WAY",
        "settlementAsset": "USDT", "reviewTimezone": "Asia/Seoul"}


class BookCreateAcceptance(MainServiceAcceptance):
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        super().initialize()
        source = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-book-create-candidate.sql"
        self.sql(f"""
BEGIN;
{source.read_text(encoding="utf-8-sig")}
UPDATE auth_authority_callers SET book_create_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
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
        self.go_config.update(metadataEnabled=False, bookCreateEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, createBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.book-create-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-book-create", snowflakeNode=NODE, fixtureWriterOnly=True)

    def record_sources(self):
        super().record_sources()
        self.evidence["bookCreateHarnessSha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def post(self, key, *, parent=ACCOUNT, body=BODY, status=201, code=None, authenticate=True, csrf=True):
        headers = {
            "Content-Type": "application/json", "traceparent": TRACE_PARENT, "Idempotency-Key": key,
            "baggage": "private=must-not-propagate", "X-Owner-ID": "9007199254740994",
            "X-RefInvest-User-Delegation": "browser-forged", "Authorization": "Bearer browser-forged",
        }
        cookies = ["REFINVEST_ACCESS_TOKEN=" + self.browser_token()] if authenticate else []
        if csrf:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": "; ".join(cookies)}, timeout=(3, 6))
            token = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(token), "BOOK_CREATE_CSRF_NOT_ISSUED")
            headers["X-XSRF-TOKEN"] = token
            cookies.append("XSRF-TOKEN=" + token)
        headers["Cookie"] = "; ".join(cookies)
        response = self.session.post(f"{self.core_origin}/trading-accounts/{parent}/books",
                                     data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers,
                                     allow_redirects=False, timeout=(3, 15))
        require(response.status_code == status, "BOOK_CREATE_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "BOOK_CREATE_CACHE_POLICY")
        if code:
            error = response.json()
            require(set(error) == {"code", "message", "traceId", "retryable"} and
                    error["code"] == code and error["traceId"] == TRACE_ID, "BOOK_CREATE_ERROR_CONTRACT")
        return response

    def count_mappings(self):
        return self.sql("SELECT count(*) FROM trading_idempotency WHERE operation_id='createTradingBook';")

    def allocated_id(self):
        return self.sql("SELECT (last_millisecond<<22)|(node_id::bigint<<12)|sequence::bigint "
                        f"FROM trading_review_snowflake_nodes WHERE node_id={NODE};")

    def scenarios(self):
        self.inspect_beans()
        self.post("fixture.security-off", csrf=False, status=403)
        self.post("fixture.security-off", authenticate=False, status=401)
        require(self.count_mappings() == "0" and not self.observations(), "UNAUTHENTICATED_BOOK_WRITE_REACHED_GO")
        self.mark("browser_login_csrf_and_no_store")

        response = self.post("fixture.book-key")
        created = response.json()
        identity = created["id"]
        require(type(identity) is str and identity.isascii() and identity.isdecimal() and not identity.startswith("0") and
                0 < int(identity) <= (1 << 63)-1 and identity == self.allocated_id(), "BOOK_CREATE_DURABLE_SNOWFLAKE")
        require(set(created) == {"id", "tradingAccountId", "venue", "productFamily", "positionMode", "settlementAsset",
                                 "reviewTimezone", "status", "createdAt"} and
                created["tradingAccountId"] == ACCOUNT and created["venue"] == "BINANCE" and created["status"] == "ACTIVE" and
                all(created[key] == BODY[key] for key in ("productFamily", "positionMode", "settlementAsset", "reviewTimezone")),
                "BOOK_CREATE_DTO_OR_INPUT")
        require(self.sql("SELECT count(*) FROM trading_books b JOIN trading_idempotency i ON i.resource_id=b.id "
                         f"WHERE b.id={identity} AND b.account_id={ACCOUNT} AND b.owner_member_id={MEMBER} AND i.owner_member_id={MEMBER} "
                         "AND i.operation_id='createTradingBook' AND i.request_key='fixture.book-key';") == "1",
                "BOOK_CREATE_PARENT_OWNER_OR_MAPPING")
        require(self.sql(f"SELECT encode(convert_to(display_name,'UTF8'),'hex') FROM trading_books WHERE id={identity};") ==
                BODY["displayName"].encode("utf-8").hex(), "BOOK_CREATE_NAME_BYTES")
        self.mark("ordinary_mains_created_with_member_revision_and_durable_snowflake")

        require(self.post("fixture.book-key").content == response.content and self.allocated_id() == identity,
                "BOOK_CREATE_REPLAY_ALLOCATED_OR_DRIFTED")
        self.post("fixture.book-key", body=dict(BODY, displayName="changed"), status=409, code="IDEMPOTENCY_PAYLOAD_CONFLICT")
        self.post("fixture.foreign", parent="202", status=404, code="RESOURCE_NOT_FOUND")
        self.post("fixture.timezone", body=dict(BODY, reviewTimezone="Fixture/Unknown"), status=422, code="REVIEW_TIMEZONE_INVALID")
        self.mark("replay_key_conflict_foreign_parent_and_timezone")

        self.sql("UPDATE auth_authority_callers SET book_create_allowed=FALSE,revision=revision+1 WHERE caller_id='core-api';")
        self.post("fixture.denied", status=403, code="MEMBER_ACCESS_DENIED")
        self.sql("UPDATE auth_authority_callers SET book_create_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.post("fixture.book-key", status=403, code="MEMBER_ACCESS_DENIED")
        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        require(self.count_mappings() == "1" and self.allocated_id() == identity, "BOOK_DENIAL_CAUSED_WRITE_OR_FALLBACK")
        self.mark("deny_book_operation_and_revalidate_member_for_replay")

        self.sql(f"DELETE FROM trading_review_snowflake_nodes WHERE node_id={NODE};")
        require(self.post("fixture.book-key").content == response.content, "BOOK_REPLAY_REQUIRED_ALLOCATOR")
        self.post("fixture.no-allocator", status=503, code="TRADING_REVIEW_UNAVAILABLE")
        require(self.count_mappings() == "1" and self.allocated_id() == "", "BOOK_ALLOCATOR_AUTO_PROVISIONED_OR_CLAIM_PERSISTED")
        self.mark("book_replay_works_without_allocator")

        self.sql(f"UPDATE trading_accounts SET status='DELETION_PENDING',deletion_generation=1 WHERE id={ACCOUNT};")
        self.post("fixture.book-key", body=dict(BODY, displayName="changed"), status=410, code="RESOURCE_DELETED")
        self.mark("deleted_parent_precedes_key_conflict")

        observations = self.observations()
        require(len(observations) == 10 and all(r["parent"].startswith("00-" + TRACE_ID + "-") and
                r["parent"] != TRACE_PARENT and not r["baggagePresent"] for r in observations), "BOOK_AUTHORITY_CALLS_OR_TRACE")
        require(self.count_mappings() == "1" and self.sql("SELECT count(*) FROM trading_books;") == "3", "BOOK_DUPLICATE_OR_FALLBACK")
        self.mark("authority_checked_once_per_request_with_child_trace")

        self.trigger_shutdown()
        require(self.core_process.wait(timeout=15) == 0, "BOOK_CREATE_CORE_SHUTDOWN_FAILED")
        self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE application_name='{self.schema}-core';",
                       "0", "BOOK_CREATE_CORE_PRIMARY_NOT_CLOSED")
        self.mark("ordinary_core_graceful_shutdown_released_primary_connections")
