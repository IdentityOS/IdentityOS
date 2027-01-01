"""Runtime-grounded repo knowledge for Daedalus.

Daedalus does not "understand the entire architecture" by prompt claim.
Understanding is established at runtime from three deterministic sources:

1. ``system_map`` -- AST index of the actual checkout (modules, symbols,
   imports, tests) with file:line evidence. No code execution.
2. ``knowledge`` -- curated, evidence-backed knowledge cards retrieved
   within a token budget, each labeled with status/applies_to.
3. This module -- path containment, diff parsing, architecture import
   rules derived from the codebase, and regression signals.

Fail-closed rule: unknown is not clean. Absent evidence yields UNKNOWN,
never READY/clean.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules",
             ".identity_store", ".identityos", "site-packages"}


# --------------------------------------------------------------------------
# Path containment
# --------------------------------------------------------------------------

def repo_root(start: Optional[Path] = None) -> Path:
    return (start or Path.cwd()).resolve()


def resolve_inside(root: Path, user_path: str) -> Optional[Path]:
    """Resolve ``user_path`` inside ``root`` or return None on escape.

    Rejects absolute paths outside root, ``..`` traversal, and symlink
    escapes (resolution is symlink-aware). Relative paths are joined to
    root, never to an arbitrary cwd outside it.
    """
    if not user_path or "\x00" in user_path:
        return None
    root = root.resolve()
    candidate = Path(user_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (ValueError, RuntimeError, OSError):
        return None
    return resolved


def iter_repo_py(root: Path, subtree: Optional[Path] = None):
    base = subtree or root
    for path in sorted(base.rglob("*.py")):
        try:
            rel_parts = path.relative_to(root).parts
        except ValueError:
            continue
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if path.is_symlink():
            resolved = resolve_inside(root, str(path))
            if resolved is None:
                continue
        yield path


# --------------------------------------------------------------------------
# Architecture import rules, derived from the codebase (2027-01-01 audit)
#
# Measured on main 9e12b14: runtime->core 65 imports (allowed, runtime is
# the hub), cli->core/runtime/adapters allowed, core->core.prometheus
# allowed, identitybench->atlas/core allowed. Forbidden rules below are
# the ones the review script already enforces; identitybench->runtime is
# aspirational (identitybench/engine.py imports runtime.orchestrator
# today), so it is reported for NEW imports in a diff, and counted as
# existing debt in a whole-tree scan, never silently clean.
# --------------------------------------------------------------------------

# (source_prefix, forbidden_import_prefix, message)
FORBIDDEN_IMPORTS: Tuple[Tuple[str, str, str], ...] = (
    ("identitybench/atlas/", "runtime", "Atlas must not import Runtime internals"),
    ("identitybench/atlas/", "core.prometheus", "Atlas must not import Prometheus internals"),
    ("identitybench/", "runtime", "IdentityBench should not import Runtime internals directly"),
    ("identitybench/", "core.prometheus", "IdentityBench must not import Prometheus directly"),
    ("core/prometheus/", "identitybench.atlas", "Prometheus should not depend on Atlas"),
    ("core/", "identitybench.atlas", "Core imports from Atlas (reverse dependency)"),
)

ALLOWED_CROSS_LAYER = (
    ("runtime/", "core"), ("runtime/", "adapters"), ("cli/", "core"),
    ("cli/", "runtime"), ("cli/", "adapters"), ("core/", "core.prometheus"),
    ("identitybench/", "identitybench.atlas"), ("identitybench/", "core"),
)


def _import_targets(tree: ast.AST) -> List[Tuple[str, int]]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.append((node.module, node.lineno))
            for alias in node.names:
                out.append((f"{node.module}.{alias.name}", node.lineno))
    return out


def import_violation(source_rel: str, target: str) -> Optional[str]:
    """Return the violated rule message for one import, or None.

    Most specific source prefix wins, so atlas rules are not shadowed by
    the broader identitybench rule, and core.prometheus is checked
    before generic core.
    """
    src = source_rel.replace("\\", "/")
    matches = []
    for prefix, forbidden, message in FORBIDDEN_IMPORTS:
        if src.startswith(prefix) and (
            target == forbidden or target.startswith(forbidden + ".")
        ):
            matches.append((len(prefix), message))
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][1]


def scan_coupling(root: Path) -> Dict[str, Any]:
    """Whole-tree coupling scan using AST imports and derived rules."""
    violations: List[Dict[str, Any]] = []
    allowed_cross = 0
    scanned = 0
    parse_errors = 0
    for path in iter_repo_py(root):
        rel = str(path.relative_to(root))
        if rel.startswith("tests/"):
            continue
        scanned += 1
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, OSError):
            parse_errors += 1
            continue
        seen_lines = set()
        for target, lineno in sorted(_import_targets(tree),
                                     key=lambda x: len(x[0])):
            message = import_violation(rel, target)
            if message and (lineno, message) not in seen_lines:
                seen_lines.add((lineno, message))
                violations.append({"file": rel, "line": lineno,
                                   "target": target, "message": message,
                                   "type": "forbidden_import"})
            elif any(rel.startswith(p) and (target == t or target.startswith(t + "."))
                     for p, t in ALLOWED_CROSS_LAYER):
                allowed_cross += 1
    return {
        "files_scanned": scanned,
        "parse_errors": parse_errors,
        "total_findings": len(violations),
        "coupling_issues": violations[:20],
        "allowed_cross_layer_imports": allowed_cross,
        "rules": [f"{s} must not import {f}" for s, f, _ in FORBIDDEN_IMPORTS],
        "recommendation": (
            "Forbidden imports are existing debt or new violations; "
            "runtime->core and cli->core/runtime are allowed architecture."
        ),
    }


# --------------------------------------------------------------------------
# Diff parsing (shared, spoof-resistant)
# --------------------------------------------------------------------------

def parse_diff(diff_text: str) -> List[Dict[str, Any]]:
    """Parse a unified diff into per-file records.

    Headers are only recognized outside hunks, so added content that
    looks like ``+++ b/evil.py`` is counted as content, not a header.
    Retains old path, rename info, deleted/new/binary flags, and both
    added and removed lines (regression signals need removals).
    """
    files: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    in_hunk = False
    hunk_remaining = 0

    def new_file() -> Dict[str, Any]:
        return {"path": "", "old_path": "", "additions": 0, "deletions": 0,
                "added_lines": [], "removed_lines": [], "is_new": False,
                "is_deleted": False, "is_binary": False, "is_rename": False}

    for raw in diff_text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("diff --git ") or line.startswith("diff --cc "):
            current = new_file()
            files.append(current)
            in_hunk = False
            parts = line.split(" ")
            # a/<old> b/<new>; paths with spaces are recovered from
            # ---/+++/rename lines below, which carry the full path.
            if len(parts) >= 4 and parts[3].startswith("b/"):
                current["path"] = parts[3][2:]
            if len(parts) >= 3 and parts[2].startswith("a/"):
                current["old_path"] = parts[2][2:]
            continue
        if current is None:
            continue
        if not in_hunk:
            if line.startswith("--- "):
                p = line[4:].strip().strip('"')
                if p == "/dev/null":
                    current["is_new"] = True
                elif p.startswith("a/"):
                    current["old_path"] = p[2:]
                continue
            if line.startswith("+++ "):
                p = line[4:].strip().strip('"')
                if p == "/dev/null":
                    current["is_deleted"] = True
                    current["path"] = current["old_path"]
                elif p.startswith("b/"):
                    current["path"] = p[2:]
                continue
            if line.startswith("rename from "):
                current["old_path"] = line[len("rename from "):].strip()
                current["is_rename"] = True
                continue
            if line.startswith("rename to "):
                current["path"] = line[len("rename to "):].strip()
                current["is_rename"] = True
                continue
            if line.startswith("new file"):
                current["is_new"] = True
                continue
            if line.startswith("deleted file"):
                current["is_deleted"] = True
                continue
            if line.startswith("Binary files") or line.startswith("GIT binary patch"):
                current["is_binary"] = True
                continue
            if line.startswith("@@"):
                in_hunk = True
                m = re.search(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
                if m:
                    hunk_remaining = int(m.group(1) or 1) + int(m.group(2) or 1)
                continue
            continue
        # inside hunk
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            current["additions"] += 1
            current["added_lines"].append(line[1:])
        elif line.startswith("-"):
            current["deletions"] += 1
            current["removed_lines"].append(line[1:])
        elif line.startswith("diff --git ") or line.startswith("diff --cc "):
            in_hunk = False
            current = new_file()
            files.append(current)
            continue
        if hunk_remaining:
            hunk_remaining -= 1
            if hunk_remaining <= 0:
                in_hunk = False
    for f in files:
        if not f["path"]:
            f["path"] = f["old_path"]
    return files


def read_diff_inside(root: Path, diff_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Read a diff file only if contained in root. Returns (text, error)."""
    if not diff_path:
        return None, "no diff_path supplied"
    resolved = resolve_inside(root, diff_path)
    if resolved is None:
        return None, f"diff_path escapes repository root: {diff_path}"
    if not resolved.is_file():
        return None, f"diff_path not found inside repository: {diff_path}"
    try:
        return resolved.read_text(encoding="utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"diff_path unreadable: {exc}"


# --------------------------------------------------------------------------
# Regression signals from a diff (static, honest about limits)
# --------------------------------------------------------------------------

_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)")
_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)")
_CLASS = re.compile(r"^\s*class\s+(\w+)")
_ASSERT = re.compile(r"^\s*(assert\b|self\.assert\w*\()")


