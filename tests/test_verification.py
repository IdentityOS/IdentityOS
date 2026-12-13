"""Independent verification primitives never treat a receipt as completion."""

from __future__ import annotations

import json

from core.verification import (
    check_csv_matches,
    check_destination,
    check_exists,
    check_idempotent,
    check_integrity,
    check_json_schema,
    check_receipt,
    check_transition,
    check_unchanged,
    sha256,
    verify_completion,
)


def test_file_checks_distinguish_missing_symlink_and_content(tmp_path):
    target = tmp_path / "out.csv"
    target.write_text("a,b\n1,2\n")
    digest = sha256(target)
    assert digest and check_exists(target).passed
    assert check_integrity(target, digest).passed
    assert check_unchanged(target, digest).passed
    assert not check_integrity(target, "0" * 64).passed

    link = tmp_path / "link.csv"
    link.symlink_to(target)
    assert not check_exists(link).passed
    assert sha256(link) is None


def test_csv_condition_ignores_row_order_and_trailing_newline():
    expected = b"year,observations\n2019,1\n2020,2\n"
    actual = b"year,observations\n2020,2\n2019,1"
    assert check_csv_matches_from_bytes(actual, expected)
    assert not check_csv_matches_from_bytes(b"year,observations\n2019,9\n", expected)


def check_csv_matches_from_bytes(actual: bytes, expected: bytes) -> bool:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "actual.csv"
        path.write_bytes(actual)
        return check_csv_matches(path, expected).passed


def test_destination_never_accepts_an_escape(tmp_path):
    (tmp_path / "inside").mkdir()
    assert check_destination(tmp_path / "inside" / "a.txt", root=tmp_path).passed
    assert not check_destination("/etc/passwd", root=tmp_path).passed


def test_structured_artifact_requires_the_declared_fields(tmp_path):
    artifact = tmp_path / "receipt.json"
    artifact.write_text(json.dumps({"action": "write_file", "bytes": 3}))
    assert check_json_schema(artifact, required=("action", "bytes")).passed
    assert not check_json_schema(artifact, required=("digest",)).passed
    artifact.write_text("[]")
    assert not check_json_schema(artifact, required=("action",)).passed


def test_transition_receipt_and_idempotency_checks():
    assert check_transition("running", "completed", [("running", "completed")]).passed
    assert not check_transition("running", "failed", [("running", "completed")]).passed

    receipts = [{"action": "write_file", "path": "out.csv", "sha256": "abc"}]
    assert check_receipt(receipts, action="write_file", require=("path", "sha256")).passed
    assert not check_receipt(receipts, action="write_file", require=("bytes",)).passed
    assert not check_receipt(receipts, action="send_email").passed

    assert check_idempotent(["msg_1", "msg_2"]).passed
    assert not check_idempotent(["msg_1", "msg_1"]).passed


def test_execution_without_an_independent_condition_is_not_completion(tmp_path):
    path = tmp_path / "out.csv"
    path.write_text("x\n")
    receipt = [{"action": "write_file"}]

    no_condition = verify_completion(receipt, [])
    assert not no_condition.passed
    assert any("executed_but_unverified" in check.detail for check in no_condition.checks)

    verified = verify_completion(receipt, [check_exists(path), check_integrity(path, sha256(path))])
    assert verified.passed
    assert verified.as_dict()["status"] == "verified"

    failed = verify_completion(receipt, [check_exists(path), check_integrity(path, "0" * 64)])
    assert not failed.passed


def test_executive_completion_propagates_executed_but_unverified():
    from core.executive.engine import ExecutiveRuntime
    from core.executive.models import Evidence, TaskStatus, TaskStepStatus
    from runtime.persistence import InMemoryBackend

    engine = ExecutiveRuntime(InMemoryBackend())
    task = engine.start_task("Write the report", "lab", steps=[{"action": "write_file", "description": "write the report"}])
    task.steps[0].status = TaskStepStatus.COMPLETED
    task.evidence.append(Evidence(step="write_file", label="receipt",
                                  detail="wrote file", success=True,
                                  data={"path": "report.txt"}))
    from core.executive.state import transition
    transition(task, TaskStatus.RUNNING)
    engine.store.save(task)
    completed = engine.complete_task("lab", task.task_id)

    assert completed.status is TaskStatus.COMPLETED
    verification = completed.completion_result["verification"]
    assert verification["status"] == "unverified"
    assert any("executed_but_unverified" in check["detail"]
               for check in verification["checks"])


def test_executive_completion_with_acceptance_is_verified():
    from core.executive.engine import ExecutiveRuntime
    from core.executive.models import Evidence, TaskStepStatus
    from runtime.persistence import InMemoryBackend

    engine = ExecutiveRuntime(InMemoryBackend())
    task = engine.start_task(
        "Write the report", "lab", steps=[{"action": "write_file", "description": "write the report"}],
        acceptance=[{"step": "write_file", "path": "receipt.success"}],
    )
    task.steps[0].status = TaskStepStatus.COMPLETED
    task.steps[0].result = {"receipt": {"success": True}}
    task.evidence.append(Evidence(step="write_file", label="receipt",
                                  detail="wrote file", success=True))
    from core.executive.state import transition
    from core.executive.models import TaskStatus
    transition(task, TaskStatus.RUNNING)
    engine.store.save(task)
    completed = engine.complete_task("lab", task.task_id)

    verification = completed.completion_result["verification"]
    assert verification["status"] == "verified"
    assert completed.completion_result["acceptance"][0]["ok"] is True
