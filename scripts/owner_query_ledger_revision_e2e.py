"""The two reads of published ledger Revisions (ADR-103): browser request, Core relay, Go API and back.

The Revisions are published by the same processes from an uploaded file, so what is read is compared with the file, the
import settings and the stored rows. More Revisions of the same Book are copied from the published one for the pages. The
run uses a disposable schema and turns on settings that are off by default; it is not an operational activation.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import NamedTuple

import owner_query_contract as contract
from owner_query_e2e import MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_import_session_list_e2e import prepare_staging
from owner_query_import_validate_e2e import BOOKS, OTHER_MEMBER, SESSION_BODY, TERMS
from owner_query_normalization_worker_e2e import NormalizationWorkerAcceptance
from trading_deletion_migrations import deletion_migrations

# The proposal this run measures (settings, not an adopted value): both sides take 100 Revisions whose quality reports are
# at Go's limit of 1 MiB, and Core has room for two such pages.
PAGE_BYTES = 128 << 20
STAGING_BYTES = 2 * PAGE_BYTES
GO_TIMEOUT, CORE_TIMEOUT = "29s", "PT30S"
# Validation issues that bring one quality report close to its limit.
LARGE_ISSUES = 15_000
ABSENT = "00000000-0000-4000-8000-000000000999"
LOCK_FILE = ".import-session-list.lock"


class Operation(NamedTuple):
    path: str
    setting: str
    column: str
    permission: str
    controller: str


GET, LIST = "getLedgerRevision", "listLedgerRevisions"
OPERATIONS = {
    GET: Operation("/ledger-revisions/{revision}", "ledger-revision-get-proxy", "ledger_revision_read_allowed",
                   "getLedgerRevisionAllowed", "LedgerRevisionGetProxyController"),
    LIST: Operation("/trading-books/{book}/ledger-revisions", "ledger-revision-list-proxy", "ledger_revisions_list_allowed",
                    "listLedgerRevisionsAllowed", "LedgerRevisionListProxyController"),
}


def copied(number):
    """The ID of the copied Revision with this number."""
    return f"00000000-0000-4000-8000-{number:012d}"


def copies_sql(source, first, last, issues):
    """Revisions first..last of the Book of source, each with rows of its own and this many validation issues."""
    identifier = "('00000000-0000-4000-8000-'||lpad(n::text,12,'0'))::uuid"

    def rows(table, column, changes):
        return f"""
INSERT INTO {table} SELECT c.* FROM generate_series({first},{last}) n, {table} s,
  LATERAL jsonb_populate_record(s, jsonb_build_object('{column}',{identifier}{changes})) c WHERE s.{column}='{source}';"""

    report = f""",'revision_number',n,'quality_report_json',s.quality_report_json||jsonb_build_object('validationIssues',
    (SELECT coalesce(jsonb_agg('{{"code":"X","severity":"ERROR","artifactRole":"TRADE_HISTORY"}}'::jsonb),'[]')
     FROM generate_series(1,{issues})))"""
    return (rows("trading_ledger_revisions", "id", report) + rows("trading_ledger_revision_records", "revision_id", "")
            + rows("trading_ledger_review_units", "revision_id", ""))


# A Run publishes one Revision and an input set is published once. The copies share both, so the keys that say so go.
COPY_KEYS = """
DO $$ DECLARE c record; BEGIN
  FOR c IN SELECT conname FROM pg_constraint k WHERE contype='u' AND conrelid='trading_ledger_revisions'::regclass
    AND NOT EXISTS (SELECT 1 FROM pg_constraint f WHERE f.contype='f' AND f.conindid=k.conindid)
    AND pg_get_constraintdef(k.oid) <> 'UNIQUE (trading_book_id, revision_number)'
  LOOP EXECUTE format('ALTER TABLE trading_ledger_revisions DROP CONSTRAINT %I', c.conname); END LOOP;
