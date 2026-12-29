"""Runtime role option and activation rehearsal wiring; no JVM, DB or network is needed."""
import importlib.util
from pathlib import Path
import re
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import owner_query_runtime_roles as roles

GRANTS = """-- comment
SET LOCAL search_path = :"trading_schema";
GRANT USAGE ON SCHEMA :"trading_schema" TO :"api_role";
GRANT SELECT, UPDATE (id) ON trading_books TO :"api_role";
"""
LOCKS = 'GRANT EXECUTE ON FUNCTION lock_trading_book_create_member(bigint, bigint) TO :"api_role";\n'


class RuntimeRolesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = Path(folder.name) / "engineering/sql/runtime-roles"
        directory.mkdir(parents=True)
        for name, text in {"api.sql": GRANTS, "worker.sql": GRANTS.replace("api_role", "worker_role"),
                           "api-member-locks.sql": LOCKS, "check.sql": "SELECT 1;"}.items():
            (directory / name).write_text(text, encoding="utf-8")
        self.statements, self.answers = [], {}
        self.run_ = types.SimpleNamespace(
            schema="tnorm_0123456789ab", secrets=set(), evidence={}, sql=self.sql,
            args=types.SimpleNamespace(go_path=Path(folder.name), go_binary=Path("api.exe"), go_worker_binary=Path("worker.exe")))
        self.roles = roles.RuntimeRoles(self.run_)

    def sql(self, statement, *, scoped=True):
        self.statements.append(statement)
        return next((answer for part, answer in self.answers.items() if part in statement), "")

    def test_reads_relations_and_functions_and_refuses_a_line_it_does_not_know(self):
        self.assertEqual([(name, function) for _, name, function in roles.read_grants(GRANTS + LOCKS)],
                         [("trading_books", False), ("lock_trading_book_create_member(bigint, bigint)", True)])
        with self.assertRaisesRegex(roles.RoleFailure, "UNREADABLE_GRANT"):
            roles.read_grants("GRANT ALL ON ALL TABLES IN SCHEMA x TO y;")

    def test_only_a_go_process_gets_a_role_and_keeps_its_address(self):
        self.answers = {"json_array_elements": '["trading_books"]'}
        url = "postgres://owner:p%40ss@127.0.0.1:6000/refinvest_integration?sslmode=disable&search_path=tnorm_0123456789ab"
        env = {roles.DATABASE_KEY: url, "OTHER": "kept"}
        self.assertIs(self.roles.environment(["java"], env), env)
        api = self.roles.environment(["api.exe"], env)
        worker = self.roles.environment(["worker.exe"], {**env, "TRADING_REVIEW_WORKER_MODE": "normalization"})
        for kind, changed in (("api", api), ("worker", worker)):
            self.assertRegex(changed[roles.DATABASE_KEY], rf"^postgres://tnorm_0123456789ab_{kind}:[^@]+@127\.0\.0\.1:6000/"
                             r"refinvest_integration\?sslmode=disable&search_path=tnorm_0123456789ab$")
            self.assertIn(changed[roles.DATABASE_KEY], self.run_.secrets)
        self.assertEqual((env[roles.DATABASE_KEY], api["OTHER"]), (url, "kept"))
        self.assertEqual(self.run_.evidence["runtimeRoles"]["startedAs"], {"api": 1, "worker": 1})
        self.assertEqual(self.run_.evidence["runtimeRoles"]["notInThisSchema"], ["lock_trading_book_create_member(bigint, bigint)"])
        self.assertEqual(sum("CREATE ROLE" in statement for statement in self.statements), 2)
        self.assertEqual(sum("BEGIN;" in statement for statement in self.statements), 1)

    def test_a_finding_of_the_check_stops_the_run(self):
        self.answers = {"json_array_elements": "[]", "SELECT 1;": "OWNS_RELATION|x.trading_books"}
        with self.assertRaisesRegex(roles.RoleFailure, "RUNTIME_ROLE_TOO_STRONG"):
            self.roles.install()

    def test_whole_files_run_as_the_owner_and_nothing_is_skipped(self):
        self.roles.install_files("tnorm_0123456789ab_owner")
        applied = [statement for statement in self.statements if "SET LOCAL ROLE tnorm_0123456789ab_owner;" in statement]
        self.assertEqual(len(applied), 3)
        self.assertTrue(all(statement.rstrip().endswith("COMMIT;") for statement in applied))
        self.assertEqual(self.run_.evidence["runtimeRoles"]["notInThisSchema"], [])

    def test_drops_only_the_roles_it_created(self):
        self.roles.drop()
        self.assertEqual(self.statements, [])
        self.roles.create()
        self.roles.drop()
        self.assertEqual([s for s in self.statements if s.startswith("DROP")],
                         [f"DROP OWNED BY tnorm_0123456789ab_{kind}; DROP ROLE tnorm_0123456789ab_{kind};" for kind in ("api", "worker")])

    def test_refuses_a_schema_it_does_not_own(self):
        self.run_.schema = "public"
        with self.assertRaisesRegex(roles.RoleFailure, "UNSAFE_ROLE_SCHEMA"):
            roles.RuntimeRoles(self.run_)


