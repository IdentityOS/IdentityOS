from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.capabilities.base import Capability, Skill, object_schema
from core.capabilities.registry import register
from core.capabilities.result import CapabilityResult

from .thinking_engine import ThinkingEngine, Thought, load_memory, save_memory, record_recommendation, record_pr_review, summarize_recommendation_follow_through  # noqa: F401
from . import repo_knowledge as _rk
from . import system_map as _system_map


DAEDALUS_VERSION = "1.0.0"
DAEDALUS_AUTHOR = "Daedalus"


def _technical_debt_marker(line: str) -> Optional[str]:
    """Find a standalone debt marker in comment text outside quoted strings."""
    comment = _comment_text(line)
    if comment is None:
        return None
    marker = re.search(
        r"\b(TODO|FIXME|HACK|XXX|TEMP|TEMPORARY|WORKAROUND)\b",
        comment,
        re.IGNORECASE,
    )
    return marker.group(1).upper() if marker else None


def _comment_text(line: str) -> Optional[str]:
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in {"'", '"', "`"}:
            quote = char
            continue
        for delimiter in ("#", "//", "/*", "--"):
            if line.startswith(delimiter, index):
                return line[index + len(delimiter):]
    return None


# =========================================================================
# Architecture Analysis Capability
# =========================================================================

_ARCHITECTURE_LAYERS = {
    "runtime": "runtime/",
    "prometheus": "core/prometheus/",
    "identitybench": "identitybench/",
    "atlas": "identitybench/atlas/",
    "core": "core/",
    "cli": "cli/",
    "registry": "registry/",
}

_IMPORT_PATTERNS = [
    ("runtime/", "runtime/", "Runtime imports another runtime module"),
]


