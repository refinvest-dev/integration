"""Go SQL of the deletion harnesses; no JVM, DB, network or third-party package is needed."""
import importlib.util
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

from trading_deletion_migrations import ACCOUNT_CONTROLS, REPROCESSING, deletion_migrations, relative_names

SCRIPTS = Path(__file__).resolve().parent
GO = SCRIPTS.parent.parent / "trading-review-api/trading-review-api"
RECORD = ("0001_upload.sql", "0002_parents.sql", ACCOUNT_CONTROLS, "0004_worksets.sql")
ANALYSIS = ("0001_account.sql", "0002_session.sql")


def checkout(root, record=RECORD, analysis=ANALYSIS, candidate=True):
    names = [*("migrations/tradingrecord/" + name for name in record), *("migrations/analysis/" + name for name in analysis)]
    for name in names + [REPROCESSING] * candidate:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("-- synthetic", encoding="utf-8")
    return root


class DeletionMigrationsTest(unittest.TestCase):
    def test_record_precedes_analysis_and_the_candidate_and_leaves_the_account_controls_out(self):
        with tempfile.TemporaryDirectory() as directory:
            root = checkout(Path(directory))
            self.assertEqual([
                "migrations/tradingrecord/0001_upload.sql", "migrations/tradingrecord/0002_parents.sql",
                "migrations/tradingrecord/0004_worksets.sql", "migrations/analysis/0001_account.sql",
                "migrations/analysis/0002_session.sql", REPROCESSING,
            ], relative_names(root, deletion_migrations(root)))

    def test_a_moved_renamed_or_removed_file_is_rejected(self):
        cases = {
            "first removed": dict(record=RECORD[1:]),
            "gap": dict(record=(*RECORD[:1], *RECORD[2:])),
            "duplicate": dict(analysis=(*ANALYSIS, "0002_other.sql")),
            "invalid": dict(analysis=(*ANALYSIS, "run-guard.sql")),
            "no analysis": dict(analysis=()),
            "no account controls": dict(record=(*RECORD[:2], "0003_other.sql")),
            "no candidate": dict(candidate=False),
        }
        for case, change in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(ValueError):
                    deletion_migrations(checkout(Path(directory), **change))

    def test_a_harness_stops_before_it_creates_or_starts_anything(self):
        # The shared Compute fixture imports psycopg at module level. CI's lint job does not install it.
        stubs = {}
        if importlib.util.find_spec("psycopg") is None:
            stubs["psycopg"] = types.SimpleNamespace(connect=None, sql=None)
        with mock.patch.dict(sys.modules, stubs), tempfile.TemporaryDirectory() as directory:
            from book_normalization_deletion_e2e import BookNormalizationAcceptance
            from owner_query_account_book_delete_cutover_e2e import AccountBookDeletionCutoverAcceptance
            from owner_query_account_delete_e2e import AccountDeletionAcceptance
            from owner_query_book_delete_e2e import BookDeletionAcceptance
            from owner_query_e2e import AcceptanceFailure
            from owner_query_import_session_delete_e2e import ImportSessionDeletionAcceptance
            from owner_query_raw_artifact_delete_e2e import RawArtifactDeletionAcceptance

            root = checkout(Path(directory) / "go", candidate=False)
            output = Path(directory) / "output"
            for harness in (BookNormalizationAcceptance, BookDeletionAcceptance, AccountDeletionAcceptance,
                            RawArtifactDeletionAcceptance, ImportSessionDeletionAcceptance,
                            AccountBookDeletionCutoverAcceptance):
                with self.subTest(harness=harness.__name__):
                    with self.assertRaisesRegex(AcceptanceFailure, re.escape(REPROCESSING)):
                        harness(types.SimpleNamespace(go_path=root, output_root=output))
                    self.assertFalse(output.exists())

    def test_every_go_file_the_scripts_name_is_in_the_checkout(self):
        if not GO.is_dir():
            self.skipTest("no Go checkout beside this repository")
        self.assertTrue(deletion_migrations(GO))
        named = re.compile(r"\b(?:migrations/)?((?:tradingrecord|analysis)/[0-9]{4}_[a-z0-9_]+\.sql)\b")
        for script in SCRIPTS.glob("*.py"):
            if script == Path(__file__).resolve():
                continue
            for name in set(named.findall(script.read_text(encoding="utf-8-sig"))):
                with self.subTest(script=script.name, name=name):
                    self.assertTrue((GO / "migrations" / name).is_file())


if __name__ == "__main__":
    unittest.main()
