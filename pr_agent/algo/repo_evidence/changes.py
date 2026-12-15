"""Seed audits and anchor review findings from the primary patch's new-side coordinates."""

import ast
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from pr_agent.algo.types import EDIT_TYPE

_HEADER = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]{1,10})(?:,([0-9]{1,10}))? @@")
_NAME = r"[a-zA-Z_$][\w$]{0,127}"
_DECL = re.compile(rf"\b(?:class|def|function)\s+({_NAME})\b|\bexports\.({_NAME})\s*=")
_ASSIGN = re.compile(rf"(?:\b(?:const|let|var)\s+|^\s*)({_NAME})\s*[:=]\s*(.*)")
_METHOD = re.compile(rf"^\s*(?:async\s+)?({_NAME})\s*\([^)]*\)\s*\{{")
_CALL = re.compile(rf"(?<![\w$])({_NAME})\s*\(")
_KEYWORDS = {"if", "for", "while", "function", "switch", "catch", "return", "assert", "super", "with", "import"}


@dataclass
class Hunk:
    start: int
    end: int
    added: dict[int, str]


def hunks(patch):
    hunk = None
    number = 0
    for line in patch.split("\n"):
        if line.startswith("@@"):
            if hunk and hunk.added:
                yield hunk
            hunk = None
            if match := _HEADER.match(line):
                number = int(match[1])
                hunk = Hunk(number, number + int(match[2] or 1) - 1, {})
        elif hunk and number <= hunk.end and line.startswith(("+", " ")):
            if line.startswith("+"):
                hunk.added[number] = line[1:]
            number += 1
    if hunk and hunk.added:
        yield hunk


def declaration(line):
    if match := _DECL.search(line):
        return match[1] or match[2]
    if match := _ASSIGN.search(line):
        if "=>" in match[2] or match[2].startswith(("function", "async function")):
            return match[1]
    if (match := _METHOD.match(line)) and match[1] not in _KEYWORDS:
        return match[1]
    return None


def changed_names(file):
    added = {n: line for hunk in hunks(file.patch) for n, line in hunk.added.items()}
    if not added:
        return
    head = file.head_file or ""
    suffix = PurePosixPath(file.filename).suffix.lower()
    enclosing = {}
    if head and suffix == ".py":
        try:
            tree = ast.parse(head)
        except (SyntaxError, ValueError, RecursionError):
            pass
        else:
            # Breadth-first traversal lets a nested method supersede its enclosing class.
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                    for n in range(node.lineno, node.end_lineno + 1):
                        if n in added:
                            enclosing[n] = node.name
    elif head and suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        nearest = None
        for n, line in enumerate(head.split("\n"), 1):
            nearest = declaration(line[:2048]) or nearest
            if n in added and nearest:
                enclosing[n] = nearest
    for n, line in added.items():
        if name := enclosing.get(n) or declaration(line[:2048]):
            yield name
        else:
            yield from (match[1] for match in _CALL.finditer(line[:2048]) if match[1] not in _KEYWORDS)


def _anchor(issue, paths, renames):
    if not isinstance(issue, dict):
        return False
    path = str(issue.get("relevant_file", "")).strip().strip("`").strip().lstrip("/")
    if path not in paths:
        path = renames.get(path)
    try:
        start = int(str(issue.get("start_line")))
        end = int(str(issue.get("end_line", start)))
    except ValueError:
        return False
    if min(start, end) <= 0:
        return False
    for hunk in paths.get(path, ()):
        if not hunk.start <= min(start, end) <= max(start, end) <= hunk.end:
            continue
        selected = [n for n in hunk.added if min(start, end) <= n <= max(start, end)]
        if not selected:
            selected = [min(hunk.added, key=lambda n: min(abs(n - start), abs(n - end)))]
        if (start, end) != (selected[0], selected[-1]):
            # Never transplant a suggested replacement onto different lines.
            issue.pop("existing_code", None)
            issue.pop("improved_code", None)
        issue.update(relevant_file=path, start_line=selected[0], end_line=selected[-1])
        return True
    return False


def validate_anchors(review, diff_files, all_issues=None):
    """Return whether any finding was dropped, including unpublished chunk findings."""
    paths = {}
    renames = {}
    for file in diff_files or ():
        paths[file.filename] = list(hunks(file.patch or ""))
        if file.edit_type == EDIT_TYPE.RENAMED and file.old_filename:
            renames[file.old_filename] = file.filename
    dropped = False
    for issues in (review.get("key_issues_to_review"), all_issues):
        if isinstance(issues, list):
            kept = [issue for issue in issues if _anchor(issue, paths, renames)]
            dropped |= len(kept) != len(issues)
            issues[:] = kept
    return dropped
