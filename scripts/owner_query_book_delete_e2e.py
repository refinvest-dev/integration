"""Book deletion through Core, Go API and Worker, and a real Compute process."""
from __future__ import annotations

import time

from owner_query_e2e import ACCOUNT, BOOK, MEMBER, AcceptanceFailure, private_write, require
from owner_query_subtree_delete_e2e import ARTIFACT, COMPONENTS, NODE, OTHER_MEMBER, SubtreeDeletionAcceptance


class BookDeletionAcceptance(SubtreeDeletionAcceptance):
    scenario_source = "owner_query_book_delete_e2e.py"
    worker_mode = "book-deletion"
    worker_prefix = "TRADING_REVIEW_BOOK_DELETE_"
    delete_path = "/trading-books/" + BOOK
    delete_key = "fixture.book-delete"

    def configure(self):
        super().configure()
        self.go_config.update(metadataEnabled=False, bookDeleteEnabled=True, snowflakeNode=NODE, snowflakeTimeout="1s")
        self.go_config["callers"][0].update(readAllowed=False, deleteBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.owner-query-proxy.enabled": False,
                              "trading-review.book-delete-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-book-delete", fixtureWriterOnly=True)

    def scenarios(self):
        self.inspect_beans()
        self.prepare_worker()
        jobs, foreign_job_id = self.seed_compute_jobs()

        self.delete_subtree(403, csrf=False)
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "0", "CSRF_FAILURE_CREATED_DELETION")
        accepted = self.delete_subtree().json()
        request_id = accepted["id"]
        require(type(request_id) is str and request_id.isascii() and request_id.isdecimal() and accepted["state"] == "REQUESTED",
                "BOOK_DELETE_ADMISSION_MISMATCH")
        require(self.sql(f"SELECT count(*) FROM trading_reprocessing_book_deletion_worksets WHERE request_id={int(request_id)};") == "1",
                "GO_BOOK_DELETE_ADMISSION_NOT_USED")
        url = self.core_origin + "/trading-deletion-requests/" + request_id
        foreign_response = self.session.get(url, headers={"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=OTHER_MEMBER)},
                                            timeout=(3, 8))
        require(foreign_response.status_code == 404, "FOREIGN_DELETION_RECEIPT_VISIBLE")
        self.mark("core_jwt_csrf_relays_to_go_and_creates_original_request")

        self.start("go-worker", *self.worker_argv)
        deadline = time.monotonic() + 45
        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token()}
        while time.monotonic() < deadline:
            response = self.session.get(url, headers=headers, timeout=(3, 8))
            require(response.status_code == 200, "BOOK_DELETE_RECEIPT_GET_FAILED")
            receipt = response.json()
            require(receipt["state"] != "FAILED", "BOOK_DELETE_FAILED")
            if receipt["state"] == "COMPLETED":
                break
            time.sleep(0.25)
        else:
            raise AcceptanceFailure("BOOK_DELETE_NOT_COMPLETED")

        require(receipt["id"] == request_id and receipt["affectedResources"] == accepted["affectedResources"]
                and receipt["completedAt"] and receipt["backupPurgeStatus"] == "IN_PROGRESS", "TERMINAL_RECEIPT_DRIFT")
        require(all(receipt[name] == "COMPLETED" for name in (
            "primaryPurgeStatus", "objectPurgeStatus", "computeRuntimePurgeStatus")), "INCOMPLETE_TERMINAL_PROJECTION")
        checkpoint = self.sql(f"SELECT string_agg(component,',' ORDER BY component) FROM trading_deletion_checkpoints "
                              f"WHERE request_id={int(request_id)};")
        require(checkpoint == COMPONENTS, "TERMINAL_CHECKPOINTS_MISSING")
        self.verify_compute_and_raw_absence(request_id, jobs, foreign_job_id)
        require(self.sql(f"SELECT count(*) FROM trading_source_artifacts WHERE id={ARTIFACT};") == "0" and
                self.sql("SELECT count(*) FROM trading_books WHERE id=302;") == "1", "BOOK_DB_ABSENCE_MISMATCH")
        book_parents = self.args.go_path / "migrations/tradingrecord/0002_book_deletion_parents.sql"
        if book_parents.is_file():
            retained = self.sql(f"""
SELECT count(*) FROM trading_book_deletion_parents p
JOIN trading_deletion_requests r ON r.id=p.request_id AND r.deletion_generation=p.deletion_generation
WHERE p.request_id={int(request_id)} AND p.owner_member_id={MEMBER} AND p.account_id={ACCOUNT} AND p.book_id={BOOK}
    AND NOT EXISTS (SELECT 1 FROM trading_books b WHERE b.id=p.book_id);""")
            require(retained == "1", "BOOK_PARENT_NOT_RETAINED_AFTER_PURGE")
            self.mark("book_parent_relation_survives_primary_purge")
        self.mark("worker_calls_real_compute_and_core_reads_committed_terminal_state")
        replay = self.delete_subtree().json()
        require(replay["id"] == request_id and replay["completedAt"] == receipt["completedAt"] and
                replay["state"] == "COMPLETED", "BOOK_DELETE_REPLAY_CHANGED_RECEIPT")
        require(self.sql("SELECT count(*) FROM trading_deletion_requests;") == "1", "DELETE_REPLAY_INSERTED_REQUEST")
        self.mark("same_delete_key_replays_original_terminal_receipt")
