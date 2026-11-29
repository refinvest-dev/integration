"""Guards for race assertions; no DB, network, or service startup."""
import unittest
import json

from owner_query_account_list_snapshot_e2e import check_snapshot
from owner_query_e2e import AcceptanceFailure
from owner_query_fleet_relay import relay_failure


class SnapshotAssertionTest(unittest.TestCase):
    def test_relay_diagnostics_exclude_private_error_text_and_bound_cause_cycles(self):
        error = OSError(10014, "private URL token or body")
        outer = RuntimeError("private outer")
        outer.__cause__, error.__cause__ = error, outer
        recorded = relay_failure(outer)
        self.assertEqual([{"type": "RuntimeError"}, {"type": "OSError", "errno": 10014}], recorded)
        self.assertNotIn("private", json.dumps(recorded))

    def page(self, identities, total):
        return {"items": [{"id": identity} for identity in identities], "page": 0, "size": 100, "total": total}

    def test_exact_old_snapshot_remains_valid_after_writer_commit(self):
        old = self.page(["3", "2"], 2)
        check_snapshot(old, ["3", "2"])
        with self.assertRaises(AcceptanceFailure):
            check_snapshot(old, ["2"])

    def test_mixed_snapshot_cannot_pass_by_checking_only_total_or_item_count(self):
        for page in (self.page(["3", "2"], 1), self.page(["2"], 2), self.page(["2", "3"], 2)):
            with self.subTest(page=page), self.assertRaises(AcceptanceFailure):
                check_snapshot(page, ["3", "2"])

    def test_full_page_preserves_actual_total_beyond_page_size(self):
        identities = [str(n) for n in range(101, 0, -1)]
        check_snapshot(self.page(identities[:100], 101), identities)
        with self.assertRaises(AcceptanceFailure):
            check_snapshot(self.page(identities[:100], 100), identities)


if __name__ == "__main__":
    unittest.main()
