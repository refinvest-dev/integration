"""Ordinary Main Book list snapshot, cancellation and shutdown acceptance."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import ssl
import time

from owner_query_body_fault import BodyFaults
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_PARENT, private_write, require
from owner_query_fleet_relay import FleetRelay
from owner_query_main_e2e import MainServiceAcceptance
from owner_query_transport_e2e import TransportServiceAcceptance

PATH = f"/trading-accounts/{ACCOUNT}/books"
INTERNAL_PATH = f"/internal/trading-review/v1/accounts/{ACCOUNT}/books?page=0&size=20"
OTHER_PARENT = "804"
OTHER_BOOK = "8041"
INSERTED_BOOK = "6001"
FIELDS = {"id", "tradingAccountId", "venue", "productFamily", "positionMode",
          "settlementAsset", "reviewTimezone", "status", "createdAt"}


def check_page(page, parent, ids, *, size=20):
    require(set(page) == {"items", "page", "size", "total"} and
            type(page["total"]) is int and page["total"] == len(ids) and
            page["page"] == 0 and page["size"] == size, "BOOK_SNAPSHOT_TOTAL_OR_ECHO")
    require(type(page["items"]) is list and [item["id"] for item in page["items"]] == ids[:size] and
            all(set(item) == FIELDS and item["tradingAccountId"] == parent for item in page["items"]),
            "BOOK_SNAPSHOT_ITEMS_OR_PARENT")


class BookListAcceptance(TransportServiceAcceptance):
    contract_sync_timeout_seconds = 1500
    primary_path = PATH
    secondary_path = PATH

    def initialize(self):
        super().initialize()
        require(re.fullmatch(r"tnorm_[0-9a-f]{12}", self.schema) is not None, "UNSAFE_BOOK_FIXTURE_SCHEMA")
        self.gate_key = int(self.schema.removeprefix("tnorm_"), 16)
        self.sql(f"""
UPDATE auth_authority_callers SET book_list_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
UPDATE trading_books SET created_at='2026-01-01T00:00:00Z' WHERE id={BOOK};
INSERT INTO trading_accounts(id,owner_member_id,venue,display_name,status,created_at,updated_at)
VALUES ({OTHER_PARENT},{MEMBER},'BINANCE','snapshot parent','ARCHIVED',now(),now());
ALTER TABLE trading_books RENAME TO book_list_rows;
{self.insert_book(OTHER_BOOK, OTHER_PARENT)}
CREATE FUNCTION book_list_snapshot_gate(bigint) RETURNS boolean LANGUAGE plpgsql VOLATILE AS $$
BEGIN PERFORM pg_advisory_xact_lock({self.gate_key}); RETURN true; END $$;
CREATE VIEW trading_books AS SELECT b.* FROM book_list_rows b WHERE book_list_snapshot_gate(b.id);
""")

    def configure(self):
        MainServiceAcceptance.configure(self)
        self.body_faults = BodyFaults(2 * 1024 * 1024)
        self.metadata_relay = FleetRelay("metadata", self.directory / "root-ca.pem", self.directory / "observer-cert.pem",
                                         self.directory / "observer-key.pem", body_fault=self.body_faults, book_list=True)
        self.metadata_relay.targets.register("go-a", self.go_origin)
        self.metadata_relay.targets.select("go-a", diagnostic=True)
        path = self.directory / "core-runtime.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot.update(goOrigin=self.metadata_relay.origin, requestTimeout="PT8S", connectTimeout="PT2S",
                        queryTimeoutSeconds=2, maxInFlight=1)
        private_write(path, snapshot)
        self.go_config.update(metadataEnabled=False, bookListEnabled=True, requestTimeout="6s", authorityTimeout="3s")
        self.go_config["callers"][0].update(readAllowed=False, listBooksAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False, "trading-review.book-list-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-book-list", fixtureOnlySnapshotGate=True,
                             deletionUseCaseExecuted=False, contractSyncTimeoutSeconds=self.contract_sync_timeout_seconds,
                             topology="Core Main -> Book TLS relay -> Go Main -> TLS authority observer -> Core Main",
                             operationalActivation=False, snapshotRaces=[], fixtureBudgets={
                                 "snapshotCoreSeconds": 8, "transportCoreSeconds": 4, "goSeconds": 6,
                                 "authoritySeconds": 3, "forcedDrainSeconds": 0.1})

    def record_sources(self):
        super().record_sources()
        source = Path(__file__)
        self.evidence["transportHarnessSources"][source.name] = hashlib.sha256(source.read_bytes()).hexdigest()

    @staticmethod
    def insert_book(identity, parent):
        return f"""INSERT INTO book_list_rows(id,account_id,owner_member_id,venue,display_name,product_family,
position_mode,settlement_asset,review_timezone,status,created_at,updated_at)
VALUES ({identity},{parent},{MEMBER},'BINANCE','snapshot Book','LINEAR_PERPETUAL','ONE_WAY','USDT','UTC',
'ARCHIVED','2026-02-01T00:00:00Z',now());"""

    @staticmethod
    def delete_resource(identity, request, *, parent=False):
        table = "trading_accounts" if parent else "book_list_rows"
        kind = "TRADING_ACCOUNT" if parent else "TRADING_BOOK"
        return f"""UPDATE {table} SET status='DELETION_PENDING',deletion_generation=1 WHERE id={identity};
