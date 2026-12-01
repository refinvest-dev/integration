"""Exercise the ADR-092 public GET with both service mains and the current authority."""
import hashlib

from owner_query_e2e import MEMBER, TRACE_ID, TRACE_PARENT, private_write, require
from owner_query_import_create_e2e import ImportCreateAcceptance

FOREIGN_MEMBER = "9007199254740994"


class ImportSessionGetAcceptance(ImportCreateAcceptance):
    import_relay_role = "import-session-get"

    def initialize(self):
        super().initialize()
        self.sql("UPDATE auth_authority_callers SET import_session_get_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")

    def configure(self):
        super().configure()
        self.settings["trading-review.import-session-get-proxy.enabled"] = True
        self.update_core_environment()
        self.go_config["importSessionGetEnabled"] = True
        self.go_config["callers"][0]["getImportSessionAllowed"] = True
        private_write(self.directory / "go-runtime.json", self.go_config)

    def get(self, path="", *, status=200, code=None, member=MEMBER, method="GET", body=None):
        headers = {"traceparent": TRACE_PARENT, "baggage": "private=fixture", "X-Owner-ID": FOREIGN_MEMBER,
                   "Authorization": "Bearer browser-forged", "X-RefInvest-User-Delegation": "browser-forged"}
        if member:
            headers["Cookie"] = "REFINVEST_ACCESS_TOKEN=" + self.browser_token(member=member)
        response = self.session.request(method, self.core_origin + "/trading-import-sessions/" + path,
                                        headers=headers, data=body, timeout=(3, 12), allow_redirects=False)
        require(response.status_code == status, "IMPORT_GET_PUBLIC_STATUS_" + str(response.status_code))
        require(response.headers.get("Cache-Control") == "no-store", "IMPORT_GET_PUBLIC_CACHE_POLICY")
        if code:
            error = response.json()
            require(set(error) == {"code", "message", "traceId", "retryable"} and error["code"] == code and
                    error["traceId"] == TRACE_ID and error["retryable"] == (status in (502, 503, 504)), "IMPORT_GET_ERROR_ENVELOPE")
        return response

    def scenarios(self):
        self.relay.targets.confirm("go-a")
        self.relay.targets.select("go-a")
        self.inspect_beans()
        probe = self.relay.import_probe

        self.get("1", status=401, code="AUTHENTICATION_REQUIRED", member=None)
        for path in ("01", "1?owner=1", "9223372036854775808"):
            self.get(path, status=400, code="REQUEST_INVALID")
        self.get("1", status=400, code="REQUEST_INVALID", body=b"{}")
        require(probe.started_requests() == 0, "INVALID_GET_REACHED_GO")
        self.mark("browser_auth_and_strict_GET_before_relay")

        created = self.post("fixture.import-session-get").json()
        identity = created["id"]
        require(identity.isascii() and identity.isdecimal() and 0 < int(identity) < (1 << 63), "INVALID_SESSION_ID")
        first = self.get(identity)
        require(first.json() == created, "GET_AND_POST_PROJECTIONS_DIFFER")
        records = probe.snapshot()
        require(len(records) == 2 and records[1]["method"] == "GET" and records[1]["keySha256"] is None and
                records[1]["requestSha256"] == hashlib.sha256(b"").hexdigest() and records[1]["upstreamStatus"] == 200 and
                records[1]["responseSha256"] == hashlib.sha256(first.content).hexdigest() and
                records[1]["traceparent"].startswith("00-" + TRACE_ID + "-") and records[1]["traceparent"] != TRACE_PARENT and
                not records[1]["baggagePresent"] and not records[1]["ownerHeaderPresent"], "GET_RELAY_WIRE_CHANGED_OR_LEAKED")
        self.mark("same_Go_projection_returned_as_original_bytes")

        self.sql(f"UPDATE trading_import_sessions SET status='VALIDATING',validation_started_at=created_at WHERE id={identity};")
        require(self.get(identity).json()["status"] == "VALIDATING", "GET_DID_NOT_RETURN_CURRENT_STATE")
        self.get(identity, status=404, code="RESOURCE_NOT_FOUND", member=FOREIGN_MEMBER)
        self.get("1", status=404, code="RESOURCE_NOT_FOUND")
        self.mark("current_status_and_foreign_missing_visibility")

        self.sql("UPDATE auth_authority_callers SET import_session_get_allowed=FALSE,revision=revision+1 WHERE caller_id='core-api';")
        self.get(identity, status=403, code="MEMBER_ACCESS_DENIED")
        self.sql("UPDATE auth_authority_callers SET import_session_get_allowed=TRUE,revision=revision+1 WHERE caller_id='core-api';")
        self.sql(f"UPDATE auth_member_access SET allowed=FALSE,revision=revision+1 WHERE member_id={MEMBER};")
        self.get(identity, status=403, code="MEMBER_ACCESS_DENIED")
        self.sql(f"UPDATE auth_member_access SET allowed=TRUE,revision=revision+1 WHERE member_id={MEMBER};")
        self.mark("distinct_current_caller_grant_and_Member_denial")

        self.relay.targets.exclude("go-a")
        self.get(identity, status=502, code="UPSTREAM_SERVICE_ERROR")
        self.relay.targets.confirm("go-a")
        self.relay.targets.select("go-a")
        self.sql(f"UPDATE trading_import_sessions SET deletion_pending=TRUE WHERE id={identity};")
        self.get(identity, status=410, code="RESOURCE_DELETED")
        self.get(identity, status=404, code="RESOURCE_NOT_FOUND", member=FOREIGN_MEMBER)
        require(self.sql("SELECT (SELECT count(*) FROM trading_import_sessions)||':'||(SELECT count(*) FROM trading_idempotency);") == "1:1",
                "GET_WROTE_COMMAND_STATE")
        self.mark("deleted_scope_and_no_Core_fallback_or_command_write")
