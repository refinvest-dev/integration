"""Go Normalization Worker mode wiring; no JVM, DB, network or third-party package is needed."""
import importlib.util
from pathlib import Path
import re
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

    def test_scenario_never_writes_rows(self):
        source = read("owner_query_normalization_worker_e2e.py")
        self.assertIsNone(re.search(r"\b(INSERT INTO|UPDATE \w+ SET|DELETE FROM|ALTER TABLE)\b", source))


if __name__ == "__main__":
    unittest.main()
