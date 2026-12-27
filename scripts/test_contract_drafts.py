"""Exercise draft gates through the real PowerShell entrypoint, without services or DB."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


INTEGRATION = Path(__file__).resolve().parents[1]
WORKSPACE = INTEGRATION.parent
CONTEXT = WORKSPACE / "context"
CORE = WORKSPACE / "api/refinvest"
OWNER = "openapi/drafts/trading-review-owner-query.yaml"
AUTHORITY = "openapi/drafts/trading-review-member-authority.yaml"
FIXTURE = "trading-review-member-authority-draft/authority-cases.json"
ACCOUNT_BOOK = "openapi/drafts/trading-review-account-book.yaml"
ACCOUNT_BOOK_CHECK = "scripts/verify-trading-review-account-book-draft.py"
IMPORT = "openapi/drafts/trading-review-import.yaml"
IMPORT_CHECK = "scripts/verify-trading-review-import-draft.py"
REPROCESSING = (
    "openapi/drafts/trading-review-reprocessing.yaml",
    "openapi/drafts/trading-review-reprocessing-public.yaml",
)
REPROCESSING_CHECK = "scripts/verify-trading-review-reprocessing-draft.py"
LEDGER = "openapi/drafts/trading-review-ledger.yaml"
LEDGER_CHECK = "scripts/verify-trading-review-ledger-read.py"
ANALYSIS_RUN = "openapi/drafts/trading-review-analysis-run.yaml"
ANALYSIS_RUN_CHECK = "scripts/verify-trading-review-analysis-run.py"
ADMISSION_VECTOR = "fixtures/trading-analysis-admission/analysis-admission-keys-v1.json"


class DraftSnapshotGateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="contract draft gates ")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.context = root / "context"
        self.core = root / "core"
        self.web = root / "web"
        self.shell = shutil.which("powershell.exe") or shutil.which("pwsh")
        self.assertIsNotNone(self.shell, "PowerShell is required for the contract gate")
        files = [
            "AI_AGENT.md", "openapi/core-api.yaml", "openapi/compute-api.yaml",
            OWNER, AUTHORITY, "fixtures/" + FIXTURE,
            "scripts/verify-trading-review-owner-query-draft.py",
            "scripts/verify-trading-review-member-authority-draft.py",
        ] + [path.relative_to(CONTEXT).as_posix() for path in (CONTEXT / "docs").rglob("*.md")]
        # Copy optional contract helpers from the same pinned Context checkout.
        # Both pre-list Context and later ADR-087/088 snapshots remain supported.
        for helper in ("scripts/account_list_contract.py", "scripts/book_list_contract.py"):
            if (CONTEXT / helper).exists():
                files.append(helper)
        if (CONTEXT / ACCOUNT_BOOK).exists():
            files += [ACCOUNT_BOOK, ACCOUNT_BOOK_CHECK]
        if (CONTEXT / IMPORT).exists():
            files += [IMPORT, IMPORT_CHECK]
        if (CONTEXT / LEDGER).exists():
            files += [LEDGER, LEDGER_CHECK]
        for name in files:
            destination = self.context / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(CONTEXT / name, destination)
        # Keep Web snapshots paired with this temporary Context, including
        # candidate public schemas not propagated to the real Web checkout yet.
        for source, target in (("openapi/core-api.yaml", "docs/api/open-api.yaml"),
                               ("openapi/compute-api.yaml", "docs/api/compute-api.yaml")):
            destination = self.web / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.context / source, destination)
        replicas = [("AI_AGENT.md", "docs/AI_AGENT.md")]
        replicas += [(name, name) for name in files if name.startswith(("docs/", "openapi/"))]
        replicas += [("fixtures/" + FIXTURE, "tradingreview/application/src/test/resources/" + FIXTURE)]
        for source, target in replicas:
            destination = self.core / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.context / source, destination)
        verifier = self.core / "scripts/verify-context-doc-sync.ps1"
        verifier.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CORE / "scripts/verify-context-doc-sync.ps1", verifier)

    def run_gate(self):
        environment = dict(os.environ)
        # Exercise the entrypoint's own -B protection, including imported helpers.
        for key in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH"):
            environment.pop(key, None)
        return subprocess.run([
            self.shell, "-NoProfile", "-File", str(INTEGRATION / "scripts/verify-contract-sync.ps1"),
            "-ContextPath", str(self.context), "-CoreApiPath", str(self.core),
            "-ComputeApiPath", str(WORKSPACE / "compute-api/refinvest"),
            "-WebPath", str(self.web), "-IncludeWeb",
        ], cwd=INTEGRATION, env=environment, text=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=60)

    def rejected_by(self, message):
        # These gates run before provenance/ordinary fixtures. An unrelated later
        # failure must not satisfy the expected rejection.
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(message, output)
        self.assertNotIn("Context revision provenance verification failed", output)

    def test_missing_draft_snapshot_is_rejected(self):
        (self.core / OWNER).unlink()
        self.rejected_by("Contract replica does not exist")

    def test_changed_draft_snapshot_is_rejected(self):
        with (self.core / AUTHORITY).open("a", encoding="utf-8") as handle:
            handle.write("\n# drift\n")
        self.rejected_by("Contract is out of sync")

    def test_synthetic_fixture_drift_is_rejected(self):
        replica = self.core / "tradingreview/application/src/test/resources" / FIXTURE
        replica.write_bytes(replica.read_bytes() + b"\n")
        self.rejected_by("Contract is out of sync")

    def test_synthetic_fixture_accepts_checkout_newlines_only(self):
        source = self.context / "fixtures" / FIXTURE
        replica = self.core / "tradingreview/application/src/test/resources" / FIXTURE
        lf = source.read_bytes().replace(b"\r\n", b"\n")
        source.write_bytes(lf.replace(b"\n", b"\r\n"))
        replica.write_bytes(lf)
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("Trading Review draft schemas/fixtures verified", output)
        # The partial temporary checkout intentionally has no revision marker.
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("Context revision provenance verification failed", output)
        self.assertNotIn("out of sync", output)

    def test_matching_snapshots_cannot_enable_owner_query_runtime(self):
        for root in (self.context, self.core):
            path = root / OWNER
            original = path.read_text(encoding="utf-8")
            self.assertIn("x-runtime-enabled: false", original)
            path.write_text(original.replace("x-runtime-enabled: false", "x-runtime-enabled: true", 1), encoding="utf-8")
        self.rejected_by("runtime enablement is outside this draft")

    def test_matching_snapshots_cannot_enable_authority_runtime(self):
        for root in (self.context, self.core):
            path = root / AUTHORITY
            original = path.read_text(encoding="utf-8")
            self.assertIn("x-runtime-enabled: false", original)
            path.write_text(original.replace("x-runtime-enabled: false", "x-runtime-enabled: true", 1), encoding="utf-8")
        # ADR-087's owner verifier checks the shared authority flag before the
        # authority entrypoint. Both stages must reject actual activation.
        message = ("authority policy/runtime" if (self.context / "scripts/account_list_contract.py").exists()
                   else "authority design must remain draft and runtime disabled")
        self.rejected_by(message)


    @unittest.skipUnless((CONTEXT / ACCOUNT_BOOK).exists(), "candidate absent in pinned Context")
    def test_account_book_missing_snapshot_is_rejected(self):
        (self.core / ACCOUNT_BOOK).unlink()
        self.rejected_by("Contract replica does not exist")

    @unittest.skipUnless((CONTEXT / ACCOUNT_BOOK).exists(), "candidate absent in pinned Context")
    def test_account_book_missing_checker_is_rejected(self):
        (self.context / ACCOUNT_BOOK_CHECK).unlink()
        self.rejected_by("Missing Context Account/Book draft verifier")

    @unittest.skipUnless((CONTEXT / ACCOUNT_BOOK).exists(), "candidate absent in pinned Context")
    def test_matching_account_book_runtime_activation_is_rejected(self):
        for root in (self.context, self.core):
            path = root / ACCOUNT_BOOK
            original = path.read_text(encoding="utf-8")
            self.assertIn("x-runtime-enabled: false", original)
            path.write_text(original.replace("x-runtime-enabled: false", "x-runtime-enabled: true", 1), encoding="utf-8")
        self.rejected_by("runtime enablement forbidden")

    def import_gate_fixture(self, *, source=True, replica=True, checker=True):
        # Exercise the real PowerShell wiring without reimplementing Context's
        # product/schema verifier. All fixture files are isolated temporary paths.
        for root, name in ((self.context, IMPORT), (self.core, IMPORT),
                           (self.context, IMPORT_CHECK)):
            (root / name).unlink(missing_ok=True)
        for root, enabled in ((self.context, source), (self.core, replica)):
            if enabled:
                path = root / IMPORT
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("openapi: 3.0.3\n", encoding="utf-8")
        if checker:
            path = self.context / IMPORT_CHECK
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('print("IMPORT_CHECKER_EXECUTED")\nraise SystemExit(23)\n', encoding="utf-8")

    def test_import_missing_snapshot_is_rejected(self):
        self.import_gate_fixture(replica=False)
        self.rejected_by("Contract replica does not exist")

    def test_import_checker_without_source_is_rejected(self):
        self.import_gate_fixture(source=False)
        self.rejected_by("Contract source does not exist")

    def test_import_source_without_checker_is_rejected(self):
        self.import_gate_fixture(checker=False)
        self.rejected_by("Missing Context Import draft verifier")

    def test_import_checker_failure_is_propagated(self):
        self.import_gate_fixture()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("IMPORT_CHECKER_EXECUTED", output)
        self.assertIn("Import draft verification failed", output)
        self.assertNotIn("Context revision provenance verification failed", output)


    def analysis_gate_fixture(self, *, source_count=2, replica_count=2, checker=True, exit_code=23):
        names = ("openapi/drafts/trading-review-analysis-read.yaml", "openapi/drafts/trading-review-analysis.yaml")
        verifier = "scripts/verify-trading-review-analysis-draft.py"
        for root in (self.context, self.core):
            for name in (*names, verifier):
                (root / name).unlink(missing_ok=True)
        for root, count in ((self.context, source_count), (self.core, replica_count)):
            for name in names[:count]:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("openapi: 3.0.3\n", encoding="utf-8")
        if checker:
            path = self.context / verifier
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'print("ANALYSIS_CHECKER_EXECUTED")\nraise SystemExit({exit_code})\n', encoding="utf-8")

    def test_analysis_old_context_remains_optional(self):
        self.analysis_gate_fixture(source_count=0, replica_count=0, checker=False)
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("Trading Review draft OpenAPI snapshots are synchronized", output)
        self.assertNotIn("ANALYSIS_CHECKER_EXECUTED", output)

    def test_analysis_checker_without_pair_is_rejected(self):
        self.analysis_gate_fixture(source_count=0)
        self.rejected_by("Analysis draft contract pair incomplete")

    def test_analysis_partial_pair_is_rejected(self):
        self.analysis_gate_fixture(source_count=1)
        self.rejected_by("Analysis draft contract pair incomplete")

    def test_analysis_source_without_checker_is_rejected(self):
        self.analysis_gate_fixture(checker=False)
        self.rejected_by("Missing Context Analysis draft verifier")

    def test_analysis_missing_snapshot_is_rejected(self):
        self.analysis_gate_fixture(replica_count=1)
        self.rejected_by("Contract replica does not exist")

    def test_analysis_snapshot_mismatch_is_rejected(self):
        self.analysis_gate_fixture()
        (self.core / "openapi/drafts/trading-review-analysis.yaml").write_text("different\n", encoding="utf-8")
        self.rejected_by("Contract is out of sync")

    def test_analysis_checker_failure_is_propagated(self):
        self.analysis_gate_fixture()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("ANALYSIS_CHECKER_EXECUTED", output)
        self.assertIn("Analysis draft verification failed", output)
        self.assertNotIn("Context revision provenance verification failed", output)

    def test_analysis_complete_pair_reaches_following_gates(self):
        self.analysis_gate_fixture(exit_code=0)
        path = self.core / "openapi/drafts/trading-review-analysis.yaml"
        path.write_bytes(b"openapi: 3.0.3\r\n")
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("ANALYSIS_CHECKER_EXECUTED", output)
        self.assertIn("Analysis candidates checked; no runtime routes, views or scopes enabled.", output)
        self.assertNotIn("Analysis draft verification failed", output)

    def reprocessing_gate_fixture(self, *, checker=True, exit_code=23):
        # Synthetic plumbing inputs; no product schema or runtime acceptance.
        for root in (self.context, self.core):
            for name in REPROCESSING:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("openapi: 3.0.3\n", encoding="utf-8")
        if checker:
            helper = self.context / "scripts/reprocessing_probe_helper.py"
            helper.write_text('VALUE = "REPROCESSING_CHECKER_EXECUTED"\n', encoding="utf-8")
            (self.context / REPROCESSING_CHECK).write_text(
                "import reprocessing_probe_helper\nprint(reprocessing_probe_helper.VALUE)\n"
                f"raise SystemExit({exit_code})\n", encoding="utf-8")

    def checkout_bytes(self):
        return {str(path): path.read_bytes() for root in (self.context, self.core)
                for path in root.rglob("*") if path.is_file()}

    def test_reprocessing_old_context_remains_optional(self):
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("Trading Review draft OpenAPI snapshots are synchronized", output)
        self.assertIn("Context revision provenance verification failed", output)
        self.assertNotIn("Reprocessing candidates checked", output)

    def test_reprocessing_checker_without_pair_is_rejected(self):
        self.reprocessing_gate_fixture()
        for name in REPROCESSING:
            (self.context / name).unlink()
        self.rejected_by("Reprocessing draft contract pair incomplete")

    def test_reprocessing_either_partial_source_is_rejected(self):
        for missing in REPROCESSING:
            with self.subTest(missing=missing):
                self.reprocessing_gate_fixture()
                (self.context / missing).unlink()
                self.rejected_by("Reprocessing draft contract pair incomplete")

    def test_reprocessing_source_without_checker_is_rejected(self):
        self.reprocessing_gate_fixture(checker=False)
        self.rejected_by("Missing Context Reprocessing draft verifier")

    def test_reprocessing_either_missing_snapshot_is_rejected(self):
        for missing in REPROCESSING:
            with self.subTest(missing=missing):
                self.reprocessing_gate_fixture()
                (self.core / missing).unlink()
                self.rejected_by("Contract replica does not exist")

    def test_reprocessing_either_snapshot_drift_is_rejected(self):
        for changed in REPROCESSING:
            with self.subTest(changed=changed):
                self.reprocessing_gate_fixture()
                (self.core / changed).write_text("different\n", encoding="utf-8")
                self.rejected_by("Contract is out of sync")

    def test_reprocessing_checker_failure_propagates_without_writes(self):
        self.reprocessing_gate_fixture()
        before = self.checkout_bytes()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("REPROCESSING_CHECKER_EXECUTED", output)
        self.assertIn("Reprocessing draft verification failed", output)
        self.assertNotIn("Context revision provenance verification failed", output)
        self.assertEqual(self.checkout_bytes(), before, "Checker imports must not create bytecode")

    def test_reprocessing_complete_pair_reaches_following_gates_without_writes(self):
        self.reprocessing_gate_fixture(exit_code=0)
        # Text snapshots accept checkout newline differences in both specs.
        for name in REPROCESSING:
            (self.core / name).write_bytes(b"openapi: 3.0.3\r\n")
        before = self.checkout_bytes()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("REPROCESSING_CHECKER_EXECUTED", output)
        self.assertIn("Reprocessing candidates checked; no runtime routes or scopes enabled.", output)
        self.assertNotIn("Reprocessing draft verification failed", output)
        # The intentionally partial checkout has no revision marker. Passing
        # this draft gate must not bypass the remaining sync/provenance gates.
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("Context revision provenance verification failed", output)
        self.assertEqual(self.checkout_bytes(), before, "Successful checks must also leave files unchanged")

    def ledger_gate_fixture(self, *, source=True, replica=True, checker=True, exit_code=23):
        # Synthetic plumbing inputs; Context's own checker owns the product rules.
        for root, name in ((self.context, LEDGER), (self.core, LEDGER),
                           (self.context, LEDGER_CHECK)):
            (root / name).unlink(missing_ok=True)
        for root, enabled in ((self.context, source), (self.core, replica)):
            if enabled:
                path = root / LEDGER
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("openapi: 3.0.3\n", encoding="utf-8")
        if checker:
            path = self.context / LEDGER_CHECK
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'print("LEDGER_CHECKER_EXECUTED")\nraise SystemExit({exit_code})\n', encoding="utf-8")

    def test_ledger_old_context_remains_optional(self):
        self.ledger_gate_fixture(source=False, replica=False, checker=False)
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("Trading Review draft OpenAPI snapshots are synchronized", output)
        self.assertNotIn("Ledger read candidate checked", output)

    def test_ledger_missing_snapshot_is_rejected(self):
        self.ledger_gate_fixture(replica=False)
        self.rejected_by("Contract replica does not exist")

    def test_ledger_snapshot_drift_is_rejected(self):
        self.ledger_gate_fixture()
        (self.core / LEDGER).write_text("different\n", encoding="utf-8")
        self.rejected_by("Contract is out of sync")

    def test_ledger_checker_without_source_is_rejected(self):
        self.ledger_gate_fixture(source=False)
        self.rejected_by("Contract source does not exist")

    def test_ledger_source_without_checker_is_rejected(self):
        self.ledger_gate_fixture(checker=False)
        self.rejected_by("Missing Context Ledger read draft verifier")

    def test_ledger_checker_failure_is_propagated(self):
        self.ledger_gate_fixture()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("LEDGER_CHECKER_EXECUTED", output)
        self.assertIn("Ledger read draft verification failed", output)
        self.assertNotIn("Context revision provenance verification failed", output)

    def test_ledger_matching_snapshot_reaches_following_gates(self):
        self.ledger_gate_fixture(exit_code=0)
        # Text snapshots accept checkout newline differences.
        (self.core / LEDGER).write_bytes(b"openapi: 3.0.3\r\n")
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("LEDGER_CHECKER_EXECUTED", output)
        self.assertIn("Ledger read candidate checked; no runtime routes or scopes enabled.", output)
        self.assertNotIn("Ledger read draft verification failed", output)

    def analysis_run_gate_fixture(self, *, source=True, replica=True, checker=True, exit_code=23):
        # Synthetic plumbing inputs; Context's own checker owns the product rules.
        for root, enabled in ((self.context, source), (self.core, replica)):
            if enabled:
                path = root / ANALYSIS_RUN
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("openapi: 3.0.3\n", encoding="utf-8")
        if checker:
            path = self.context / ANALYSIS_RUN_CHECK
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'print("ADMISSION_CHECKER_EXECUTED")\nraise SystemExit({exit_code})\n', encoding="utf-8")

    def test_analysis_admission_old_context_remains_optional(self):
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("Trading Review draft OpenAPI snapshots are synchronized", output)
        self.assertNotIn("Analysis admission", output)

    def test_analysis_admission_missing_snapshot_is_rejected(self):
        self.analysis_run_gate_fixture(replica=False)
        self.rejected_by("Contract replica does not exist")

    def test_analysis_admission_snapshot_drift_is_rejected(self):
        self.analysis_run_gate_fixture()
        (self.core / ANALYSIS_RUN).write_text("different\n", encoding="utf-8")
        self.rejected_by("Contract is out of sync")

    def test_analysis_admission_checker_without_source_is_rejected(self):
        self.analysis_run_gate_fixture(source=False)
        self.rejected_by("Contract source does not exist")

    def test_analysis_admission_source_without_checker_is_rejected(self):
        self.analysis_run_gate_fixture(checker=False)
        self.rejected_by("Missing Context Analysis admission verifier")

    def test_analysis_admission_checker_failure_is_propagated(self):
        self.analysis_run_gate_fixture()
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("ADMISSION_CHECKER_EXECUTED", output)
        self.assertIn("Analysis admission verification failed", output)
        self.assertNotIn("Context revision provenance verification failed", output)

    def test_analysis_admission_matching_snapshot_reaches_following_gates(self):
        self.analysis_run_gate_fixture(exit_code=0)
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertIn("ADMISSION_CHECKER_EXECUTED", output)
        self.assertIn("Analysis admission contract checked; no runtime routes or scopes enabled.", output)
        self.assertNotIn("Analysis admission verification failed", output)

    def test_analysis_admission_vector_requires_matching_harness_snapshot(self):
        path = self.context / ADMISSION_VECTOR
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"synthetic": "never published"}\n', encoding="utf-8")
        result = self.run_gate()
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        # Absent before the first propagation, different from these bytes afterwards.
        self.assertRegex(output, "Contract replica does not exist|Contract is out of sync|fixture is out of sync")
        self.assertIn("analysis-admission-keys-v1.json", output)
        self.assertNotIn("Analysis admission key vector synchronized", output)



if __name__ == "__main__":
    unittest.main()
