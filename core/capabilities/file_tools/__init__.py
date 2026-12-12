from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Optional

from core.capabilities.base import Capability, Skill
from core.capabilities.paths import resolve_workspace_path
from core.capabilities.registry import register
from core.capabilities.result import CapabilityResult


@register
class FileToolsCapability(Capability):
    id = "file_tools"
    name = "File Tools"
    version = "1.0.0"
    author = "IdentityOS"
    license = "MIT"
    homepage = "https://github.com/lacebx/IdentityOS"
    description = "Write, create, and modify files and directories on the local filesystem"
    permissions = ["filesystem:write"]

    def __init__(self, config: Optional[dict] = None) -> None:
        super().__init__(config)
        # Optional trusted installation policy, not a model-supplied argument.
        # This is a narrow exact-output guard, not a general filesystem sandbox.
        self._write_contract = self._config.get("write_contract")
        if self._write_contract is not None:
            contract = self._write_contract
            if (not isinstance(contract, dict) or set(contract) != {"target", "sha256"}
                    or not isinstance(contract["target"], str)
                    or not Path(contract["target"]).is_absolute()
                    or not isinstance(contract["sha256"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", contract["sha256"]) is None):
                raise ValueError("write_contract requires an absolute target and lowercase SHA-256")
            target = Path(os.path.abspath(contract["target"]))
            if resolve_workspace_path(str(target), self._config) != target:
                raise ValueError("write_contract target must be a canonical workspace path")
            self._write_contract = {"target": target, "sha256": contract["sha256"]}

    def install(self, identity_id: str, storage: Any) -> None:
        storage.save(identity_id, "capability.file_tools", {"installed_at": None})

    def uninstall(self, identity_id: str, storage: Any) -> None:
        storage.delete(identity_id, "capability.file_tools")

    def prompts(self, identity_id: str) -> list[str]:
        return [
            "## File Tools Skills (MANDATORY — use for creating/writing files)",
            "When you need to create a new file, write code, or modify an existing file, you MUST use the skills below.",
            "You have the ability to create directories, write files, and append to files.",
            "Use these skills when generating new capability code, creating manifests, or any file creation task.",
        ]

    _SKILLS = [
        Skill(
            name="file_tools.write_file",
            description="Write content to a file within an allowed workspace root",
            permission="filesystem:write",
            effect="write",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        Skill(
            name="file_tools.append_file",
            description="Append content to a file within an allowed workspace root",
            permission="filesystem:write",
            effect="write",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "content": {"type": "string", "minLength": 1},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        Skill(
            name="file_tools.create_directory",
            description="Create a directory within an allowed workspace root",
            permission="filesystem:write",
            effect="write",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "minLength": 1}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
    ]

    def skills(self) -> list[Skill]:
        return list(self._SKILLS)

    def call(self, skill_name: str, **params: Any) -> CapabilityResult:
        import time as _time
        _t0 = _time.monotonic()
        try:
            dispatch = {
                "file_tools.write_file": self._write_file,
                "file_tools.append_file": self._append_file,
                "file_tools.create_directory": self._create_directory,
            }
            handler = dispatch.get(skill_name)
            if handler is None:
                return CapabilityResult.fail("file_tools", skill_name, "unknown_skill", f"Unknown skill: {skill_name}")
            data = handler(**params)
            return CapabilityResult.from_data("file_tools", skill_name, data, source="local filesystem", duration_ms=(_time.monotonic() - _t0) * 1000)
        except Exception as e:
            return CapabilityResult.fail("file_tools", skill_name, type(e).__name__, str(e), duration_ms=(_time.monotonic() - _t0) * 1000)

    def _write_file(self, path: str = "", content: str = "", **kwargs: Any) -> dict[str, Any]:
        """Atomically write UTF-8 text, preserving the old file on failure.

        ``status`` remains ``created`` for compatibility. ``operation`` tells
        callers whether this call created or replaced the destination.
        """
        if not path:
            return {"error": "path is required"}
        resolved = resolve_workspace_path(path, self._config)
        payload = content.encode("utf-8")
        if self._write_contract is not None:
            contract = self._write_contract
            # Validate before any filesystem mutation. Reject aliases and
            # creation at any location except the caller-approved target.
            lexical = Path(os.path.abspath(os.path.expanduser(path)))
            if lexical != contract["target"] or resolved != contract["target"]:
                raise PermissionError("write_contract denies this output path")
            if hashlib.sha256(payload).hexdigest() != contract["sha256"]:
                raise ValueError("write_contract rejects unexpected content digest")
            if not resolved.parent.is_dir():
                raise ValueError("write_contract requires an existing output directory")
            if resolved.exists() or resolved.is_symlink():
                raise FileExistsError("write_contract output already exists")
        else:
            os.makedirs(resolved.parent, exist_ok=True)
        existed = resolved.exists()
        temporary = None
        try:
            # A named file in the same directory allows an atomic replacement
            # on the same filesystem and cleanup if the replacement fails.
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=resolved.parent,
                prefix=f".{resolved.name}.", delete=False,
            ) as f:
                temporary = f.name
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if self._write_contract is not None:
                # Same-directory link is atomic and cannot clobber a file that
                # appeared after the existence check. Unsupported filesystems
                # fail closed rather than falling back to replacement.
                os.link(temporary, resolved)
                with resolved.open("rb") as actual:
                    observed = actual.read(len(payload) + 1)
                if (len(observed) != len(payload)
                        or hashlib.sha256(observed).hexdigest() != self._write_contract["sha256"]):
                    raise OSError("write_contract output verification failed")
            else:
                os.replace(temporary, resolved)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)
        return {
            "path": str(resolved),
            "bytes_written": len(payload),
            "status": "created",
            "operation": "replaced" if existed else "created",
            **({"verified_sha256": self._write_contract["sha256"]}
               if self._write_contract is not None else {}),
        }

    def _append_file(self, path: str = "", content: str = "", **kwargs: Any) -> dict[str, Any]:
        if self._write_contract is not None:
            raise PermissionError("write_contract does not allow append")
        if not path:
            return {"error": "path is required"}
        resolved = resolve_workspace_path(path, self._config)
        if not resolved.is_file():
            return {"error": f"File does not exist: {resolved}"}
        with resolved.open("a") as f:
            f.write(content)
        return {
            "path": str(resolved),
            "bytes_appended": len(content),
            "status": "appended",
        }

    def _create_directory(self, path: str = "", **kwargs: Any) -> dict[str, Any]:
        if self._write_contract is not None:
            raise PermissionError("write_contract does not allow directory creation")
        if not path:
            return {"error": "path is required"}
        resolved = resolve_workspace_path(path, self._config)
        os.makedirs(resolved, exist_ok=True)
        return {
            "path": str(resolved),
            "status": "created" if resolved.is_dir() else "error",
        }
