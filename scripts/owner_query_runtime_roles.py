"""Run the Go processes of a disposable schema as two restricted PostgreSQL roles.

Without this the acceptance lets Go log in with the role that built the schema, which owns every table. The privileges
come from the candidate SQL of the Go repository, so a run shows whether that SQL is enough for the paths it takes.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from urllib.parse import quote, urlsplit, urlunsplit

DATABASE_KEY = "TRADING_REVIEW_DATABASE_URL"
SOURCES = ("api.sql", "worker.sql", "api-member-locks.sql", "check.sql")
GRANT = re.compile(r"^GRANT (?P<what>[^;]+?) ON (?P<function>FUNCTION )?(?P<name>[a-z_]+)(?P<arguments>\([^)]*\))? "
                   r"TO :\"(?P<role>api|worker)_role\";$")


class RoleFailure(RuntimeError):
    pass


def read_grants(text):
    """The statements of a grant file as (statement, relation or function signature, is function)."""
    grants = []
    for line in text.splitlines():
        if not line.startswith("GRANT ") or " ON SCHEMA " in line:
            continue
        match = GRANT.match(line)
        if match is None:
            raise RoleFailure("UNREADABLE_GRANT")
        grants.append((line, match["name"] + (match["arguments"] or ""), bool(match["function"])))
    return grants


def as_role(url, name, password):
    """The same connection URL, relay address included, with another login."""
    parts = urlsplit(url)
    address = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{quote(name, safe='')}:{quote(password, safe='')}@{address}"))


class RuntimeRoles:
    def __init__(self, run):
        if re.fullmatch(r"tnorm_[0-9a-f]{12}", run.schema) is None:
            raise RoleFailure("UNSAFE_ROLE_SCHEMA")
        self.run = run
        self.names = {kind: f"{run.schema}_{kind}" for kind in ("api", "worker")}
        self.passwords = {kind: secrets.token_urlsafe(32) for kind in self.names}
        run.secrets.update(self.passwords.values())
        directory = run.args.go_path / "engineering/sql/runtime-roles"
        self.sources = {name: (directory / name).read_text(encoding="utf-8-sig") for name in SOURCES}
        self.grants = [grant for name in SOURCES[:3] for grant in read_grants(self.sources[name])]
        self.created = False
        self.installed = None
        run.evidence["runtimeRoles"] = {
            "sources": {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in SOURCES},
            "startedAs": {}}

    def environment(self, command, env):
        """The environment of a process to start: a Go process gets its role, any other is left alone."""
        binaries = {str(path) for path in (self.run.args.go_binary, self.run.args.go_worker_binary) if path}
        if DATABASE_KEY not in env or str(command[0]) not in binaries:
            return env
        kind = "worker" if "TRADING_REVIEW_WORKER_MODE" in env else "api"
        self.install()
        url = as_role(env[DATABASE_KEY], self.names[kind], self.passwords[kind])
        self.run.secrets.add(url)
        started = self.run.evidence["runtimeRoles"]["startedAs"]
        started[kind] = started.get(kind, 0) + 1
        return {**env, DATABASE_KEY: url}

    def variables(self, role=""):
        schema = self.run.schema
        values = {"api_role": self.names["api"], "worker_role": self.names["worker"], "role": role,
                  "trading_schema": schema, "auth_schema": schema}
        return "".join(f"\\set {name} {value}\n" for name, value in values.items() if value)

    def create(self):
        if self.created:
            return
        self.created = True
        for kind, name in self.names.items():
            self.run.sql(f"CREATE ROLE {name} LOGIN PASSWORD '{self.passwords[kind]}' NOSUPERUSER NOCREATEDB NOCREATEROLE "
                         "NOREPLICATION NOBYPASSRLS;", scoped=False)

    def install(self):
        """Grant what this schema has. A mode installs only the tables it uses, so the rest is skipped and recorded."""
        self.create()
        names = json.dumps([[name, function] for _, name, function in self.grants])
        present = set(json.loads(self.run.sql(f"""
SELECT coalesce(json_agg(g->>0), '[]') FROM json_array_elements('{names}'::json) g
WHERE CASE WHEN (g->>1)::boolean THEN to_regprocedure(g->>0) IS NOT NULL ELSE to_regclass(g->>0) IS NOT NULL END;""")))
        if present == self.installed:
            return
        schema = f'GRANT USAGE ON SCHEMA {self.run.schema} TO {self.names["api"]}, {self.names["worker"]};\n'
        statements = "\n".join(statement for statement, name, _ in self.grants if name in present)
        self.run.sql(self.variables() + "BEGIN;\n" + schema + statements + "\nCOMMIT;")
        self.installed = present
        self.run.evidence["runtimeRoles"]["notInThisSchema"] = sorted({name for _, name, _ in self.grants} - present)
        self.check()

    def install_files(self, owner):
        """The files as they are, each in one transaction of the owner of the tables; every relation has to be there."""
        self.create()
        for name in SOURCES[:3]:
            self.run.sql(f"{self.variables()}BEGIN;\nSET LOCAL ROLE {owner};\n{self.sources[name]}\nCOMMIT;")
        self.installed = {name for _, name, _ in self.grants}
        self.run.evidence["runtimeRoles"]["notInThisSchema"] = []
        self.check()

    def check(self):
        findings = {kind: self.run.sql(self.variables(name) + self.sources["check.sql"]).splitlines()
                    for kind, name in self.names.items()}
        self.run.evidence["runtimeRoles"]["findings"] = findings
        if any(findings.values()):
            raise RoleFailure("RUNTIME_ROLE_TOO_STRONG")

    def drop(self):
        """After the schema is gone the roles hold nothing in it."""
        if self.created:
            for name in self.names.values():
                self.run.sql(f"DROP OWNED BY {name}; DROP ROLE {name};", scoped=False)
            self.run.evidence["runtimeRoles"]["removed"] = True
