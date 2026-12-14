"""Guard the report's blocking decisions without opening a database connection."""
from datetime import datetime, timezone
import unittest

from trading_deletion_handoff_inventory import (
    CORE_TABLES, GO_MARKER_TABLES, classification, schema_mode, summarize,
)


def request(**changes):
    return {
        "request_id": "9223372036854775806", "target_type": "TRADING_ACCOUNT",
        "requested_scope": "ACCOUNT_SUBTREE", "state": "REQUESTED", "lease": "NONE",
        "has_completion": False, "completion_present": False, "remediation": False,
        "legacy_coverage_unknown": False, "has_go_marker": False, "matches_go_provenance": False,
        "has_analysis_or_reprocessing_runs": False, **changes,
    }


NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


class DeletionHandoffInventoryTest(unittest.TestCase):
    def test_core_controls_alone_do_not_mark_a_go_deletion_schema(self):
        self.assertEqual("CORE_BASELINE", schema_mode(CORE_TABLES | {"trading_account_controls"}))
        self.assertEqual("PARTIAL_GO", schema_mode(CORE_TABLES | {"trading_book_deletion_parents"}))
        self.assertEqual("GO_DELETION_SCHEMA",
                         schema_mode(CORE_TABLES | GO_MARKER_TABLES | {"trading_account_controls"}))
        self.assertEqual("BLOCKED", summarize(NOW, "PARTIAL_GO", [])["result"])

    def test_open_core_scopes_keep_a_distinct_disposition(self):
        self.assertEqual("NEEDS_CORE_DISPOSITION", classification(request(), "GO_DELETION_SCHEMA"))
        for target_type, scope in (
            ("TRADING_SOURCE_ARTIFACT", "RAW_ONLY"),
            ("TRADING_IMPORT_SESSION", "IMPORT_SESSION_SUBTREE"),
            ("TRADING_IMPORT_SESSION", "IMPORT_SUBTREE"),
        ):
            with self.subTest(scope=scope):
                row = request(target_type=target_type, requested_scope=scope)
                self.assertEqual("CORE_ONLY_PENDING", classification(row, "GO_DELETION_SCHEMA"))
        self.assertEqual("UNRECOGNIZED_REQUEST",
                         classification(request(requested_scope="RAW_ONLY"), "CORE_BASELINE"))

    def test_go_provenance_has_to_match_and_related_run_scopes_block(self):
        self.assertEqual("INCONSISTENT_GO_PROVENANCE", classification(request(has_go_marker=True), "GO_DELETION_SCHEMA"))
        go = request(has_go_marker=True, matches_go_provenance=True)
        self.assertEqual("GO_PENDING_CANDIDATE", classification(go, "GO_DELETION_SCHEMA"))
        go["has_analysis_or_reprocessing_runs"] = True
        self.assertEqual("UNSUPPORTED_GO_RUN_SCOPE", classification(go, "GO_DELETION_SCHEMA"))

    def test_active_lease_blocks_without_changing_request_ownership(self):
        for lease, expected in (
            ("NONE", "NO_BLOCKING_ROWS_OBSERVED"), ("EXPIRED", "NO_BLOCKING_ROWS_OBSERVED"),
            ("ACTIVE", "BLOCKED"), ("INCONSISTENT", "BLOCKED"),
        ):
            with self.subTest(lease=lease):
                report = summarize(NOW, "GO_DELETION_SCHEMA",
                                   [request(has_go_marker=True, matches_go_provenance=True, lease=lease)])
                self.assertEqual(expected, report["result"])
                self.assertEqual({"GO_PENDING_CANDIDATE": 1}, report["counts"])
                self.assertEqual("9223372036854775806", report["requests"][0]["requestId"])

    def test_failed_untrusted_and_remediation_requests_remain_visible(self):
        report = summarize(NOW, "CORE_BASELINE", [
            request(state="FAILED"), request(legacy_coverage_unknown=True),
            request(remediation=True), request(completion_present=True),
        ])
        self.assertEqual("BLOCKED", report["result"])
        self.assertEqual(4, report["blockingRequests"])
        self.assertEqual({"FAILED_NEEDS_DISPOSITION": 1, "INCONSISTENT_COMPLETION": 1,
                          "NEEDS_RECOVERY_REVIEW": 2}, report["counts"])