class ConnectionRetryTest(unittest.TestCase):
    def test_only_a_first_connection_that_failed_with_10014_is_tried_again(self):
        from owner_query_e2e import windows_connection_failed
        failed = 'psql: error: connection to server at "127.0.0.1", port 1 failed: Bad address (0x0000271E/10014)'
        self.assertTrue(windows_connection_failed(2, failed))
        self.assertTrue(windows_connection_failed(
            2, 'psql: 오류: "127.0.0.1" 포트 1 서버에 접속 할 수 없음: Bad address (0x0000271E/10014)\n\t해당 호스트에'))
        self.assertFalse(windows_connection_failed(2, failed.replace("psql: ", "psql:<stdin>:3: ")))
        self.assertFalse(windows_connection_failed(3, failed))
        self.assertFalse(windows_connection_failed(2, "psql:<stdin>:1: error: connection to server was lost"))
        self.assertFalse(windows_connection_failed(2, failed.replace("10014", "10061")))


class AuthorityObserverTest(unittest.TestCase):
    def observer(self, *answers):
        import owner_query_authority_observer as module
        observer = module.AuthorityObserver.__new__(module.AuthorityObserver)
        observer.target, observer.failures, observer.lock = "https://127.0.0.1:1/x", [], threading.Lock()
        observer.session = types.SimpleNamespace(post=mock.Mock(side_effect=answers))
        return observer

    def test_only_a_check_that_never_reached_core_is_sent_again(self):
        failure = type("RequestException", (OSError,), {})
        requests = types.SimpleNamespace(RequestException=failure, ReadTimeout=type("ReadTimeout", (failure,), {}),
                                         ConnectionError=type("ConnectionError", (failure,), {}))
        stubbed = mock.patch.dict(sys.modules, {"requests": requests})
        stubbed.start()
        self.addCleanup(stubbed.stop)
        refused = requests.ConnectionError("NewConnectionError: [WinError 10014]")
        observer = self.observer(refused, "answer")
        self.assertEqual(observer.forward(b"", {}), "answer")
        self.assertEqual(observer.failures, ["NOT_CONNECTED_10014_TRIED_AGAIN"])
        for error in (requests.ReadTimeout("late"), requests.ConnectionError("Connection aborted 10054"),
                      requests.ConnectionError("NewConnectionError: 10061")):
            observer = self.observer(error, "answer")
            with self.assertRaises(requests.RequestException):
                observer.forward(b"", {})
            self.assertEqual(observer.session.post.call_count, 1)
        observer = self.observer(refused, refused, refused, "answer")
        with self.assertRaises(requests.ConnectionError):
            observer.forward(b"", {})


class ReceiptTimeTest(unittest.TestCase):
    def test_trailing_zeros_do_not_change_an_instant(self):
        stubs = {} if importlib.util.find_spec("psycopg") else {"psycopg": types.SimpleNamespace(connect=None, sql=None)}
        with mock.patch.dict(sys.modules, stubs):
            from owner_query_subtree_delete_e2e import same_instant
        self.assertTrue(same_instant("2026-12-30T00:53:50.12345Z", "2026-12-30T00:53:50.123450Z"))
        self.assertFalse(same_instant("2026-12-30T00:53:50.12345Z", "2026-12-30T00:53:50.123451Z"))


class ActivationRehearsalTest(unittest.TestCase):
    def test_mode_and_role_option_are_registered_in_launcher_and_parser(self):
        launcher = (SCRIPTS / "test-trading-owner-query-service.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("'activation-rehearsal'", re.search(r"ValidateSet\((.*?)\)\]", launcher).group(1))
        self.assertIn("if ($RestrictedRoles) { $arguments += '--restricted-roles' }", launcher)
        entry = (SCRIPTS / "owner_query_e2e.py").read_text(encoding="utf-8-sig")
        self.assertIn('"activation-rehearsal"', re.search(r"--core-mode.*?default=", entry, re.S).group(0))
        self.assertIn('args.core_mode == "activation-rehearsal"', entry)

    def test_record_then_analysis_then_reprocessing_with_every_file_once(self):
        stubs = {} if importlib.util.find_spec("psycopg") else {"psycopg": types.SimpleNamespace(connect=None, sql=None)}
        with mock.patch.dict(sys.modules, stubs):
            from owner_query_activation_rehearsal_e2e import installation
        with tempfile.TemporaryDirectory() as folder:
            go = Path(folder)
            names = ["migrations/tradingrecord/" + name for name in ("0001_a.sql", "0002_b.sql", "0003_account_controls.sql", "0004_d.sql")]
            names += ["migrations/analysis/0001_x.sql", "migrations/analysis/0002_y.sql",
                      "engineering/sql/book-deletion-inventory/reprocessing.sql"]
            for name in names:
                (go / name).parent.mkdir(parents=True, exist_ok=True)
                (go / name).touch()
            plan = installation(go, Path("core"))
            self.assertEqual([path.relative_to(go).as_posix() for path in plan["go"]], names)
        self.assertEqual(plan["auth"][0].name, "member-authority-candidate.sql")
        self.assertEqual(len(plan["auth"]), 12)
        self.assertEqual(list(plan), ["auth", "go", "candidates"])


if __name__ == "__main__":
    unittest.main()
