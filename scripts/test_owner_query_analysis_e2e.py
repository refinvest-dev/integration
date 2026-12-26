"""Analysis mode wiring and its trades; no JVM, DB, network or third-party package is needed."""
from decimal import Decimal
from fractions import Fraction
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import types
import unittest
from unittest import mock

import trading_analysis_fixture as fixture

SCRIPTS = Path(__file__).resolve().parent


def read(name):
    return (SCRIPTS / name).read_text(encoding="utf-8-sig")


def scenario_module():
    # The shared Compute fixture imports psycopg at module level. CI's lint job does not install it.
    stubs = {}
    if importlib.util.find_spec("psycopg") is None:
        stubs["psycopg"] = types.SimpleNamespace(connect=None, sql=None)
    with mock.patch.dict(sys.modules, stubs):
        import owner_query_analysis_e2e
    return owner_query_analysis_e2e


def rational(value):
    value = Fraction(value)
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def public_unit(label, **changes):
    trade = fixture.TRADES[label]
    utc = lambda text: fixture.instant(text).isoformat().replace("+00:00", "Z")
    return {"openedAt": utc(trade.opened), "closedAt": utc(trade.closed), "direction": trade.direction,
            "outcome": {"classification": "LOSS" if label in fixture.LOSSES else "WIN",
                        "netTradingPnl": {"amount": str(trade.net_pnl)}},
            "initialQuantity": {"value": str(trade.quantity)}, "initialNotional": {"amount": str(trade.notional)},
            "reconstructionStatus": "COMPLETE", "reconciliationStatus": "EXACT", **changes}


