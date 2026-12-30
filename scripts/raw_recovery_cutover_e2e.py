"""Exercise the Core raw-orphan to Go candidate-recovery handoff on local fixtures."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from uuid import uuid4

from core_migrations import core_migrations
from owner_query_e2e import BOOK, MEMBER, ServiceAcceptance, private_write, require
from owner_query_main_e2e import MainServiceAcceptance


JOURNAL = "trading_raw_upload_candidates"
ARTIFACTS = "trading_source_artifacts"
SYNTHETIC_OBJECT = b"synthetic ciphertext"


class RawRecoveryCutoverAcceptance(MainServiceAcceptance):
    contract_sync_include_web = False
    contract_sync_timeout_seconds = 1500
    source_repositories = (*ServiceAcceptance.source_repositories, "compute")
    worker_role_owned = False

    def initialize(self):
        self.create_schema()
        self.worker_role = self.schema + "_raw"
        self.raw_root = self.directory / "raw"
        (self.raw_root / "objects").mkdir(parents=True)
        self.legacy_orphan = self.raw_root / "objects" / "synthetic-legacy-orphan"
        self.legacy_orphan.write_bytes(SYNTHETIC_OBJECT)
        self.legacy_unjournaled = self.raw_root / "objects" / "synthetic-legacy-unjournaled"
        self.legacy_unjournaled.write_bytes(SYNTHETIC_OBJECT)
        old = time.time() - 7200
        os.utime(self.legacy_orphan, (old, old))

    def configure(self):
        _, self.settings = ServiceAcceptance.configure(self)
        (self.directory / "core-fixture.json").unlink()
        self.core_env.pop("REFINVEST_OWNER_QUERY_FIXTURE_FILE", None)

        raw_secret = secrets.token_hex(24)
        self.secrets.add(raw_secret)
        store = self.directory / "raw-fixture.p12"
        keytool = self.args.java.with_name("keytool" + self.args.java.suffix) if self.args.java else "keytool"
        with (self.directory / "raw-keytool.log").open("w", encoding="utf-8") as output:
            result = subprocess.run([str(keytool), "-genseckey", "-alias", "fixture-raw", "-keyalg", "AES",
                                     "-keysize", "256", "-storetype", "PKCS12", "-keystore", str(store),
                                     "-storepass:env", "REFINVEST_FIXTURE_WRAP_PASSWORD"],
                                    env=dict(os.environ, REFINVEST_FIXTURE_WRAP_PASSWORD=raw_secret),
                                    stdout=output, stderr=subprocess.STDOUT, timeout=30)
        require(result.returncode == 0, "RAW_FIXTURE_KEYSTORE_FAILED")

        self.settings.pop("trading-review.owner-query-proxy.request-timeout")
        self.settings.update({
            "trading-review.owner-query-runtime.enabled": False,
            "trading-review.owner-query-proxy.enabled": False,
            "spring.flyway.enabled": True,
            "spring.flyway.baseline-on-migrate": False,
            "spring.flyway.clean-disabled": True,
            "spring.flyway.default-schema": self.schema,
            "spring.flyway.schemas": self.schema,
            "refinvest.trading-review.raw.root": str(self.raw_root),
            "refinvest.trading-review.raw.keystore-path": str(store),
            "refinvest.trading-review.raw.keystore-password": raw_secret,
            "refinvest.trading-review.raw.key-alias": "fixture-raw",
            "refinvest.trading-review.raw.orphan-grace-seconds": 3600,
            "refinvest.trading-review.normalization.delivery.spool-sweep-enabled": False,
            "management.endpoints.web.exposure.include": "health,beans,shutdown",
            "management.endpoint.beans.access": "read-only",
            "management.endpoint.shutdown.access": "unrestricted",
        })
        self.settings["spring.datasource.url"] += "&ApplicationName=" + self.schema + "-core"
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-raw-recovery-cutover", operationalActivation=False)

    def build_go(self):
        if self.args.go_binary is None:
            executable = "trading-review-worker.exe" if os.name == "nt" else "trading-review-worker"
            self.args.go_binary = self.directory / executable
            with (self.directory / "worker-build.log").open("w", encoding="utf-8") as output:
                result = subprocess.run(["go", "build", "-o", str(self.args.go_binary), "./cmd/worker"],
                                        cwd=self.args.go_path, stdout=output, stderr=subprocess.STDOUT, timeout=300)
            require(result.returncode == 0, "WORKER_BUILD_FAILED")
        self.args.go_binary = self.args.go_binary.resolve()
        require(self.args.go_binary.is_file(), "WORKER_BINARY_MISSING")

    def start_services(self):
        self.checkpoint("LEGACY_CORE_STARTUP")
        java = str(self.args.java or shutil.which("java") or "java")
        self.core_process = self.start("legacy-core", [java, "@" + str(self.directory / "core.args")],
                                       self.core_env, self.core_origin + "/actuator/health")

    def history(self):
        return self.sql("SELECT md5(string_agg(row_to_json(h)::text, ',' ORDER BY installed_rank)) "
                        "FROM flyway_schema_history h;")

    def drain_core(self):
        expected = [p.name for p in core_migrations(self.args.core_path)]
        actual = self.sql("SELECT script FROM flyway_schema_history WHERE type='SQL' AND success "
                          "AND checksum IS NOT NULL ORDER BY installed_rank;").splitlines()
        require(actual == expected, "FLYWAY_DID_NOT_APPLY_EXACT_CORE_MIGRATIONS")
        require(self.sql(f"SELECT to_regclass('{JOURNAL}') IS NULL;") == "t", "GO_DDL_ALREADY_PRESENT")
        self.evidence["migrationFiles"] = actual
        self.mark("legacy_core_flyway_applied_without_go_ddl")

        cookie = "REFINVEST_ACCESS_TOKEN=" + self.browser_token()
        beans = self.session.get(self.core_origin + "/actuator/beans", headers={"Cookie": cookie}, timeout=(3, 8))
        require(beans.status_code == 200 and len(beans.content) < 2 * 1024 * 1024, "BEAN_OBSERVATION_FAILED")
        types = [bean["type"] for context in beans.json()["contexts"].values() for bean in context["beans"].values()]
        require(sum(t.endswith(".TradingRawOrphanWorker") for t in types) == 1, "CORE_ORPHAN_WORKER_NOT_PRESENT")
        deadline = time.monotonic() + 65
        while self.legacy_orphan.exists() and time.monotonic() < deadline:
            time.sleep(0.25)
        require(not self.legacy_orphan.exists(), "CORE_ORPHAN_NOT_REMOVED")
        require(self.legacy_unjournaled.is_file(), "CORE_REMOVED_FRESH_LEGACY_OBJECT")
        self.mark("legacy_orphan_worker_removed_unreferenced_synthetic_object")

        core_sessions = ("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                         f"AND application_name='{self.schema}-core';")
        require(int(self.sql(core_sessions)) > 0, "CORE_CONNECTIONS_NOT_IDENTIFIED")
        self.trigger_shutdown()
        require(self.core_process.wait(timeout=30) == 0, "CORE_SHUTDOWN_EXIT_NONZERO")
        self.await_sql(core_sessions, "0", "CORE_SESSIONS_STILL_ACTIVE")
        old = time.time() - 7200
        os.utime(self.legacy_unjournaled, (old, old))
        self.mark("core_stopped_and_db_connections_drained_before_go_start")

    def prepare_recovery(self):
        ddl = self.args.go_path / "migrations/tradingrecord/0001_raw_upload_candidates.sql"
        self.sql("BEGIN;\n" + ddl.read_text(encoding="utf-8-sig") + "\nCOMMIT;")
        self.evidence["goMigrationSha256"] = hashlib.sha256(ddl.read_bytes()).hexdigest()
        self.evidence["harnessSources"][Path(__file__).name] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.evidence["harnessSources"]["test-trading-owner-query-service.ps1"] = hashlib.sha256(
            Path(__file__).with_name("test-trading-owner-query-service.ps1").read_bytes()).hexdigest()

        self.storage_id = str(uuid4())
        self.foreign_storage_id = str(uuid4())
        private_write(self.raw_root / "go-upload-storage-id", self.storage_id)
        for name in ("go-upload-staging", "go-upload-locks", "go-upload-discard"):
            (self.raw_root / name).mkdir()

        password = secrets.token_hex(24)
        expires = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.secrets.add(password)
        self.sql(f"CREATE ROLE {self.worker_role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
                 f"NOBYPASSRLS PASSWORD '{password}' VALID UNTIL '{expires}';", scoped=False)
        self.worker_role_owned = True
        self.sql(f"""
