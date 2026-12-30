"""Owned, non-production Core -> Go -> Core metadata service acceptance."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import quote

from core_migrations import core_migrations
from owner_query_runtime_roles import RuntimeRoles
from process_control import powershell_executable

TRACE_ID = "12345678901234567890123456789012"
TRACE_PARENT = "00-" + TRACE_ID + "-1234567890123456-01"
MEMBER = "9007199254740993"
ACCOUNT = "9223372036854775806"
BOOK = "9223372036854775807"
ISSUER = "https://owner-query.integration.invalid/delegation"


class AcceptanceFailure(Exception):
    pass


def windows_connection_failed(returncode, error):
    """psql could not connect at first, so no SQL reached the server. Its message is in the language of the computer,
    but a failure of a running script starts with psql:<stdin> instead."""
    return returncode == 2 and re.match(r"psql: [^\n]*\(0x0000271E/10014\)", error) is not None


def require(condition, code):
    if not condition:
        raise AcceptanceFailure(code)


def environment(path):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if re.match(r"^\s*[A-Za-z_][A-Za-z0-9_]*=", line):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    require(values.get("POSTGRES_DB") == "refinvest_integration", "UNSAFE_DATABASE")
    host = values.get("INTEGRATION_POSTGRES_HOST", "127.0.0.1")
    require(host in ("localhost", "127.0.0.1", "::1"), "UNSAFE_DATABASE_HOST")
    port = values.get("INTEGRATION_POSTGRES_PORT", "5433")
    require(port.isdecimal() and 0 < int(port) < 65536, "INVALID_DATABASE_PORT")
    require(bool(values.get("POSTGRES_USER")) and bool(values.get("POSTGRES_PASSWORD")), "MISSING_DATABASE_CREDENTIAL")
    values["INTEGRATION_POSTGRES_HOST"] = "127.0.0.1" if host == "localhost" else host
    return values


def free_port():
    with socket.socket() as handle:
        handle.bind(("127.0.0.1", 0))
        return handle.getsockname()[1]


def private_write(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    path.chmod(0o600)


def identities(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "RefInvest synthetic owner query")])
    ca = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key()) \
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1)) \
        .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True) \
        .sign(ca_key, hashes.SHA256())

    def server(label):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
        certificate = x509.CertificateBuilder().subject_name(subject).issuer_name(name).public_key(key.public_key()) \
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1)) \
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=False, path_length=None), True) \
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False) \
            .sign(ca_key, hashes.SHA256())
        return key, certificate

    pem = lambda cert: cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    private = lambda key: key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()).decode("ascii")
    go_key, go_certificate = server("Go integration TLS")
    core_key, core_certificate = server("Core integration TLS")
    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = signing.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    ca_pem = pem(ca)
    private_write(directory / "root-ca.pem", ca_pem)
    (directory / "core.p12").write_bytes(pkcs12.serialize_key_and_certificates(b"core-fixture", core_key, core_certificate,
        [ca], serialization.BestAvailableEncryption(b"fixture-only")))
    (directory / "core.p12").chmod(0o600)
    return {"ca": ca_pem, "goCertificate": pem(go_certificate) + ca_pem, "goPrivateKey": private(go_key),
            "publicKey": public, "privateKey": private(signing)}


class ServiceAcceptance:
    contract_sync_timeout_seconds = 600
    contract_sync_include_web = True
    source_repositories = ("context", "core", "go", "integration")

    def __init__(self, args):
        self.args = args
        self.values = environment(args.environment_file)
        self.schema = "tnorm_" + secrets.token_hex(6)
        self.directory = args.output_root.resolve() / self.schema
        self.directory.mkdir(parents=True, exist_ok=False)
        self.directory.chmod(0o700)
        self.children = []
        self.logs = []
        self.evidence = {"result": "RUNNING", "schema": self.schema, "scenarios": {}, "startupAttempts": [], "processes": []}
        self.secrets = {self.values["POSTGRES_PASSWORD"]}
        self.schema_owned = False
        self.runtime_roles = RuntimeRoles(self) if getattr(args, "restricted_roles", False) else None
        self.go_port = args.go_port or free_port()
        self.core_port = args.core_port or free_port()
        require(self.go_port != self.core_port, "PORT_COLLISION")
        self.core_origin = f"https://127.0.0.1:{self.core_port}"
        self.go_origin = f"https://127.0.0.1:{self.go_port}"
        self.psql = str(args.psql or shutil.which("psql") or shutil.which("psql.exe") or "C:/Program Files/PostgreSQL/17/bin/psql.exe")
        self.pg_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
        self.pg_env.update(PGHOST=self.values["INTEGRATION_POSTGRES_HOST"], PGPORT=self.values.get("INTEGRATION_POSTGRES_PORT", "5433"),
                           PGUSER=self.values["POSTGRES_USER"], PGPASSWORD=self.values["POSTGRES_PASSWORD"], PGDATABASE="refinvest_integration")

    def sql(self, statement, *, scoped=True):
        env = dict(self.pg_env)
        if scoped:
            env["PGOPTIONS"] = "-c search_path=" + self.schema
        for _ in range(3):
            result = subprocess.run([self.psql, "-X", "-w", "-v", "ON_ERROR_STOP=1", "-tA"], input=statement,
                                    env=env, capture_output=True, text=True, encoding="utf-8", timeout=40)
            if not windows_connection_failed(result.returncode, result.stderr):
                break
            time.sleep(0.25)
        if result.returncode != 0:
            # Only what psql says about the connection: an SQL error may quote the statement.
            connection = re.match(r"psql: [^\n]*", result.stderr) if result.returncode == 2 else None
            self.evidence["lastSqlFailure"] = {"exitCode": result.returncode, "connection": connection and connection[0][:300]}
        require(result.returncode == 0, "FIXTURE_SQL_FAILED")
        return result.stdout.strip()

    def sync(self):
        command = [powershell_executable(), "-NoProfile", "-File", str(self.args.integration_path / "scripts/verify-contract-sync.ps1"),
                   "-ContextPath", str(self.args.context_path), "-CoreApiPath", str(self.args.core_path),
                   "-ComputeApiPath", str(self.args.compute_path), "-WebPath", str(self.args.web_path)]
        if self.contract_sync_include_web:
            command.append("-IncludeWeb")
        process, _ = self.spawn("contract-sync", command, dict(os.environ))
        try:
            code = process.wait(timeout=self.contract_sync_timeout_seconds)
        except subprocess.TimeoutExpired:
            self.stop(process)
            raise AcceptanceFailure("CONTRACT_SYNC_TIMEOUT") from None
        require(code == 0, "CONTRACT_SYNC_FAILED")
        self.evidence["contractSync"] = "PASS"

    def create_schema(self):
        require(self.sql("SELECT current_database();", scoped=False) == "refinvest_integration", "DATABASE_IDENTITY_MISMATCH")
        self.sql("CREATE SCHEMA " + self.schema + ";", scoped=False)
        self.schema_owned = True

    def initialize(self):
        self.create_schema()
        migrations = core_migrations(self.args.core_path)
        ddl = "\n".join(path.read_text(encoding="utf-8-sig") for path in migrations)
        self.seed_database(ddl)
        self.install_account_controls()
        self.evidence["migrationFiles"] = [p.name for p in migrations]

    def seed_database(self, ddl=""):
        candidate = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql/member-authority-candidate.sql"
        seed = f"""
