#!/usr/bin/env python3
"""Check relative Markdown links and anchors in this repository.

Shared by every coding agent (Codex, Claude Code) and humans. Only the Python
standard library is used.

Usage:
  python -B scripts/check-doc-links.py              # all tracked Markdown files
  python -B scripts/check-doc-links.py --changed    # files changed vs. main (+ working tree)
  python -B scripts/check-doc-links.py docs/a.md    # explicit files
  python -B scripts/check-doc-links.py --exclude "docs/TRADING_*"   # skip synced snapshots

Checked:
  - relative file/directory targets exist
  - `#anchor` targets exist in Markdown files (GitHub heading slugs and explicit id/name)
Skipped (reported as counts, never as failures):
  - external links (http, https, mailto, ...)
  - targets outside the repository whose sibling checkout is absent
  - links inside fenced code blocks and inline code spans

Exit status: 0 when no broken link is found, 1 otherwise, 2 on usage errors.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent

FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# [text](target) and ![alt](target); target may be wrapped in <>, optional "title".
LINK_RE = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*(<[^>]*>|[^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(\S+)")
HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ID_RE = re.compile(r"<[^>]+\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def github_slug(text: str) -> str:
    """Approximate GitHub's heading anchor generation."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links -> text
    text = re.sub(r"<[^>]+>", "", text)  # inline html
    text = text.replace("`", "").replace("*", "").replace("~", "")
    text = text.strip().lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch in "-_ " or _is_mark(ch))
    return text.replace(" ", "-")


def _is_mark(ch: str) -> bool:
    import unicodedata

    return unicodedata.category(ch).startswith("M")


def iter_lines_outside_code(path: Path):
    """Yield (line_number, line) for lines outside fenced code blocks."""
    fence = None
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            match = FENCE_RE.match(line)
            if match:
                marker = match.group(1)
                if fence is None:
                    fence = marker[0] * len(marker)
                    continue
                if marker[0] == fence[0] and len(marker) >= len(fence):
                    fence = None
                    continue
            if fence is None:
                yield number, line.rstrip("\r\n")


_anchor_cache: dict[Path, set[str]] = {}


def anchors_of(path: Path) -> set[str]:
    cached = _anchor_cache.get(path)
    if cached is not None:
        return cached
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in iter_lines_outside_code(path):
        for html_id in HTML_ID_RE.findall(line):
            anchors.add(html_id)
        heading = HEADING_RE.match(line)
        if not heading:
            continue
        slug = github_slug(heading.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    _anchor_cache[path] = anchors
    return anchors


def is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class Result:
    def __init__(self) -> None:
        self.checked = 0
        self.anchors = 0
        self.external = 0
        self.outside_missing = 0
        self.broken: list[str] = []


def check_target(source: Path, number: int, raw: str, result: Result) -> None:
    target = raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw
    if not target or SCHEME_RE.match(target):
        result.external += 1
        return
    location = f"{source.relative_to(REPO_ROOT).as_posix()}:{number}"
    path_part, _, fragment = target.partition("#")
    path_part = unquote(path_part)
    fragment = unquote(fragment)

    resolved = source if not path_part else (source.parent / path_part).resolve()
    if not resolved.exists():
        if not is_inside(resolved, REPO_ROOT) and not _sibling_checkout_exists(resolved):
            result.outside_missing += 1
            return
        result.checked += 1
        result.broken.append(f"{location}: missing target {target}")
        return
    result.checked += 1

    if fragment and resolved.is_file() and resolved.suffix.lower() == ".md":
        result.anchors += 1
        if fragment not in anchors_of(resolved) and fragment.lower() not in anchors_of(resolved):
            result.broken.append(
                f"{location}: missing anchor #{fragment} in {path_part or source.name}"
            )


def _sibling_checkout_exists(resolved: Path) -> bool:
    """For a missing target outside the repo, report it only when another checkout holds that path.

    The nearest existing ancestor of the target is looked up; if it lies inside a Git checkout
    other than this repository, the sibling is present and the link is really broken. Otherwise
    the sibling checkout is absent and the link is counted as unavailable.
    """
    ancestor = resolved.parent
    while not ancestor.exists():
        if ancestor.parent == ancestor:
            return False
        ancestor = ancestor.parent
    probe = ancestor
    while True:
        if (probe / ".git").exists():
            return probe.resolve() != REPO_ROOT
        if probe.parent == probe:
            return False
        probe = probe.parent


def check_file(path: Path, result: Result) -> None:
    for number, line in iter_lines_outside_code(path):
        visible = INLINE_CODE_RE.sub("", line)
        for match in LINK_RE.finditer(visible):
            check_target(path, number, match.group(1), result)
        ref = REF_DEF_RE.match(visible)
        if ref:
            check_target(path, number, ref.group(1), result)


def git_lines(*args: str) -> list[str]:
    output = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    return [line for line in output.splitlines() if line]


def select_files(args: argparse.Namespace) -> list[Path]:
    if args.files:
        return [Path(name).resolve() for name in args.files]
    if args.changed:
        base = git_lines("merge-base", args.base, "HEAD")[0]
        names = set(git_lines("diff", "--name-only", "--diff-filter=d", base))
        names |= set(git_lines("ls-files", "--others", "--exclude-standard"))
    else:
        names = set(git_lines("ls-files")) | set(
            git_lines("ls-files", "--others", "--exclude-standard")
        )
    return sorted(
        REPO_ROOT / name
        for name in names
        if name.lower().endswith(".md") and (REPO_ROOT / name).is_file()
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("files", nargs="*", help="Markdown files to check (default: all tracked)")
    parser.add_argument(
        "--changed", action="store_true", help="only Markdown files changed since --base"
    )
    parser.add_argument("--base", default="main", help="base ref for --changed (default: main)")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="skip source files matching this repo-relative glob (repeatable)",
    )
    args = parser.parse_args()
    if args.files and args.changed:
        parser.error("give files or --changed, not both")

    files = [
        path
        for path in select_files(args)
        if not any(
            fnmatch.fnmatch(path.relative_to(REPO_ROOT).as_posix(), pattern)
            for pattern in args.exclude
            if is_inside(path, REPO_ROOT)
        )
    ]
    result = Result()
    for path in files:
        if not path.is_file():
            result.broken.append(f"{path}: file not found")
            continue
        check_file(path, result)

    for line in result.broken:
        print(f"BROKEN {line}")
    print(
        f"files={len(files)} links_checked={result.checked} anchors_checked={result.anchors} "
        f"external_skipped={result.external} outside_unavailable={result.outside_missing} "
        f"broken={len(result.broken)}"
    )
    return 1 if result.broken else 0


if __name__ == "__main__":
    sys.exit(main())