@register
class ArchitectureAnalysisCapability(Capability):
    id = "architecture_analysis"
    name = "Architecture Analysis"
    version = DAEDALUS_VERSION
    author = DAEDALUS_AUTHOR
    license = "Apache-2.0"
    homepage = "https://github.com/IdentityOS/IdentityOS"
    description = "Analyze codebase architecture, detect coupling, evaluate layer separation, identify weaknesses"
    permissions = ["public"]

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.architecture_analysis", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.architecture_analysis")

    def prompts(self, identity_id: str) -> list[str]:
        return [
            "## Architecture Analysis",
            "Ground repo claims in architecture_analysis.repo_context evidence (system map + knowledge cards, file:line). Unknown evidence means UNKNOWN, never invented architecture.",
        ]

    _SKILLS = [
        Skill(name="architecture_analysis.analyze_module", description="Analyze a specific module or package for architectural health", permission="public", input_schema=object_schema({"module_name": {"type": "string"}}), verification_params={"module_name": "core/capabilities/base.py"}),
        Skill(name="architecture_analysis.detect_coupling", description="Detect tight coupling between layers or modules", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="architecture_analysis.evaluate_separation", description="Evaluate whether layers are properly separated with clean interfaces", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="architecture_analysis.identify_weaknesses", description="Identify architectural weaknesses with evidence and recommended improvements", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="architecture_analysis.produce_report", description="Produce comprehensive architecture health report", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="architecture_analysis.repo_context", description="Retrieve grounded repo evidence (system map + knowledge cards) for a question, within a token budget", permission="public", input_schema=object_schema({"question": {"type": "string"}}), verification_params={"question": "What is the north star and how does memory recall work?"}),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        t0 = time.monotonic()
        try:
            dispatch = {
                "architecture_analysis.analyze_module": self._analyze_module,
                "architecture_analysis.detect_coupling": self._detect_coupling,
                "architecture_analysis.evaluate_separation": self._evaluate_separation,
                "architecture_analysis.identify_weaknesses": self._identify_weaknesses,
                "architecture_analysis.produce_report": self._produce_report,
                "architecture_analysis.repo_context": self._repo_context,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("architecture_analysis", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("architecture_analysis", skill_name, data, source="local analysis", duration_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("architecture_analysis", skill_name, type(e).__name__, str(e), duration_ms=(time.monotonic() - t0) * 1000)

    def _find_module_path(self, module_name: str) -> Optional[Path]:
        root = _rk.repo_root()
        candidates = [
            module_name,
            module_name.replace(".", "/"),
            module_name.replace(".", "/") + ".py",
            "core/" + module_name.replace(".", "/"),
            "core/" + module_name.replace(".", "/") + ".py",
            "identitybench/" + module_name.replace(".", "/"),
            "runtime/" + module_name.replace(".", "/"),
        ]
        for cand in candidates:
            resolved = _rk.resolve_inside(root, cand)
            if resolved is not None and resolved.exists() and (
                    resolved.is_dir() or resolved.suffix == ".py"):
                return resolved
        return None

    def _repo_context(self, question: str = "", **kwargs: Any) -> Dict[str, Any]:
        if not question.strip():
            return {"error": "question required", "verdict": "UNKNOWN"}
        return _rk.build_repo_context(question)

    def _analyze_module(self, module_name: str = "", **kwargs: Any) -> Dict[str, Any]:
        root = _rk.repo_root()
        path = self._find_module_path(module_name) if module_name else root
        if path is None:
            return {"error": f"Module '{module_name}' not found inside repository "
                              f"(path escapes are rejected)", "module": module_name}
        files = list(_rk.iter_repo_py(root, path)) if path.is_dir() else [path]
        total_lines = class_count = func_count = parse_errors = 0
        imports: List[str] = []
        for f in files:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
                total_lines += len(text.splitlines())
                tree = ast.parse(text)
            except (SyntaxError, OSError):
                parse_errors += 1
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    class_count += 1
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_count += 1
                elif isinstance(node, ast.Import):
                    imports.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
        try:
            rel = str(path.relative_to(root))
        except ValueError:
            rel = str(path)
        return {
            "module": rel, "files": len(files), "total_lines": total_lines,
            "classes": class_count, "functions": func_count,
            "parse_errors": parse_errors,
            "unique_imports": len(set(imports)),
            "imports": sorted(set(imports))[:20],
        }

    def _detect_coupling(self, **kwargs: Any) -> Dict[str, Any]:
        return _rk.scan_coupling(_rk.repo_root())

    def _evaluate_separation(self, **kwargs: Any) -> Dict[str, Any]:
        root = _rk.repo_root()
        # Longest prefix first so atlas/prometheus are not shadowed.
        layers = sorted(_ARCHITECTURE_LAYERS.items(),
                        key=lambda kv: -len(kv[1]))
        layer_files: Dict[str, int] = {}
        for name, prefix in layers:
            path = root / prefix
            if path.exists():
                layer_files[name] = len(list(_rk.iter_repo_py(root, path)))
        scan = _rk.scan_coupling(root)
        violations = scan["coupling_issues"]
        return {
            "layer_file_counts": layer_files,
            "cross_layer_imports": [
                f"{v['file']}:{v['line']} imports {v['target']}"
                for v in violations[:15]],
            "total_cross_imports": scan["total_findings"],
            "allowed_cross_layer_imports": scan["allowed_cross_layer_imports"],
            "separation_verdict": (
                "violations" if scan["total_findings"] else "clean"),
        }

    def _identify_weaknesses(self, **kwargs: Any) -> Dict[str, Any]:
        root = _rk.repo_root()
        weaknesses: List[Dict[str, Any]] = []
        for f in _rk.iter_repo_py(root):
            rel = str(f.relative_to(root))
            if rel.startswith("tests/"):
                continue
            count = 0
            try:
                for line in f.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                    if _technical_debt_marker(line):
                        count += 1
            except OSError:
                continue
            if count:
                weaknesses.append({"file": rel, "type": "debt_marker",
                                   "count": count})
        return {
            "total_weaknesses": len(weaknesses),
            "items": sorted(weaknesses, key=lambda x: -x["count"])[:20],
            "recommendation": "Debt markers in comments only; strings and "
                              "identifiers are not counted.",
        }

    def _produce_report(self, **kwargs: Any) -> Dict[str, Any]:
        module_analysis = self._analyze_module()
        coupling = self._detect_coupling()
        separation = self._evaluate_separation()
        weaknesses = self._identify_weaknesses()
        return {
            "summary": f"Module analysis: {module_analysis['files']} files, {module_analysis['total_lines']} lines. "
                       f"Forbidden-import findings: {coupling['total_findings']} "
                       f"(allowed cross-layer: {coupling['allowed_cross_layer_imports']}). "
                       f"Debt-marker files: {weaknesses['total_weaknesses']}.",
            "module_analysis": module_analysis,
            "coupling": coupling,
            "layer_separation": separation,
            "weaknesses": weaknesses,
        }


# =========================================================================
# Code Review Capability
# =========================================================================

@register
class CodeReviewCapability(Capability):
    id = "code_review"
    name = "Code Review"
    version = DAEDALUS_VERSION
    author = DAEDALUS_AUTHOR
    license = "Apache-2.0"
    homepage = "https://github.com/IdentityOS/IdentityOS"
    description = "Review PRs with architectural perspective, detect regressions, verify separation, assess readiness"
    permissions = ["public"]

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.code_review", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.code_review")

    def prompts(self, identity_id: str) -> list[str]:
        return [
            "## Code Review",
            "Review from diff evidence only. Unknown is not clean: no diff or no test evidence means UNKNOWN, not READY.",
        ]

    _SKILLS = [
        Skill(name="code_review.review_pr", description="Review a pull request with architectural perspective", permission="public", input_schema=object_schema({"diff_path": {"type": "string"}, "title": {"type": "string"}}), verification_params={}),
        Skill(name="code_review.check_regressions", description="Check a diff for regression-risk signals (removed tests/assertions/public API, skipped tests). No diff means UNKNOWN, not clean.", permission="public", input_schema=object_schema({"diff_path": {"type": "string"}}), verification_params={}),
        Skill(name="code_review.verify_separation", description="Verify layer separation is maintained after a change", permission="public", input_schema=object_schema({"diff_path": {"type": "string"}}), verification_params={}),
        Skill(name="code_review.detect_technical_debt", description="Detect technical debt introduced or addressed by a change", permission="public", input_schema=object_schema({"diff_path": {"type": "string"}}), verification_params={}),
        Skill(name="code_review.assess_readiness", description="Assess whether a PR is ready for merge or needs changes", permission="public", input_schema=object_schema({"diff_path": {"type": "string"}}), verification_params={}),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        t0 = time.monotonic()
        try:
            dispatch = {
                "code_review.review_pr": self._review_pr,
                "code_review.check_regressions": self._check_regressions,
                "code_review.verify_separation": self._verify_separation,
                "code_review.detect_technical_debt": self._detect_technical_debt,
                "code_review.assess_readiness": self._assess_readiness,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("code_review", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("code_review", skill_name, data, source="local analysis", duration_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("code_review", skill_name, type(e).__name__, str(e), duration_ms=(time.monotonic() - t0) * 1000)

    def _load_diff(self, diff_path: str):
        return _rk.read_diff_inside(_rk.repo_root(), diff_path)

    def _review_pr(self, diff_path: str = "", title: str = "", **kwargs: Any) -> Dict[str, Any]:
        diff_text, error = self._load_diff(diff_path)
        if diff_text is None:
            return {"title": title, "verdict": "UNKNOWN",
                    "reason": error,
                    "review_notes": ["No readable diff inside the repository; "
                                     "a review without diff evidence would be invented."]}
        files = _rk.parse_diff(diff_text)
        changes = {
            "files_changed": len(files),
            "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files),
            "paths": [f["path"] for f in files],
        }
        signals = _rk.regression_signals(files)
        violations = _rk.separation_violations(files)
        try:
            impact = _rk.impact_analysis(
                _rk.repo_root(), [f["path"] for f in files])
        except Exception as exc:
            impact = [{"error": f"impact unavailable: {exc}"}]
        return {
            "title": title,
            "diff_stats": changes,
            "regression_signals": signals,
            "separation_violations": violations,
            "impact": impact,
            "review_notes": [
                "Findings above are deterministic diff evidence.",
                "Model interpretation remains advisory until verified by tests/checks.",
            ],
            "verdict": "NEEDS_WORK" if (signals or violations) else "PENDING_CHECKS",
        }

    def _check_regressions(self, diff_path: str = "", **kwargs: Any) -> Dict[str, Any]:
        if not diff_path:
            # Backward-compatible no_data status, but explicitly not clean.
            return {
                "status": "no_data",
                "verdict": "UNKNOWN",
                "clean": False,
                "regressions": [],
                "benchmark_status": "No diff supplied; regression state is "
                                    "unknown, not clean. Supply diff_path.",
            }
        diff_text, error = self._load_diff(diff_path)
        if diff_text is None:
            return {"status": "unknown", "verdict": "UNKNOWN", "clean": False,
                    "regressions": [], "reason": error}
        files = _rk.parse_diff(diff_text)
        signals = _rk.regression_signals(files)
        return {
            "status": "signals_found" if signals else "no_signals",
            "verdict": "NEEDS_WORK" if signals else "NO_STATIC_SIGNALS",
            "clean": False,  # static absence of signals never proves safety
            "regressions": signals,
            "benchmark_status": (
                f"{len(signals)} static regression-risk signal(s); "
                "running the affected tests is still required."
                if signals else
                "No static regression signals in diff; this does not "
                "prove no regression. Run affected tests."),
        }

    def _verify_separation(self, diff_path: str = "", **kwargs: Any) -> Dict[str, Any]:
        diff_text, error = self._load_diff(diff_path)
        if diff_text is None:
            return {"violations": [], "verdict": "UNKNOWN", "reason": error}
        violations = _rk.separation_violations(_rk.parse_diff(diff_text))
        return {
            "violations": violations,
            "verdict": "violations found" if violations else "clean",
        }

    def _detect_technical_debt(self, diff_path: str = "", **kwargs: Any) -> Dict[str, Any]:
        diff_text, error = self._load_diff(diff_path)
        if diff_text is None:
            return {"technical_debt_introduced": 0, "items": [],
                    "verdict": "UNKNOWN", "reason": error,
                    "recommendation": "No diff evidence; debt state unknown."}
        findings = []
        for f in _rk.parse_diff(diff_text):
            for line in f["added_lines"]:
                marker = _technical_debt_marker(line)
                if marker:
                    findings.append({"type": marker, "file": f["path"],
                                     "line": line.strip()})
        return {
            "technical_debt_introduced": len(findings),
            "items": findings[:10],
            "verdict": "debt_introduced" if findings else "clean",
            "recommendation": "Address technical debt markers before merging" if findings else "No new technical debt introduced",
        }

    def _assess_readiness(self, diff_path: str = "", **kwargs: Any) -> Dict[str, Any]:
        """READY requires positive evidence, not absence of TODOs.

        Evidence required: readable non-empty diff, no separation
        violations, no regression signals, no new debt markers, and
        test evidence (test files changed, or docs-only change).
        Anything missing is UNKNOWN or NEEDS_WORK, never READY.
        """
        diff_text, error = self._load_diff(diff_path)
        if diff_text is None:
            return {"ready": False, "blockers": [error],
                    "readiness_verdict": "UNKNOWN"}
        files = _rk.parse_diff(diff_text)
        if not files:
            return {"ready": False, "blockers": ["empty diff: nothing to assess"],
                    "readiness_verdict": "UNKNOWN"}
        blockers: List[str] = []
        for v in _rk.separation_violations(files):
            blockers.append(f"{v['file']}: {v['message']} ({v['target']})")
        for s in _rk.regression_signals(files):
            blockers.append(f"{s['file']}: {s['detail']}")
        debt = self._detect_technical_debt(diff_path=diff_path)
        if debt.get("technical_debt_introduced", 0) > 0:
            blockers.append(
                f"{debt['technical_debt_introduced']} technical debt marker(s) introduced")
        source_changed = [f["path"] for f in files
                          if f["path"].endswith(".py")
                          and not f["path"].startswith("tests/")
                          and "/tests/" not in f"/{f['path']}"
                          and not f.get("is_deleted")]
        tests_changed = [f["path"] for f in files
                         if f["path"].startswith("tests/")
                         or Path(f["path"]).name.startswith("test_")]
        if source_changed and not tests_changed:
            blockers.append(
                "source changed with no test files in diff: "
                + ", ".join(source_changed[:5])
                + " (test evidence required; candidate tests via impact analysis)")
        return {
            "ready": len(blockers) == 0,
            "blockers": blockers,
            "evidence": {
                "files_changed": len(files),
                "source_changed": source_changed,
                "tests_changed": tests_changed,
            },
            "readiness_verdict": "READY" if not blockers else "NEEDS_WORK",
        }


# =========================================================================
# Changelog Generator Capability
# =========================================================================

@register
class ChangelogGenCapability(Capability):
    id = "changelog_gen"
    name = "Changelog Generator"
    version = DAEDALUS_VERSION
    author = DAEDALUS_AUTHOR
    license = "Apache-2.0"
    homepage = "https://github.com/IdentityOS/IdentityOS"
    description = "Generate structured changelogs from git history, detect breaking changes, format releases"
    permissions = ["public"]

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.changelog_gen", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.changelog_gen")

    def prompts(self, identity_id: str) -> list[str]:
        return ["## Changelog Generator", "Generate changelogs from git history only; do not invent commits."]

    _SKILLS = [
        Skill(name="changelog_gen.generate", description="Generate changelog from git history between two refs", permission="public", input_schema=object_schema({"from_ref": {"type": "string"}, "to_ref": {"type": "string"}}), verification_params={"from_ref": "HEAD", "to_ref": "HEAD"}),
        Skill(name="changelog_gen.detect_breaking", description="Detect breaking changes from commit history", permission="public", input_schema=object_schema({"from_ref": {"type": "string"}, "to_ref": {"type": "string"}}), verification_params={"from_ref": "HEAD", "to_ref": "HEAD"}),
        Skill(name="changelog_gen.categorize", description="Categorize changes by type (feat, fix, refactor, etc.)", permission="public", input_schema=object_schema({"from_ref": {"type": "string"}, "to_ref": {"type": "string"}}), verification_params={"from_ref": "HEAD", "to_ref": "HEAD"}),
        Skill(name="changelog_gen.format_release", description="Format changelog for a specific release version", permission="public", input_schema=object_schema({"version": {"type": "string"}, "from_ref": {"type": "string"}, "to_ref": {"type": "string"}}), verification_params={"version": "0.0.0", "from_ref": "HEAD", "to_ref": "HEAD"}),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        t0 = time.monotonic()
        try:
            dispatch = {
                "changelog_gen.generate": self._generate,
                "changelog_gen.detect_breaking": self._detect_breaking,
                "changelog_gen.categorize": self._categorize,
                "changelog_gen.format_release": self._format_release,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("changelog_gen", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("changelog_gen", skill_name, data, source="git history", duration_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("changelog_gen", skill_name, type(e).__name__, str(e), duration_ms=(time.monotonic() - t0) * 1000)

    def _run_git(self, cmd: List[str]) -> str:
        # Reject option-like refs so caller input cannot become git flags.
        for arg in cmd:
            if arg.startswith("-") and arg not in ("log", "--oneline", "--no-decorate"):
                return ""
            if ".." in arg:
                for ref in arg.split(".."):
                    if ref and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/\-]*", ref):
                        return ""
        try:
            return subprocess.check_output(["git"] + cmd, stderr=subprocess.STDOUT, text=True).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return ""

    def _commit_subjects(self, from_ref: str, to_ref: str) -> List[str]:
        log = self._run_git(["log", f"{from_ref}..{to_ref}",
                             "--format=%s", "--no-decorate"])
        return [l.strip() for l in log.split("\n") if l.strip()] if log else []

    def _generate(self, from_ref: str = "HEAD~10", to_ref: str = "HEAD", **kwargs: Any) -> Dict[str, Any]:
        commits = self._commit_subjects(from_ref, to_ref)
        return {"from": from_ref, "to": to_ref, "commits": commits[:50],
                "total": len(commits),
                "categories": self._categorize(from_ref, to_ref)}

    def _detect_breaking(self, from_ref: str = "HEAD~10", to_ref: str = "HEAD", **kwargs: Any) -> Dict[str, Any]:
        subjects = self._commit_subjects(from_ref, to_ref)
        breaking = [s for s in subjects
                    if re.match(r"\w+(\([^)]*\))?!:", s)
                    or "BREAKING CHANGE" in s.upper()]
        return {"breaking_changes": breaking, "total": len(breaking)}

    def _categorize(self, from_ref: str = "HEAD~10", to_ref: str = "HEAD", **kwargs: Any) -> Dict[str, List[str]]:
        categories: Dict[str, List[str]] = {"feat": [], "fix": [], "refactor": [], "docs": [], "test": [], "chore": [], "other": []}
        for subject in self._commit_subjects(from_ref, to_ref):
            m = re.match(r"(feat|fix|refactor|docs|test|chore)(\([^)]*\))?!?:", subject.lower())
            categories[m.group(1) if m else "other"].append(subject)
        return categories

    def _format_release(self, version: str = "0.0.0", from_ref: str = "HEAD~10", to_ref: str = "HEAD", **kwargs: Any) -> str:
        cats = self._categorize(from_ref=from_ref, to_ref=to_ref)
        lines = [f"## [{version}]", ""]
        for category, commits in cats.items():
            if commits:
                lines.append(f"### {category.capitalize()}")
                for c in commits:
                    lines.append(f"- {c}")
                lines.append("")
        return "\n".join(lines)


# =========================================================================
# Repository Health Capability
# =========================================================================

@register
class RepoHealthCapability(Capability):
    id = "repo_health"
    name = "Repository Health"
    version = DAEDALUS_VERSION
    author = DAEDALUS_AUTHOR
    license = "Apache-2.0"
    homepage = "https://github.com/IdentityOS/IdentityOS"
    description = "Report measured repository counts; coverage, reliability, freshness, and benchmark trend are UNKNOWN without evidence"
    permissions = ["public"]

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.repo_health", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.repo_health")

    def prompts(self, identity_id: str) -> list[str]:
        return ["## Repository Health", "Report measured health only; absent benchmark data is no_data, not healthy."]

    _SKILLS = [
        Skill(name="repo_health.assess_code_quality", description="Assess code quality metrics from repository analysis", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="repo_health.check_test_health", description="Count test files; coverage and reliability are UNKNOWN without run evidence", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="repo_health.evaluate_documentation", description="Count documentation files; freshness and completeness are UNKNOWN without review evidence", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="repo_health.analyze_benchmark_trend", description="Analyze IdentityBench benchmark trends over time", permission="public", input_schema=object_schema()),
        Skill(name="repo_health.produce_report", description="Produce measured repository counts with explicit UNKNOWN fields", permission="public", input_schema=object_schema()),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        t0 = time.monotonic()
        try:
            dispatch = {
                "repo_health.assess_code_quality": self._assess_code_quality,
                "repo_health.check_test_health": self._check_test_health,
                "repo_health.evaluate_documentation": self._evaluate_documentation,
                "repo_health.analyze_benchmark_trend": self._analyze_benchmark_trend,
                "repo_health.produce_report": self._produce_report,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("repo_health", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("repo_health", skill_name, data, source="local analysis", duration_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("repo_health", skill_name, type(e).__name__, str(e), duration_ms=(time.monotonic() - t0) * 1000)

    def _assess_code_quality(self, **kwargs: Any) -> Dict[str, Any]:
        base = _rk.repo_root()
        py_files = [f for f in _rk.iter_repo_py(base)
                    if not str(f.relative_to(base)).startswith("tests/")]
        total = len(py_files)
        total_lines = 0
        definitions = 0
        has_docstring = 0
        parse_errors = 0
        for f in py_files:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
                total_lines += len(text.splitlines())
                tree = ast.parse(text)
            except (SyntaxError, OSError):
                parse_errors += 1
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
                    definitions += 1
                    if ast.get_docstring(node):
                        has_docstring += 1
        coverage = round(has_docstring / max(definitions, 1) * 100, 1)
        return {
            "python_files": total,
            "total_lines": total_lines,
            "definitions": definitions,
            "parse_errors": parse_errors,
            "docstring_coverage": coverage,
            "quality_verdict": "good" if coverage > 30 else "needs improvement",
        }

    def _check_test_health(self, **kwargs: Any) -> Dict[str, Any]:
        base = _rk.repo_root()
        all_py = list(_rk.iter_repo_py(base))
        test_files = [f for f in all_py
                      if str(f.relative_to(base)).startswith("tests/test_")]
        source_excluding_tests = [f for f in all_py
                                  if not str(f.relative_to(base)).startswith("tests/")]
        return {
            "test_files": len(test_files),
            "source_files": len(source_excluding_tests),
            "test_ratio": round(len(test_files) / max(len(source_excluding_tests), 1), 2),
            "coverage": "UNKNOWN: no coverage report supplied",
            "reliability": "UNKNOWN: no test-run history supplied",
        }

    def _evaluate_documentation(self, **kwargs: Any) -> Dict[str, Any]:
        base = _rk.repo_root()
        doc_files = [f for f in base.rglob("*.md")
                     if not any(part in _rk.SKIP_DIRS
                                for part in f.relative_to(base).parts)]
        docs_dir = base / "docs"
        arch_docs = list(docs_dir.rglob("*.md")) if docs_dir.exists() else []
        return {
            "total_markdown_files": len(doc_files),
            "architecture_docs": len(arch_docs),
            "readme_exists": (base / "README.md").exists(),
            "freshness": "UNKNOWN: file counts do not establish freshness",
            "completeness": "UNKNOWN: file counts do not establish completeness",
        }

    def _analyze_benchmark_trend(self, **kwargs: Any) -> Dict[str, Any]:
        bench_dir = _rk.repo_root() / ".identitybench"
        if not bench_dir.exists():
            return {"trend_files_found": 0, "status": "no_data",
                    "trend": "UNKNOWN: no benchmark trend data supplied"}
        trend_files = sorted(bench_dir.rglob("*trend*.json"))
        series: Dict[str, List[float]] = {}
        parsed_files = 0
        for trend_file in trend_files:
            try:
                data = json.loads(trend_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            rows = data if isinstance(data, list) else [data]
            file_parsed = False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                scores = row.get("category_scores") \
                    if isinstance(row.get("category_scores"), dict) else row
                for key, value in scores.items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        series.setdefault(str(key), []).append(float(value))
                        file_parsed = True
            parsed_files += int(file_parsed)
        trends = {}
        for key, values in sorted(series.items()):
            if len(values) >= 2:
                delta = values[-1] - values[0]
                trends[key] = {
                    "points": len(values), "first": values[0],
                    "last": values[-1], "delta": delta,
                    "direction": "improving" if delta > 0 else
                    "declining" if delta < 0 else "stable",
                }
        if not trends:
            return {"trend_files_found": len(trend_files),
                    "parsed_files": parsed_files, "status": "no_trend_data",
                    "trend": "UNKNOWN: fewer than two numeric points per metric"}
        return {"trend_files_found": len(trend_files),
                "parsed_files": parsed_files, "status": "available",
                "trends": trends}

    def _produce_report(self, **kwargs: Any) -> Dict[str, Any]:
        code = self._assess_code_quality()
        tests = self._check_test_health()
        docs = self._evaluate_documentation()
        bench = self._analyze_benchmark_trend()
        return {"code_quality": code, "test_health": tests, "documentation": docs, "benchmark_trends": bench}


# =========================================================================
# Dependency Graph Capability
# =========================================================================

@register
class DependencyGraphCapability(Capability):
    id = "dependency_graph"
    name = "Dependency Graph"
    version = DAEDALUS_VERSION
    author = DAEDALUS_AUTHOR
    license = "Apache-2.0"
    homepage = "https://github.com/IdentityOS/IdentityOS"
    description = "Analyze AST module imports, detect transitive import cycles, list declared capability dependencies as text"
    permissions = ["public"]

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.dependency_graph", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.dependency_graph")

    def prompts(self, identity_id: str) -> list[str]:
        return ["## Dependency Graph", "Dependency claims come from the AST system map with file:line evidence."]

    _SKILLS = [
        Skill(name="dependency_graph.analyze_module_deps", description="Analyze import dependencies for a specific module", permission="public", input_schema=object_schema({"module_path": {"type": "string"}}), verification_params={"module_path": "core/capabilities/base.py"}),
        Skill(name="dependency_graph.detect_cycles", description="Detect circular dependencies in the codebase", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="dependency_graph.map_capability_deps", description="Map dependencies between capabilities", permission="public", input_schema=object_schema(), verification_params={}),
        Skill(name="dependency_graph.visualize", description="Generate a text list of capabilities and declared dependencies", permission="public", input_schema=object_schema({"format": {"type": "string", "enum": ["text"]}}), verification_params={"format": "text"}),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        t0 = time.monotonic()
        try:
            dispatch = {
                "dependency_graph.analyze_module_deps": self._analyze_module_deps,
                "dependency_graph.detect_cycles": self._detect_cycles,
                "dependency_graph.map_capability_deps": self._map_capability_deps,
                "dependency_graph.visualize": self._visualize,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("dependency_graph", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("dependency_graph", skill_name, data, source="static analysis", duration_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("dependency_graph", skill_name, type(e).__name__, str(e), duration_ms=(time.monotonic() - t0) * 1000)

    def _analyze_module_deps(self, module_path: str = "", **kwargs: Any) -> Dict[str, Any]:
        base = _rk.repo_root()
        target = _rk.resolve_inside(base, module_path) if module_path else base
        if target is None:
            return {"error": f"Path '{module_path}' escapes repository root"}
        if not target.exists():
            return {"error": f"Path '{module_path}' not found"}
        imports: Dict[str, List[str]] = {}
        for f in (_rk.iter_repo_py(base, target) if target.is_dir() else [target]):
            try:
                text = f.read_text()
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        if node.module:
                            for alias in node.names:
                                imports.setdefault(str(f.relative_to(base)), []).append(f"{node.module}.{alias.name}")
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.setdefault(str(f.relative_to(base)), []).append(alias.name)
            except Exception:
                pass
        return {"files": len(imports), "dependencies": imports}

    def _detect_cycles(self, **kwargs: Any) -> Dict[str, Any]:
        """Transitive import cycles as strongly connected components.

        Edges come from the AST system map (relative imports resolved).
        An import target is mapped to the longest known module prefix,
        so ``core.identity.Identity`` maps to ``core.identity`` only
        when that module exists. Substring matches never create edges.
        """
        index = _system_map.build_index(_rk.repo_root())
        known = {m["module"] for m in index["modules"] if m["module"]}
        graph: Dict[str, set] = {m: set() for m in known}
        evidence: Dict[tuple, Dict[str, Any]] = {}
        for record in index["imports"]:
            source = record["from_module"]
            target = record["imports"]
            while target and target not in known:
                target = target.rsplit(".", 1)[0] if "." in target else ""
            if source in known and target:
                graph[source].add(target)
                evidence.setdefault((source, target), {
                    "from": source, "to": target,
                    "path": record["path"], "line": record["line"]})
        # Iterative Tarjan SCC (no recursion limit on large repos).
        counter = [0]
        indices: Dict[str, int] = {}
        lowlink: Dict[str, int] = {}
        stack: List[str] = []
        on_stack = set()
        components = []
        for root in sorted(graph):
            if root in indices:
                continue
            work = [(root, iter(sorted(graph[root])))]
            indices[root] = lowlink[root] = counter[0]; counter[0] += 1
            stack.append(root); on_stack.add(root)
            while work:
                node, neighbors = work[-1]
                advanced = False
                for neighbor in neighbors:
                    if neighbor not in indices:
                        indices[neighbor] = lowlink[neighbor] = counter[0]
                        counter[0] += 1
                        stack.append(neighbor); on_stack.add(neighbor)
                        work.append((neighbor, iter(sorted(graph[neighbor]))))
                        advanced = True
                        break
                    if neighbor in on_stack:
                        lowlink[node] = min(lowlink[node], indices[neighbor])
                if advanced:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    component = []
                    while True:
                        member = stack.pop(); on_stack.discard(member)
                        component.append(member)
                        if member == node:
                            break
                    if len(component) > 1 or node in graph[node]:
                        components.append(sorted(component))
        cycles = []
        for component in sorted(components):
            members = set(component)
            cycles.append({
                "modules": component,
                "evidence": [evidence[(a, b)] for a in component
                             for b in sorted(graph[a] & members)
                             if (a, b) in evidence][:20],
            })
        return {"cycles_found": len(cycles), "cycles": cycles[:20],
                "modules_scanned": len(known),
                "method": "AST import graph strongly connected components",
                "recommendation": "Review each component; package __init__ "
                                  "re-export cycles may be benign"}

    def _map_capability_deps(self, **kwargs: Any) -> Dict[str, Any]:
        registry_path = _rk.repo_root() / "registry" / "capabilities"
        if not registry_path.exists():
            return {"error": "Registry path not found"}
        caps = {}
        for cap_dir in registry_path.iterdir():
            manifest_path = cap_dir / "manifest.json"
            if manifest_path.exists():
                try:
                    data = json.loads(manifest_path.read_text())
                    declared = data.get("dependencies")
                    caps[data["id"]] = {
                        "name": data.get("name", ""),
                        "skills": len(data.get("skills", [])),
                        "permissions": data.get("permissions", {}),
                        "dependencies": declared if isinstance(declared, list) else [],
                        "dependency_status": "declared" if isinstance(declared, list)
                        else "UNKNOWN: manifest declares no dependencies field",
                    }
                except Exception:
                    pass
        return {"capabilities": caps, "total": len(caps)}

    def _visualize(self, format: str = "text", **kwargs: Any) -> str:
        deps = self._map_capability_deps()
        caps = deps.get("capabilities", {})
        if not caps:
            return "No capabilities found in registry."
        lines = ["Capability Dependency Map", "=" * 40, ""]
        for cap_id, info in sorted(caps.items()):
            deps = ", ".join(str(d) for d in info.get("dependencies", [])) or "none declared"
            lines.append(f"  {cap_id:25s}  {info['name'][:30]:30s}  "
                         f"{info['skills']} skills  deps: {deps}")
        return "\n".join(lines)
