"""Controlled statement-snapshot races through ordinary Core and Go Main.

Only the disposable fixture schema gets a gate view. Production SQL, transactions,
authority decisions and HTTP serialization stay unchanged.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re

from owner_query_account_list_e2e import AccountListServiceAcceptance, LIST
from owner_query_e2e import ACCOUNT, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require


BASE_IDS = [ACCOUNT] + [str(n) for n in range(9098, 8999, -1)]


def check_snapshot(page, expected):
    require(page["total"] == len(expected) and page["page"] == 0 and page["size"] == 100,
            "SNAPSHOT_COUNT_OR_ECHO")
    require([item["id"] for item in page["items"]] == expected[:100], "SNAPSHOT_ITEMS_OR_ORDER")


class AccountListSnapshotAcceptance(AccountListServiceAcceptance):
    # A measured local static-check timeout occurred before any service startup.
    # This harness phase budget is unrelated to API/Compute request deadlines.
    contract_sync_timeout_seconds = 1200

    def __init__(self, args):
        super().__init__(args)
        self.evidence["contractSyncTimeoutSeconds"] = self.contract_sync_timeout_seconds

    def execute(self):
        try:
            super().execute()
        finally:
            if self.metadata_relay:
                self.evidence["readRelayDiagnostics"] = self.metadata_relay.failure_observations()

    def configure(self):
        super().configure()
        snapshot_file = self.directory / "core-runtime.json"
        snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
        snapshot.update(requestTimeout="PT10S", connectTimeout="PT2S")
        private_write(snapshot_file, snapshot)
        self.go_config.update(requestTimeout="6s", authorityTimeout="4s")
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.evidence.update(coreMode="ordinary-main-account-list-snapshot", productionSQLModified=False,
                             deletionUseCaseExecuted=False, fixtureOnlySnapshotGate=True,
                             fixtureBudgets={"coreRequestSeconds": 10, "goRequestSeconds": 6, "authoritySeconds": 4,
                                             "coreListMaxInFlight": 1})
        self.evidence["snapshotRaces"] = []

    def record_sources(self):
        super().record_sources()
        source = Path(__file__)
        self.evidence["snapshotHarnessSources"] = {source.name: hashlib.sha256(source.read_bytes()).hexdigest()}

    def install_snapshot_gate(self):
        require(re.fullmatch(r"tnorm_[0-9a-f]{12}", self.schema), "UNSAFE_SNAPSHOT_SCHEMA")
        self.gate_key = int(self.schema.removeprefix("tnorm_"), 16)
        # VOLATILE prevents flattening the fixture predicate. The lock pauses the
        # real outer SELECT after its statement snapshot has been acquired.
        self.sql(f"""ALTER TABLE trading_accounts RENAME TO account_list_rows;
CREATE FUNCTION account_list_snapshot_gate(bigint) RETURNS boolean LANGUAGE plpgsql VOLATILE AS $$
BEGIN PERFORM pg_advisory_xact_lock({self.gate_key}); RETURN true; END $$;
CREATE VIEW trading_accounts AS SELECT a.* FROM account_list_rows a WHERE account_list_snapshot_gate(a.id);""")

    @contextmanager
    def held_snapshot_gate(self):
        application = self.schema + "-list-snapshot-holder"
        environment = dict(self.pg_env, PGOPTIONS="-c search_path=" + self.schema, PGAPPNAME=application)
        holder, _ = self.spawn("snapshot-holder-" + str(len(self.children)),
                               [self.psql, "-X", "-w", "-v", "ON_ERROR_STOP=1", "-c",
                                f"BEGIN; SELECT pg_advisory_xact_lock({self.gate_key}); SELECT pg_sleep(25); ROLLBACK;"],
                               environment)
        owned = f"a.application_name='{application}' AND a.datname=current_database()"
        try:
            self.await_sql("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
                           f"WHERE {owned} AND l.locktype='advisory' AND l.granted;", "1", "SNAPSHOT_HOLDER_NOT_READY")
            pid = int(self.sql(f"SELECT a.pid FROM pg_stat_activity a WHERE {owned};"))
            yield pid
        finally:
            # Only this owned holder is cancelled. No unrelated backend or port
            # owner is selected, even on a failed assertion.
            self.sql(f"SELECT pg_cancel_backend(a.pid) FROM pg_stat_activity a WHERE {owned};")
            self.stop(holder)
            self.await_sql(f"SELECT count(*) FROM pg_stat_activity a WHERE {owned};", "0", "SNAPSHOT_HOLDER_REMAINED")

    def blocked_readers(self, holder):
        return ("SELECT count(*) FROM pg_stat_activity a "
                f"WHERE {holder}=ANY(pg_blocking_pids(a.pid)) AND a.datname=current_database() "
                "AND a.query LIKE 'WITH visible AS (%';")

    def add_account(self, identity):
        self.sql(f"""INSERT INTO account_list_rows(id,owner_member_id,venue,display_name,status,created_at,updated_at)
VALUES({identity},{MEMBER},'BINANCE','snapshot fixture','ACTIVE','2026-02-01T00:00:00Z',now());""")

    def deletion_sql(self, identity, request, *, tombstone_only=False):
        update = "" if tombstone_only else (
            f"UPDATE account_list_rows SET status='DELETION_PENDING',deletion_generation=deletion_generation+1 WHERE id={identity};")
        return f"""{update}
