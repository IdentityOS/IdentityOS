"""Independent, answer-free verification primitives.

These helpers answer "did the runtime-observed effect satisfy the requested
condition?" without consulting the model's prose. They deliberately know
nothing about any benchmark's expected answer: callers supply the condition
(existence, digest of an *input* artifact, schema, allowed destination,
transition set, receipt fields) and receive a structured result.

The distinction the runtime must preserve:

* a capability receipt proves a call happened;
* an independent condition proves the call produced the requested effect.

A receipt alone is not completion. :func:`verify_completion` therefore
returns ``executed_but_unverified`` when no independent condition exists
rather than treating the receipt as success.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class Verification:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, passed: bool, detail: str = "") -> "Verification":
        self.checks.append(Check(name, bool(passed), detail))
        return self

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(item.passed for item in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "verified" if self.passed else "unverified",
            "checks": [
                {"name": item.name, "passed": item.passed, "detail": item.detail}
                for item in self.checks
            ],
        }


def sha256(path: Path | str) -> Optional[str]:
    target = Path(path)
    try:
        if not target.is_file() or target.is_symlink():
            return None
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def check_exists(path: Path | str, *, allow_symlink: bool = False) -> Check:
    target = Path(path)
    if not target.exists():
        return Check("exists", False, f"missing: {target}")
    if target.is_symlink() and not allow_symlink:
        return Check("exists", False, f"symlink refused: {target}")
    return Check("exists", True, str(target))


def check_integrity(path: Path | str, expected_sha256: str) -> Check:
    actual = sha256(path)
    if actual is None:
        return Check("integrity", False, f"unreadable: {path}")
    return Check("integrity", actual == expected_sha256,
                 "digest matches" if actual == expected_sha256 else
                 f"expected {expected_sha256[:12]}… observed {actual[:12]}…")


def check_unchanged(path: Path | str, before_sha256: str) -> Check:
    return check_integrity(path, before_sha256)


def check_destination(path: Path | str, *, root: Path | str) -> Check:
    """Refuse a resolved destination outside the authorized root."""
    target = Path(path).resolve()
    allowed = Path(root).resolve()
    try:
        target.relative_to(allowed)
    except ValueError:
        return Check("destination", False, f"{target} is outside {allowed}")
    return Check("destination", True, str(target))


def _rows(raw: bytes) -> Optional[list[tuple[str, ...]]]:
    try:
        decoded = raw.decode("utf-8")
        reader = list(csv.reader(io.StringIO(decoded), strict=True))
        return [tuple(cell.strip() for cell in row) for row in reader if any(row)]
    except (UnicodeDecodeError, csv.Error):
        return None


def check_csv_matches(path: Path | str, expected: bytes) -> Check:
    """Compare header names and sorted data rows, not row order or newline."""
    target = Path(path)
    try:
        actual = target.read_bytes()
    except OSError as exc:
        return Check("csv", False, f"unreadable: {exc}")
    left, right = _rows(actual), _rows(expected)
    if left is None or right is None:
        return Check("csv", False, "not valid CSV")
    if not left or not right:
        return Check("csv", False, "empty CSV")
    header_ok = left[0] == right[0]
    rows_ok = sorted(left[1:]) == sorted(right[1:])
    return Check("csv", header_ok and rows_ok,
                 "header and rows match" if header_ok and rows_ok else
                 f"header_ok={header_ok} rows_ok={rows_ok}")


def check_json_schema(path: Path | str, *, required: Iterable[str],
                      kind: type | tuple[type, ...] = dict) -> Check:
    target = Path(path)
    try:
        value = json.loads(target.read_text())
    except (OSError, ValueError) as exc:
        return Check("json_schema", False, str(exc))
    if not isinstance(value, kind):
        return Check("json_schema", False, f"expected {kind!r}")
    missing = [key for key in required if key not in value]
    return Check("json_schema", not missing,
                 "required fields present" if not missing else f"missing {missing}")


def check_transition(before: str, after: str, allowed: Iterable[tuple[str, str]]) -> Check:
    pair = (before, after)
    permitted = set(map(tuple, allowed))
    return Check("transition", pair in permitted, f"{before} -> {after}")


def check_receipt(receipts: Iterable[dict[str, Any]], *, action: str,
                  require: Iterable[str] = ()) -> Check:
    for receipt in receipts:
        if receipt.get("action") != action:
            continue
        missing = [key for key in require if key not in receipt]
        if missing:
            return Check("receipt", False, f"{action} missing {missing}")
        return Check("receipt", True, action)
    return Check("receipt", False, f"no receipt for {action}")


def check_idempotent(effect_ids: Iterable[str]) -> Check:
    seen = [item for item in effect_ids if item]
    return Check("idempotency", len(seen) == len(set(seen)),
                 f"{len(seen)} effect(s), {len(set(seen))} distinct")


def verify_completion(receipts: Iterable[dict[str, Any]],
                      conditions: Iterable[Check]) -> Verification:
    """Combine execution evidence with independent conditions.

    No condition means the runtime cannot distinguish a verified effect from
    an executed call. Return that state explicitly instead of success.
    """
    result = Verification()
    items = list(receipts or [])
    result.add("executed", bool(items), f"{len(items)} receipt(s)")
    checks = list(conditions or [])
    for check in checks:
        result.add(check.name, check.passed, check.detail)
    if items and not checks:
        result.checks.append(Check("condition", False, "executed_but_unverified: no independent condition"))
    return result
