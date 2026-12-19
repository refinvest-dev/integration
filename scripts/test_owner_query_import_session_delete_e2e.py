"""ImportSession deletion mode wiring, read as text so no JVM, DB, network or third-party package is needed."""
from pathlib import Path
import re
import unittest

SCRIPTS = Path(__file__).resolve().parent


def read(name):
    return (SCRIPTS / name).read_text(encoding="utf-8-sig")


class ImportSessionDeletionModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'import-session-delete'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"import-session-delete"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "import-session-delete"', entry)
        self.assertIn("ImportSessionDeletionAcceptance", entry)

    def test_scenario_selects_only_the_import_session_relay_and_worker(self):
        source = read("owner_query_import_session_delete_e2e.py")
        for expected in (
            '"trading-review.import-session-delete-proxy.enabled": True',
            '"trading-review.owner-query-proxy.enabled": False',
            "importSessionDeleteEnabled=True", "deleteImportSessionAllowed=True",
            'worker_mode = "import-session-deletion"',
            'worker_prefix = "TRADING_REVIEW_IMPORT_SESSION_DELETE_"',
            "member-authority-import-session-delete-candidate.sql",
            "import_session_delete_allowed=true",
        ):
            self.assertIn(expected, source)
        # No other delete scope is granted or selected.
        for forbidden in ('account-delete-proxy.enabled": True', 'book-delete-proxy.enabled": True',
                          'import-artifact-delete-proxy.enabled": True', "deleteAccountAllowed=True",
                          "deleteBookAllowed=True", "deleteArtifactAllowed=True",
                          "account_delete_allowed=true", "book_delete_allowed=true", "artifact_delete_allowed=true"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
