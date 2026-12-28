"""Ledger revision mode wiring; no JVM, DB, network or third-party package is needed."""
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
        import owner_query_ledger_revision_e2e
    return owner_query_ledger_revision_e2e


class LedgerRevisionModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'ledger-revision'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"ledger-revision"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "ledger-revision"', entry)

    def test_the_two_reads_share_no_setting(self):
        operations = list(scenario_module().OPERATIONS.values())
        self.assertEqual(2, len(operations))
        for field in ("path", "setting", "column", "permission", "controller"):
            self.assertEqual(2, len({getattr(operation, field) for operation in operations}), field)

    def test_copies_have_an_id_and_rows_of_their_own(self):
        module = scenario_module()
        self.assertRegex(module.copied(7), "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        text = module.copies_sql("source", 11, 16, 3)
        self.assertEqual(3, text.count("generate_series(11,16)"))
        self.assertIn("generate_series(1,3)", text)
        self.assertIn('{"code":"X","severity":"ERROR","artifactRole":"TRADE_HISTORY"}', text)

    def test_only_success_schemas_that_the_contract_has_are_used(self):
        import owner_query_contract as contract

        document = {"components": {"schemas": {"A": {"type": "string", "nullable": True}}}, "paths": {"/a": {
            "parameters": [], "get": {"operationId": "read", "responses": {"200": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/A"}}}}}}}}}
        schema = contract.response_schemas(document, {"read": 200})["read"]
        self.assertEqual("#/components/schemas/A", schema["$ref"])
        self.assertEqual({"anyOf": [{"type": "string"}, {"type": "null"}]}, schema["components"]["schemas"]["A"])
        with self.assertRaises(Exception):
            contract.response_schemas(document, {"read": 200, "other": 200})

    def test_scenario_writes_rows_only_for_the_copies_and_the_authority(self):
        source = read("owner_query_ledger_revision_e2e.py") + scenario_module().copies_sql("source", 1, 1, 0)
        source = source.replace("INSERT INTO {table}", "")
        written = re.findall(r"\b(?:INSERT INTO|UPDATE|DELETE FROM|ALTER TABLE) (\w+)", source)
        self.assertEqual({"trading_ledger_revisions", "trading_ledger_revision_records", "trading_ledger_review_units",
                          "auth_authority_callers", "auth_member_access"}, set(written))


if __name__ == "__main__":
    unittest.main()