GRANT USAGE ON SCHEMA {self.schema} TO {self.worker_role};
GRANT SELECT (storage_id, object_key, expires_at, discard, owner_member_id, trading_book_id, import_session_id),
    UPDATE (expires_at, discard), DELETE ON {JOURNAL} TO {self.worker_role};
GRANT SELECT (owner_member_id, target_type, target_id) ON trading_deleted_resources TO {self.worker_role};
GRANT SELECT (id) ON {ARTIFACTS} TO {self.worker_role};
""")
        host = self.pg_env["PGHOST"]
        address = "[" + host + "]" if ":" in host else host
        url = (f"postgres://{self.worker_role}:{password}@{address}:{self.pg_env['PGPORT']}/refinvest_integration"
               f"?sslmode=disable&search_path={self.schema}")
        self.secrets.add(url)
        self.worker_origin = f"http://127.0.0.1:{self.go_port}"
        self.go_env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("TRADING_REVIEW_", "PG"))}
        self.go_env.update(TRADING_REVIEW_DATABASE_URL=url, TRADING_REVIEW_WORKER_ADDR=f"127.0.0.1:{self.go_port}",
                           TRADING_REVIEW_WORKER_MODE="raw-upload-recovery", TRADING_REVIEW_DB_MAX_CONNS="2",
                           TRADING_REVIEW_RAW_RECOVERY_ROOT=str(self.raw_root),
                           TRADING_REVIEW_RAW_RECOVERY_STORAGE_ID=self.storage_id,
                           TRADING_REVIEW_RAW_RECOVERY_INTERVAL="750ms", TRADING_REVIEW_RAW_RECOVERY_BATCH_SIZE="1")
        self.go_command = [str(self.args.go_binary)]
        self.mark("go_candidate_ddl_applied_after_core_drained")

    def candidate(self, artifact_id, storage_id, expiry, *, discard=False):
        scope, leaf = "a" * 64, str(uuid4())
        key = f"objects/{scope}/{leaf}"
        paths = [self.raw_root / key, self.raw_root / "go-upload-staging" / f"{scope}-{leaf}"]
        paths[0].parent.mkdir(exist_ok=True)
        for path in paths:
            path.write_bytes(SYNTHETIC_OBJECT)
        self.sql(f"INSERT INTO {JOURNAL} (storage_id, object_key, artifact_id, owner_member_id, trading_book_id, "
                 f"import_session_id, session_generation, expires_at, discard) VALUES ('{storage_id}', '{key}', "
                 f"{artifact_id}, {MEMBER}, {BOOK}, 701, 0, now() + interval '{expiry}', {str(discard).lower()});")
        return key, paths

    def referenced_artifact(self, key):
        self.seed_database()
        self.sql(f"""
