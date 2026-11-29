"""Book list scope interoperability, real page and Fetch numeric acceptance."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from owner_query_account_list_fault import LIST_LIMIT, ListFaults
from owner_query_book_list_e2e import FIELDS, INTERNAL_PATH, PATH
from owner_query_e2e import ACCOUNT, BOOK, MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_fleet_relay import FleetRelay
from owner_query_main_e2e import MainServiceAcceptance
from owner_query_transport_e2e import TransportServiceAcceptance

METADATA = "trading-review:owner:read"
ACCOUNTS = "trading-review:owner:accounts:list"
BOOKS = "trading-review:owner:books:list"
ROUTES = {
    METADATA: (f"/trading-books/{BOOK}", f"/internal/trading-review/v1/books/{BOOK}"),
    ACCOUNTS: ("/trading-accounts", "/internal/trading-review/v1/accounts?page=0&size=20"),
    BOOKS: (PATH + "?size=100", INTERNAL_PATH),
}
MAX_TOTAL = 9223372036854775807

# Input is the actual public Core response, with a synthetic total added at the upstream fixture.
FETCH_PROBE = r"""
let raw = "";
for await (const chunk of process.stdin) raw += chunk;
const result = await new Response(raw).json();
const token = raw.match(/"total"\s*:\s*([0-9]+)/)?.[1];
const exact = token === "9223372036854775807" ? BigInt(token) : null;
console.log(JSON.stringify({
  integerTokenExact: exact !== null,
  nativeFetchRounded: exact !== null && !Number.isSafeInteger(result.total) && BigInt(result.total) !== exact,
  itemIdPreserved: result.items[0].id === "9223372036854775807",
  parentIdPreserved: result.items[0].tradingAccountId === "9223372036854775806"
}));
"""


def token_scope(compact):
    segments = compact.split(".")
    require(len(segments) == 3, "BOOK_DELEGATION_SHAPE")
    token = segments[1]
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))["scope"]


def verify_page(page, page_number, expected, total):
    require(set(page) == {"items", "page", "size", "total"} and type(page["total"]) is int and
            page["page"] == page_number and page["size"] == 100 and page["total"] == total,
            "BOOK_WIRE_PAGE_ENVELOPE")
    require([item["id"] for item in page["items"]] == expected and
            all(set(item) == FIELDS and item["tradingAccountId"] == ACCOUNT for item in page["items"]),
            "BOOK_WIRE_ITEMS_ORDER_OR_PARENT")


class BookListWireAcceptance(TransportServiceAcceptance):
    contract_sync_timeout_seconds = 1500

    def initialize(self):
        super().initialize()
        self.sql(f"""
