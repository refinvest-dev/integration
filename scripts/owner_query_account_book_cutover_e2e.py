"""Rehearse six Account and Book routes against one legacy PostgreSQL schema."""
from datetime import datetime
import hashlib
from pathlib import Path
import shutil

from core_migrations import core_migrations
from owner_query_account_create_e2e import BODY as ACCOUNT_BODY
from owner_query_book_create_e2e import BODY as BOOK_BODY
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_main_e2e import MainServiceAcceptance


ACCOUNTS = "/trading-accounts"
BOOKS = "/trading-books"
PAGE = "?page=0&size=20"
LEGACY_ACCOUNT_KEY = "fixture.cutover.legacy-account"
LEGACY_BOOK_KEY = "fixture.cutover.legacy-book"
NODE = 41
GO_WRITER = "trading-review-api"
FIXTURE = Path(__file__).parent / "fixtures/account-book-cutover.sql"


def book_collection(account_id):
    return f"{ACCOUNTS}/{account_id}/books"


def comparable(value):
    # Spring and Go can render the same PostgreSQL instant with different offsets or precision.
    if isinstance(value, list):
        return [comparable(item) for item in value]
    if isinstance(value, dict):
        return {name: datetime.fromisoformat(item) if name == "createdAt" else comparable(item)
                for name, item in value.items()}
    return value


