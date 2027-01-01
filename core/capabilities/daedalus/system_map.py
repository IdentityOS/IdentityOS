"""Deterministic system map for Daedalus/Engineer repo understanding.

AST-only index of an IdentityOS checkout: modules, symbols, imports,
capability skills, advertised services, tests, and doc headings.
No target code is imported or executed. Queries return bounded
evidence records (kind, name, path, line) the runtime can hand to a
model instead of relying on prompt memory.

Safety: root containment, skip VCS/venv/cache dirs, per-file size cap,
symlinks not followed outside the root.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from pathlib import Path

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules",
             ".identity_store", ".identityos"}
MAX_FILE_BYTES = 2_000_000
INDEX_VERSION = 1


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, RuntimeError):
        return False


def _iter_files(root: Path, suffix: str):
    for path in sorted(root.rglob(f"*{suffix}")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_symlink() or not _inside(root, path):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        yield path


def _module_name(root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = [p for p in rel.parts if p != "__init__"]
    return ".".join(parts)


def _git_commit(root: Path):
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10)
        sha = out.stdout.strip()
        return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def build_index(root) -> dict:
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    modules, symbols, imports, skills, services, tests = [], [], [], [], [], []
    parse_errors = []
    for path in _iter_files(root, ".py"):
        rel = str(path.relative_to(root))
        module = _module_name(root, path)
        text = path.read_text(encoding="utf-8", errors="replace")
        modules.append({"module": module, "path": rel,
                        "lines": len(text.splitlines())})
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            parse_errors.append({"path": rel, "line": exc.lineno,
                                 "error": exc.msg})
            continue
        is_test = path.name.startswith("test_") or "/tests/" in f"/{rel}"
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                symbols.append({"kind": kind, "name": node.name,
                                "module": module, "path": rel,
                                "line": node.lineno})
                if is_test and node.name.startswith("test_"):
                    tests.append({"name": node.name, "module": module,
                                  "path": rel, "line": node.lineno})
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append({"from_module": module, "path": rel,
                                    "line": node.lineno,
                                    "imports": alias.name})
            elif isinstance(node, ast.ImportFrom):
                # Resolve relative imports against the containing package
                # so who_imports does not understate package-internal use.
                package = module if path.name == "__init__.py" else \
                    module.rsplit(".", 1)[0] if "." in module else ""
                if node.level:
                    parts = package.split(".") if package else []
                    keep = max(0, len(parts) - (node.level - 1))
                    base = ".".join(parts[:keep])
                    target = ".".join(p for p in (base, node.module) if p)
                else:
                    target = node.module or ""
                if target:
                    imports.append({"from_module": module, "path": rel,
                                    "line": node.lineno,
                                    "imports": target})
                    for alias in node.names:
                        if alias.name != "*":
                            imports.append({
                                "from_module": module, "path": rel,
                                "line": node.lineno,
                                "imports": f"{target}.{alias.name}"})
            elif isinstance(node, ast.Call):
                func = node.func
                fname = func.id if isinstance(func, ast.Name) else None
                if fname == "Skill":
                    for kw in node.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant) \
                                and isinstance(kw.value.value, str):
                            skills.append({"skill": kw.value.value,
                                           "module": module, "path": rel,
                                           "line": node.lineno})
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "SERVICES" \
                            and isinstance(node.value, (ast.List, ast.Tuple)):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) \
                                    and isinstance(elt.value, str):
                                services.append({"service": elt.value,
                                                 "module": module, "path": rel,
                                                 "line": node.lineno})
    docs = []
    for path in _iter_files(root, ".md"):
        rel = str(path.relative_to(root))
        for i, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if line.startswith("#"):
                docs.append({"heading": line.lstrip("# ").strip(),
                             "path": rel, "line": i})
    return {
        "version": INDEX_VERSION,
        "root": str(root),
        "commit": _git_commit(root),
        "counts": {"modules": len(modules), "symbols": len(symbols),
                   "imports": len(imports), "skills": len(skills),
                   "services": len(services), "tests": len(tests),
                   "doc_headings": len(docs),
                   "parse_errors": len(parse_errors)},
        "modules": modules, "symbols": symbols, "imports": imports,
        "skills": skills, "services": services, "tests": tests,
        "docs": docs, "parse_errors": parse_errors,
    }


KIND_WEIGHT = {"skill": 6, "service": 6, "class": 5, "function": 5,
               "test": 2, "doc": 1}


def _score(terms, name, *fields):
    name_l = str(name).lower()
    hay = " ".join(str(f).lower() for f in fields)
    score = 0
    for term in terms:
        if term == name_l:
            score += 10
        elif term in name_l:
            score += 4
        elif term in hay:
            score += 1
    return score


def query(index: dict, text: str, limit: int = 20) -> list:
    """Ranked, bounded evidence records for a natural-language query."""
    terms = [t for t in re.split(r"[^a-z0-9_.]+", text.lower()) if len(t) > 2]
    if not terms:
        return []
    records = []
    for s in index["symbols"]:
        sc = _score(terms, s["name"], s["module"], s["path"])
        if sc:
            records.append((sc + KIND_WEIGHT[s["kind"]], {"kind": s["kind"], "name": s["name"],
                                 "path": s["path"], "line": s["line"],
                                 "detail": s["module"]}))
    for s in index["skills"]:
        sc = _score(terms, s["skill"], s["module"])
        if sc:
            records.append((sc + KIND_WEIGHT["skill"], {"kind": "skill", "name": s["skill"],
                                     "path": s["path"], "line": s["line"],
                                     "detail": s["module"]}))
    for s in index["services"]:
        sc = _score(terms, s["service"], s["module"])
        if sc:
            records.append((sc + KIND_WEIGHT["service"], {"kind": "service", "name": s["service"],
                                     "path": s["path"], "line": s["line"],
                                     "detail": s["module"]}))
    for t in index["tests"]:
        sc = _score(terms, t["name"], t["module"])
        if sc:
            records.append((sc + KIND_WEIGHT["test"], {"kind": "test", "name": t["name"],
                                 "path": t["path"], "line": t["line"],
                                 "detail": t["module"]}))
    for d in index["docs"]:
        sc = _score(terms, d["heading"], d["path"])
        if sc:
            records.append((sc + KIND_WEIGHT["doc"], {"kind": "doc", "name": d["heading"],
                                 "path": d["path"], "line": d["line"],
                                 "detail": ""}))
    records.sort(key=lambda r: (-r[0], r[1]["path"], r[1]["line"]))
    return [r for _, r in records[:limit]]


def who_imports(index: dict, module: str, limit: int = 50) -> list:
    return [i for i in index["imports"]
            if i["imports"] == module or i["imports"].startswith(module + ".")][:limit]


def tests_for(index: dict, module: str, limit: int = 50) -> list:
    """Tests that import the module or share its leaf name."""
    leaf = module.rsplit(".", 1)[-1]
    importing = {i["from_module"] for i in who_imports(index, module, 10000)}
    return [t for t in index["tests"]
            if t["module"] in importing or leaf in t["module"]][:limit]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--query")
    parser.add_argument("--who-imports")
    parser.add_argument("--tests-for")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    index = build_index(args.root)
    if args.query:
        print(json.dumps(query(index, args.query, args.limit), indent=1))
    elif args.who_imports:
        print(json.dumps(who_imports(index, args.who_imports, args.limit), indent=1))
    elif args.tests_for:
        print(json.dumps(tests_for(index, args.tests_for, args.limit), indent=1))
    else:
        print(json.dumps({"commit": index["commit"],
                          "counts": index["counts"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