INSERT INTO trading_deletion_requests(id,owner_member_id,target_type,target_id,requested_scope,state,deletion_generation,
account_count,revoked_at,requested_at,updated_at,backup_purge_due_at)
VALUES({request},{MEMBER},'TRADING_ACCOUNT',{identity},'ALL','REQUESTED',1,1,now(),now(),now(),now());
INSERT INTO trading_deleted_resources VALUES({MEMBER},'TRADING_ACCOUNT',{identity},{request});"""

    def during_snapshot(self, name, before, mutation, after):
        with ThreadPoolExecutor(max_workers=1) as workers:
            with self.held_snapshot_gate() as holder:
                pending = workers.submit(self.page, "?size=100")
                self.await_sql(self.blocked_readers(holder), "1", "REAL_GO_SELECT_NOT_BLOCKED")
                require(not pending.done(), "READ_FINISHED_BEFORE_SNAPSHOT_FAULT")
                self.sql("BEGIN; SET LOCAL statement_timeout='4s'; " + mutation + " COMMIT;")
                require(not pending.done(), "READ_ESCAPED_SNAPSHOT_GATE")
            previous, _ = pending.result(timeout=12)

        check_snapshot(previous, before)
        current, _ = self.page("?size=100")
        check_snapshot(current, after)
        self.evidence["snapshotRaces"].append({"kind": name, "blockedProductionSelectObserved": True,
                                               "writerCommittedBeforeReadRelease": True,
                                               "oldResponseTotal": len(before), "nextResponseTotal": len(after)})
        self.mark(name)

    def snapshot_cases(self):
        insert = f"""INSERT INTO account_list_rows(id,owner_member_id,venue,display_name,status,created_at,updated_at)
VALUES(6100,{MEMBER},'BINANCE','concurrent insert','ACTIVE','2026-02-01T00:00:00Z',now());"""
        self.during_snapshot("concurrent_insert_keeps_items_total_snapshot_then_next_read_advances",
                             BASE_IDS, insert, ["6100"] + BASE_IDS)
        self.sql("DELETE FROM account_list_rows WHERE id=6100;")

        for identity, request, tombstone_only in ((6101, 7101, False), (6102, 7102, True)):
            self.add_account(identity)
            name = ("committed_tombstone_excludes_active_row_on_next_snapshot" if tombstone_only else
                    "deletion_state_generation_request_tombstone_commit_preserves_old_snapshot_only")
            self.during_snapshot(name, [str(identity)] + BASE_IDS,
                                 self.deletion_sql(identity, request, tombstone_only=tombstone_only), BASE_IDS)

    def deletion_before_resource_snapshot(self):
        self.add_account(6103)
        check_snapshot(self.page("?size=100")[0], ["6103"] + BASE_IDS)
        self.observer.arm()
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.page, "?size=100")
            try:
                require(self.observer.held.wait(timeout=3) and not pending.done(), "AUTHORITY_HOP_NOT_HELD")
                self.sql("BEGIN; SET LOCAL statement_timeout='4s'; " + self.deletion_sql(6103, 7103) + " COMMIT;")
                self.observer.release.set()
                check_snapshot(pending.result(timeout=12)[0], BASE_IDS)
            finally:
                self.observer.release.set()
        self.mark("deletion_commit_before_resource_snapshot_excludes_account_in_same_inflight_request")

    def denied_authority_never_waits_for_resource_gate(self):
        self.observer.arm()
        with ThreadPoolExecutor(max_workers=1) as workers:
            with self.held_snapshot_gate() as holder:
                pending = workers.submit(self.request, LIST, 403, "MEMBER_ACCESS_DENIED")
                try:
                    require(self.observer.held.wait(timeout=3), "DENIAL_AUTHORITY_HOP_NOT_HELD")
                    self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
                    self.observer.release.set()
                    pending.result(timeout=6)
                    require(self.sql(self.blocked_readers(holder)) == "0", "DENIED_REQUEST_ENTERED_RESOURCE_SELECT")
                    self.evidence["denialObservedBeforeRecovery"] = True
                finally:
                    self.observer.release.set()
                    self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        check_snapshot(self.page("?size=100")[0], BASE_IDS)
        self.mark("committed_member_denial_returns_403_while_resource_gate_remains_held")

    def scenarios(self):
        self.inspect_beans()
        self.seed_page()
        self.baseline_list()
        self.install_snapshot_gate()
        # Discard prepared plans for the original table before observing the
        # fixture view; no runtime statement-cache setting is changed.
        self.restart_go("go-snapshot-gated")
        self.snapshot_cases()
        self.deletion_before_resource_snapshot()
        self.denied_authority_never_waits_for_resource_gate()
        observations = self.observations()
        require(observations and all(r["parent"].startswith("00-" + TRACE_ID + "-") and r["parent"] != TRACE_PARENT and
                                    not r["baggagePresent"] for r in observations), "SNAPSHOT_TRACE")
        require(self.sql("SELECT count(*) FROM trading_idempotency;") == "0" and
                self.sql("SELECT count(*) FROM trading_import_sessions;") == "0", "SNAPSHOT_CREATED_DURABLE_WORK")
        require(self.sql("SELECT count(*) FROM pg_stat_activity WHERE application_name='" + self.schema +
                         "-list-snapshot-holder';") == "0", "SNAPSHOT_LOCKER_NOT_CLOSED")
        self.mark("snapshot_trace_no_durable_admission_and_no_remaining_owned_holder")
