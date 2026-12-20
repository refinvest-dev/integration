"""Go Normalization Worker mode wiring; no JVM, DB, network or third-party package is needed."""
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent


def read(name):
    return (SCRIPTS / name).read_text(encoding="utf-8-sig")


def scenario_module():
    # The shared Compute fixture imports psycopg at module level. CI's lint job does not install it.
    stubs = {}
    if importlib.util.find_spec("psycopg") is None:
        stubs["psycopg"] = types.SimpleNamespace(connect=None, sql=None)
    with mock.patch.dict(sys.modules, stubs):
        import owner_query_normalization_worker_e2e
    return owner_query_normalization_worker_e2e


class NormalizationWorkerModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'normalization-worker'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"normalization-worker"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "normalization-worker"', entry)
        self.assertIn("NormalizationWorkerAcceptance", entry)

    def test_core_scheduler_switch_is_detected_from_the_checked_out_core(self):
        module = scenario_module()
        with tempfile.TemporaryDirectory() as directory:
            resources = Path(directory) / "app/src/main/resources"
            resources.mkdir(parents=True)
            application = resources / "application.yaml"
            application.write_text("refinvest:\n  compute:\n    enabled: false\n", encoding="utf-8")
            self.assertFalse(module.core_scheduler_switch(Path(directory)))
            application.write_text(f"scheduler-enabled: ${{{module.SCHEDULER_SWITCH_ENV}:true}}\n", encoding="utf-8")
            self.assertTrue(module.core_scheduler_switch(Path(directory)))

    def test_worker_environment_inherits_nothing_of_the_api_process(self):
        env = scenario_module().worker_environment(
            {"PATH": "p", "TRADING_REVIEW_API_MODE": "owner-query", "TRADING_REVIEW_IMPORT_PIN_DIRECTORY": "d",
             "PGPASSWORD": "x", "REFINVEST_OTHER": "y"},
            database_url="url", address="127.0.0.1:1", settings={"LEASE": "1m"}, api_key="key")
        self.assertEqual("p", env["PATH"])
        self.assertEqual("normalization", env["TRADING_REVIEW_WORKER_MODE"])
        self.assertEqual("1m", env["TRADING_REVIEW_NORMALIZATION_LEASE"])
        self.assertEqual("key", env["REFINVEST_INTERNAL_API_KEY"])
        for leaked in ("TRADING_REVIEW_API_MODE", "TRADING_REVIEW_IMPORT_PIN_DIRECTORY", "PGPASSWORD", "REFINVEST_OTHER"):
            self.assertNotIn(leaked, env)

    def test_result_version_is_an_explicit_choice_of_this_mode_only(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("[ValidateSet('V1', 'V2')][string]$ResultVersion = 'V1'", launcher)
        self.assertIn("'--result-version', $ResultVersion", launcher)
        self.assertIn('parser.add_argument("--result-version", choices=("V1", "V2"), default="V1")',
                      read("owner_query_e2e.py"))
        rejected = subprocess.run([sys.executable, "-B", str(SCRIPTS / "owner_query_e2e.py"), "--core-mode",
                                   "import-validate", "--result-version", "V2"],
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(2, rejected.returncode)
        self.assertIn("only supported by --core-mode normalization-worker", rejected.stderr)

    def test_published_rows_must_match_the_selected_pair(self):
        module = scenario_module()

        def published(version, **changes):
            pair = module.result_pair(version)
            rows = 2 if version == "V2" else 0
            return {"run": pair, "dispatches": [pair], "revision": pair, "declaredReviewUnits": 2, "reviewUnits": 2,
                    "supplementRows": rows, "reviewUnitsWithoutSupplement": 2 - rows,
                    "supplementSections": int(version == "V2"), **changes}

        self.assertTrue(module.published_as(published("V1"), "V1"))
        self.assertTrue(module.published_as(published("V2"), "V2"))
        self.assertFalse(module.published_as(published("V1"), "V2"))
        self.assertFalse(module.published_as(published("V2"), "V1"))
        for version, changes in (
                ("V2", {"supplementRows": 1, "reviewUnitsWithoutSupplement": 1}),
                ("V2", {"revision": module.result_pair("V1")}),
                ("V2", {"dispatches": [module.result_pair("V1")]}),
                ("V2", {"declaredReviewUnits": 3}),
                ("V2", {"reviewUnits": 0, "declaredReviewUnits": 0, "supplementRows": 0}),
                ("V1", {"supplementRows": 2, "reviewUnitsWithoutSupplement": 0})):
            self.assertFalse(module.published_as(published(version, **changes), version), (version, changes))

    def test_scenario_never_writes_rows(self):
        source = read("owner_query_normalization_worker_e2e.py")
        self.assertIsNone(re.search(r"\b(INSERT INTO|UPDATE \w+ SET|DELETE FROM|ALTER TABLE)\b", source))


if __name__ == "__main__":
    unittest.main()