UPDATE trading_books SET created_at='2026-01-01T00:00:00Z' WHERE id={BOOK};
INSERT INTO trading_accounts(id,owner_member_id,venue,display_name,status,created_at,updated_at)
VALUES (804,{MEMBER},'BINANCE','empty parent','ARCHIVED',now(),now());
INSERT INTO trading_books(id,account_id,owner_member_id,venue,display_name,product_family,position_mode,
settlement_asset,review_timezone,status,created_at,updated_at)
SELECT n,{ACCOUNT},{MEMBER},'BINANCE','fixture','LINEAR_PERPETUAL','ONE_WAY','USDT','Asia/Seoul',
CASE WHEN n=6199 THEN 'ARCHIVED' ELSE 'ACTIVE' END,'2026-01-01T00:00:00Z',now()
FROM generate_series(6100,6199) n;""")

    def configure(self):
        MainServiceAcceptance.configure(self)
        self.body_faults = ListFaults()
        self.metadata_relay = FleetRelay("metadata", self.directory / "root-ca.pem", self.directory / "observer-cert.pem",
                                         self.directory / "observer-key.pem", body_fault=self.body_faults,
                                         account_list=True, book_list=True)
        self.metadata_relay.targets.register("go-a", self.go_origin)
        self.metadata_relay.targets.select("go-a", diagnostic=True)
        path = self.directory / "core-runtime.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        snapshot.update(goOrigin=self.metadata_relay.origin, requestTimeout="PT8S", connectTimeout="PT2S",
                        queryTimeoutSeconds=2)
        private_write(path, snapshot)
        self.go_config.update(accountListEnabled=True, bookListEnabled=True, requestTimeout="6s", authorityTimeout="3s")
        self.go_config["callers"][0].update(listAccountsAllowed=True, listBooksAllowed=True)
        private_write(self.directory / "go-runtime.json", self.go_config)
        self.settings.update({"trading-review.account-list-proxy.enabled": True,
                              "trading-review.book-list-proxy.enabled": True})
        self.update_core_environment()
        self.evidence.update(coreMode="ordinary-main-book-list-wire", operationalActivation=False,
                             contractSyncTimeoutSeconds=self.contract_sync_timeout_seconds,
                             browserUIExecuted=False, longTotalIsSynthetic=True)

    def record_sources(self):
        super().record_sources()
        for name in (Path(__file__).name, "owner_query_account_list_fault.py", "owner_query_book_list_e2e.py"):
            path = Path(__file__).with_name(name)
            self.evidence["transportHarnessSources"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.evidence["contractConsumerRevisions"] = {}
        for repo in ("compute", "web"):
            rev = subprocess.run(["git", "-C", str(getattr(self.args, repo + "_path")), "rev-parse", "HEAD"],
                                 capture_output=True, text=True, timeout=15, check=True)
            self.evidence["contractConsumerRevisions"][repo] = rev.stdout.strip()

    def set_book_authority(self, allowed, revision):
        changed = self.sql(f"""WITH changed AS (
UPDATE auth_authority_callers SET book_list_allowed={str(allowed).upper()},revision=revision+1
WHERE caller_id='core-api' AND revision={revision} RETURNING revision)
SELECT revision FROM changed;""")
        require(changed == str(revision + 1), "BOOK_WIRE_AUTHORITY_CAS")

    def max_page(self):
        reply = self.request(PATH + "?size=100")
        page = reply.json()
        verify_page(page, 0, [BOOK] + [str(n) for n in range(6199, 6100, -1)], 101)
        require(page["items"][1]["status"] == "ARCHIVED" and 16384 < len(reply.content) <= LIST_LIMIT,
                "BOOK_WIRE_LARGE_PAGE_RANGE")
        verify_page(self.request(PATH + "?page=1&size=100").json(), 1, ["6100"], 101)
        verify_page(self.request(PATH + "?page=2147483647&size=100").json(), 2147483647, [], 101)
        self.evidence["actualBookPage"] = {"items": len(page["items"]), "total": page["total"],
                                           "coreResponseBytes": len(reply.content)}
        self.mark("postgres_101_books_return_maximum_page_stable_ties_and_exact_offset")

    def cross_scope(self):
        tokens = {}
        for scope, (public_path, _) in ROUTES.items():
            before = len(self.observations())
            self.request(public_path)
            token = self.metadata_relay.token.peek()
            require(token is not None and token_scope(token) == scope, "BOOK_WIRE_KOTLIN_SCOPE")
            require(len(self.observations()) == before + 1, "BOOK_WIRE_REAL_AUTHORITY_MISSING")
            tokens[scope] = token

        rejected = []
        for scope, token in tokens.items():
            for expected, (_, path) in ROUTES.items():
                if scope == expected:
                    continue
                before = len(self.observations())
                response = self.session.get(self.go_origin + path, headers={"Authorization": "Bearer " + self.service_credential,
                    "X-RefInvest-User-Delegation": token, "traceparent": TRACE_PARENT}, timeout=(3, 7))
                require(response.status_code == 401 and response.headers.get("Cache-Control") == "no-store" and
                        response.json() == {"code": "USER_DELEGATION_INVALID", "message": "Internal authentication failed",
                                            "traceId": TRACE_ID, "retryable": False}, "BOOK_WIRE_CROSS_SCOPE_NOT_REJECTED")
                require(len(self.observations()) == before, "BOOK_WIRE_CROSS_SCOPE_REACHED_AUTHORITY")
                rejected.append({"issuedScope": scope, "routeScope": expected, "status": response.status_code})
        require(len(rejected) == 6, "BOOK_WIRE_CROSS_SCOPE_MATRIX_INCOMPLETE")
        self.evidence["crossScope"] = rejected
        self.mark("three_real_kotlin_profiles_and_all_six_cross_scope_rejections_before_authority")

    def fetch_precision(self):
        node = shutil.which("node")
        require(node is not None, "BOOK_WIRE_NODE_REQUIRED")
        fault = self.body_faults.mutate("longmax")
        try:
            captured = self.request(PATH + "?size=1")
            require(fault.finished.wait(timeout=2) and type(captured.json()["total"]) is int and
                    captured.json()["total"] == MAX_TOTAL, "BOOK_WIRE_CORE_ROUNDED_TOTAL")
            result = subprocess.run([node, "--input-type=module", "-e", FETCH_PROBE],
                                    input=captured.content, capture_output=True, timeout=15)
            require(result.returncode == 0, "BOOK_WIRE_FETCH_PROBE_FAILED")
            types = json.loads(result.stdout)
            require(set(types) == {"integerTokenExact", "nativeFetchRounded", "itemIdPreserved", "parentIdPreserved"} and
                    all(value is True for value in types.values()), "BOOK_WIRE_FETCH_PRECISION_RESULT")
            self.evidence["nodeFetchProbe"] = types
        finally:
            fault.release.set()
        self.mark("core_preserves_synthetic_int64_total_fetch_number_rounds_and_string_ids_remain_exact")

    def public_boundaries(self):
        before = len(self.observations())
        self.request(PATH + "?page=0&page=0", 400, "INVALID_REQUEST")
        self.request("/trading-accounts/01/books", 400, "INVALID_REQUEST")
        require(len(self.observations()) == before, "BOOK_WIRE_INVALID_INPUT_REACHED_AUTHORITY")
        for parent in (202, 9999):
            self.request(f"/trading-accounts/{parent}/books", 404, "RESOURCE_NOT_FOUND")
        empty = self.request("/trading-accounts/804/books").json()
        require(empty == {"items": [], "page": 0, "size": 20, "total": 0}, "BOOK_WIRE_OWNED_EMPTY_PARENT")
        self.mark("malformed_input_never_reaches_authority_foreign_and_absent_parent_are_404_owned_empty_is_200")

    def consumer_inventory(self):
        repo = self.args.web_path
        src = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "HEAD", "--", "src"],
                             capture_output=True, text=True, timeout=15, check=True)
        require(not src.stdout.strip(), "BOOK_WIRE_WEB_TRACKED_SOURCE_DIRTY")
        matches = subprocess.run(["git", "-C", str(repo), "grep", "-I", "-l", "-i", "-E",
                                  "listTradingBooks|trading-accounts|trading-books", "HEAD", "--", "src"],
                                 capture_output=True, text=True, timeout=15)
        require(matches.returncode in (0, 1), "BOOK_WIRE_WEB_INVENTORY_FAILED")
        self.evidence["webSourceInventory"] = {"scope": "tracked Web src at HEAD (operation id or route literals)",
                                               "matchingFiles": matches.stdout.splitlines()}
        self.mark("web_source_inventory_recorded")

    def scenarios(self):
        self.inspect_beans()
        self.request(PATH, 403, "MEMBER_ACCESS_DENIED")
        self.set_book_authority(True, 1)
        self.max_page()
        self.metadata_relay.targets.confirm("go-a")
        self.metadata_relay.targets.select("go-a")
        self.cross_scope()
        self.public_boundaries()
        self.fetch_precision()
        self.set_book_authority(False, 2)
        self.request(PATH, 403, "MEMBER_ACCESS_DENIED")
        self.request(ROUTES[METADATA][0])
        self.request(ROUTES[ACCOUNTS][0])
        self.mark("book_current_authority_default_deny_grant_and_revoke_keeps_other_reads")
        self.consumer_inventory()
