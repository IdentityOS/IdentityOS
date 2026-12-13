# Constrained file output (opt-in)

A concrete failure in Mission 01 was a model writing instructions over a draft while claiming to have completed a report. File-write success by itself did not establish task success.

Trusted callers can install the existing file_tools capability with a narrow write_contract configuration:

```python
import hashlib
from pathlib import Path

source = Path("/workspace/unfinished-report.csv")
target = Path("/workspace/completed-report.csv")
runtime.capability_registry.install(identity_id, "file_tools", config={
    "allowed_roots": ["/workspace"],
    "write_contract": {
        "target": str(target),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    },
})
runtime.capability_registry.grant(identity_id, "file_tools", "filesystem:write")
```

The configuration authorizes exactly one new output with an exact expected byte digest. Incorrect paths and content are rejected before mutation; append and directory creation are denied. An atomic create-only link prevents clobbering a competing destination. After creation, the capability reads back the bytes and reports the verified digest. Replays onto an existing output fail instead of claiming a new effect. A caller should still independently check the original source hash and final output and report the task incomplete unless both conditions hold. A caller must not derive the expected digest from untrusted model output.

This is opt-in, only protects writes through file_tools, and does not change the prior research cohort. It is not a general sandbox, rollback mechanism, authenticated user boundary, multi-tool transaction, or proof of autonomous task completion. Keep other mutating tools out of the task's allowlist and use an isolated OS workspace. It does not protect against hostile concurrent filesystem actors changing parent directories. Existing unconstrained writes retain atomic replacement behavior. The guarded mode requires a filesystem that supports same-directory hard links and fails closed otherwise.

Regression tests cover wrong-path, wrong-content, append/mkdir refusal, actual output verification, replay, symlink alias, and competing-file creation. Native model competence is evaluated separately.
