"""The Go-owned SQL a deletion harness installs, taken from the Go checkout under test."""
import re


ACCOUNT_CONTROLS = "0003_account_controls.sql"
# Not a migration of Go yet: the deletions also list the runs of a later reprocessing.
REPROCESSING = "engineering/sql/book-deletion-inventory/reprocessing.sql"


def numbered(directory):
    """The migrations of one module in numeric order. A gap means that a file was moved or removed."""
    versions = {}
    for path in directory.glob("*.sql"):
        match = re.fullmatch(r"([0-9]{4})_[a-z0-9_]+\.sql", path.name)
        if not match:
            raise ValueError("Invalid Go migration filename: " + path.name)
        version = int(match[1])
        if version in versions:
            raise ValueError("Duplicate Go migration version: " + path.name)
        versions[version] = path
    if not versions or sorted(versions) != list(range(1, len(versions) + 1)):
        raise ValueError("Go migration set is empty or has a gap: " + directory.name)
    return [versions[version] for version in sorted(versions)]


def deletion_migrations(go_path):
    """Everything but the Account controls, which the shared fixture installs before any deletion table.

    The Record module comes first: its Run guard precedes the Run catalogs of Analysis and of the reprocessing.
    """
    record = numbered(go_path / "migrations/tradingrecord")
    if ACCOUNT_CONTROLS not in [path.name for path in record]:
        raise ValueError("Go migration is missing: " + ACCOUNT_CONTROLS)
    files = [path for path in record if path.name != ACCOUNT_CONTROLS]
    files += [*numbered(go_path / "migrations/analysis"), go_path / REPROCESSING]
    if not files[-1].is_file():
        raise ValueError("Go candidate SQL is missing: " + REPROCESSING)
    return files


def relative_names(go_path, files):
    return [path.relative_to(go_path).as_posix() for path in files]