INSERT INTO members(id,role,created_at) VALUES ({MEMBER},'MEMBER',now()),(9007199254740994,'MEMBER',now());
INSERT INTO auth_authority_policy VALUES (1,1,TRUE);
INSERT INTO auth_member_access VALUES ({MEMBER},TRUE,1),(9007199254740994,TRUE,1);
INSERT INTO auth_authority_callers VALUES ('core-api',TRUE,FALSE,TRUE,1),('trading-review-api',FALSE,TRUE,TRUE,1);
INSERT INTO auth_authority_keys VALUES ('{ISSUER}','fixture-key',TRUE,1);
INSERT INTO trading_accounts(id,owner_member_id,venue,display_name,status,created_at,updated_at) VALUES
({ACCOUNT},{MEMBER},'BINANCE','synthetic owner','ACTIVE',now(),now()),(202,9007199254740994,'BINANCE','foreign','ACTIVE',now(),now());
INSERT INTO trading_books(id,account_id,owner_member_id,venue,display_name,product_family,position_mode,settlement_asset,review_timezone,status,created_at,updated_at) VALUES
({BOOK},{ACCOUNT},{MEMBER},'BINANCE','synthetic book','LINEAR_PERPETUAL','ONE_WAY','USDT','Asia/Seoul','ACTIVE',now(),now()),
(302,202,9007199254740994,'BINANCE','foreign','LINEAR_PERPETUAL','ONE_WAY','USDT','UTC','ACTIVE',now(),now());
"""
        self.sql("BEGIN;\n" + ddl + "\n" + candidate.read_text(encoding="utf-8-sig") + "\n" + seed + "\nCOMMIT;")

    def install_account_controls(self):
        # Older Go revisions pair with the original Account/Book fixture alone.
        migration = self.args.go_path / "migrations/tradingrecord/0003_account_controls.sql"
        if migration.is_file():
            self.sql("BEGIN;\n" + migration.read_text(encoding="utf-8-sig") + "\nCOMMIT;")

    def configure(self):
        material = identities(self.directory)
        self.browser_secret = secrets.token_urlsafe(64)
        self.service_credential = secrets.token_urlsafe(32)
        self.authority_credential = secrets.token_urlsafe(32)
        self.secrets.update([self.browser_secret, self.service_credential, self.authority_credential,
                             material["privateKey"], material["goPrivateKey"]])
        self.go_config = {"tlsCertificate": material["goCertificate"], "tlsPrivateKey": material["goPrivateKey"],
            "keys": [{"issuer": ISSUER, "kid": "fixture-key", "publicKey": material["publicKey"]}],
            "callers": [{"id": "core-api", "credentials": [self.service_credential], "readAllowed": True}],
            "authorityEndpoint": self.core_origin + "/internal/trading-review/v1/delegations/check",
            "authorityRootCAs": material["ca"], "authorityCredential": self.authority_credential,
            "requestTimeout": "4s", "authorityTimeout": "2s", "maxInFlight": 16, "authorityConnections": 4, "maxConnections": 32}
        private_write(self.directory / "go-runtime.json", self.go_config)
        private_write(self.directory / "core-fixture.json", {"issuer": ISSUER, "kid": "fixture-key", "publicKey": material["publicKey"],
            "privateKey": material["privateKey"], "serviceCredential": self.service_credential,
            "authorityCredential": self.authority_credential, "goOrigin": self.go_origin, "goRootCA": material["ca"]})
        host, port = self.pg_env["PGHOST"], self.pg_env["PGPORT"]
        address = "[" + host + "]" if ":" in host else host
        self.go_env = dict(os.environ, TRADING_REVIEW_API_MODE="owner-query", TRADING_REVIEW_OWNER_QUERY_FILE=str(self.directory / "go-runtime.json"),
            TRADING_REVIEW_API_ADDR=f"127.0.0.1:{self.go_port}", TRADING_REVIEW_STARTUP_TIMEOUT="15s", TRADING_REVIEW_DB_MAX_CONNS="4",
            TRADING_REVIEW_DATABASE_URL=f"postgres://{quote(self.pg_env['PGUSER'],safe='')}:{quote(self.pg_env['PGPASSWORD'],safe='')}@{address}:{port}/refinvest_integration?sslmode=disable&search_path={self.schema}")
        settings = {"spring.config.import": "", "spring.datasource.url": f"jdbc:postgresql://{address}:{port}/refinvest_integration?currentSchema={self.schema}",
            "spring.datasource.username": self.pg_env["PGUSER"], "spring.datasource.password": self.pg_env["PGPASSWORD"],
            "spring.datasource.hikari.maximum-pool-size": 4, "spring.flyway.enabled": False, "spring.jpa.show-sql": False,
            "server.address": "127.0.0.1", "server.port": self.core_port, "server.ssl.enabled": True,
            "server.ssl.key-store": str(self.directory / "core.p12"), "server.ssl.key-store-type": "PKCS12",
            "server.ssl.key-store-password": "fixture-only", "server.tomcat.threads.max": 4, "server.tomcat.threads.min-spare": 2,
            "server.ssl.key-alias": "core-fixture",
            "refinvest.id.node-id": 0, "refinvest.security.issuer": "https://browser.integration.invalid", "refinvest.security.audience": "integration-browser",
            "refinvest.security.jwt-secret": self.browser_secret, "refinvest.security.web-origin": "https://web.integration.invalid",
            "refinvest.compute.enabled": False, "refinvest.trading-review.retention-enabled": False, "refinvest.trading-review.deletion-enabled": False,
            "refinvest.trading-review.raw.root": str(self.directory / "raw-workspaces"),
            "trading-review.owner-query-proxy.enabled": True, "trading-review.owner-query-proxy.request-timeout": "8s"}
        self.core_env = dict(os.environ, SPRING_APPLICATION_JSON=json.dumps(settings),
                             REFINVEST_OWNER_QUERY_FIXTURE_FILE=str(self.directory / "core-fixture.json"))
        self.core_env["SPRING_PROFILES_ACTIVE"] = ""
        self.secrets.add(self.go_env["TRADING_REVIEW_DATABASE_URL"])
        return material, settings

    def build(self):
        if not self.args.skip_build:
            wrapper = "gradlew.bat" if os.name == "nt" else "./gradlew"
            command = (["cmd.exe", "/d", "/c", wrapper] if os.name == "nt" else ["bash", wrapper]) + [":app:prepareOwnerQueryFixture", "--console=plain", "--no-daemon", "--max-workers=1"]
            with (self.directory / "core-build.log").open("w", encoding="utf-8") as output:
                result = subprocess.run(command, cwd=self.args.core_path, stdout=output, stderr=subprocess.STDOUT, timeout=600)
            require(result.returncode == 0, "CORE_FIXTURE_BUILD_FAILED")
        self.build_go()
        classpath = (self.args.core_path / "app/build/owner-query-fixture-classpath.txt").read_text(encoding="utf-8")
        quoted = classpath.replace("\\", "\\\\").replace('"', '\\"')
        temporary = self.directory / "jvm-tmp"
        temporary.mkdir(mode=0o700)
        quoted_temp = str(temporary).replace("\\", "\\\\").replace('"', '\\"')
        private_write(self.directory / "core.args", '"-Djava.io.tmpdir=' + quoted_temp + '"\n-cp\n"' + quoted +
                      '"\ncom.refinvestfixture.ownerquery.OwnerQueryServiceFixtureKt\n--spring.config.import=\n')
        self.record_sources()

    def build_go(self):
        if self.args.go_binary is None:
            self.args.go_binary = self.directory / ("trading-review-api.exe" if os.name == "nt" else "trading-review-api")
            with (self.directory / "go-build.log").open("w", encoding="utf-8") as output:
                result = subprocess.run(["go", "build", "-o", str(self.args.go_binary), "./cmd/api"], cwd=self.args.go_path,
                                        stdout=output, stderr=subprocess.STDOUT, timeout=300)
            require(result.returncode == 0, "GO_BUILD_FAILED")
        require(self.args.go_binary.is_file(), "GO_BINARY_MISSING")

    def record_sources(self):
        self.evidence["goBinarySha256"] = hashlib.sha256(self.args.go_binary.read_bytes()).hexdigest()
        self.evidence["harnessSourceSha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.evidence["jvmTemporaryDirectoryIsolated"] = True
        self.evidence["revisions"] = {}
        self.evidence["sourceDirty"] = {}
        for name in self.source_repositories:
            root = getattr(self.args, name + "_path")
            result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15)
            require(result.returncode == 0, "SOURCE_REVISION_UNAVAILABLE")
            self.evidence["revisions"][name] = result.stdout.strip()
            changed = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "HEAD"], capture_output=True, text=True, timeout=15)
            require(changed.returncode == 0, "SOURCE_STATE_UNAVAILABLE")
            self.evidence["sourceDirty"][name] = bool(changed.stdout.strip())

    def spawn(self, name, command, env):
        if self.runtime_roles:
            env = self.runtime_roles.environment(command, env)
        log = self.directory / (name + ".log")
        output = log.open("w", encoding="utf-8")
        self.logs.append((log, output))
        process = subprocess.Popen(command, cwd=self.directory, env=env, stdout=output, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.children.append(process)
        self.evidence["processes"].append({"name": name, "pid": process.pid})
        return process, log

    def stop(self, process):
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def start(self, name, command, env, ready):
        import requests
        for attempt in range(1, 4):
            process, log = self.spawn(name + "-" + str(len(self.children)), command, env)
            deadline = time.monotonic() + self.args.timeout_seconds
            last_probe = "NOT_CONNECTED"
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    response = self.session.get(ready, timeout=(2, 3))
                    last_probe = "HTTP_" + str(response.status_code)
                    if response.status_code == 200:
                        self.evidence["startupAttempts"].append({"service": name, "attempt": attempt, "result": "READY"})
                        return process
                except requests.RequestException as error:
                    last_probe = type(error).__name__
                time.sleep(0.25)
            self.stop(process)
            text = log.read_text(encoding="utf-8", errors="replace")
            known = os.name == "nt" and ("Bad address: listen" in text or "os_error_code\":10014" in text or "os_error_code\": 10014" in text or "WinError 10014" in text)
            self.evidence["startupAttempts"].append({"service": name, "attempt": attempt,
                "result": "WINDOWS_LISTEN_FAILED" if known else "STARTUP_FAILED", "lastProbe": last_probe})
            require(known and attempt < 3, "SERVICE_STARTUP_FAILED")
        raise AcceptanceFailure("SERVICE_STARTUP_FAILED")

    def browser_token(self, role="MEMBER", *, member=MEMBER):
        encode = lambda value: base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")
        now = int(time.time())
        claims = {"sub": member, "role": role, "typ": "access", "iss": "https://browser.integration.invalid",
                  "aud": ["integration-browser"], "iat": now, "exp": now + 300, "jti": secrets.token_hex(16)}
        signing = encode({"alg": "HS256", "typ": "JWT"}) + "." + encode(claims)
        signature = base64.urlsafe_b64encode(hmac.new(self.browser_secret.encode(), signing.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return signing + "." + signature

    def request(self, path, status=200, code=None, *, role="MEMBER", method="GET", authenticate=True):
        headers = {"traceparent": TRACE_PARENT, "baggage": "private=must-not-propagate", "X-Owner-ID": "2",
                   "X-RefInvest-User-Delegation": "browser-forged", "Authorization": "Bearer browser-forged"}
        if authenticate:
            headers["Cookie"] = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(role)
        response = self.session.request(method, self.core_origin + path, headers=headers, timeout=(3, 12))
        require(response.status_code == status, "UNEXPECTED_PUBLIC_STATUS_" + str(response.status_code))
        if method == "GET":
            require(response.headers.get("Cache-Control") == "no-store", "PUBLIC_CACHE_POLICY")
        if code:
            body = response.json()
            require(body.get("code") == code, "UNEXPECTED_PUBLIC_ERROR")
            if status not in (401,):
                require(set(body) == {"code", "message", "traceId", "retryable"} and body["traceId"] == TRACE_ID,
                        "UNSAFE_PUBLIC_ERROR_ENVELOPE")
        return response

    def mark(self, name):
        self.evidence["scenarios"][name] = "PASS"
        self.checkpoint()

    def checkpoint(self, phase=None):
        if phase:
            self.evidence["phase"] = phase
        (self.directory / "evidence.json").write_text(json.dumps(self.evidence, indent=2), encoding="utf-8")

    def scenarios(self):
        account = self.request("/trading-accounts/" + ACCOUNT).json()
        require(account["id"] == ACCOUNT and set(account) == {"id", "venue", "displayName", "status", "createdAt"}, "ACCOUNT_DTO")
        book = self.request("/trading-books/" + BOOK).json()
        require(book["id"] == BOOK and book["tradingAccountId"] == ACCOUNT and book["reviewTimezone"] == "Asia/Seoul" and
                set(book) == {"id", "tradingAccountId", "venue", "productFamily", "positionMode", "settlementAsset", "reviewTimezone", "status", "createdAt"}, "BOOK_DTO")
        self.mark("authenticated_principal_delegation_authority_and_bigint_metadata")
        self.request("/trading-accounts/202", 404, "RESOURCE_NOT_FOUND", role="ADMIN")
        self.request("/trading-books/302", 404, "RESOURCE_NOT_FOUND")
        self.request("/trading-books/301", 404, "RESOURCE_NOT_FOUND")
        self.mark("foreign_absent_and_admin_ownership")
        self.request("/trading-accounts/" + ACCOUNT, 401, authenticate=False)
        self.request("/trading-accounts", 403, method="POST")
        self.request("/trading-accounts/" + ACCOUNT + "?ownerId=2", 400, "INVALID_REQUEST")
        self.mark("browser_auth_csrf_and_untrusted_headers")
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.request("/trading-books/" + BOOK, 403, "MEMBER_ACCESS_DENIED")
        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        self.request("/trading-books/" + BOOK)
        self.mark("member_block_commit_and_no_positive_cache")
        self.sql("UPDATE auth_authority_keys SET enabled=FALSE,revision=revision+1;")
        self.request("/trading-books/" + BOOK, 403, "MEMBER_ACCESS_DENIED")
        self.sql("UPDATE auth_authority_keys SET enabled=TRUE,revision=revision+1;")
        self.sql("UPDATE auth_authority_policy SET ready=FALSE;")
        self.request("/trading-books/" + BOOK, 503, "AUTHORITY_UNAVAILABLE")
        require(self.session.get(self.go_origin + "/readyz", timeout=3).status_code == 200, "READINESS_CONFUSED_WITH_AUTHORITY")
        self.sql("UPDATE auth_authority_policy SET ready=TRUE;")
        self.mark("key_revocation_authority_unavailable_and_readiness")
        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(lambda _: self.request("/trading-books/" + BOOK), range(8)))
        self.mark("eight_concurrent_callbacks_with_four_core_servlet_threads")
        self.deadline_and_abort()
        self.sql(f"UPDATE trading_accounts SET status='ARCHIVED' WHERE id={ACCOUNT}; UPDATE trading_books SET status='ARCHIVED' WHERE id={BOOK};")
        require(self.request("/trading-books/" + BOOK).json()["status"] == "ARCHIVED", "ARCHIVED_METADATA")
        self.sql(f"UPDATE trading_accounts SET status='DELETION_PENDING',deletion_generation=deletion_generation+1 WHERE id={ACCOUNT};")
        self.request("/trading-books/" + BOOK, 410, "RESOURCE_DELETED")
        self.mark("archived_metadata_and_current_parent_deletion_guard")
        self.stop(self.go_process)
        self.go_config["callers"][0]["credentials"] = [secrets.token_urlsafe(32)]
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.go_process = self.start("go-reconfigured", [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")
        self.request("/trading-books/" + BOOK, 502, "UPSTREAM_SERVICE_ERROR")
        self.mark("internal_auth_failure_maps_to_502_without_legacy_fallback")
        require(self.sql("SELECT count(*) FROM trading_idempotency;") == "0", "READ_CREATED_IDEMPOTENCY")
        require(self.sql("SELECT count(*) FROM trading_import_sessions;") == "0", "READ_CREATED_JOB")
        observations = self.observations()
        require(len(observations) >= 15 and all(r["parent"].startswith("00-" + TRACE_ID + "-") and
                r["parent"] != TRACE_PARENT and not r["baggagePresent"] for r in observations), "TRACE_PROPAGATION")
        self.mark("trace_children_without_baggage_or_durable_admission")

    def observations(self):
        return [json.loads(line) for line in (self.directory / "authority-observations.jsonl").read_text().splitlines()]

    def deadline_and_abort(self):
        env = dict(self.pg_env, PGOPTIONS="-c search_path=" + self.schema)
        locker, _ = self.spawn("record-lock", [self.psql, "-X", "-w", "-v", "ON_ERROR_STOP=1", "-c",
            "BEGIN; LOCK TABLE trading_accounts IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(20); COMMIT;"], env)
        locked = "SELECT count(*) FROM pg_locks WHERE relation='trading_accounts'::regclass AND mode='AccessExclusiveLock' AND granted;"
        waiting = "SELECT count(*) FROM pg_locks WHERE relation='trading_accounts'::regclass AND NOT granted;"
        try:
            deadline = time.monotonic() + 5
            while self.sql(locked) != "1" and time.monotonic() < deadline:
                time.sleep(0.1)
            require(self.sql(locked) == "1", "LOCK_FAULT_NOT_ESTABLISHED")
            self.request("/trading-accounts/" + ACCOUNT, 504, "REQUEST_DEADLINE_EXCEEDED")
            self.mark("go_query_deadline_maps_to_public_504")
            context = ssl.create_default_context(cafile=str(self.directory / "root-ca.pem"))
            connection = context.wrap_socket(socket.create_connection(("127.0.0.1", self.core_port), timeout=3), server_hostname="127.0.0.1")
            try:
                message = f"GET /trading-accounts/{ACCOUNT} HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: REFINVEST_ACCESS_TOKEN={self.browser_token()}\r\ntraceparent: {TRACE_PARENT}\r\nConnection: close\r\n\r\n"
                connection.sendall(message.encode("ascii"))
                deadline = time.monotonic() + 3
                while self.sql(waiting) == "0" and time.monotonic() < deadline:
                    time.sleep(0.1)
                require(self.sql(waiting) != "0", "ABORT_QUERY_NOT_OBSERVED")
            finally:
                connection.close()
            deadline = time.monotonic() + 6
            while self.sql(waiting) != "0" and time.monotonic() < deadline:
                time.sleep(0.1)
            require(self.sql(waiting) == "0" and self.sql(locked) == "1", "ABORT_NOT_BOUNDED_BY_REQUEST_DEADLINE")
            self.mark("browser_disconnect_is_bounded_not_durable_job_cancellation")
        finally:
            self.sql("SELECT pg_cancel_backend(pid) FROM pg_locks WHERE relation='trading_accounts'::regclass AND mode='AccessExclusiveLock' AND granted;")
            self.stop(locker)
            deadline = time.monotonic() + 3
            while self.sql(locked) != "0" and time.monotonic() < deadline:
                time.sleep(0.1)
            require(self.sql(locked) == "0", "OWNED_FAULT_LOCK_NOT_RELEASED")
        self.request("/trading-accounts/" + ACCOUNT)

    def execute(self):
        import requests
        self.checkpoint("CONTRACT_SYNC")
        self.sync()
        self.checkpoint("DATABASE_FIXTURE")
        self.initialize()
        self.checkpoint("KEY_AND_CONFIGURATION_FIXTURE")
        self.configure()
        self.checkpoint("BUILD")
        self.build()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = str(self.directory / "root-ca.pem")
        self.start_services()
        self.checkpoint("SCENARIOS")
        self.scenarios()
        self.evidence["result"] = "PASS"

    def start_services(self):
        java = str(self.args.java or shutil.which("java") or "java")
        self.checkpoint("CORE_STARTUP")
        self.core_process = self.start("core", [java, "@" + str(self.directory / "core.args")], self.core_env, self.core_origin + "/actuator/health")
        self.checkpoint("GO_STARTUP")
        self.go_process = self.start("go", [str(self.args.go_binary)], self.go_env, self.go_origin + "/readyz")

    def cleanup(self):
        stop_errors = []
        for child in reversed(self.children):
            try:
                self.stop(child)
            except (OSError, subprocess.SubprocessError):
                stop_errors.append(child.pid)
        self.evidence["ownedProcessesStopped"] = all(p.poll() is not None for p in self.children)
        for _, handle in self.logs:
            handle.close()
        if self.schema_owned and self.evidence["ownedProcessesStopped"] and not stop_errors:
            require(re.fullmatch(r"tnorm_[0-9a-f]{12}", self.schema) is not None, "UNSAFE_CLEANUP_SCHEMA")
            require(self.sql("SELECT current_database();", scoped=False) == "refinvest_integration", "UNSAFE_CLEANUP_DATABASE")
            self.sql("DROP SCHEMA " + self.schema + " CASCADE;", scoped=False)
            self.evidence["ownedSchemaRemoved"] = True
            if self.runtime_roles:
                self.runtime_roles.drop()
        require(not stop_errors and self.evidence["ownedProcessesStopped"], "OWNED_PROCESS_CLEANUP_FAILED")
        for log, _ in self.logs:
            text = log.read_text(encoding="utf-8", errors="replace")
            for secret in sorted(self.secrets, key=len, reverse=True):
                for value in (secret, json.dumps(secret)[1:-1]):
                    if value:
                        text = text.replace(value, "<redacted>")
            log.write_text(text, encoding="utf-8")
        self.evidence["termination"] = "owned process termination; Windows forced exit is not graceful-drain evidence"
        (self.directory / "evidence.json").write_text(json.dumps(self.evidence, indent=2), encoding="utf-8")


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment-file", type=Path, default=root / ".env.local")
    parser.add_argument("--integration-path", type=Path, default=root)
    for name, suffix in [("context", "context"), ("core", "api/refinvest"), ("go", "trading-review-api/trading-review-api"),
                         ("compute", "compute-api/refinvest"), ("web", "web/web")]:
        parser.add_argument("--" + name + "-path", type=Path, default=root.parent / suffix)
    parser.add_argument("--output-root", type=Path, default=root / ".integration-data/owner-query-service")
    parser.add_argument("--go-binary", type=Path)
    parser.add_argument("--go-worker-binary", type=Path)
    parser.add_argument("--result-version", choices=("V1", "V2"), default="V1")
    parser.add_argument("--core-mode", choices=("main", "fixture", "fleet", "transport", "account-list", "account-list-snapshot",
                                               "book-list", "book-list-wire", "account-create", "book-create", "book-delete", "account-delete", "raw-delete", "import-session-delete",
                                               "import-validate", "normalization-worker", "analysis", "activation-rehearsal", "ledger-revision", "import-retry", "import-create",
                                               "import-session-get", "import-session-list", "account-book-cutover", "account-book-delete-cutover",
                                               "raw-recovery-cutover", "import-artifact-upload", "import-artifact-upload-faults",
                                               "import-artifact-commit-unknown"), default="main")
    parser.add_argument("--restricted-roles", action="store_true",
                        help="log the Go processes in with the runtime roles of the Go repository's candidate SQL")
    parser.add_argument("--core-jar", type=Path)
    parser.add_argument("--java", type=Path)
    parser.add_argument("--psql", type=Path)
    parser.add_argument("--go-port", type=int, default=0)
    parser.add_argument("--core-port", type=int, default=0)
    parser.add_argument("--timeout-seconds", type=int, default=90)
    parser.add_argument("--skip-build", action="store_true")
    args = parser.parse_args()
    if args.result_version != "V1" and args.core_mode != "normalization-worker":
        parser.error("--result-version V2 is only supported by --core-mode normalization-worker")
    run = None
    try:
        if args.core_mode == "import-artifact-commit-unknown":
            from owner_query_import_artifact_commit_e2e import ImportArtifactCommitAcceptance
            run = ImportArtifactCommitAcceptance(args)
        elif args.core_mode == "import-artifact-upload-faults":
            from owner_query_import_artifact_faults_e2e import ImportArtifactUploadFaultAcceptance
            run = ImportArtifactUploadFaultAcceptance(args)
        elif args.core_mode == "import-artifact-upload":
            from owner_query_import_artifact_upload_e2e import ImportArtifactUploadAcceptance
            run = ImportArtifactUploadAcceptance(args)
        elif args.core_mode == "raw-recovery-cutover":
            from raw_recovery_cutover_e2e import RawRecoveryCutoverAcceptance
            run = RawRecoveryCutoverAcceptance(args)
        elif args.core_mode == "account-book-delete-cutover":
            from owner_query_account_book_delete_cutover_e2e import AccountBookDeletionCutoverAcceptance
            run = AccountBookDeletionCutoverAcceptance(args)
        elif args.core_mode == "account-book-cutover":
            from owner_query_account_book_cutover_e2e import AccountBookCutoverAcceptance
            run = AccountBookCutoverAcceptance(args)
        elif args.core_mode == "import-session-list":
            from owner_query_import_session_list_e2e import ImportSessionListAcceptance
            run = ImportSessionListAcceptance(args)
        elif args.core_mode == "import-session-get":
            from owner_query_import_session_get_e2e import ImportSessionGetAcceptance
            run = ImportSessionGetAcceptance(args)
        elif args.core_mode == "normalization-worker":
            from owner_query_normalization_worker_e2e import NormalizationWorkerAcceptance
            run = NormalizationWorkerAcceptance(args)
        elif args.core_mode == "analysis":
            from owner_query_analysis_e2e import AnalysisAcceptance
            run = AnalysisAcceptance(args)
        elif args.core_mode == "activation-rehearsal":
            from owner_query_activation_rehearsal_e2e import ActivationRehearsal
            run = ActivationRehearsal(args)
        elif args.core_mode == "ledger-revision":
            from owner_query_ledger_revision_e2e import LedgerRevisionAcceptance
            run = LedgerRevisionAcceptance(args)
        elif args.core_mode == "import-retry":
            from owner_query_import_retry_e2e import ImportRetryAcceptance
            run = ImportRetryAcceptance(args)
        elif args.core_mode == "import-validate":
            from owner_query_import_validate_e2e import ImportValidateAcceptance
            run = ImportValidateAcceptance(args)
        elif args.core_mode == "import-create":
            from owner_query_import_create_e2e import ImportCreateAcceptance
            run = ImportCreateAcceptance(args)
        elif args.core_mode == "import-session-delete":
            from owner_query_import_session_delete_e2e import ImportSessionDeletionAcceptance
            run = ImportSessionDeletionAcceptance(args)
        elif args.core_mode == "raw-delete":
            from owner_query_raw_artifact_delete_e2e import RawArtifactDeletionAcceptance
            run = RawArtifactDeletionAcceptance(args)
        elif args.core_mode == "account-delete":
            from owner_query_account_delete_e2e import AccountDeletionAcceptance
            run = AccountDeletionAcceptance(args)
        elif args.core_mode == "book-delete":
            from owner_query_book_delete_e2e import BookDeletionAcceptance
            run = BookDeletionAcceptance(args)
        elif args.core_mode == "book-create":
            from owner_query_book_create_e2e import BookCreateAcceptance
            run = BookCreateAcceptance(args)
        elif args.core_mode == "account-create":
            from owner_query_account_create_e2e import AccountCreateAcceptance
            run = AccountCreateAcceptance(args)
        elif args.core_mode == "book-list-wire":
            from owner_query_book_list_wire_e2e import BookListWireAcceptance
            run = BookListWireAcceptance(args)
        elif args.core_mode == "book-list":
            from owner_query_book_list_e2e import BookListAcceptance
            run = BookListAcceptance(args)
        elif args.core_mode == "account-list-snapshot":
            from owner_query_account_list_snapshot_e2e import AccountListSnapshotAcceptance
            run = AccountListSnapshotAcceptance(args)
        elif args.core_mode == "account-list":
            from owner_query_account_list_e2e import AccountListServiceAcceptance
            run = AccountListServiceAcceptance(args)
        elif args.core_mode == "transport":
            from owner_query_transport_e2e import TransportServiceAcceptance
            run = TransportServiceAcceptance(args)
        elif args.core_mode == "fleet":
            from owner_query_fleet_e2e import FleetServiceAcceptance
            run = FleetServiceAcceptance(args)
        elif args.core_mode == "main":
            from owner_query_main_e2e import MainServiceAcceptance
            run = MainServiceAcceptance(args)
        else:
            run = ServiceAcceptance(args)
        run.execute()
    except Exception as error:
        code = str(error) if isinstance(error, AcceptanceFailure) else type(error).__name__
        if run:
            run.evidence.update(result="FAIL", failure=code)
        print("Owner query service acceptance failed: " + code, file=sys.stderr)
    finally:
        if run:
            try:
                run.cleanup()
            except Exception as error:
                run.evidence.update(result="FAIL", cleanupFailure=type(error).__name__)
                (run.directory / "evidence.json").write_text(json.dumps(run.evidence, indent=2), encoding="utf-8")
            print(json.dumps({"result": run.evidence["result"], "scenarios": len(run.evidence["scenarios"]),
                              "evidence": str(run.directory / "evidence.json")}))
    return 0 if run and run.evidence["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.modules.setdefault("owner_query_e2e", sys.modules[__name__])
    raise SystemExit(main())