INSERT INTO trading_deletion_requests(id,owner_member_id,target_type,target_id,requested_scope,state,
deletion_generation,account_count,book_count,revoked_at,requested_at,updated_at,backup_purge_due_at)
VALUES ({request},{MEMBER},'{kind}',{identity},'ALL','REQUESTED',1,{int(parent)},1,now(),now(),now(),now());
INSERT INTO trading_deleted_resources VALUES ({MEMBER},'{kind}',{identity},{request});"""

    @contextmanager
    def held_snapshot_gate(self):
        application = self.schema + "-book-list-holder"
        env = dict(self.pg_env, PGOPTIONS="-c search_path=" + self.schema, PGAPPNAME=application)
        holder, _ = self.spawn("book-list-holder-" + str(len(self.children)),
                               [self.psql, "-X", "-w", "-v", "ON_ERROR_STOP=1", "-c",
                                f"BEGIN; SELECT pg_advisory_xact_lock({self.gate_key}); SELECT pg_sleep(25); ROLLBACK;"], env)
        owned = f"a.application_name='{application}' AND a.datname=current_database()"
        try:
            self.await_sql("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
                           f"WHERE {owned} AND l.locktype='advisory' AND l.granted;", "1", "BOOK_HOLDER_NOT_READY")
            yield int(self.sql(f"SELECT a.pid FROM pg_stat_activity a WHERE {owned};"))
        finally:
            self.sql(f"SELECT pg_cancel_backend(a.pid) FROM pg_stat_activity a WHERE {owned};")
            self.stop(holder)
            self.await_sql(f"SELECT count(*) FROM pg_stat_activity a WHERE {owned};", "0", "BOOK_HOLDER_REMAINED")

    @staticmethod
    def blocked_readers(holder):
        return ("SELECT count(*) FROM pg_stat_activity a "
                f"WHERE {holder}=ANY(pg_blocking_pids(a.pid)) AND a.datname=current_database() "
                "AND ltrim(a.query, chr(10) || chr(13) || ' ') LIKE 'WITH parent AS (%';")

    def snapshot_race(self, name, parent, before, mutation, after):
        path = f"/trading-accounts/{parent}/books"
        waiting = 0
        with ThreadPoolExecutor(max_workers=1) as workers:
            with self.held_snapshot_gate() as holder:
                pending = workers.submit(self.request, path)
                wait_query = self.blocked_readers(holder)
                self.await_sql(wait_query, "1", "BOOK_PRODUCTION_SELECT_NOT_BLOCKED", seconds=3)
                require(not pending.done(), "BOOK_READ_FINISHED_BEFORE_WRITER")
                self.sql("BEGIN; SET LOCAL statement_timeout='4s'; " + mutation + " COMMIT;")
                waiting = int(self.sql(wait_query))
                require(waiting == 1 and not pending.done(), "BOOK_READ_ESCAPED_SNAPSHOT_GATE")
            check_page(pending.result(timeout=9).json(), parent, before)
        if after is None:
            self.request(path, 410, "RESOURCE_DELETED")
        else:
            check_page(self.request(path).json(), parent, after)
        self.evidence["snapshotRaces"].append({"kind": name, "blockedProductionSelectAfterCommit": waiting == 1,
            "oldTotal": len(before), "nextTotal": len(after) if after is not None else None,
            "nextStatus": 410 if after is None else 200})
        self.mark(name)

    def recovered(self):
        check_page(self.request(PATH).json(), ACCOUNT, [BOOK])

    def go_disconnect(self):
        self.recovered()  # refresh the actual Kotlin-issued, short-lived token
        token = self.metadata_relay.token.peek()
        require(token is not None, "BOOK_CANCEL_TOKEN_MISSING")
        context = ssl.create_default_context(cafile=str(self.directory / "root-ca.pem"))
        with self.held_snapshot_gate() as holder:
            wait_query = self.blocked_readers(holder)
            with socket.create_connection(("127.0.0.1", self.go_port), timeout=3) as tcp:
                with context.wrap_socket(tcp, server_hostname="127.0.0.1") as tls:
                    started = time.monotonic()
                    tls.sendall((f"GET {INTERNAL_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                 f"Authorization: Bearer {self.service_credential}\r\n"
                                 f"X-RefInvest-User-Delegation: {token}\r\n"
                                 f"traceparent: {TRACE_PARENT}\r\nConnection: close\r\n\r\n").encode("ascii"))
                    self.await_sql(wait_query, "1", "BOOK_GO_DISCONNECT_QUERY_NOT_OBSERVED", seconds=3)
            self.await_sql(wait_query, "0", "BOOK_GO_DISCONNECT_DID_NOT_RELEASE_QUERY", seconds=3)
            elapsed = time.monotonic() - started
            require(elapsed < 5, "BOOK_GO_QUERY_ONLY_RELEASED_AT_DEADLINE")
            require(self.sql(f"SELECT count(*) FROM pg_locks WHERE pid={holder} AND locktype='advisory' AND granted;") == "1",
                    "BOOK_GO_CANCEL_HOLDER_RELEASED_EARLY")
        self.recovered()
        self.evidence["goDisconnectBeforeDeadlineSeconds"] = round(elapsed, 2)
        self.mark("go_tls_client_disconnect_releases_blocked_reader_before_deadline")

    def restart_core(self, label):
        self.update_core_environment()
        java = str(self.args.java or shutil.which("java") or "java")
        self.core_process = self.start(label, [java, "@" + str(self.directory / "core.args")],
                                       self.core_env, self.core_origin + "/actuator/health")

    def scenarios(self):
        self.inspect_beans()
        self.recovered()
        self.metadata_relay.targets.confirm("go-a")
        self.metadata_relay.targets.select("go-a")
        self.snapshot_race("insert_advances_next_page_and_total", ACCOUNT, [BOOK],
                           self.insert_book(INSERTED_BOOK, ACCOUNT), [INSERTED_BOOK, BOOK])
        self.snapshot_race("book_deletion_preserves_old_page_and_total_until_next_statement", ACCOUNT,
                           [INSERTED_BOOK, BOOK], self.delete_resource(INSERTED_BOOK, 7101), [BOOK])
        self.snapshot_race("parent_deletion_turns_next_page_into_410", OTHER_PARENT, [OTHER_BOOK],
                           self.delete_resource(OTHER_PARENT, 7102, parent=True), None)
        self.go_disconnect()

        # The transport checks use a shorter Core budget than the real SQL races.
        self.stop(self.core_process)
        snapshot_path = self.directory / "core-runtime.json"
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        snapshot["requestTimeout"] = "PT4S"
        private_write(snapshot_path, snapshot)
        self.restart_core("core-book-transport")
        self.recovered()
        self.deadline_and_slot()
        self.browser_abort()
        self.healthy_body_drain()
        self.settings["trading-review.owner-query-runtime.drain-timeout"] = "PT0.1S"
        self.restart_core("core-book-short-drain")
        self.forced_body_drain()
        require(self.sql("SELECT count(*) FROM trading_idempotency;") == "0" and
                self.sql("SELECT count(*) FROM trading_import_sessions;") == "0", "BOOK_LIST_CREATED_DURABLE_WORK")
        self.mark("book_reads_and_cancellation_do_not_create_durable_jobs")

    def execute(self):
        try:
            super().execute()
        finally:
            if self.metadata_relay:
                self.evidence["readRelayDiagnostics"] = self.metadata_relay.failure_observations()
            if self.body_faults:
                self.evidence["transportFaults"] = [fault.observation() for fault in self.body_faults.records]
