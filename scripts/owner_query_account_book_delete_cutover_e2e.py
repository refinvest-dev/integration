"""Rehearse Account and Book DELETE across a single-writer switch on one database."""
from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
import time

from owner_query_account_book_cutover_e2e import ACCOUNTS, BOOKS, GO_WRITER, AccountBookCutoverAcceptance
from owner_query_account_delete_e2e import ACCOUNT_MIGRATIONS
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, AcceptanceFailure, private_write, require
from owner_query_subtree_delete_e2e import COMPONENTS, SubtreeDeletionAcceptance
from trading_deletion_handoff_inventory import inspect_inventory


LEGACY_REQUESTS = (
    (f"{BOOKS}/402", "fixture.cutover.legacy-delete-book", "TRADING_BOOK", "BOOK_SUBTREE", "402"),
    (f"{ACCOUNTS}/401", "fixture.cutover.legacy-delete-account", "TRADING_ACCOUNT", "ACCOUNT_SUBTREE", "401"),
)
GO_BOOK = (f"{BOOKS}/{BOOK}", "fixture.cutover.go-delete-book", "TRADING_BOOK", "BOOK_SUBTREE", BOOK)
GO_ACCOUNT = (f"{ACCOUNTS}/{ACCOUNT}", "fixture.cutover.go-delete-account", "TRADING_ACCOUNT", "ACCOUNT_SUBTREE", ACCOUNT)
GO_WORKER = "trading-review-worker"
RECEIPT_FIELDS = (
    "id", "targetId", "targetType", "requestedScope", "state", "affectedResources", "retryable",
    "primaryPurgeStatus", "objectPurgeStatus", "computeRuntimePurgeStatus", "backupPurgeStatus", "failure",
)
RECEIPT_TIMES = ("requestedAt", "revokedAt", "updatedAt", "completedAt", "backupPurgeDueAt")


def receipt_identity(receipt):
    return (
        *(receipt[name] for name in RECEIPT_FIELDS),
        *(datetime.fromisoformat(receipt[name]) if receipt[name] is not None else None for name in RECEIPT_TIMES),
    )


