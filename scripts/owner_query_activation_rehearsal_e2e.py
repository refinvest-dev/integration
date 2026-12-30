"""Rehearse the activation order of the Go service on a disposable schema that Core's own Flyway created.

The order is the one of engineering/ACTIVATION_PLAN.md in the Go repository: Core first, then the Go and Auth SQL as the
non-superuser owner of the tables, then the restricted runtime roles, then the settings, and the way back. It shows that
the order works on synthetic data. It says nothing about an operational database, which it never touches.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
import shutil
import time
from uuid import uuid4

from core_migrations import core_migrations
from owner_query_account_create_e2e import BODY as ACCOUNT_BODY
from owner_query_analysis_e2e import AnalysisAcceptance, RESULT_NODE
from owner_query_book_create_e2e import BODY as BOOK_BODY
from owner_query_e2e import ACCOUNT, ISSUER, MEMBER, AcceptanceFailure, free_port, private_write, require
from owner_query_import_validate_e2e import BOOKS, NODE, OTHER_MEMBER
from owner_query_normalization_worker_e2e import worker_environment
from owner_query_runtime_roles import RuntimeRoles
from trading_deletion_migrations import deletion_migrations

FIXTURES = Path(__file__).with_name("fixtures")
MEMBER_LOCKS = ("account-create", "book-create", "import-create", "import-artifact-upload", "import-validate",
                "import-retry", "analysis-admit", "source-artifact-delete", "book-delete", "account-delete",
                "import-session-delete")
GO_FEATURES = ("metadata", "accountList", "bookList", "accountCreate", "bookCreate", "accountDelete", "importSessionGet",
               "importSessionDelete", "importRetry", "ledgerRevisionGet")
GO_PERMISSIONS = ("read", "listAccounts", "listBooks", "createAccount", "createBook", "deleteAccount", "getImportSession",
                  "deleteImportSession", "retryImport", "getLedgerRevision")
# Every relay but the two lists that need a staging directory of their own.
RELAYS = ("owner-query", "account-list", "book-list", "account-create", "book-create", "account-delete", "book-delete",
          "import-create", "import-artifact-upload", "import-validate", "import-retry", "import-session-get",
          "import-artifact-delete", "import-session-delete", "ledger-revision-get")
DELETION_WORKERS = {"book-deletion": "TRADING_REVIEW_BOOK_DELETE_", "account-deletion": "TRADING_REVIEW_ACCOUNT_DELETE_"}


def installation(go_path, core_path):
    """The SQL files in the order of the plan, by the step that owns them."""
    auth = core_path / "auth/adapter/persistence/src/main/resources/sql"
    controls = go_path / "migrations/tradingrecord/0003_account_controls.sql"
    go = deletion_migrations(go_path)
    # The shared helper leaves the Account controls to the caller; the plan applies them in numeric order.
    go.insert(next(n for n, path in enumerate(go) if path.name > controls.name), controls)
    return {
        "auth": [auth / "member-authority-candidate.sql",
                 *(auth / f"member-authority-{name}-candidate.sql" for name in MEMBER_LOCKS)],
        "go": go,
        # Go has no migration for these two yet.
        "candidates": [FIXTURES / "trading-review-snowflake.sql", FIXTURES / "import-create-native.sql"],
    }


class ActivationRehearsal(AnalysisAcceptance):
    def __init__(self, args):
        super().__init__(args)
        self.owner = self.schema + "_owner"
        self.owner_password = secrets.token_urlsafe(32)
        self.secrets.add(self.owner_password)
        self.owner_created = False
        self.runtime_roles = self.runtime_roles or RuntimeRoles(self)

    # -- fixture --------------------------------------------------------------------------------------------

    def initialize(self):
        require(self.sql("SELECT current_database();", scoped=False) == "refinvest_integration", "DATABASE_IDENTITY_MISMATCH")
        self.owner_created = True
        self.sql(f"CREATE ROLE {self.owner} LOGIN PASSWORD '{self.owner_password}' NOSUPERUSER NOCREATEDB NOCREATEROLE "
                 f"NOREPLICATION NOBYPASSRLS; CREATE SCHEMA {self.schema} AUTHORIZATION {self.owner};", scoped=False)
        self.schema_owned = True
        self.initialize_compute()

    def configure(self):
        super().configure()
        self.go_config.update({name + "Enabled": True for name in GO_FEATURES})
        self.go_config["callers"][0].update({name + "Allowed": True for name in GO_PERMISSIONS})
        private_write(self.directory / "go-runtime.json", self.go_config)
        # Core logs in as the owner of its tables, as its Flyway needs, and not as a superuser.
        self.core_settings.update({
            "spring.datasource.username": self.owner, "spring.datasource.password": self.owner_password,
            "spring.flyway.enabled": True, "spring.flyway.baseline-on-migrate": False, "spring.flyway.clean-disabled": True,
            "spring.flyway.default-schema": self.schema, "spring.flyway.schemas": self.schema})
        self.revisions = self.directory / "revisions"
        self.revisions.mkdir(mode=0o700)
        self.evidence.update(coreMode="activation-rehearsal", operationalDatabase="not touched", installation={})

    def build(self):
        super().build()
        for name in (Path(__file__).name, "owner_query_analysis_e2e.py", "owner_query_runtime_roles.py",
                     "trading_deletion_migrations.py", "fixtures/trading-review-snowflake.sql"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    def as_owner(self, text, variables=""):
        """One transaction as the owner of the tables."""
        self.sql(f"{variables}BEGIN;\nSET LOCAL ROLE {self.owner};\n{text}\nCOMMIT;")

    def catalog(self):
        """What the schema holds: relations, columns, constraints, triggers and functions, and how many Accounts are controlled."""
        return self.sql(f"""