END $$;"""


class LedgerRevisionAcceptance(NormalizationWorkerAcceptance):
    ledger_selected = False

    # -- fixture --------------------------------------------------------------------------------------------

    def initialize(self):
        super().initialize()
        auth = self.args.core_path / "auth/adapter/persistence/src/main/resources/sql"
        # The upload candidates and the pins are there already, for the import.
        installed = ("0001_raw_upload_candidates.sql", "0013_import_pin_origins.sql")
        files = [auth / "member-authority-book-delete-candidate.sql", *(
            path for path in deletion_migrations(self.args.go_path) if path.name not in installed)]
        columns = ",".join(f"{operation.column}=TRUE" for operation in OPERATIONS.values())
        self.sql("BEGIN;\n" + "\n".join(path.read_text(encoding="utf-8-sig") for path in files) + f"""
UPDATE auth_authority_callers SET {columns},book_delete_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';
COMMIT;""")
        self.evidence["ledgerSqlFiles"] = [path.name for path in files]

    def configure(self):
        super().configure()
        self.staging = self.directory / "ledger-list-staging"
        prepare_staging(self.staging)
        self.go_env["TRADING_REVIEW_WRITE_TIMEOUT"] = "40s"
        self.go_config.update(ledgerRevisionGetEnabled=True, ledgerRevisionListEnabled=True,
                              ledgerRevisionListResponseBytes=PAGE_BYTES, bookDeleteEnabled=True, requestTimeout=GO_TIMEOUT)
        self.go_config["callers"][0].update({operation.permission: True for operation in OPERATIONS.values()},
                                            deleteBookAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        snapshot_path = self.directory / "core-runtime.json"
        snapshot = json.loads(snapshot_path.read_bytes())
        snapshot["requestTimeout"] = CORE_TIMEOUT
        private_write(snapshot_path, snapshot)
        self.core_settings["trading-review.book-delete-proxy.enabled"] = True
        self.schemas = contract.read_schemas(self.args.context_path, dict.fromkeys(OPERATIONS, 200))
        self.evidence.update(
            coreMode="ordinary-main-go-ledger-revision",
            measuredSettings={"pageBytes": PAGE_BYTES, "coreStagingBytes": STAGING_BYTES, "goRequestTimeout": GO_TIMEOUT,
                              "coreRequestTimeout": CORE_TIMEOUT, "coreMaxInFlight": snapshot["maxInFlight"]})

    def build(self):
        super().build()
        for name in (Path(__file__).name, "owner_query_contract.py", "owner_query_normalization_worker_e2e.py",
                     "trading_deletion_migrations.py"):
            self.evidence["harnessSources"][name] = hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()

    # -- processes ------------------------------------------------------------------------------------------

    def start_core(self, label, *, ledger, **selection):
        self.ledger_selected = ledger
        listing = "trading-review." + OPERATIONS[LIST].setting
        staging = {f"{listing}.staging-directory": str(self.staging), f"{listing}.page-bytes": PAGE_BYTES,
                   f"{listing}.staging-bytes": STAGING_BYTES}
        for name in staging:
            self.core_settings.pop(name, None)
        self.core_settings.update({f"trading-review.{operation.setting}.enabled": ledger for operation in OPERATIONS.values()},
                                  **(staging if ledger else {}))
        super().start_core(label, **selection)

    def expected_schedulers(self, compute):
        selected = int(self.ledger_selected)
        return {**super().expected_schedulers(compute), "LedgerRevisionProxyHeadersFilter": selected,
                **{operation.controller: selected for operation in OPERATIONS.values()}}

    # -- public requests ------------------------------------------------------------------------------------

    def path(self, name, **identifiers):
        return OPERATIONS[name].path.format(**{**self.identifiers, **identifiers})

    def call(self, name, status=200, code=None, *, query="", **request):
        """One relayed read. A success has the shape of the public contract."""
        identifiers = {key: request.pop(key) for key in ("revision", "book") if key in request}
        response = self.public("GET", self.path(name, **identifiers) + query, status, code, **request)
        require(response.headers.get("Cache-Control") == "no-store", "LEDGER_CACHE_POLICY_" + name)
        if status == 200:
            self.assert_contract(name, response.json())
        return response

    def assert_contract(self, name, body):
        problems = contract.problems(self.schemas[name], body)
        self.evidence.setdefault("contractProblems", {}).setdefault(name, []).extend(problems[:5])
        require(problems == [], "RESPONSE_DIFFERS_FROM_CONTRACT_" + name)

    def staging_is_clean(self):
        require({path.name for path in self.staging.iterdir()} == {LOCK_FILE}, "LEDGER_STAGING_NOT_CLEAN")

    # -- scenarios ------------------------------------------------------------------------------------------

    def unselected(self):
        hops = len(self.observations())
        for name in OPERATIONS:
            self.public("GET", self.path(name), 404)
        require(len(self.observations()) == hops, "UNSELECTED_RELAY_REACHED_GO")
        self.mark("core_without_the_two_settings_serves_neither_read")

    def empty_book(self):
        body = self.call(LIST).json()
        require(body == {"items": [], "page": 0, "size": 20, "total": 0}, "LIST_OF_A_BOOK_WITHOUT_REVISIONS")
        self.call(GET, 404, "RESOURCE_NOT_FOUND")
        self.mark("a_book_without_revisions_has_an_empty_first_page")

    def published(self):
        session, artifacts = self.new_session("live")
        self.validate(session, "fixture.validate.live")
        self.processed("live", "live", session, "fixture.validate.live")
        self.identifiers["revision"] = self.public("GET", f"/trading-import-sessions/{session}", 200).json()["createdLedgerRevisionId"]
        revision = self.call(GET).json()
        self.evidence["revision"] = revision
        self.compare(revision, session, artifacts)
        page = self.call(LIST).json()
        require(page == {"items": [revision], "page": 0, "size": 20, "total": 1}, "LIST_ITEM_DIFFERS_FROM_THE_SINGLE_READ")
        self.mark("the_published_revision_is_read_alone_and_in_the_list_of_its_book")

    def compare(self, revision, session, artifacts):
        """The Revision against the uploaded files, the import settings and the stored rows, not against Go's answer."""
        stored = self.rows("trading_ledger_revisions", f"id='{revision['id']}'")[0]
        files = self.import_files()
        versions = json.loads(self.core_settings["refinvest.trading-review.version-set-json"])
        records = self.rows("trading_records", f"trading_book_id={BOOKS['live']}")
        term = TERMS[0]
        expected = {
            "id": self.identifiers["revision"], "tradingBookId": BOOKS["live"], "revisionNumber": 1,
            "sourceImportSessionIds": [session],
            "sourceArtifacts": [{"artifactId": artifacts[role], "role": role, "sha256": hashlib.sha256(files[role]).hexdigest()}
                                for role in ("TRADE_HISTORY", "POSITION_HISTORY")],
            "sourceTimezone": SESSION_BODY["sourceTimezone"], "reviewTimezone": SESSION_BODY["reviewTimezone"],
            "declaredPositionMode": "ONE_WAY",
            "productDeclaration": {"venue": "BINANCE", "productFamily": "LINEAR_PERPETUAL", "positionMode": "ONE_WAY",
                                   "settlementAsset": "USDT"},
            "inputSetHash": stored["input_set_hash"], "contentHash": stored["ledger_content_hash"],
            "reconciliationManifestHash": stored["reconciliation_manifest_hash"],
            "canonicalRecordCount": len(records),
            "episodeCount": len(self.rows("trading_ledger_review_units", f"revision_id='{revision['id']}'")),
            "normalizerVersionSet": versions["normalizer"], "reconstructionVersionSet": versions["reconstruction"],
            "instrumentDescriptors": [{
                "instrumentId": term["instrumentId"], "venue": "BINANCE", "venueSymbol": term["venueSymbol"],
                "productFamily": "LINEAR_PERPETUAL", "settlementAsset": term["settlementAsset"],
                "contractMultiplier": term["contractMultiplier"], "instrumentTermsVersion": term["instrumentTermsVersion"]}],
            "capability": stored["capability_json"], "coverageCompleteness": "COMPLETE", "parentLedgerRevisionIds": [], "lineage": None,
        }
        wrong = sorted(name for name, value in expected.items() if revision.get(name) != value)
        counts = {role: len(content.splitlines()) - 1 for role, content in files.items()}
        if revision["qualitySummary"]["rowCountsByArtifactRole"] != counts:
            wrong.append("qualitySummary.rowCountsByArtifactRole")
        # The observed period holds every record: from the first instant to one second after the last.
        instants = [record["record_json"][name] for record in records for name in ("occurredAt", "openedAt", "closedAt")
                    if record["record_json"].get(name)]
        coverage = revision["coverage"]
        end = datetime.fromisoformat(max(instants)) + timedelta(seconds=1)
        if coverage["startInclusive"] != min(instants) or datetime.fromisoformat(coverage["endExclusive"]) != end:
            wrong.append("coverage")
        times = {datetime.fromisoformat(value) for value in (revision["createdAt"], revision["publishedAt"], stored["published_at"])}
        if len(times) != 1:
            wrong.append("publishedAt")
        self.evidence["revisionDifferences"] = wrong
        require(wrong == [], "REVISION_DIFFERS_FROM_ITS_SOURCES")
        text = json.dumps(revision)
        locators = [row["object_key"] for row in self.rows("trading_source_artifacts")]
        require(not any(locator in text for locator in locators) and MEMBER not in text, "REVISION_SHOWS_A_WITHHELD_VALUE")

    def pages(self):
        """Six more Revisions of the Book, read a page at a time."""
        source = self.identifiers["revision"]
        self.sql(COPY_KEYS + copies_sql(source, 11, 16, 0))
        whole = self.call(LIST).json()
        numbers = [item["revisionNumber"] for item in whole["items"]]
        require(numbers == [16, 15, 14, 13, 12, 11, 1] and whole["total"] == 7, "LIST_ORDER")
        for item in whole["items"]:
            require(self.call(GET, revision=item["id"]).json() == item, "LIST_ITEM_DIFFERS_FROM_THE_SINGLE_READ")
        for size in (1, 3, 7):
            items = []
            for page in range(-(-7 // size)):
                body = self.call(LIST, query=f"?page={page}&size={size}").json()
                require((body["page"], body["size"], body["total"]) == (page, size, 7), "LIST_PAGE_ECHO")
                items += body["items"]
            require(items == whole["items"], "LIST_DEPENDS_ON_THE_PAGE_SIZE")
        beyond = self.call(LIST, query="?page=2147483647&size=100").json()
        require(beyond == {"items": [], "page": 2147483647, "size": 100, "total": 7}, "LIST_BEYOND_THE_LAST_PAGE")
        self.staging_is_clean()
        self.mark("pages_of_any_size_give_the_revisions_newest_first_and_equal_to_the_single_reads")

    def invalid_requests(self):
        hops = len(self.observations())
        revision = self.identifiers["revision"]
        for identifier in (revision.upper(), revision.replace("-", ""), "1"):
            self.call(GET, 400, "REQUEST_INVALID", revision=identifier)
        for query in ("?page=0", "?x"):
            self.call(GET, 400, "REQUEST_INVALID", query=query)
        for query in ("?size=0", "?size=101", "?page=-1", "?page=01", "?page=0&page=0", "?page=2147483648", "?sort=asc"):
            self.call(LIST, 400, "REQUEST_INVALID", query=query)
        self.call(LIST, 400, "REQUEST_INVALID", book="0")
        for name in OPERATIONS:
            self.call(name, 400, "REQUEST_INVALID", data=b"{}")
        require(len(self.observations()) == hops, "INVALID_READ_REACHED_GO")
        self.mark("another_spelling_of_an_id_a_query_or_a_body_is_refused_before_go")

    def access(self):
        for name in OPERATIONS:
            response = self.session.get(self.core_origin + self.path(name), headers={"traceparent": TRACE_PARENT}, timeout=(3, 8))
            require(response.status_code == 401 and response.json()["code"] == "AUTHENTICATION_REQUIRED"
                    and response.headers.get("Cache-Control") == "no-store", "UNAUTHENTICATED_READ")
            self.call(name, 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER)
        self.call(GET, 404, "RESOURCE_NOT_FOUND", revision=ABSENT)
        self.call(LIST, 404, "RESOURCE_NOT_FOUND", book="999")
        self.mark("unauthenticated_reads_are_401_and_another_member_finds_nothing")

        for denied, other in ((GET, LIST), (LIST, GET)):
            column = OPERATIONS[denied].column
            self.sql(f"UPDATE auth_authority_callers SET {column}=FALSE,revision=revision+1 WHERE caller_id='core-api';")
            try:
                self.call(denied, 403, "MEMBER_ACCESS_DENIED")
                self.call(other)
            finally:
                self.sql(f"UPDATE auth_authority_callers SET {column}=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.mark("core_authority_is_decided_for_each_read_alone")

        for denied, other in ((GET, LIST), (LIST, GET)):
            config = copy.deepcopy(self.go_config)
            config["callers"][0][OPERATIONS[denied].permission] = False
            self.restart_go("go-denies-" + OPERATIONS[denied].setting, config)
            self.call(denied, 502, "UPSTREAM_SERVICE_ERROR")
            self.call(other)
        self.mark("go_caller_permission_is_decided_for_each_read_alone")

        self.stop(self.go_process)
        for name in OPERATIONS:
            self.call(name, 502, "UPSTREAM_SERVICE_ERROR")
        self.start_go("go-after-outage")
        for name in OPERATIONS:
            self.call(name)
        self.staging_is_clean()
        self.mark("an_absent_go_api_is_502_for_both_reads_and_both_recover")

    def small_limit(self):
        """A page over Go's configured limit is refused whole, while its Revisions can still be read."""
        config = copy.deepcopy(self.go_config)
        config["ledgerRevisionListResponseBytes"] = 4096
        self.restart_go("go-small-limit", config)
        self.call(LIST, 503, "TRADING_REVIEW_UNAVAILABLE")
        self.call(LIST, query="?size=1")
        self.call(GET)
        self.restart_go("go-after-small-limit")
        self.call(LIST)
        self.mark("a_page_over_the_limit_is_503_and_smaller_pages_and_single_reads_still_work")

    def large_page(self):
        """One hundred Revisions near the limit of a quality report, alone and as two requests at once."""
        self.sql(copies_sql(self.identifiers["revision"], 101, 200, LARGE_ISSUES))
        single = self.timed(self.path(GET, revision=copied(200)))
        page = self.path(LIST) + "?size=100"
        first = self.timed(page)
        body = json.loads(first["content"])
        self.assert_contract(LIST, {**body, "items": body["items"][:1]})
        require([item["revisionNumber"] for item in body["items"]] == list(range(200, 100, -1)) and body["total"] == 107,
                "LARGE_PAGE_ITEMS")
        require(body["items"][0] == json.loads(single["content"]), "LARGE_ITEM_DIFFERS_FROM_THE_SINGLE_READ")

        both, started = [None, None], threading.Barrier(2)

        def read(index):
            started.wait(10)
            both[index] = self.timed(page)

        readers = [threading.Thread(target=read, args=(index,), daemon=True) for index in range(2)]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(90)
        shown = lambda read: None if read is None else {name: value for name, value in read.items() if name != "content"}
        self.evidence["largeReads"] = {"validationIssuesPerRevision": LARGE_ISSUES, "single": shown(single),
                                       "page": shown(first), "twoPagesAtOnce": [shown(read) for read in both]}
        self.checkpoint()
        require(first["bytes"] > 90_000_000 and all(read and read["sha256"] == first["sha256"] for read in both),
                "LARGE_PAGES_DIFFER")
        self.staging_is_clean()
        self.mark("a_hundred_revisions_near_the_report_limit_are_relayed_whole_alone_and_twice_at_once")

    def timed(self, path):
        import requests

        headers = {"Cookie": "REFINVEST_ACCESS_TOKEN=" + self.browser_token(), "traceparent": TRACE_PARENT}
        with requests.Session() as session:
            session.trust_env, session.verify = False, self.session.verify
            began = time.monotonic()
            with session.get(self.core_origin + path, headers=headers, timeout=(3, 60), stream=True) as response:
                first_byte = time.monotonic() - began
                content = response.content
                elapsed = time.monotonic() - began
        require(response.status_code == 200, f"LARGE_READ_STATUS_{response.status_code}")
        require(response.headers.get("Content-Length") == str(len(content)), "LARGE_READ_LENGTH")
        return {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(), "content": content,
                "firstByteSeconds": round(first_byte, 2), "seconds": round(elapsed, 2)}

    def races(self):
        block = "UPDATE auth_member_access SET allowed={},revision=revision+1 WHERE member_id=" + MEMBER + ";"
        page = self.path(LIST) + "?page=5&size=20"
        try:
            self.reads_during("MEMBER_BLOCK", page, lambda: self.sql(block.format("FALSE")), "403 MEMBER_ACCESS_DENIED")
            self.call(GET, 403, "MEMBER_ACCESS_DENIED")
        finally:
            self.sql(block.format("TRUE"))
        self.mark("a_member_blocked_during_reads_gets_whole_pages_before_and_none_after")
        self.reads_during("BOOK_DELETION", page, lambda: self.public(
            "DELETE", "/trading-books/" + self.identifiers["book"], 202, key="fixture.book-delete"), "410 RESOURCE_DELETED")
        self.call(GET, 410, "RESOURCE_DELETED")
        for name in OPERATIONS:
            self.call(name, 404, "RESOURCE_NOT_FOUND", member=OTHER_MEMBER)
        self.staging_is_clean()
        self.mark("a_book_deleted_during_reads_gives_whole_pages_before_and_none_after")

    def quiet(self):
        """The reads wrote nothing, and no Go process wrote a credential to its log."""
        for log in self.directory.glob("go*.log"):
            text = log.read_text(encoding="utf-8", errors="replace")
            require(not any(secret in text for secret in self.secrets), "CREDENTIAL_IN_LOG_" + log.stem)
        self.evidence["goApiLogProblems"] = self.log_problems(self.go_process)
        self.evidence["coreLogProblems"] = self.core_problems()
        hops = self.observations()
        require(all(hop["parent"].startswith("00-" + TRACE_ID + "-") and hop["parent"] != TRACE_PARENT
                    and not hop["baggagePresent"] for hop in hops), "TRACE_PROPAGATION")
        self.evidence["authorityHops"] = len(hops)
        self.mark("the_trace_continues_and_go_logs_hold_no_credential")

    def durable(self):
        """Everything a read could have touched."""
        return self.sql("""
SELECT concat_ws(':', (SELECT md5(string_agg(r::text,'|' ORDER BY r.id)) FROM trading_ledger_revisions r),
  (SELECT count(*) FROM trading_idempotency), (SELECT count(*) FROM trading_deleted_resources),
  (SELECT md5(string_agg(b::text,'|' ORDER BY b.id)) FROM trading_books b));""")

    def scenarios(self):
        self.cache_policy = {}
        self.identifiers = {"revision": ABSENT, "book": BOOKS["live"]}
        self.start_core("core-ledger-unselected", relay=True, compute=self.core_switch, storage="separate", ledger=False)
        self.start_go("go")
        self.unselected()
        self.stop(self.core_process)
        self.start_core("core-ledger-selected", relay=True, compute=self.core_switch, storage="separate", ledger=True)
        self.empty_book()

        self.start_compute()
        self.start_go_worker()
        self.published()
        self.pages()
        before = self.durable()
        self.invalid_requests()
        self.access()
        self.small_limit()
        require(self.durable() == before, "LEDGER_READS_WROTE_ROWS")
        self.large_page()
        self.races()
        self.quiet()
