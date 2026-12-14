"""Account subtree deletion through Core, Go API and Worker, and real Compute."""
from __future__ import annotations

import time

from book_normalization_deletion_e2e import SESSION_ID
from owner_query_e2e import ACCOUNT, MEMBER, AcceptanceFailure, private_write, require
from owner_query_subtree_delete_e2e import ARTIFACT, COMPONENTS, NODE, OTHER_MEMBER, SubtreeDeletionAcceptance


SECOND_BOOK = 303
EXPECTED_COUNTS = {
    "accounts": 1, "books": 2, "importSessions": 1, "artifacts": 1,
    "ledgerRevisions": 0, "analysisRuns": 0, "reprocessingRuns": 0,
    "snapshotStatus": "REQUEST_TIME_SNAPSHOT",
}
ACCOUNT_MIGRATIONS = (
    "tradingrecord/0004_account_deletion_worksets.sql",
    "tradingrecord/0005_account_book_dependency_proofs.sql",
    "tradingrecord/0006_account_internal_book_primary.sql",
    "tradingrecord/0007_account_deletion_retained_book_scope.sql",
    "analysis/0001_account_deletion_inventory.sql",
)


class AccountDeletionAcceptance(SubtreeDeletionAcceptance):
    scenario_source = "owner_query_account_delete_e2e.py"
    worker_mode = "account-deletion"
    worker_prefix = "TRADING_REVIEW_ACCOUNT_DELETE_"
    delete_path = "/trading-accounts/" + ACCOUNT
    delete_key = "fixture.account-delete"

    def initialize(self):
        super().initialize()
        go_migrations = self.args.go_path / "migrations"
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        files = [*(go_migrations / name for name in ACCOUNT_MIGRATIONS),
                 auth / "member-authority-account-delete-candidate.sql"]
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
UPDATE auth_authority_callers SET account_delete_allowed=true, book_delete_allowed=false WHERE caller_id='core-api';
INSERT INTO trading_books
    (id,account_id,owner_member_id,venue,display_name,product_family,position_mode,
     settlement_asset,review_timezone,status,created_at,updated_at)
VALUES ({SECOND_BOOK},{ACCOUNT},{MEMBER},'BINANCE','second Account Book',
        'LINEAR_PERPETUAL','ONE_WAY','USDT','UTC','ACTIVE',now(),now());
COMMIT;""")
        self.evidence["accountDeletionMigrations"] = list(ACCOUNT_MIGRATIONS)

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, accountDeleteEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, deleteAccountAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.account-delete-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-account-delete", fixtureWriterOnly=True)

    def status(self, request_id, expected=200, *, member=MEMBER):
        url = self.core_origin + f"/trading-deletion-requests/{request_id}"
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)}
        response = self.session.get(url, headers=headers, timeout=(3, 8), allow_redirects=False)
        require(response.status_code == expected, "ACCOUNT_DELETE_RECEIPT_STATUS_" + str(response.status_code))
        return response.json()

    def assert_receipt(self, receipt, request_id, state):
        require(receipt["id"] == str(request_id) and receipt["targetId"] == ACCOUNT
                and receipt["targetType"] == "TRADING_ACCOUNT" and receipt["requestedScope"] == "ACCOUNT_SUBTREE"
                and receipt["state"] == state and receipt["affectedResources"] == EXPECTED_COUNTS,
                "ACCOUNT_DELETE_RECEIPT_DRIFT")

    def admit(self):
        self.delete_subtree(403, csrf=False)
        self.delete_subtree(404, member=OTHER_MEMBER)
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "0", "DENIED_DELETE_CREATED_REQUEST")
        self.mark("missing_csrf_and_foreign_account_create_no_request")

        accepted = self.delete_subtree().json()
        identifier = accepted["id"]
        require(type(identifier) is str and identifier.isascii() and identifier.isdecimal(), "INVALID_ACCOUNT_DELETION_ID")
        request_id = int(identifier)
        require(0 < request_id <= 2**63 - 1, "INVALID_ACCOUNT_DELETION_ID")
        self.assert_receipt(accepted, request_id, "REQUESTED")
        require(self.sql(f"SELECT count(*) FROM trading_account_deletion_books WHERE request_id={request_id};") == "2",
                "GO_ACCOUNT_DELETE_WORKSET_NOT_CAPTURED")
        require(self.sql(f"""
