"""Find Context documents by file name, wherever they sit below docs/.

Context may group its documents into subfolders. File names stay unique, so
checks name the document and leave its folder to Context.
"""

from __future__ import annotations

from pathlib import Path


def find_context_document(docs: Path, name: str) -> Path:
    """Return the only document called name; fail if it is missing or ambiguous."""
    matches = sorted(path for path in docs.rglob(name) if path.is_file())
    if not matches:
        raise ValueError(f"Context document is missing: {name}")
    if len(matches) > 1:
        raise ValueError(
            f"Context document name is ambiguous: {name}: "
            f"{[path.relative_to(docs).as_posix() for path in matches]}"
        )
    return matches[0]


def link_target_exists(target: Path) -> bool:
    """Accept an existing path, or a Context docs/ link whose document moved below docs/.

    The preserved v1 fixture README is covered by a tree hash, so its links
    cannot follow a Context folder change.
    """
    if target.exists():
        return True
    if target.parent.name != "docs" or target.parent.parent.name != "context":
        return False
    try:
        find_context_document(target.parent, target.name)
    except ValueError:
        return False
    return True
