"""Paired-runner persistence, validation and incomplete-cohort accounting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks import augmentation


def _arm(success: bool, *, seconds: float = 1.0, tokens: int = 10) -> dict:
    return {"success": success, "seconds": seconds, "provider_calls": 1,
            "token_usage": tokens, "error": None}


def _case(case_id: str, family: str = "arithmetic") -> dict:
    return {"id": case_id, "family": family, "setup": [], "question": "q",
            "expected": "a", "restart": family == "restart"}


def _write_run(path: Path, *, arms: list[str], cases: list[dict],
               records: list[dict], digest: str = "d" * 64) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pairs").mkdir()
    manifest = {
        "model": "fixture", "model_digest": digest, "commit": "abc",
        "seed": 1, "per_family": len(cases), "timeout": 10, "cases": cases,
        "configuration": {"host": "local", "arms": arms},
    }
    (path / "manifest.json").write_text(json.dumps(manifest))
    for record in records:
        (path / "pairs" / (record["case_id"] + ".json")).write_text(json.dumps(record))


def test_incomplete_cohort_is_reported_without_dropping_completed_pairs(tmp_path):
    cases = [_case("a-1"), _case("a-2"), _case("a-3")]
    first = {"case_id": "a-1", "family": "arithmetic", "model_digest": "d" * 64,
             "arms": {arm: _arm(True) for arm in augmentation.ARMS}}
    _write_run(tmp_path, arms=list(augmentation.ARMS), cases=cases, records=[first])

    summary = augmentation.analyze(tmp_path)
    assert summary["planned"] == 3
    assert summary["completed"] == 1
    assert summary["complete"] is False
    assert summary["comparisons"]["bare_to_adaptive"]["n"] == 1


def test_legacy_five_arm_manifest_still_validates(tmp_path):
    arms = ["bare", "harness", "idos", "idos_compact", "idos_augmented"]
    case = _case("a-1")
    record = {"case_id": "a-1", "family": "arithmetic", "model_digest": "d" * 64,
              "arms": {arm: _arm(arm == "idos") for arm in arms}}
    _write_run(tmp_path, arms=arms, cases=[case], records=[record])

    summary = augmentation.analyze(tmp_path)
    assert summary["complete"] is True
    assert summary["comparisons"]["bare_to_standard"]["wins"] == 1
    # An arm absent from the manifest has no paired sample, not a crash.
    assert summary["comparisons"]["bare_to_adaptive"]["n"] == 0


def test_duplicate_or_foreign_pair_records_are_rejected(tmp_path):
    cases = [_case("a-1"), _case("a-2")]
    record = {"case_id": "a-1", "family": "arithmetic", "model_digest": "d" * 64,
              "arms": {arm: _arm(True) for arm in augmentation.ARMS}}
    _write_run(tmp_path, arms=list(augmentation.ARMS), cases=cases, records=[record])
    (tmp_path / "pairs" / "a-1-copy.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="duplicate or foreign"):
        augmentation.analyze(tmp_path)


def test_mismatched_model_digest_is_rejected(tmp_path):
    case = _case("a-1")
    record = {"case_id": "a-1", "family": "arithmetic", "model_digest": "e" * 64,
              "arms": {arm: _arm(True) for arm in augmentation.ARMS}}
    _write_run(tmp_path, arms=list(augmentation.ARMS), cases=[case], records=[record])
    with pytest.raises(ValueError, match="mismatched model digest"):
        augmentation.analyze(tmp_path)


def test_adaptive_arm_is_part_of_the_seeded_manifest():
    import inspect

    assert "idos_adaptive" in augmentation.ARMS
    source = inspect.getsource(augmentation.main)
    assert "manifest[\"cases\"]" in source and "not (path/\"pairs\"" in source
