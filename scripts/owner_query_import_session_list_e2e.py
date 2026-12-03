"""Exercise the ADR-093 list through ordinary Core and Go with synthetic PostgreSQL data."""
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from string import Template
import subprocess
import time

from owner_query_body_fault import BodyFaults
from owner_query_e2e import BOOK, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_fleet_relay import FleetRelay, IMPORT_LIST_FIXTURE_RESPONSE_LIMIT as PAGE_LIMIT
from owner_query_main_e2e import MainServiceAcceptance
from owner_query_transport_e2e import TransportServiceAcceptance

FIXTURES = Path(__file__).with_name("fixtures")
FOREIGN_MEMBER = "9007199254740994"
ARCHIVED_BOOK = "303"
PUBLIC = "/trading-books/" + BOOK + "/imports"
INTERNAL = "/internal/trading-review/v1/books/" + BOOK + "/imports"


def prepare_staging(path):
    path.mkdir(mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
        return

    result = subprocess.run(["whoami.exe", "/user", "/fo", "csv", "/nh"], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=10, check=True)
    _, sid = next(csv.reader(result.stdout.splitlines()))
    require(re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", sid) is not None, "STAGING_OWNER_ID_UNAVAILABLE")
    result = subprocess.run(["icacls.exe", str(path), "/grant:r", "*" + sid + ":(OI)(CI)F", "/inheritance:r"],
                            capture_output=True, timeout=10)
    require(result.returncode == 0, "STAGING_OWNER_ACL_FAILED")


class ImportSessionListAcceptance(TransportServiceAcceptance):
    primary_path = PUBLIC + "?page=2147483647&size=1"
    secondary_path = PUBLIC + "?page=2147483647&size=2"
    unavailable_code = "TRADING_REVIEW_UNAVAILABLE"
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        super().initialize()
        manifest = self.args.go_path / "scripts/testdata/import-pin-supply/manifest.json"
        pin = json.loads(manifest.read_bytes())["profiles"][0]
        policy = pin["policy"]
        self.pin = {key: "'" + value.replace("'", "''") + "'" for key, value in {
            "data_policy": policy["dataPolicyVersion"], "retention": policy["retentionPolicy"],
            "masking": policy["maskingPolicyVersion"], "evidence": policy["evidenceRetention"],
            "deletion": policy["deletionPolicyVersion"], "version_set": pin["versionSetJSON"],
        }.items()}
        self.seed_sessions(1, 3)
        self.sql("UPDATE trading_import_sessions SET deletion_pending=TRUE WHERE id=2;")
        self.sql(f"""INSERT INTO trading_books (
            id, account_id, owner_member_id, venue, display_name, product_family, position_mode,
            settlement_asset, review_timezone, status, created_at, updated_at
        )
        SELECT {ARCHIVED_BOOK}, account_id, owner_member_id, venue, 'archived fixture', product_family,
               position_mode, settlement_asset, review_timezone, 'ARCHIVED', now(), now()
        FROM trading_books WHERE id={BOOK};""")
        self.set_grant(True)

    def seed_sessions(self, first, last):
        template = Template((FIXTURES / "import-session-list.sql").read_text(encoding="utf-8"))
        self.sql(template.substitute(book=BOOK, member=MEMBER, first=first, last=last, **self.pin))

    def set_grant(self, enabled):
        value = "TRUE" if enabled else "FALSE"
        self.sql("UPDATE auth_authority_callers SET import_session_list_allowed=" + value +
                 ",revision=revision+1 WHERE caller_id='core-api';")

    def configure(self):
        MainServiceAcceptance.configure(self)
        self.staging = self.directory / "list-staging"
        prepare_staging(self.staging)
        self.body_faults = BodyFaults()
        self.metadata_relay = FleetRelay("import-session-list", self.directory / "root-ca.pem",
                                         self.directory / "observer-cert.pem", self.directory / "observer-key.pem",
                                         body_fault=self.body_faults)
        self.metadata_relay.targets.register("go-a", self.go_origin)
        self.metadata_relay.targets.select("go-a", diagnostic=True)
        self.settings.update({
            "trading-review.owner-query-proxy.enabled": False,
            "trading-review.import-session-list-proxy.enabled": True,
            "trading-review.import-session-list-proxy.staging-directory": str(self.staging),
            "trading-review.import-session-list-proxy.page-bytes": PAGE_LIMIT,
            "trading-review.import-session-list-proxy.staging-bytes": PAGE_LIMIT,
        })
        self.update_core_environment()
        self.go_config.update(metadataEnabled=False, importSessionListEnabled=True,
                              importSessionListResponseBytes=PAGE_LIMIT, requestTimeout="45s")
        self.go_config["callers"][0].update(readAllowed=False, listImportSessionsAllowed=True)
        self.go_env["TRADING_REVIEW_WRITE_TIMEOUT"] = "60s"
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.snapshot_path = self.directory / "core-runtime.json"
        self.snapshot = json.loads(self.snapshot_path.read_bytes())
        self.snapshot.update(goOrigin=self.metadata_relay.origin, requestTimeout="PT55S", maxInFlight=1)
        private_write(self.snapshot_path, self.snapshot)
        self.evidence.update(coreMode="ordinary-main-import-session-list",
                             topology="Core Main -> streaming TLS observer -> Go Main -> authority TLS observer -> Core Main",
                             fixtureBudgets={"pageBytes": PAGE_LIMIT, "stagingBytes": PAGE_LIMIT, "coreMaxInFlight": 1,
                                             "coreLargeRequestSeconds": 55, "goRequestSeconds": 45, "coreFaultRequestSeconds": 3})

    def record_sources(self):
        super().record_sources()
        self.evidence["listHarnessSources"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
            (Path(__file__), FIXTURES / "import-session-list.sql", FIXTURES / "import-session-list-publications.sql")}

    def request(self, path, status=200, code=None, *, member=MEMBER, body=None, stream=False):
        headers = {"traceparent": TRACE_PARENT, "baggage": "private=fixture", "X-Owner-ID": FOREIGN_MEMBER,
                   "Authorization": "Bearer browser-forged", "X-RefInvest-User-Delegation": "browser-forged"}
        if member is not None:
            headers["Cookie"] = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        response = self.session.get(self.core_origin + path, headers=headers, data=body, timeout=(3, 60),
                                    allow_redirects=False, stream=stream)
        if response.status_code != status:
            response.close()
            require(False, "IMPORT_LIST_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "IMPORT_LIST_PUBLIC_CACHE")
        if code:
            error = response.json()
            require(set(error) == {"code", "message", "traceId", "retryable"} and error["code"] == code and
                    error["traceId"] == TRACE_ID and error["retryable"] == (status in (502, 503, 504)),
                    "IMPORT_LIST_PUBLIC_ERROR_ENVELOPE")
        return response

    def recovered(self):
        require(self.request(self.primary_path).json()["items"] == [], "IMPORT_LIST_SLOT_NOT_REUSABLE")
        require({p.name for p in self.staging.iterdir()} == {".import-session-list.lock"}, "IMPORT_LIST_STAGING_NOT_CLEAN")

    def scenarios(self):
        self.inspect_beans()
        probe = self.metadata_relay.import_probe
        self.request(PUBLIC, 401, "AUTHENTICATION_REQUIRED", member=None)
        for suffix in ("?size=0", "?size=101", "?page=01", "?page=0&%70age=1", "?owner=1"):
            self.request(PUBLIC + suffix, 400, "REQUEST_INVALID")
        self.request(PUBLIC, 400, "REQUEST_INVALID", body=b"{}")
        require(probe.started_requests() == 0, "INVALID_LIST_REACHED_GO")
        self.mark("browser_auth_and_strict_query_before_relay")

        first = self.request(PUBLIC + "?size=1&page=0")
        body = first.json()
        wire = probe.snapshot()[-1]
        require(body["total"] == 2 and [item["id"] for item in body["items"]] == ["3"] and
                body["page"] == 0 and body["size"] == 1, "IMPORT_LIST_FIRST_PAGE_OR_COUNT")
        require(wire["responseSha256"] == hashlib.sha256(first.content).hexdigest() and
                wire["traceparent"].startswith("00-" + TRACE_ID + "-") and wire["traceparent"] != TRACE_PARENT and
                not wire["baggagePresent"] and not wire["ownerHeaderPresent"], "IMPORT_LIST_WIRE_MISMATCH")
        require([item["id"] for item in self.request(PUBLIC + "?page=1&size=1").json()["items"]] == ["1"],
                "IMPORT_LIST_LAST_PAGE")
        require(self.request(self.primary_path).json() == {"items": [], "page": 2147483647, "size": 1, "total": 2},
                "IMPORT_LIST_EMPTY_PAGE")
        require(self.session.get(self.go_origin + "/internal/trading-review/v1/import-sessions/1", timeout=(2, 4)).status_code == 404,
                "IMPORT_LIST_MOUNTED_SINGLE_SESSION")
        self.mark("isolated_Go_route_pagination_snapshot_and_original_bytes")

        self.metadata_relay.targets.confirm("go-a")
        self.metadata_relay.targets.select("go-a")
        self.request(PUBLIC, 404, "RESOURCE_NOT_FOUND", member=FOREIGN_MEMBER)
        self.request("/trading-books/1/imports", 404, "RESOURCE_NOT_FOUND")
        self.set_grant(False)
        self.request(PUBLIC, 403, "MEMBER_ACCESS_DENIED")
        self.set_grant(True)
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.request(PUBLIC, 403, "MEMBER_ACCESS_DENIED")
        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        self.request(f"/trading-books/{ARCHIVED_BOOK}/imports", 410, "RESOURCE_DELETED")
        self.metadata_relay.targets.exclude("go-a")
        self.request(PUBLIC, 502, "UPSTREAM_SERVICE_ERROR")
        self.metadata_relay.targets.confirm("go-a")
        self.metadata_relay.targets.select("go-a")
        self.mark("current_caller_Member_and_parent_guard_without_Core_fallback")

        self.large_page(probe)
        require(len(self.observations()) >= 8, "IMPORT_LIST_CURRENT_AUTHORITY_NOT_OBSERVED")
        self.short_budget()
        self.deadline_and_slot()
        self.browser_abort()
        self.healthy_body_drain()
        require(self.sql("SELECT count(*) FROM trading_idempotency;") == "0" and
                self.sql("SELECT count(*) FROM trading_import_sessions;") == "103" and
                self.sql("SELECT count(*) FROM trading_normalization_dispatches;") == "0", "IMPORT_LIST_CREATED_WORK")
        require({p.name for p in self.staging.iterdir()} == {".import-session-list.lock"}, "IMPORT_LIST_DRAIN_LEFT_PAYLOAD")
        self.evidence["transportFaults"] = [fault.observation() for fault in self.body_faults.records]

    def large_page(self, probe):
        self.checkpoint("LARGE_POSTGRESQL_PAGE")
        self.seed_sessions(101, 200)
        self.sql((FIXTURES / "import-session-list-publications.sql").read_text(encoding="utf-8"))
        digest = hashlib.sha256()
        byte_count = 0
        started = time.monotonic()
        with self.request(PUBLIC + "?size=100", stream=True) as response:
            for chunk in response.iter_content(64 * 1024):
                digest.update(chunk)
                byte_count += len(chunk)
                require(byte_count <= PAGE_LIMIT, "IMPORT_LIST_PAGE_EXCEEDED_TEST_LIMIT")
            require(response.headers.get("Content-Length") == str(byte_count), "IMPORT_LIST_PUBLIC_LENGTH_CHANGED")
        upstream = probe.snapshot()[-1]
        require(85_000_000 < byte_count <= PAGE_LIMIT and upstream["responseBytes"] == byte_count and
                upstream["responseSha256"] == digest.hexdigest(), "IMPORT_LIST_LARGE_HASH_OR_LENGTH_CHANGED")
        self.evidence["largePage"] = {"pageSize": 100, "bytes": byte_count, "sha256": digest.hexdigest(),
                                      "elapsedSeconds": round(time.monotonic() - started, 2)}
        require(self.request(self.primary_path).json()["total"] == 102, "IMPORT_LIST_LARGE_FIXTURE_COUNT")
        self.recovered()
        self.mark("hundred_session_PostgreSQL_page_preserves_raw_length_and_SHA256")

    def short_budget(self):
        self.trigger_shutdown()
        self.confirm_core_exit()
        self.snapshot["requestTimeout"] = "PT3S"
        private_write(self.snapshot_path, self.snapshot)
        java = str(self.args.java or shutil.which("java") or "java")
        self.core_process = self.start("core-list-short-request", [java, "@" + str(self.directory / "core.args")],
                                       self.core_env, self.core_origin + "/actuator/health")