INSERT INTO trading_import_sessions (id,trading_book_id,owner_member_id,source_timezone,review_timezone,
    declared_position_mode,data_policy_version,retention_policy,masking_policy_version,evidence_retention,
    deletion_policy_version,version_set_json,status,created_at,updated_at)
VALUES (701,{BOOK},{MEMBER},'UTC','UTC','ONE_WAY','fixture','fixture','fixture','BOOK_LIFECYCLE','fixture','{{}}',
    'RECEIVED',now(),now());
INSERT INTO {ARTIFACTS} (id,import_session_id,artifact_role,content_type,byte_size,content_sha256,dialect_candidate,
    object_key,wrapped_dek,upload_status,retention_status,uploaded_at,raw_expires_at)
VALUES (801,701,'TRADE_HISTORY','text/csv',1,repeat('a',64),'fixture','{key}',decode('00','hex'),
    'UPLOADED','ACTIVE',now(),now()+interval '1 hour');
""")

    def require_files(self, candidates, present):
        for _, paths in candidates:
            for path in paths:
                if present:
                    require(path.is_file() and path.read_bytes() == SYNTHETIC_OBJECT, "EXPECTED_FILES_NOT_INTACT")
                else:
                    require(not path.exists(), "RECOVERED_FILES_STILL_PRESENT")

    def candidate_ids(self):
        return f"SELECT string_agg(artifact_id::text,',' ORDER BY artifact_id) FROM {JOURNAL};"

    def candidate_digest(self):
        return self.sql(f"SELECT md5(string_agg(row_to_json(c)::text, ',' ORDER BY artifact_id)) FROM {JOURNAL} c;")

    def reject_start(self, label, env):
        child, log = self.spawn(label, self.go_command, env)
        require(child.wait(timeout=30) == 1, label + "_EXPECTED_FAILED_START")
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        require(any(event.get("code") == "RUNTIME_STARTUP_FAILED" and event.get("stage") == "resources" for event in events),
                label + "_WRONG_FAILURE_PHASE")

    def stop_worker(self, worker):
        self.stop(worker)
        self.await_sql(f"SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                       f"AND usename='{self.worker_role}';", "0", "GO_SESSIONS_STILL_ACTIVE")

    def scenarios(self):
        self.drain_core()
        history = self.history()
        self.checkpoint("GO_RECOVERY_PREPARATION")
        self.prepare_recovery()

        referenced = self.candidate(801, self.storage_id, "-1 hour")
        self.referenced_artifact(referenced[0])
        expired = self.candidate(802, self.storage_id, "-1 minute")
        discarded = self.candidate(803, self.storage_id, "-1 second", discard=True)
        active = self.candidate(804, self.storage_id, "1 hour")
        foreign = self.candidate(805, self.foreign_storage_id, "-1 minute")
        initial_digest = self.candidate_digest()

        standby = self.start("worker-standby", self.go_command, dict(self.go_env, TRADING_REVIEW_WORKER_MODE="standby"),
                             self.worker_origin + "/livez")
        response = self.session.get(self.worker_origin + "/readyz", timeout=(2, 3))
        require(response.status_code == 503, "STANDBY_BECAME_READY")
        time.sleep(1.5)
        self.stop_worker(standby)
        require(self.candidate_digest() == initial_digest, "STANDBY_RECOVERED_CANDIDATES")
        self.mark("standby_live_unready_and_journal_untouched")

        self.reject_start("missing-object-key-grant", self.go_env)
        self.sql(f"GRANT SELECT (object_key) ON {ARTIFACTS} TO {self.worker_role};")
        require(self.sql(f"""