class AccountBookDeletionCutoverAcceptance(AccountBookCutoverAcceptance, SubtreeDeletionAcceptance):
    contract_sync_include_web = True
    scenario_source = "owner_query_account_book_delete_cutover_e2e.py"
    worker_mode = "account-deletion"

    def configure(self):
        super().configure()
        self.go_config.update(accountDeleteEnabled=True, bookDeleteEnabled=True)
        self.go_config["callers"][0].update(deleteAccountAllowed=True, deleteBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        for resource in ("account", "book"):
            self.relay_settings[f"trading-review.{resource}-delete-proxy.enabled"] = True
        self.evidence["coreMode"] = "ordinary-main-account-book-delete-cutover"

    def start_services(self):
        super().start_services()
        self.sql(f"""
BEGIN;
INSERT INTO trading_accounts(id,owner_member_id,venue,display_name,status,created_at,updated_at) VALUES
    (401,{MEMBER},'BINANCE','legacy Account target','ACTIVE',now(),now()),
    (403,{MEMBER},'BINANCE','legacy Book parent','ACTIVE',now(),now());
INSERT INTO trading_books
    (id,account_id,owner_member_id,venue,display_name,product_family,position_mode,settlement_asset,review_timezone,
     status,created_at,updated_at)
VALUES (402,403,{MEMBER},'BINANCE','legacy Book target','LINEAR_PERPETUAL','ONE_WAY','USDT','UTC','ACTIVE',now(),now()),
       (303,{ACCOUNT},{MEMBER},'BINANCE','internal Account Book','LINEAR_PERPETUAL','ONE_WAY','USDT','UTC','ACTIVE',now(),now());
TRUNCATE cutover_writes;
CREATE TRIGGER cutover_audit AFTER INSERT OR UPDATE OR DELETE ON trading_deletion_requests
    FOR EACH ROW EXECUTE FUNCTION capture_cutover_write();
CREATE TRIGGER cutover_audit AFTER INSERT OR UPDATE OR DELETE ON trading_deletion_checkpoints
    FOR EACH ROW EXECUTE FUNCTION capture_cutover_write();
COMMIT;
""")

    def install_go_schema(self):
        super().install_go_schema()
        go = self.args.go_path
        inv = go / "engineering/sql/book-deletion-inventory"
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        sources = [
            *(auth / f"member-authority-{resource}-delete-candidate.sql" for resource in ("account", "book")),
            *(inv / name for name in ("record-run-guard.sql", "analysis.sql", "reprocessing.sql")),
            *(go / "migrations" / name for name in (
                "tradingrecord/0001_raw_upload_candidates.sql", "tradingrecord/0002_book_deletion_parents.sql",
                *ACCOUNT_MIGRATIONS,
            )),
        ]
        ddl = "\n".join(source.read_text(encoding="utf-8-sig") for source in sources)
        self.sql(f"""
BEGIN;
{ddl}
UPDATE auth_authority_callers SET account_delete_allowed=TRUE,book_delete_allowed=TRUE,revision=revision+1
    WHERE caller_id='core-api';
COMMIT;
""")
        self.evidence["cutoverSources"].update({source.name: hashlib.sha256(source.read_bytes()).hexdigest() for source in sources})

    def submit(self, spec, label, *, relay=True):
        path, key, target_type, scope, target_id = spec
        accepted = self.public(label, path, 202, key=key, method="DELETE", relay=relay)
        request_id = accepted["id"]
        require(type(request_id) is str and request_id.isascii() and request_id.isdecimal()
                and 0 < int(request_id) <= 2**63 - 1 and str(int(request_id)) == request_id, "INVALID_DELETE_ID")
        require(accepted["targetType"] == target_type and accepted["requestedScope"] == scope
                and accepted["targetId"] == target_id, "DELETE_SCOPE_MISMATCH")
        return int(request_id)

    def deletion_status(self, request_id):
        return self.public("DELETION_STATUS", f"/trading-deletion-requests/{request_id}", 200, relay=False)

    def replay(self, spec, baseline):
        result = self.public("DELETE_REPLAY", spec[0], 202, key=spec[1], method="DELETE")
        require(receipt_identity(result) == receipt_identity(baseline), "DELETE_REPLAY_RECEIPT_DRIFT")

    def request_rows(self, request_ids):
        ids = ",".join(str(request_id) for request_id in request_ids)
        return self.sql(f"SELECT row_to_json(d)::text FROM trading_deletion_requests d WHERE id IN ({ids}) ORDER BY id;")

    def delete_mappings(self):
        return self.sql(f"""
SELECT row_to_json(i)::text FROM trading_idempotency i
WHERE owner_member_id={MEMBER} AND operation_id IN ('deleteTradingBook','deleteTradingAccount')
    AND request_key LIKE 'fixture.cutover.legacy-delete-%' ORDER BY operation_id;
""")

    def legacy_receipts(self):
        legacy = []
        for spec in LEGACY_REQUESTS:
            request_id = self.submit(spec, "LEGACY_DELETE_ADMISSION", relay=False)
            baseline = self.deletion_status(request_id)
            require(baseline["state"] == "REQUESTED", "LEGACY_DELETE_NOT_PENDING")
            legacy.append((spec, request_id, baseline))
        core_writer = self.schema + "-core"
        writes = self.writes()
        require({row.split("|", 1)[0] for row in writes} == {core_writer}
                and writes.count(f"{core_writer}|trading_deletion_requests|INSERT") == 2,
                "LEGACY_DELETE_WRITER_OR_COUNT_MISMATCH")
        self.mark("core_commits_two_legacy_deletion_requests_and_keys")
        return legacy

    def exercise_relay_without_fallback(self, legacy):
        before_id = self.allocator_id()
        for spec, request_id, baseline in legacy:
            require(receipt_identity(self.deletion_status(request_id)) == receipt_identity(baseline), "LEGACY_STATUS_DRIFT")
            self.replay(spec, baseline)
        self.stop(self.go_process)
        for spec in (GO_BOOK, GO_ACCOUNT):
            self.public("DELETE_GO_DOWN", spec[0], 502, key=spec[1], method="DELETE", error="UPSTREAM_SERVICE_ERROR")
        require(not self.writes() and self.allocator_id() == before_id, "REPLAY_OR_GO_OUTAGE_WROTE_DATA")
        self.start_go("deletion-cutover-go-restart")
        self.mark("legacy_status_and_same_keys_replay_without_writes_and_go_outage_fails_closed")

    def start_deletion_worker(self, scope, label):
        mode, prefix = {
            "account": ("account-deletion", "TRADING_REVIEW_ACCOUNT_DELETE_"),
            "book": ("book-deletion", "TRADING_REVIEW_BOOK_DELETE_"),
        }[scope]
        return self.start(label, *self.worker_launch(mode, prefix))

    def await_completed(self, request_id):
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            receipt = self.deletion_status(request_id)
            require(receipt["state"] != "FAILED", "GO_DELETION_FAILED")
            if receipt["state"] == "COMPLETED":
                return receipt
            time.sleep(0.25)
        raise AcceptanceFailure("GO_DELETION_NOT_COMPLETED")

    def assert_handoff_inventory(self, label, mode, expected_counts):
        report = inspect_inventory(self.args.environment_file, self.schema)
        require(report["schemaMode"] == mode and report["counts"] == expected_counts
                and report["result"] == "BLOCKED" and report["blockingRequests"] == 2,
                "HANDOFF_INVENTORY_MISCLASSIFIED_REQUESTS")
        self.evidence.setdefault("deletionHandoffInventory", {})[label] = {
            field: report[field] for field in ("schemaMode", "counts", "result", "blockingRequests")
        }

    def exercise_deletion_workers(self):
        book_id = self.submit(GO_BOOK, "GO_BOOK_DELETE")
        account_id = self.submit(GO_ACCOUNT, "GO_ACCOUNT_DELETE")
        require(self.sql(f"""
SELECT count(*) FROM trading_account_deletion_books
WHERE request_id={account_id} AND book_id={BOOK} AND independent_request_id={book_id};""") == "1",
                "ACCOUNT_DID_NOT_LINK_INDEPENDENT_BOOK")
        self.assert_handoff_inventory("mixed", "GO_DELETION_SCHEMA",
                                      {"NEEDS_CORE_DISPOSITION": 2, "GO_PENDING_CANDIDATE": 2})
        self.mark("inventory_distinguishes_legacy_backlog_and_go_requests")

        api_env = self.go_env
        self.initialize_compute()
        self.configure_compute({"goCertificate": self.go_config["tlsCertificate"], "goPrivateKey": self.go_config["tlsPrivateKey"]})
        self.go_env = api_env
        self.prepare_worker_storage()

        account_worker = self.start_deletion_worker("account", "account-worker-wait")
        self.await_sql(f"""
SELECT count(*) FROM trading_deletion_requests
WHERE id={account_id} AND state='CANCELLING_JOBS' AND execution_lease_token IS NULL
    AND attempt_count=0 AND next_attempt_at > statement_timestamp();""", "1", "ACCOUNT_DID_NOT_DEFER", seconds=20)
        require(self.deletion_status(book_id)["state"] == "REQUESTED"
                and self.sql(f"SELECT count(*) FROM trading_account_deletion_book_proofs WHERE request_id={account_id};") == "0"
                and self.sql(f"SELECT count(*) FROM trading_books WHERE id={BOOK};") == "1", "ACCOUNT_PROCESSED_INDEPENDENT_BOOK")
        self.stop(account_worker)
        self.mark("account_worker_defers_without_claiming_or_purging_independent_book")

        book_worker = self.start_deletion_worker("book", "book-worker")
        book = self.await_completed(book_id)
        self.stop(book_worker)
        account_worker = self.start_deletion_worker("account", "account-worker-resume")
        account = self.await_completed(account_id)
        self.stop(account_worker)
        require(self.sql(f"""
SELECT count(*) FROM trading_account_deletion_book_proofs
WHERE request_id={account_id} AND book_request_id={book_id};""") == "1", "ACCOUNT_COMPLETED_WITHOUT_BOOK_PROOF")
        for spec, request_id, receipt in ((GO_BOOK, book_id, book), (GO_ACCOUNT, account_id, account)):
            checkpoints = self.sql(f"SELECT string_agg(component,',' ORDER BY component) FROM trading_deletion_checkpoints "
                                   f"WHERE request_id={request_id};")
            require(checkpoints == COMPONENTS and receipt["backupPurgeStatus"] == "IN_PROGRESS", "GO_PURGE_CHECKPOINT_MISMATCH")
            require(receipt["affectedResources"]["accounts"] == (1 if request_id == account_id else 0)
                    and receipt["affectedResources"]["books"] == (2 if request_id == account_id else 1),
                    "GO_DELETE_ORIGINAL_COUNT_DRIFT")
            self.replay(spec, receipt)
        require(self.sql(f"""
SELECT NOT EXISTS (SELECT FROM trading_accounts WHERE id={ACCOUNT})
   AND NOT EXISTS (SELECT FROM trading_books WHERE account_id={ACCOUNT})
   AND EXISTS (SELECT FROM trading_accounts WHERE id=202)
   AND EXISTS (SELECT FROM trading_books WHERE id=302);""") == "t", "GO_DELETE_ABSENCE_OR_FOREIGN_RESOURCE_MISMATCH")
        self.mark("book_completes_then_restarted_account_worker_proves_and_completes_original_requests")

    def scenarios(self):
        legacy = self.legacy_receipts()
        legacy_ids = [request_id for _, request_id, _ in legacy]
        before_rows, before_mappings = self.request_rows(legacy_ids), self.delete_mappings()
        require(len(before_rows.splitlines()) == len(before_mappings.splitlines()) == 2, "LEGACY_DELETE_LEDGER_MISSING")
        self.assert_handoff_inventory("before_switch", "CORE_BASELINE", {"NEEDS_CORE_DISPOSITION": 2})
        self.switch_writers()
        self.exercise_relay_without_fallback(legacy)
        self.exercise_deletion_workers()
        require(self.request_rows(legacy_ids) == before_rows and self.delete_mappings() == before_mappings
                and self.sql("SELECT count(*) FROM trading_deletion_requests;") == "4", "GO_TOUCHED_LEGACY_DELETION")
        self.assert_handoff_inventory("after_go_completion", "GO_DELETION_SCHEMA", {"NEEDS_CORE_DISPOSITION": 2})
        require(self.history_digest() == self.history, "FLYWAY_HISTORY_CHANGED")
        writes = self.writes()
        require({row.split("|", 1)[0] for row in writes} == {GO_WRITER, GO_WORKER}
                and writes.count(f"{GO_WRITER}|trading_deletion_requests|INSERT") == 2
                and f"{GO_WORKER}|trading_deletion_checkpoints|INSERT" in writes, "GO_DELETE_WRITER_MISMATCH")
        inventory_source = Path(__file__).with_name("trading_deletion_handoff_inventory.py")
        self.evidence["harnessSources"][inventory_source.name] = hashlib.sha256(inventory_source.read_bytes()).hexdigest()
        self.evidence.update(
            selectedRoutes=8, verifiedDeletionRoutes=2, legacyPendingRequests=2,
            legacyPendingOwnership="separate disposition required before operational cutover",
            committedWriters={"before": ["Core"], "after": ["Go API", "Go Worker"]},
        )
        self.mark("both_workers_leave_legacy_pending_requests_and_mappings_unchanged")