SELECT md5(string_agg(item, ',' ORDER BY item)) FROM (
  SELECT 'c:'||c.relname||'.'||a.attname||':'||a.atttypid||':'||a.attnotnull FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
    WHERE c.relnamespace='{self.schema}'::regnamespace AND a.attnum>0
  UNION ALL SELECT 'k:'||conname||':'||pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='{self.schema}'::regnamespace
  UNION ALL SELECT 't:'||tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
    WHERE c.relnamespace='{self.schema}'::regnamespace AND NOT tgisinternal
  UNION ALL SELECT 'f:'||proname||':'||md5(prosrc) FROM pg_proc WHERE pronamespace='{self.schema}'::regnamespace) catalog(item);""")

    def refused(self, name, apply):
        """The attempt fails and leaves the schema as it was."""
        before = self.catalog()
        try:
            apply()
        except AcceptanceFailure as error:
            require(str(error) == "FIXTURE_SQL_FAILED", "UNEXPECTED_REFUSAL_" + name)
        else:
            raise AcceptanceFailure("NOT_REFUSED_" + name)
        require(self.catalog() == before, "REFUSED_SQL_LEFT_A_CHANGE_" + name)

    # -- steps of the plan ----------------------------------------------------------------------------------

    def boot_core(self, label, *, relays, runtime=True):
        settings = {**self.core_settings, **self.raw_settings["separate"], "refinvest.compute.enabled": False,
                    "trading-review.owner-query-runtime.enabled": runtime}
        for name in [key for key in settings if key.endswith("-proxy.enabled")]:
            settings[name] = False
        settings.update({f"trading-review.{name}-proxy.enabled": True for name in relays})
        if not runtime:
            for option in ("snapshot-file", "preparation-timeout", "drain-timeout"):
                settings.pop("trading-review.owner-query-runtime." + option)
        self.settings = settings
        self.update_core_environment()
        java = str(self.args.java or shutil.which("java") or "java")
        self.core_process = self.start(label, [java, "@" + str(self.directory / "core.args")], self.core_env,
                                       self.core_origin + "/actuator/health")

    def stop_core(self):
        self.trigger_shutdown()
        require(self.core_process.wait(timeout=30) == 0, "CORE_SHUTDOWN_FAILED")
        self.await_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                       f"AND usename='{self.owner}';", "0", "CORE_DATABASE_DID_NOT_DISCONNECT", seconds=15)

    def history(self):
        return self.sql("SELECT md5(string_agg(row_to_json(h)::text, ',' ORDER BY installed_rank)) FROM flyway_schema_history h;")

    def create(self, path, key, body):
        return self.public("POST", path, 201, key=key, json=body).json()

    def core_alone(self):
        """Core creates its schema and serves its own Trading Review before anything of Go is installed."""
        self.boot_core("core-before", relays=(), runtime=False)
        expected = [path.name for path in core_migrations(self.args.core_path)]
        applied = self.sql("SELECT script FROM flyway_schema_history WHERE type='SQL' AND success ORDER BY installed_rank;")
        require(applied.splitlines() == expected, "FLYWAY_DID_NOT_APPLY_EXACT_CORE_MIGRATIONS")
        self.core_history = self.history()
        books = ",".join(f"({book},{ACCOUNT},{MEMBER},'BINANCE','synthetic {name}','LINEAR_PERPETUAL','ONE_WAY','USDT','UTC',"
                         "'ACTIVE',now(),now())" for name, book in BOOKS.items())
        self.sql(f"""BEGIN;
