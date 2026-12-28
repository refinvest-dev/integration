"""Raw-only deletion mode wiring, read as text so no JVM, DB, network or third-party package is needed."""
from pathlib import Path
import re
import unittest

SCRIPTS = Path(__file__).resolve().parent


def read(name):
    return (SCRIPTS / name).read_text(encoding="utf-8-sig")


class RawArtifactDeletionModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'raw-delete'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"raw-delete"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "raw-delete"', entry)
        self.assertIn("RawArtifactDeletionAcceptance", entry)

    def test_scenario_selects_only_the_raw_only_relay_and_worker(self):
        source = read("owner_query_raw_artifact_delete_e2e.py")
        for expected in (
            '"trading-review.import-artifact-delete-proxy.enabled": True',
            '"trading-review.owner-query-proxy.enabled": False',
            "importArtifactDeleteEnabled=True", "deleteArtifactAllowed=True",
            'worker_mode = "raw-artifact-deletion"', 'worker_prefix = "TRADING_REVIEW_RAW_ARTIFACT_DELETE_"',
            "member-authority-source-artifact-delete-candidate.sql",
            "artifact_delete_allowed=true",
        ):
            self.assertIn(expected, source)
        # No other delete scope is granted or selected.
        for forbidden in ('account-delete-proxy.enabled": True', 'book-delete-proxy.enabled": True',
                          "deleteAccountAllowed=True", "deleteBookAllowed=True",
                          "account_delete_allowed=true", "book_delete_allowed=true"):
            self.assertNotIn(forbidden, source)
        # The Raw-only Worker uses neither the legacy Revision and JVM temp roots nor the Analysis inputs.
        self.assertIn('for name in ("REVISION_ROOT", "ANALYSIS_INPUT_ROOT", "CORE_TEMP_ROOTS")', source)


if __name__ == "__main__":
    unittest.main()
