"""Import validate mode wiring and its pure fixtures; no JVM, DB, network or third-party package is needed."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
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
        import owner_query_import_validate_e2e
    return owner_query_import_validate_e2e


class ImportValidateModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'import-validate'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"import-validate"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "import-validate"', entry)
        self.assertIn("ImportValidateAcceptance", entry)

    def test_scenario_selects_the_three_import_relays_and_only_their_permissions(self):
        source = read("owner_query_import_validate_e2e.py")
        for expected in (
            '"trading-review.import-create-proxy.enabled": relay',
            '"trading-review.import-artifact-upload-proxy.enabled": relay',
            '"trading-review.import-validate-proxy.enabled": relay',
            "importValidateEnabled=True", "validateImportAllowed=True",
            "import_validate_allowed=TRUE", '"import-create", "import-artifact-upload", "import-validate"',
            "LegacyTradingImportValidateController", "TradingNormalizationDispatchScheduler",
        ):
            self.assertIn(expected, source)
        for forbidden in ("deleteAccountAllowed=True", "deleteBookAllowed=True", "deleteArtifactAllowed=True",
                          "account_delete_allowed=TRUE", "book_delete_allowed=TRUE", "artifact_delete_allowed=TRUE"):
            self.assertNotIn(forbidden, source)

    def test_go_admission_settings_default_to_the_v1_result_pair(self):
        module = scenario_module()
        self.assertEqual("V1", module.ImportValidateAcceptance.result_version)
        for version in ("V1", "V2"):
            self.assertEqual({"resultSchemaVersion": "TRADING_NORMALIZATION_RESULT_" + version,
                              "resultHashSpecificationVersion": "TRADING_NORMALIZATION_RESULT_HASH_" + version},
                             module.RESULT_VERSION_PINS[version])
        source = read("owner_query_import_validate_e2e.py")
        settings = re.search(r"importValidateSettings=\{(.*?)\}\)", source, re.S).group(1)
        self.assertIn('"resultVersionPin": RESULT_VERSION_PINS[self.result_version]', settings)

    def test_scheduler_observation_only_reads(self):
        source = read("owner_query_import_validate_e2e.py")
        body = source[source.index("    def processing_state("):source.index("    # -- scenarios")]
        self.assertIsNone(re.search(r"\b(INSERT|UPDATE|DELETE|ALTER)\b", body))

    def test_conclusion_needs_publication_and_ack(self):
        classify = scenario_module().classify
        self.assertEqual("PROCESSED", classify({"session": "ACCEPTED", "ack": "ACKNOWLEDGED"}))
        self.assertEqual("STALLED", classify({"session": "ACCEPTED", "ack": "PENDING"}))
        self.assertEqual("STALLED", classify({"session": "VALIDATING", "ack": None}))
        self.assertEqual("FAILED", classify({"session": "PROCESSING_FAILED", "ack": None}))
        self.assertEqual("FAILED", classify({"session": "REJECTED", "ack": None}))

    def test_pin_catalog_is_closed_over_content_hashes(self):
        module = scenario_module()
        version_set = '{"versionSetHash":"' + "a" * 64 + '"}'
        catalog = module.pin_catalog(version_set, module.TERMS)
        artifacts = catalog["artifacts"]
        for name, raw in artifacts.items():
            self.assertEqual(name, hashlib.sha256(raw).hexdigest())
        approval = catalog["approval"]
        release = json.loads(artifacts[catalog["releaseSha256"]])
        self.assertEqual(catalog["releaseSha256"], approval["expectedReleaseSha256"])
        manifest = json.loads(artifacts[release["manifestSha256"]])
        profile = release["profiles"][0]
        evidence = json.loads(artifacts[profile["approvalEvidenceSha256"]])
        snapshot = json.loads(artifacts[profile["termsSnapshot"]["sha256"]])
        self.assertEqual(module.TERMS, snapshot["instruments"])
        for document in (manifest["profiles"][0], evidence, approval["approvedBindings"][0]):
            self.assertEqual(version_set, document["versionSetJSON"])
        self.assertEqual(catalog["builds"], evidence["buildBindings"])
        self.assertEqual(catalog["builds"], approval["buildBindings"])
        self.assertEqual(4, len(artifacts))


if __name__ == "__main__":
    unittest.main()
