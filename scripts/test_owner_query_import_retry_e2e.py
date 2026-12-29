"""Import retry mode wiring; no JVM, DB, network or third-party package is needed."""
import importlib.util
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
        import owner_query_import_retry_e2e
    return owner_query_import_retry_e2e


class ImportRetryModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'import-retry'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"import-retry"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "import-retry"', entry)

    def test_the_retry_has_a_setting_and_permissions_of_its_own(self):
        source = read("owner_query_import_retry_e2e.py")
        for expected in ("trading-review.import-retry-proxy.enabled", '"importRetryEnabled"', '"retryImportAllowed"',
                         "import_retry_allowed=TRUE", "member-authority-import-retry-candidate.sql"):
            self.assertIn(expected, source)

    def test_only_validating_sessions_count_as_one_run(self):
        one_run = scenario_module().one_run
        answers = [("a", 202, "VALIDATING"), ("b", 202, "VALIDATING")]
        self.assertTrue(one_run(answers))
        self.assertFalse(one_run(answers[:1]))
        self.assertFalse(one_run([*answers, ("b", 409, "RESOURCE_STATE_CONFLICT")]))
        self.assertFalse(one_run([*answers, ("b", 202, "ACCEPTED")]))

    def test_a_success_schema_behind_a_shared_response_is_found(self):
        import owner_query_contract as contract
        shared = {"content": {"application/json": {"schema": {"type": "object", "nullable": True}}}}
        document = {"components": {"responses": {"Shared": shared}}, "paths": {"/a": {
            "post": {"operationId": "a", "responses": {"202": {"$ref": "#/components/responses/Shared"}}},
            "get": {"operationId": "b", "responses": {"200": shared}}}}}
        schemas = contract.response_schemas(document, {"a": 202, "b": 200})
        self.assertEqual(schemas["a"], schemas["b"])
        self.assertIn("anyOf", schemas["a"])


if __name__ == "__main__":
    unittest.main()