SELECT count(*) FROM trading_deleted_resources
WHERE owner_member_id={MEMBER} AND target_type='TRADING_ACCOUNT' AND target_id={ACCOUNT}
    AND deletion_request_id={request_id};""") == "1", "ACCOUNT_DELETE_TOMBSTONE_MISSING")
        self.assert_receipt(self.status(request_id), request_id, "REQUESTED")
        self.status(request_id, expected=404, member=OTHER_MEMBER)
        replay = self.delete_subtree().json()
        self.assert_receipt(replay, request_id, "REQUESTED")
        require(replay["requestedAt"] == accepted["requestedAt"], "ACCOUNT_REPLAY_CHANGED_REQUEST_TIME")
        self.mark("core_relays_go_admission_and_status_get_preserves_owner_counts_and_replay")
        return request_id, accepted

    def wait_for_completion(self, request_id):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            receipt = self.status(request_id)
            require(receipt["state"] != "FAILED", "ACCOUNT_DELETE_FAILED")
            if receipt["state"] == "COMPLETED":
                return receipt
            time.sleep(0.25)
        raise AcceptanceFailure("ACCOUNT_DELETE_NOT_COMPLETED")

    def verify_primary_absence(self, request_id):
        checks = self.sql(f"""
SELECT NOT EXISTS (SELECT FROM trading_accounts WHERE id={ACCOUNT})
   AND NOT EXISTS (SELECT FROM trading_books WHERE account_id={ACCOUNT})
   AND NOT EXISTS (SELECT FROM trading_import_sessions WHERE id={SESSION_ID})
   AND NOT EXISTS (SELECT FROM trading_source_artifacts WHERE id={ARTIFACT})
   AND EXISTS (SELECT FROM trading_accounts WHERE id=202)
   AND EXISTS (SELECT FROM trading_books WHERE id=302 AND account_id=202)
   AND EXISTS (SELECT FROM trading_account_controls WHERE account_id={ACCOUNT} AND owner_member_id={MEMBER})
   AND (SELECT count(*) FROM trading_account_deletion_book_primary WHERE request_id={request_id})=2;""")
        require(checks == "t", "ACCOUNT_PRIMARY_ABSENCE_OR_UNRELATED_DATA_MISMATCH")

    def scenarios(self):
        self.inspect_beans()
        self.prepare_worker()
        jobs, foreign_job_id = self.seed_compute_jobs()
        request_id, accepted = self.admit()

        self.start("go-worker", *self.worker_argv)
        receipt = self.wait_for_completion(request_id)
        self.assert_receipt(receipt, request_id, "COMPLETED")
        require(receipt["completedAt"] and receipt["backupPurgeStatus"] == "IN_PROGRESS",
                "ACCOUNT_TERMINAL_RECEIPT_DRIFT")
        require(all(receipt[name] == "COMPLETED" for name in (
            "primaryPurgeStatus", "objectPurgeStatus", "computeRuntimePurgeStatus")), "ACCOUNT_TERMINAL_COMPONENT_MISMATCH")
        checkpoints = self.sql(f"SELECT string_agg(component,',' ORDER BY component) FROM trading_deletion_checkpoints "
                               f"WHERE request_id={request_id};")
        require(checkpoints == COMPONENTS, "ACCOUNT_TERMINAL_CHECKPOINTS_MISSING")
        self.verify_primary_absence(request_id)
        self.verify_compute_and_raw_absence(str(request_id), jobs, foreign_job_id)
        self.mark("worker_proves_compute_storage_and_two_books_absent_while_foreign_data_survives")

        replay = self.delete_subtree().json()
        self.assert_receipt(replay, request_id, "COMPLETED")
        require(replay["requestedAt"] == accepted["requestedAt"] and replay["completedAt"] == receipt["completedAt"],
                "ACCOUNT_TERMINAL_REPLAY_CHANGED_RECEIPT")
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "1", "ACCOUNT_REPLAY_INSERTED_REQUEST")
        self.mark("same_key_returns_completed_receipt_after_account_purge")