INSERT INTO members(id,role,created_at) VALUES ({MEMBER},'MEMBER',now()),({OTHER_MEMBER},'MEMBER',now());
INSERT INTO trading_accounts(id,owner_member_id,venue,display_name,status,created_at,updated_at) VALUES
  ({ACCOUNT},{MEMBER},'BINANCE','synthetic owner','ACTIVE',now(),now()),
  (202,{OTHER_MEMBER},'BINANCE','foreign','ACTIVE',now(),now());
INSERT INTO trading_books(id,account_id,owner_member_id,venue,display_name,product_family,position_mode,settlement_asset,
  review_timezone,status,created_at,updated_at) VALUES {books};
COMMIT;""")
        self.legacy_account = self.create("/trading-accounts", "fixture.before.account", ACCOUNT_BODY)
        self.legacy_book = self.create(f"/trading-accounts/{self.legacy_account['id']}/books", "fixture.before.book", BOOK_BODY)
        self.evidence["installation"]["core"] = expected
        self.mark("core_flyway_builds_the_schema_as_a_role_that_is_not_superuser_and_serves_it")
        self.stop_core()
        self.mark("core_stops_and_returns_every_database_connection_before_the_installation")

    def install(self):
        plan = installation(self.args.go_path, self.args.core_path)
        read = lambda path: path.read_text(encoding="utf-8-sig")
        files = {path.name if path.parent.name != "analysis" else "analysis/" + path.name: path for path in plan["go"]}
        self.refused("GRANTS_BEFORE_THE_TABLES", self.apply_roles)
        # The first two analysis files stand alone, so only the missing guard function can stop the third.
        early = "\n".join(read(path) for name, path in files.items() if name.startswith("analysis/") and name < "analysis/0004")
        self.refused("ANALYSIS_BEFORE_THE_RECORD_GUARD", lambda: self.as_owner(early))
        self.mark("a_step_taken_too_early_fails_and_changes_nothing")

        for step, paths in plan.items():
            for path in paths:
                self.as_owner(read(path))
            self.evidence["installation"][step] = [
                {"file": f"{path.parent.name}/{path.name}", "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in paths]
        accounts = "SELECT (SELECT count(*) FROM trading_accounts), (SELECT count(*) FROM trading_account_controls);"
        require(self.sql(accounts) == "3|3", "EXISTING_ACCOUNTS_WITHOUT_CONTROL")
        self.mark("every_file_installs_in_its_own_transaction_and_existing_accounts_get_their_control")
        before = self.catalog()
        answers = self.sql("\\set ON_ERROR_STOP off\n" + "".join(
            f"\\echo @@{name}\nBEGIN;\nSET LOCAL ROLE {self.owner};\n{read(path)}\nCOMMIT;\n" for name, path in files.items()))
        # PostgreSQL answers COMMIT with ROLLBACK when a statement of the transaction failed.
        accepted = [part.split("\n", 1)[0] for part in answers.split("@@")[1:] if part.split()[-1] != "ROLLBACK"]
        require(answers.count("@@") == len(files) and accepted == ["0011_run_identity_guard.sql"], "SECOND_TIME_" + ",".join(accepted))
        require(self.catalog() == before, "SECOND_TIME_CHANGED_THE_SCHEMA")
        self.mark("a_file_applied_twice_is_refused_or_changes_nothing")

    def apply_roles(self):
        self.runtime_roles.install_files(self.owner)

    def grant(self):
        self.apply_roles()
        # The rows an operator writes. No Core code registers a Member yet, so the rehearsal writes those too.
        columns = self.sql("SELECT string_agg(column_name||'=TRUE', ',') FROM information_schema.columns WHERE "
                           f"table_schema='{self.schema}' AND table_name='auth_authority_callers' AND column_name LIKE '%\\_allowed';")
        self.as_owner(f"""