class AnalysisModeTest(unittest.TestCase):
    def test_mode_is_registered_in_launcher_parser_and_dispatch(self):
        launcher = read("test-trading-owner-query-service.ps1")
        self.assertIn("'analysis'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        entry = read("owner_query_e2e.py")
        self.assertIn('"analysis"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "analysis"', entry)
        self.assertIn("AnalysisAcceptance", entry)

    def test_result_version_is_not_a_choice_of_this_mode(self):
        rejected = subprocess.run([sys.executable, "-B", str(SCRIPTS / "owner_query_e2e.py"), "--core-mode",
                                   "analysis", "--result-version", "V2"], capture_output=True, text=True, timeout=60)
        self.assertEqual(2, rejected.returncode)

    def test_operations_have_a_setting_column_permission_and_controller_of_their_own(self):
        operations = list(scenario_module().OPERATIONS.values())
        self.assertEqual(8, len(operations))
        for field in ("path", "setting", "column", "permission", "controller"):
            self.assertEqual(8, len({getattr(operation, field) for operation in operations}), field)

    def test_worker_environment_uses_only_the_prefix_of_its_mode(self):
        module = scenario_module()
        env = module.worker_environment(
            {"PATH": "p", "TRADING_REVIEW_ANALYSIS_MAX_TRADES": "9"}, database_url="url", address="127.0.0.1:1",
            settings={"SNOWFLAKE_NODE": "38"}, api_key="key", mode="analysis", prefix=module.WORKER_PREFIX, connections=9)
        self.assertEqual("analysis", env["TRADING_REVIEW_WORKER_MODE"])
        self.assertEqual("38", env["TRADING_REVIEW_ANALYSIS_WORKER_SNOWFLAKE_NODE"])
        self.assertEqual("9", env["TRADING_REVIEW_DB_MAX_CONNS"])
        self.assertNotIn("TRADING_REVIEW_ANALYSIS_MAX_TRADES", env)
        self.assertFalse([name for name in env if name.startswith("TRADING_REVIEW_NORMALIZATION_")])

    def test_modes_before_this_one_keep_their_files_and_compute_settings(self):
        module = scenario_module()
        base = module.NormalizationWorkerAcceptance
        mode = types.SimpleNamespace(args=types.SimpleNamespace(integration_path=SCRIPTS.parent))
        files = base.import_files(mode)
        self.assertEqual({"TRADE_HISTORY", "POSITION_HISTORY"}, set(files))
        self.assertTrue(all(files.values()))
        self.assertNotEqual(files, fixture.import_files(module.SYMBOL))
        self.assertEqual({}, base.extra_compute_environment(mode))
        env = module.worker_environment({}, database_url="url", address="127.0.0.1:1", settings={"INTERVAL": "500ms"},
                                        api_key="key")
        self.assertEqual("normalization", env["TRADING_REVIEW_WORKER_MODE"])
        self.assertEqual("500ms", env["TRADING_REVIEW_NORMALIZATION_INTERVAL"])
        self.assertEqual("8", env["TRADING_REVIEW_DB_MAX_CONNS"])

    def test_nullable_becomes_a_null_type(self):
        convert = scenario_module().json_schema
        self.assertEqual({"type": "string"}, convert({"type": "string", "nullable": False}))
        self.assertEqual({"properties": {"a": {"anyOf": [{"$ref": "#/components/schemas/A"}, {"type": "null"}]}}},
                         convert({"properties": {"a": {"$ref": "#/components/schemas/A", "nullable": True}}}))

    def test_only_a_failure_or_an_acknowledged_result_ends_the_watch(self):
        finished = scenario_module().finished
        self.assertTrue(finished({"run": "FAILED", "ack": None}))
        self.assertTrue(finished({"run": "COMPLETED", "ack": "ACKED"}))
        for state in ({"run": "COMPLETED", "ack": "PENDING"}, {"run": "RUNNING", "ack": None}):
            self.assertFalse(finished(state))

    def test_scenario_writes_only_authority_columns_and_the_worker_node(self):
        source = read("owner_query_analysis_e2e.py")
        written = re.findall(r"\b(?:INSERT INTO|UPDATE|DELETE FROM|ALTER TABLE) (\w+)", source)
        self.assertEqual({"trading_review_snowflake_nodes", "auth_authority_callers"}, set(written))


class TradesTest(unittest.TestCase):
    def test_trades_do_not_overlap_and_only_the_last_is_outside_the_period(self):
        ordered = list(fixture.TRADES.values())
        for earlier, later in zip(ordered, ordered[1:]):
            self.assertLess(fixture.instant(earlier.closed), fixture.instant(later.opened))
        inside = [label for label, trade in fixture.TRADES.items()
                  if fixture.PERIOD["startInclusive"] <= fixture.instant(trade.closed).strftime("%Y-%m-%dT%H:%M:%SZ")
                  < fixture.PERIOD["endExclusive"]]
        self.assertEqual(sorted(set(fixture.TRADES) - {fixture.OUTSIDE}), inside)
        self.assertEqual(scenario_module().MAX_TRADES, len(inside))

    def test_losses_are_the_trades_that_lost_money(self):
        self.assertEqual(fixture.LOSSES, {label for label, trade in fixture.TRADES.items() if trade.net_pnl < 0})
        self.assertEqual(Decimal("-20.20"), fixture.TRADES["B"].net_pnl)
        self.assertEqual(Decimal("29.80"), fixture.TRADES["E"].net_pnl)

    def test_files_hold_two_fills_and_one_position_a_trade(self):
        files = {role: raw.decode("utf-8-sig").split("\r\n") for role, raw in fixture.import_files("SYM").items()}
        self.assertEqual({"TRADE_HISTORY": 22, "POSITION_HISTORY": 12}, {role: len(rows) for role, rows in files.items()})
        self.assertEqual("883800000001,2026-01-02 12:30:00,SYM,BUY,102.00,3,306.00,0.10USDT,-6.00,true,false,"
                         "833800001007,843800001007", files["TRADE_HISTORY"][8])
        self.assertEqual("SYM,Isolated,Short,100.00,102.00,3,3,-6.00,2026-01-02 12:00:00,2026-01-02 12:30:00,Closed",
                         files["POSITION_HISTORY"][4])

    def test_public_values_are_compared_exactly(self):
        expected = {"count": 2, "rate": Fraction(1, 3), "reason": "X", "none": None, "inner": {"median": Fraction(5)}}
        actual = {"count": 2, "rate": rational("1/3"), "reason": "X", "none": None, "inner": {"median": rational(5)}}
        self.assertEqual([], fixture.differences(actual, expected))
        for name, value in (("count", 3), ("rate", rational("33/100")), ("rate", None), ("reason", None), ("none", "X"),
                            ("none", rational(0))):
            self.assertEqual([name], fixture.differences({**actual, name: value}, expected), (name, value))
        self.assertEqual(["inner.median"], fixture.differences({**actual, "inner": {"median": rational(6)}}, expected))
        self.assertEqual(["inner.median"], fixture.differences({**actual, "inner": None}, expected))
        self.assertEqual(list(expected)[:-1] + ["inner.median"], fixture.differences({}, expected))

    def test_review_unit_facts_are_compared_with_their_trade(self):
        for label in fixture.TRADES:
            self.assertEqual(label, fixture.label_of(public_unit(label)))
            self.assertEqual([], fixture.unit_differences(public_unit(label)))
        self.assertEqual(["B.direction"], fixture.unit_differences(public_unit("B", direction="SHORT")))
        self.assertEqual(["B.initialNotional"], fixture.unit_differences(public_unit("B", initialNotional={"amount": "400.01"})))
        self.assertEqual(["B.reconciliation"], fixture.unit_differences(public_unit("B", reconciliationStatus="AMBIGUOUS")))


if __name__ == "__main__":
    unittest.main()