SELECT NOT has_any_column_privilege('{self.worker_role}', '{JOURNAL}', 'INSERT')
   AND NOT has_column_privilege('{self.worker_role}', '{JOURNAL}', 'object_key', 'UPDATE')
   AND NOT has_any_column_privilege('{self.worker_role}', '{ARTIFACTS}', 'INSERT')
   AND NOT has_any_column_privilege('{self.worker_role}', '{ARTIFACTS}', 'UPDATE')
   AND NOT has_table_privilege('{self.worker_role}', '{ARTIFACTS}', 'DELETE');
""") == "t", "WORKER_ROLE_HAS_UNEXPECTED_WRITE_GRANTS")
        wrong = dict(self.go_env, TRADING_REVIEW_RAW_RECOVERY_STORAGE_ID=self.foreign_storage_id)
        self.reject_start("mismatched-storage-id", wrong)
        require(self.candidate_digest() == initial_digest, "REJECTED_WORKER_CHANGED_JOURNAL")
        self.require_files([referenced, expired, discarded, active, foreign], True)
        self.mark("missing_grant_and_wrong_store_id_rejected_before_recovery")

        self.checkpoint("GO_RECOVERY")
        worker = self.start("worker-recovery", self.go_command, self.go_env, self.worker_origin + "/readyz")
        self.await_sql(self.candidate_ids(), "801,804,805", "ELIGIBLE_CANDIDATES_NOT_RECOVERED", seconds=12)
        self.require_files([expired, discarded], False)
        self.require_files([referenced, active, foreign], True)
        require(self.sql(f"SELECT object_key FROM {ARTIFACTS} WHERE id=801;") == referenced[0],
                "PUBLISHED_ARTIFACT_REFERENCE_CHANGED")
        self.mark("recovered_expired_and_discarded_preserved_referenced_active_and_foreign")

        self.stop_worker(worker)
        self.sql(f"UPDATE {JOURNAL} SET expires_at=now()-interval '1 minute' WHERE artifact_id=804;")
        self.require_files([active], True)
        self.start("worker-restart", self.go_command, self.go_env, self.worker_origin + "/readyz")
        self.await_sql(self.candidate_ids(), "801,805", "RESTART_DID_NOT_RECOVER", seconds=12)
        self.require_files([active], False)
        self.require_files([referenced, foreign], True)
        require(self.legacy_unjournaled.read_bytes() == SYNTHETIC_OBJECT, "UNJOURNALED_LEGACY_FILE_CHANGED")
        require(self.history() == history, "CORE_FLYWAY_HISTORY_CHANGED")
        self.mark("restart_recovered_newly_due_candidate_and_preserved_flyway_history")

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            if self.worker_role_owned and self.evidence.get("ownedSchemaRemoved") and self.evidence["ownedProcessesStopped"]:
                self.sql(f"DROP ROLE {self.worker_role};", scoped=False)
                self.evidence["ownedWorkerRoleRemoved"] = True
                private_write(self.directory / "evidence.json", self.evidence)
