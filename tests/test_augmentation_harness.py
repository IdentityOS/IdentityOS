"""The benchmark's tool-harness arm executes through the real registry.

No provider is contacted. A deterministic fake client returns tool calls so the
harness wiring (catalog, contract validation, execution, scoring) can be tested.
"""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import benchmarks.augmentation as augmentation


def _tool_call(name: str, arguments: dict, call_id: str = "c1") -> NS:
    raw = json.dumps(arguments)
    return NS(
        id=call_id,
        function=NS(name=name, arguments=raw),
        model_dump=lambda: {"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": raw}},
    )


class _Completions:
    def __init__(self, script):
        self.script = list(script)

    def create(self, **kwargs):
        message = self.script.pop(0) if self.script else NS(content="", tool_calls=[])
        return NS(usage=None, choices=[NS(message=message)])


class _Client:
    def __init__(self, script):
        self.chat = NS(completions=_Completions(script))


def _script(tool_name: str, arguments: dict, final: str):
    return [
        NS(content="", tool_calls=[_tool_call(tool_name, arguments)]),
        NS(content=final, tool_calls=[]),
    ]


def _case():
    return {"id": "file-x", "family": "file", "setup": [], "restart": False,
            "question": "Create report.txt", "expected": "report-123456"}


def test_harness_writes_through_the_authoritative_registry(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    client = _Client(_script("file_tools__write_file",
                             {"path": "report.txt", "content": "report-123456"},
                             "report-123456"))
    outputs, calls, stages, output = augmentation.run_harness(
        _case(), client, "fake", tmp_path, 10, workspace)

    assert output == "report-123456"
    assert len(calls) == 2
    assert (workspace / "report.txt").read_text() == "report-123456"
    assert augmentation.score(_case(), output, workspace)


def test_harness_refuses_a_tool_it_did_not_offer(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    client = _Client(_script("delete_everything", {"path": "report.txt"}, "done"))
    _, _, _, output = augmentation.run_harness(_case(), client, "fake", tmp_path, 10, workspace)

    assert output == "done"
    assert not (workspace / "report.txt").exists()