INSERT INTO auth_authority_policy VALUES (1,1,TRUE);
INSERT INTO auth_authority_callers VALUES ('core-api',TRUE,FALSE,TRUE,1),('trading-review-api',FALSE,TRUE,TRUE,1);
UPDATE auth_authority_callers SET {columns},revision=revision+1 WHERE caller_id='core-api';
INSERT INTO auth_authority_keys VALUES ('{ISSUER}','fixture-key',TRUE,1);
INSERT INTO auth_member_access SELECT id,TRUE,1 FROM members;
INSERT INTO trading_review_snowflake_nodes VALUES ({NODE},-1,0),({RESULT_NODE},-1,0);""")
        self.mark("go_gets_two_roles_without_ownership_ddl_member_or_auth_tables")

    def sessions(self, kind):
        return int(self.sql(f"SELECT count(*) FROM pg_stat_activity WHERE usename='{self.runtime_roles.names[kind]}';"))

    def account_and_book(self):
        """With the remaining relays on: what Core made before is read through Go, and Go makes more of it."""
        self.stop_core()
        self.boot_core("core-every-relay", relays=RELAYS)
        account, book = self.legacy_account["id"], self.legacy_book["id"]
        require(self.public("GET", "/trading-accounts/" + account, 200).json()["displayName"] == self.legacy_account["displayName"]
                and self.public("GET", "/trading-books/" + book, 200).json()["tradingAccountId"] == account, "LEGACY_READ_THROUGH_GO")
        created = self.create("/trading-accounts", "fixture.after.account", ACCOUNT_BODY)
        self.go_book = self.create(f"/trading-accounts/{account}/books", "fixture.after.book", BOOK_BODY)
        listed = {item["id"] for item in self.public("GET", "/trading-accounts?page=0&size=20", 200).json()["items"]}
        require(listed == {ACCOUNT, account, created["id"]} and int(created["id"]) >> 12 & 1023 == NODE, "ACCOUNTS_AFTER_ACTIVATION")
        revision = self.sql(f"SELECT latest_ledger_revision_id FROM trading_books WHERE id={BOOKS['pending']};")
        require(self.public("GET", "/ledger-revisions/" + revision, 200).json()["id"] == revision, "LEDGER_READ_THROUGH_GO")
        require(self.sessions("api") > 0 and self.sessions("worker") > 0, "GO_DID_NOT_USE_THE_RESTRICTED_ROLES")
        self.go_account = created
        self.mark("go_reads_what_core_created_and_creates_beside_it_as_the_restricted_role")

    def upload_recovery(self):
        """An upload that never finished: its expired candidate and both of its files go, and no other file does."""
        scope, leaf = "a" * 64, str(uuid4())
        paths = [self.go_raw / "objects" / scope / leaf, self.go_raw / "go-upload-staging" / f"{scope}-{leaf}"]
        paths[0].parent.mkdir()
        for path in paths:
            path.write_bytes(b"synthetic")
        kept = {path for path in (self.go_raw / "objects").rglob("*") if path.is_file()} - set(paths)
        storage, port = self.go_config["importArtifactUploadSettings"]["storageId"], free_port()
        self.sql("INSERT INTO trading_raw_upload_candidates (storage_id,object_key,artifact_id,owner_member_id,trading_book_id,"
                 f"import_session_id,session_generation,expires_at,discard) VALUES ('{storage}','objects/{scope}/{leaf}',999,"
                 f"{MEMBER},{BOOKS['separate']},999,0,now()-interval '1 hour',false);")
        env = worker_environment(self.go_env, database_url=self.go_env["TRADING_REVIEW_DATABASE_URL"],
                                 address=f"127.0.0.1:{port}", api_key=self.api_key, mode="raw-upload-recovery",
                                 prefix="TRADING_REVIEW_RAW_RECOVERY_", connections=2,
                                 settings={"ROOT": str(self.go_raw), "STORAGE_ID": storage, "INTERVAL": "750ms", "BATCH_SIZE": "1"})
        self.start("go-raw-upload-recovery", [str(self.args.go_worker_binary)], env, f"http://127.0.0.1:{port}/readyz")
        self.await_sql("SELECT count(*) FROM trading_raw_upload_candidates WHERE artifact_id=999;", "0", "CANDIDATE_LEFT", seconds=30)
        require(not any(path.exists() for path in paths) and all(path.is_file() for path in kept), "RECOVERED_FILES")
        self.mark("the_upload_recovery_worker_removes_an_expired_candidate_as_the_restricted_role")

    def deletion_worker(self, mode):
        prefix, port = DELETION_WORKERS[mode], free_port()
        settings = {**self.raw_worker_settings, "REVISION_ROOT": str(self.revisions), "ANALYSIS_INPUT_ROOT": str(self.input_root),
                    "CORE_TEMP_ROOTS": str(self.directory / "jvm-tmp")}
        env = worker_environment(self.go_env, database_url=self.go_env["TRADING_REVIEW_DATABASE_URL"],
                                 address=f"127.0.0.1:{port}", settings=settings, api_key=self.api_key, mode=mode, prefix=prefix)
        return self.start("go-" + mode, [str(self.args.go_worker_binary)], env, f"http://127.0.0.1:{port}/readyz")

    def deleted(self, request, seconds=240):
        deadline = time.monotonic() + seconds
        while request["state"] not in ("COMPLETED", "FAILED") and time.monotonic() < deadline:
            time.sleep(0.5)
            request = self.public("GET", "/trading-deletion-requests/" + request["id"], 200).json()
        self.evidence.setdefault("deletions", []).append({name: request[name] for name in ("requestedScope", "state")})
        require(request["state"] == "COMPLETED", "DELETION_" + request["requestedScope"] + "_" + request["state"])

    def deletions(self):
        """The Account with every import, Revision, analysis and result of this run goes, and the others stay."""
        self.deletion_worker("book-deletion")
        book = self.sql("SELECT id FROM trading_deletion_requests WHERE requested_scope='BOOK_SUBTREE';")
        self.deleted({"id": book, "state": "REQUESTED", "requestedScope": "BOOK_SUBTREE"})
        self.deletion_worker("account-deletion")
        self.deleted(self.public("DELETE", "/trading-accounts/" + ACCOUNT, 202, key="fixture.after.delete").json())
        rest = self.sql("SELECT concat_ws(':', (SELECT count(*) FROM trading_accounts), (SELECT count(*) FROM trading_books), "
                        "(SELECT count(*) FROM trading_import_sessions), (SELECT count(*) FROM trading_ledger_revisions), "
                        "(SELECT count(*) FROM trading_analysis_runs), (SELECT count(*) FROM trading_analysis_results));")
        require(rest == "3:2:0:0:0:0", "ROWS_AFTER_ACCOUNT_DELETION_" + rest)
        self.mark("the_deletion_workers_finish_a_book_and_an_account_with_real_results_as_the_restricted_role")

    # -- the way back ---------------------------------------------------------------------------------------

    def back(self):
        """Relays off and Go stopped: Core serves again what both made, on the schema as it is."""
        self.stop_core()
        for process in self.go_processes():
            self.stop(process)
        for name in self.runtime_roles.names.values():
            self.sql(f"ALTER ROLE {name} NOLOGIN;", scoped=False)
        for kind in self.runtime_roles.names:
            self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE usename='{self.runtime_roles.names[kind]}';",
                           "0", "GO_SESSION_LEFT")
        self.boot_core("core-after", relays=(), runtime=False)
        for account in (self.legacy_account, self.go_account):
            require(self.public("GET", "/trading-accounts/" + account["id"], 200).json()["displayName"] == account["displayName"],
                    "ACCOUNT_READ_AFTER_RETURN")
        require(self.public("GET", "/trading-books/" + self.go_book["id"], 200).json()["tradingAccountId"] ==
                self.legacy_account["id"], "BOOK_READ_AFTER_RETURN")
        require(self.history() == self.core_history, "FLYWAY_HISTORY_CHANGED")
        self.mark("with_the_relays_off_and_the_roles_locked_core_reads_what_both_made")

    def again(self):
        """Core wrote while Go was off, so the Accounts it made have no control until the backfill runs again."""
        between = self.create("/trading-accounts", "fixture.between.account", ACCOUNT_BODY)
        missing = ("SELECT count(*) FROM trading_accounts a WHERE NOT EXISTS (SELECT 1 FROM trading_account_controls c "
                   "WHERE c.account_id=a.id);")
        require(self.sql(missing) == "1", "ACCOUNT_CONTROL_AFTER_CORE_WRITE")
        self.stop_core()
        for name in self.runtime_roles.names.values():
            self.sql(f"ALTER ROLE {name} LOGIN;", scoped=False)
        self.start_go("go-again")
        self.boot_core("core-again", relays=RELAYS)
        books = f"/trading-accounts/{between['id']}/books"
        import requests
        try:
            answer = self.public("POST", books, 201, key="fixture.between.book", json=BOOK_BODY).status_code
        except (AcceptanceFailure, requests.RequestException) as error:
            answer = str(error)
        self.evidence["bookUnderAnAccountWithoutControl"] = answer
        require(answer != 201, "BOOK_CREATED_WITHOUT_ACCOUNT_CONTROL")
        self.as_owner("INSERT INTO trading_account_controls (account_id,owner_member_id) SELECT id,owner_member_id "
                      "FROM trading_accounts WHERE id>0 AND owner_member_id>0 ON CONFLICT (account_id) DO NOTHING;")
        require(self.sql(missing) == "0", "ACCOUNT_CONTROL_BACKFILL")
        self.create(books, "fixture.between.book", BOOK_BODY)
        self.mark("after_core_wrote_alone_go_needs_the_control_backfill_before_it_writes_again")

    def go_processes(self):
        binaries = {str(self.args.go_binary), str(self.args.go_worker_binary)}
        return [process for process in self.children if process.poll() is None and str(process.args[0]) in binaries]

    def scenarios(self):
        self.cache_policy = {}
        self.core_alone()
        self.checkpoint("INSTALLATION")
        self.install()
        self.grant()
        self.checkpoint("ACTIVATION")
        super().scenarios()
        self.account_and_book()
        self.upload_recovery()
        self.deletions()
        self.checkpoint("RETURN")
        self.back()
        self.again()

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            if self.owner_created and (self.evidence.get("ownedSchemaRemoved") or not self.schema_owned):
                self.sql(f"DROP OWNED BY {self.owner}; DROP ROLE {self.owner};", scoped=False)
                self.evidence["ownerRoleRemoved"] = True
                self.checkpoint()