def regression_signals(files: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Static regression-risk signals. These are risk flags, not proof
    a regression occurred; absence of signals is not proof of safety."""
    signals: List[Dict[str, Any]] = []
    for f in files:
        path = f.get("path", "")
        is_test = "/tests/" in f"/{path}" or path.startswith("tests/") \
            or Path(path).name.startswith("test_")
        added = f.get("added_lines", [])
        removed = f.get("removed_lines", [])
        if f.get("is_deleted") and is_test:
            signals.append({"file": path, "type": "deleted_test_file",
                            "detail": "test file deleted in this change"})
        removed_tests = {m.group(1) for l in removed if (m := _TEST_DEF.match(l))}
        added_tests = {m.group(1) for l in added if (m := _TEST_DEF.match(l))}
        for name in sorted(removed_tests - added_tests):
            signals.append({"file": path, "type": "removed_test",
                            "detail": f"test removed without replacement: {name}"})
        removed_asserts = sum(1 for l in removed if _ASSERT.match(l))
        added_asserts = sum(1 for l in added if _ASSERT.match(l))
        if is_test and removed_asserts > added_asserts and removed_asserts >= 3:
            signals.append({"file": path, "type": "assertions_removed",
                            "detail": f"{removed_asserts} assertions removed, "
                                      f"{added_asserts} added"})
        if not is_test and path.endswith(".py"):
            removed_defs = {m.group(1) for l in removed
                            if (m := _DEF.match(l)) and not m.group(1).startswith("_")}
            added_defs = {m.group(1) for l in added if (m := _DEF.match(l))}
            for name in sorted(removed_defs - added_defs):
                signals.append({"file": path, "type": "removed_public_function",
                                "detail": f"public function removed: {name}"})
            removed_cls = {m.group(1) for l in removed if (m := _CLASS.match(l))}
            added_cls = {m.group(1) for l in added if (m := _CLASS.match(l))}
            for name in sorted(removed_cls - added_cls):
                signals.append({"file": path, "type": "removed_public_class",
                                "detail": f"public class removed: {name}"})
        for line in added:
            if re.search(r"\bpytest\.mark\.skip\b|\bunittest\.skip\b|@skip\b", line) and is_test:
                signals.append({"file": path, "type": "test_skipped",
                                "detail": line.strip()[:120]})
    return signals


def separation_violations(files: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Forbidden imports introduced by added lines, attributed per file."""
    violations = []
    for f in files:
        path = f.get("path", "")
        if not path.endswith(".py"):
            continue
        for line in f.get("added_lines", []):
            stripped = line.strip()
            targets = []
            m = re.match(r"from\s+([\w\.]+)\s+import\s+(.+)", stripped)
            if m:
                targets.append(m.group(1))
                for name in m.group(2).strip("()").split(","):
                    name = name.strip().split(" as ")[0].strip()
                    if name and name != "*":
                        targets.append(f"{m.group(1)}.{name}")
            else:
                m = re.match(r"import\s+([\w\.]+)", stripped)
                if m:
                    targets.append(m.group(1))
            for target in targets:
                message = import_violation(path, target)
                if message:
                    violations.append({"file": path, "target": target,
                                       "message": message, "line": stripped})
                    break
    return violations


# --------------------------------------------------------------------------
# Grounded context: system map + knowledge cards within a token budget
# --------------------------------------------------------------------------

def build_repo_context(question: str, root: Optional[Path] = None,
                       token_budget: int = 900) -> Dict[str, Any]:
    """Evidence block Daedalus must ground repo answers in.

    Returns the fenced block plus citations. If retrieval finds nothing,
    the block says so explicitly; the model must answer UNKNOWN rather
    than invent architecture.
    """
    root = repo_root(root)
    citations: List[str] = []
    sections: List[str] = []
    used = 0

    # Knowledge cards (vision, laws, architecture, status).
    try:
        from .knowledge import KnowledgeBase, estimate_tokens
        kb = KnowledgeBase.load()
        hits = kb.query(question, k=4, token_budget=max(300, token_budget * 2 // 3))
        if hits:
            block = kb.render(hits)
            sections.append(block)
            used += estimate_tokens(block)
            citations.extend(h["card"]["id"] for h in hits)
    except Exception as exc:  # knowledge unavailable is reported, not hidden
        sections.append(f"<trusted_system_knowledge>UNAVAILABLE: {exc}"
                        "</trusted_system_knowledge>")

    # System map symbol/module evidence from the actual checkout.
    try:
        from . import system_map
        index = system_map.build_index(root)
        hits = system_map.query(index, question, limit=8)
        lines = ["<repo_system_map>",
                 f"commit={index.get('commit')} modules={len(index.get('modules', []))} "
                 f"tests={len(index.get('tests', []))}"]
        for h in hits:
            loc = f"{h.get('path')}:{h.get('line')}" if h.get("line") else h.get("path")
            lines.append(f"- {h.get('kind')} {h.get('name')} at {loc}")
            if loc:
                citations.append(loc)
        if not hits:
            lines.append("- no symbol/module matches in this checkout")
        lines.append("</repo_system_map>")
        block = "\n".join(lines)
        if used + len(block) // 4 <= token_budget or not sections:
            sections.append(block)
            used += len(block) // 4
    except Exception as exc:
        sections.append(f"<repo_system_map>UNAVAILABLE: {exc}</repo_system_map>")

    return {
        "question": question,
        "context_block": "\n\n".join(sections),
        "citations": citations,
        "est_tokens": used,
        "grounding_rule": (
            "Answer only from the evidence above, citing card ids or "
            "file:line. If evidence is absent or status is broken/"
            "unverified, say UNKNOWN or state the status; never claim "
            "architecture understanding beyond cited evidence."
        ),
    }


def impact_analysis(root: Path, changed_paths: Sequence[str],
                    limit_per_file: int = 10) -> List[Dict[str, Any]]:
    """Who imports each changed module, and candidate tests for it."""
    from . import system_map
    index = system_map.build_index(root)
    out = []
    for path in changed_paths:
        if not path.endswith(".py"):
            continue
        module = system_map._module_name(root, root / path)
        importers = system_map.who_imports(index, module, limit=limit_per_file)
        tests = system_map.tests_for(index, module, limit=limit_per_file)
        out.append({
            "path": path, "module": module,
            "importers": [f"{i.get('path')}:{i.get('line')}" for i in importers],
            "importer_count_capped": len(importers),
            "candidate_tests": [t.get("path") for t in tests],
            "note": "candidate tests by name/import match, not proven coverage",
        })
    return out