class AccountBookCutoverAcceptance(MainServiceAcceptance):
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        self.create_schema()

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=True, accountListEnabled=True, bookListEnabled=True,
                              accountCreateEnabled=True, bookCreateEnabled=True,
                              snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(listAccountsAllowed=True, listBooksAllowed=True,
                                             createAccountAllowed=True, createBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.relay_settings = dict(self.settings)
        for capability in ("account-list", "book-list", "account-create", "book-create"):
            self.relay_settings[f"trading-review.{capability}-proxy.enabled"] = True

        for option in ("snapshot-file", "preparation-timeout", "drain-timeout"):
            self.settings.pop("trading-review.owner-query-runtime." + option)
        self.settings.update({"trading-review.owner-query-runtime.enabled": False,
                              "trading-review.owner-query-proxy.enabled": False,
                              "spring.flyway.enabled": True,
                              "spring.flyway.baseline-on-migrate": False,
                              "spring.flyway.clean-disabled": True,
                              "spring.flyway.default-schema": self.schema,
                              "spring.flyway.schemas": self.schema})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-account-book-cutover", snowflakeNode=NODE,
                             fixtureWriterOnly=True)

    def start_core(self, label):
        java = str(self.args.java or shutil.which("java") or "java")
        command = [java, "@" + str(self.directory / "core.args")]
        self.core_process = self.start(label, command, self.core_env, self.core_origin + "/actuator/health")

    def start_go(self, label):
        self.go_process = self.start(label, [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")

    def start_services(self):
        self.checkpoint("LEGACY_CORE_STARTUP_WITH_FLYWAY")
        self.start_core("legacy-core")
        self.checkpoint("LEGACY_SCHEMA_FIXTURE")
        expected = [path.name for path in core_migrations(self.args.core_path)]
        actual = self.sql("SELECT script FROM flyway_schema_history WHERE type='SQL' AND success "
                          "AND checksum IS NOT NULL ORDER BY installed_rank;").splitlines()
        require(actual == expected, "FLYWAY_DID_NOT_APPLY_EXACT_CORE_MIGRATIONS")
        self.history = self.history_digest()
        self.evidence["migrationFiles"] = actual
        self.seed_database()

        authority = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        sources = [authority / f"member-authority-{resource}-create-candidate.sql" for resource in ("account", "book")]
        sources.append(self.args.go_path / "migrations/platform/0001_snowflake_nodes.sql")
        sql = "\n".join(source.read_text(encoding="utf-8-sig") for source in [*sources, FIXTURE])
        self.sql(f"""
BEGIN;
{sql}
UPDATE auth_authority_callers SET account_create_allowed=TRUE, book_create_allowed=TRUE,
    book_list_allowed=TRUE, revision=revision+1 WHERE caller_id='core-api';
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0);
COMMIT;
""")
        harnesses = [Path(__file__), FIXTURE, Path(__file__).with_name("owner_query_account_create_e2e.py"),
                     Path(__file__).with_name("owner_query_book_create_e2e.py"), *sources]
        self.evidence["cutoverSources"] = {source.name: hashlib.sha256(source.read_bytes()).hexdigest() for source in harnesses}
        self.mark("core_flyway_applied_migrations_with_checksums")

    def public(self, label, path, expected, *, key=None, body=None, relay=True, error=None, method=None):
        headers = {"traceparent": TRACE_PARENT}
        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token()
        method = method or ("POST" if key is not None else "GET")
        if key is not None:
            issued = self.session.get(self.core_origin + "/auth/csrf", headers={"Cookie": cookie}, timeout=(3, 6))
            csrf = issued.cookies.get("XSRF-TOKEN") or self.session.cookies.get("XSRF-TOKEN")
            require(issued.status_code == 204 and bool(csrf), "CUTOVER_CSRF_NOT_ISSUED")
            cookie += "; XSRF-TOKEN=" + csrf
            headers.update({"Idempotency-Key": key, "X-XSRF-TOKEN": csrf})
        headers["Cookie"] = cookie
        response = self.session.request(method, self.core_origin + path, json=body, headers=headers,
                                        allow_redirects=False, timeout=(3, 15))
        require(response.status_code == expected, f"{label}_HTTP_{response.status_code}_EXPECTED_{expected}")
        if relay:
            require(response.headers.get("Cache-Control") == "no-store", label + "_CACHE_POLICY")
        result = response.json()
        if error is not None:
            require(set(result) == {"code", "message", "traceId", "retryable"} and
                    result["code"] == error and result["traceId"] == TRACE_ID, label + "_ERROR_CONTRACT")
        return result

    def read_routes(self, account_id, book_id):
        return {"ACCOUNT_GET": f"{ACCOUNTS}/{account_id}", "ACCOUNT_LIST": ACCOUNTS + PAGE,
                "BOOK_GET": f"{BOOKS}/{book_id}", "BOOK_LIST": book_collection(account_id) + PAGE}

    def read_all(self, routes, *, relay):
        return {label: self.public(label, path, 200, relay=relay) for label, path in routes.items()}

    def history_digest(self):
        return self.sql("SELECT md5(string_agg(row_to_json(h)::text, ',' ORDER BY installed_rank)) "
                        "FROM flyway_schema_history h;")

    def legacy_mappings(self):
        return self.sql(f"SELECT row_to_json(i)::text FROM trading_idempotency i WHERE owner_member_id={MEMBER} "
                        f"AND request_key IN ('{LEGACY_ACCOUNT_KEY}','{LEGACY_BOOK_KEY}') ORDER BY operation_id;")

    def allocator_id(self):
        return int(self.sql("SELECT (last_millisecond<<22)|(node_id::bigint<<12)|sequence::bigint "
                            f"FROM trading_review_snowflake_nodes WHERE node_id={NODE};"))

    def counts(self):
        return self.sql("SELECT (SELECT count(*) FROM trading_accounts), (SELECT count(*) FROM trading_books), "
                        "(SELECT count(*) FROM trading_idempotency), (SELECT count(*) FROM cutover_writes);")

    def writes(self):
        return self.sql("SELECT writer,relation_name,operation FROM cutover_writes ORDER BY 1,2,3;").splitlines()

    def require_writer(self, writes, writer):
        require({row.split("|")[0] for row in writes} == {writer}, "UNEXPECTED_COMMITTED_WRITER")
        for relation in ("trading_accounts", "trading_books", "trading_idempotency"):
            require(f"{writer}|{relation}|INSERT" in writes, "MISSING_COMMITTED_WRITE_" + relation)

    def install_go_schema(self):
        self.install_account_controls()

    def switch_writers(self):
        core_writer = self.schema + "-core"
        self.checkpoint("SINGLE_WRITER_SWITCH")
        self.trigger_shutdown()
        require(self.core_process.wait(timeout=20) == 0, "LEGACY_CORE_SHUTDOWN_FAILED")
        self.await_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                       f"AND application_name='{core_writer}';", "0", "LEGACY_CORE_DATABASE_DID_NOT_DISCONNECT")
        self.install_go_schema()
        self.sql("TRUNCATE cutover_writes;")
        self.settings = self.relay_settings
        self.update_core_environment()
        self.start_go("cutover-go")
        self.start_core("relay-core")
        self.inspect_beans()
        self.mark("legacy_core_exited_and_released_db_connections_before_go_started")

    def scenarios(self):
        self.checkpoint("LEGACY_CREATE_AND_READ")
        legacy_account = self.public("LEGACY_ACCOUNT_CREATE", ACCOUNTS, 201, key=LEGACY_ACCOUNT_KEY,
                                     body=ACCOUNT_BODY, relay=False)
        legacy_books = book_collection(legacy_account["id"])
        legacy_book = self.public("LEGACY_BOOK_CREATE", legacy_books, 201, key=LEGACY_BOOK_KEY,
                                  body=BOOK_BODY, relay=False)
        routes = self.read_routes(legacy_account["id"], legacy_book["id"])
        legacy_reads = self.read_all(routes, relay=False)
        require(legacy_reads["ACCOUNT_GET"]["id"] == legacy_account["id"] and
                legacy_reads["BOOK_GET"]["id"] == legacy_book["id"] and
                legacy_reads["BOOK_GET"]["tradingAccountId"] == legacy_account["id"] and
                {item["id"] for item in legacy_reads["ACCOUNT_LIST"]["items"]} == {ACCOUNT, legacy_account["id"]} and
                [item["id"] for item in legacy_reads["BOOK_LIST"]["items"]] == [legacy_book["id"]],
                "LEGACY_DATA_OR_PARENT_MISMATCH")
        old_book = self.public("LEGACY_BIGINT_BOOK_GET", f"{BOOKS}/{BOOK}", 200, relay=False)
        require(old_book["id"] == BOOK and old_book["tradingAccountId"] == ACCOUNT, "BIGINT_WIRE_ID_MISMATCH")
        mappings = self.legacy_mappings()
        require(len(mappings.splitlines()) == 2, "LEGACY_RECEIPTS_MISSING")
        core_writer = self.schema + "-core"
        self.require_writer(self.writes(), core_writer)
        self.mark("legacy_core_created_both_resources_and_real_receipts")

        self.switch_writers()

        self.checkpoint("GO_LEGACY_RECEIPT_AND_READ_PARITY")
        start_count, start_id = self.counts(), self.allocator_id()
        replay_account = self.public("GO_LEGACY_ACCOUNT_REPLAY", ACCOUNTS, 201, key=LEGACY_ACCOUNT_KEY, body=ACCOUNT_BODY)
        replay_book = self.public("GO_LEGACY_BOOK_REPLAY", legacy_books, 201, key=LEGACY_BOOK_KEY, body=BOOK_BODY)
        # Replay returns persisted metadata. The original Kotlin POST can include pre-insert nanoseconds.
        require(comparable(replay_account) == comparable(legacy_reads["ACCOUNT_GET"]), "LEGACY_ACCOUNT_REPLAY_DRIFT")
        require(comparable(replay_book) == comparable(legacy_reads["BOOK_GET"]), "LEGACY_BOOK_REPLAY_DRIFT")
        relayed_reads = self.read_all(routes, relay=True)
        for label, baseline in legacy_reads.items():
            require(comparable(relayed_reads[label]) == comparable(baseline), label + "_LEGACY_RESPONSE_DRIFT")
        require(comparable(self.public("GO_BIGINT_BOOK_GET", f"{BOOKS}/{BOOK}", 200)) == comparable(old_book),
                "GO_BIGINT_BOOK_DRIFT")
        require(self.legacy_mappings() == mappings and self.counts() == start_count and self.allocator_id() == start_id,
                "LEGACY_REPLAY_OR_READ_MUTATED_DB")
        self.mark("same_legacy_keys_and_four_reads_preserve_ids_responses_and_receipts")

        self.checkpoint("GO_CREATE_AND_NO_FALLBACK")
        created = self.public("GO_NEW_ACCOUNT", ACCOUNTS, 201, key="fixture.cutover.go-account", body=ACCOUNT_BODY)
        account_id = self.allocator_id()
        require(account_id > 0 and created["id"] == str(account_id), "ACCOUNT_ID_NOT_DURABLE_SNOWFLAKE")
        self.stop(self.go_process)
        # Go sets its own application_name. Restrict the check to backends that wrote in this fixture.
        self.await_sql("SELECT count(*) FROM pg_stat_activity a WHERE a.datname=current_database() "
                       f"AND a.application_name='{GO_WRITER}' AND EXISTS "
                       "(SELECT 1 FROM cutover_writes w WHERE w.backend_pid=a.pid AND w.writer=a.application_name);",
                       "0", "GO_DATABASE_WRITER_DID_NOT_DISCONNECT")
        before_fault = self.counts()
        for label, path in routes.items():
            self.public(label + "_GO_DOWN", path, 502, error="UPSTREAM_SERVICE_ERROR")
        self.public("ACCOUNT_CREATE_GO_DOWN", ACCOUNTS, 502, key="fixture.cutover.failed-account",
                    body=ACCOUNT_BODY, error="UPSTREAM_SERVICE_ERROR")
        self.public("BOOK_CREATE_GO_DOWN", book_collection(str(account_id)), 502, key="fixture.cutover.failed-book",
                    body=BOOK_BODY, error="UPSTREAM_SERVICE_ERROR")
        require(self.counts() == before_fault and self.allocator_id() == account_id, "GO_OUTAGE_FELL_BACK_TO_CORE")
        self.mark("six_selected_routes_fail_closed_with_go_down")

        self.checkpoint("GO_RESTART_AND_BOOK_CREATE")
        self.start_go("cutover-go-restart")
        require(self.allocator_id() == account_id, "GO_RESTART_CHANGED_ALLOCATOR")
        new_book = self.public("GO_NEW_BOOK", book_collection(str(account_id)), 201, key="fixture.cutover.go-book", body=BOOK_BODY)
        book_id = self.allocator_id()
        require(new_book["id"] == str(book_id) and book_id > account_id and new_book["tradingAccountId"] == str(account_id),
                "BOOK_ID_NOT_DURABLE_SNOWFLAKE")
        created_reads = self.read_all(self.read_routes(str(account_id), str(book_id)), relay=True)
        require(comparable(created_reads["ACCOUNT_GET"]) == comparable(created) and
                comparable(created_reads["BOOK_GET"]) == comparable(new_book) and
                str(account_id) in {item["id"] for item in created_reads["ACCOUNT_LIST"]["items"]} and
                [item["id"] for item in created_reads["BOOK_LIST"]["items"]] == [str(book_id)], "NEW_ROWS_NOT_VISIBLE")
        self.require_writer(self.writes(), GO_WRITER)
        require(self.legacy_mappings() == mappings and self.history_digest() == self.history, "LEGACY_HISTORY_CHANGED")
        self.evidence.update(legacyMigrationCount=len(self.evidence["migrationFiles"]), selectedRoutes=6,
                             committedWriters={"before": ["Core"], "after": ["Go"]})
        self.mark("go_owns_committed_writes_and_preserves_flyway_history_across_restart")
