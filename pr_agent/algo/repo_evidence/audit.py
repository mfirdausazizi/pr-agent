"""Single-pass lexical reference counts and bounded caller, importer and test samples."""

import json
import re
import time
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from pr_agent.algo.repo_evidence.changes import changed_names, declaration
from pr_agent.algo.repo_evidence.workspace import allowed_path

_MAX_OCCURRENCES = 50_000
_MAX_LINE = 2048
_TEST = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_|_test\.py$|\.(?:test|spec)\.")
_IMPORT = re.compile(r"\b(?:import|from|require)\b")


def seeds(files, excluded, max_file_bytes, partial):
    names = {}
    modules = {}
    for file in files:
        if not allowed_path(file.filename, excluded):
            continue
        if not file.patch or file.content_fetch_failed:
            partial.add("missing patch")
            continue
        if len(modules) >= 20:
            partial.add("seed limit")
            break
        if any(len(value) > max_file_bytes or len(value.encode()) > max_file_bytes
               for value in (file.head_file or "", file.patch)):
            partial.add("seed limit")
            continue
        modules[file.filename] = PurePosixPath(file.filename).stem
        for name in changed_names(file):
            if name in names:
                continue
            if len(names) == 5:
                partial.add("symbol limit")
                break
            names[name] = file.filename
    return names, modules


def second_argument(line, opening):
    """Classify single-line calls only. Do not guess across comments or incomplete delimiters."""
    stack = []
    quote = None
    escaped = False
    second = None
    pairs = {"(": ")", "[": "]", "{": "}"}
    for index in range(opening, len(line)):
        char = line[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
        elif char in pairs:
            stack.append(pairs[char])
        elif char in ")}]":
            if not stack or stack.pop() != char:
                return "unknown"
            if not stack:
                arg = line[second:index].lstrip() if second else ""
                if not arg:
                    return "missing"
                return {"[": "array", "{": "object"}.get(arg[0], "other")
        elif char == "," and len(stack) == 1 and not second:
            second = index + 1
        elif char in "/#":
            return "unknown"
    return "unknown"


class Audit:
    def __init__(self, names, modules, partial, primary):
        self.paths = {name: Counter() for name in names}
        self.shapes = defaultdict(Counter)
        self.examples = defaultdict(dict)
        self.samples = defaultdict(dict)
        self.partial = partial
        self.primary = primary
        self.modules = modules
        stems = "|".join(map(re.escape, modules.values()))
        self.module_pattern = re.compile(rf"(?<![\w$])(?:{stems})(?![\w$])") if stems else None
        self.count = 0
        self.files = 0
        self.pattern = re.compile(r"(?<![\w$])(?:" + "|".join(map(re.escape, names)) + r")(?![\w$])") if names else None

    def scan(self, path, text, deadline):
        self.files += 1
        test = _TEST.search(path) is not None
        changed = self.primary and path in self.modules
        for n, line in enumerate(text.split("\n"), 1):
            if n % 256 == 1 and time.monotonic() >= deadline:
                self.partial.add("timeout")
                return False
            if len(line) > _MAX_LINE:
                self.partial.add("long line")
                continue
            if not line.strip() or line.lstrip().startswith(("//", "#", "*")):
                continue
            sample = None
            if (not changed and (test or _IMPORT.search(line))
                    and self.module_pattern and self.module_pattern.search(line)):
                sample = "test" if test else "importer"
            if self.pattern:
                for match in self.pattern.finditer(line):
                    if self.count >= _MAX_OCCURRENCES:
                        self.partial.add("occurrence limit")
                        return False
                    self.count += 1
                    name = match[0]
                    self.paths[name][path] += 1
                    tail = line[match.end():].lstrip()
                    if tail.startswith("(") and declaration(line) != name:
                        shape = second_argument(line, len(line) - len(tail))
                        self.shapes[name][shape] += 1
                        if shape != "array":
                            self.examples[name].setdefault(shape, f"{path}:{n}")
                        sample = "test" if test else "caller"
                    elif not changed and not sample:
                        sample = "test" if test else "reference"
            if sample and len(self.samples[sample]) < 20:
                self.samples[sample].setdefault(path, (n, line.strip()[:300]))
        return True

    def render(self, label):
        yield f"{label}: scanned {self.files} files"
        for name, counts in self.paths.items():
            paths = ", ".join(f"{path} ({count})" for path, count in counts.most_common(5))
            shapes = self.shapes[name]
            yield (f"{name}: {counts.total()} exact references across {len(counts)} files; "
                   f"second argument: {shapes['array']} array, {shapes['object']} object, "
                   f"{shapes['missing']} missing, {shapes['other']} other, {shapes['unknown']} unknown. "
                   f"Examples: {json.dumps(self.examples[name])}. Top paths: {paths}")

    def snippets(self, label, kind):
        for path, (line, content) in self.samples[kind].items():
            yield f"{label} {kind} {path}:{line} {json.dumps(content, ensure_ascii=False)}"
