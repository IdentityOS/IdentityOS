# Mission 02 commands

All commands assume the Mission 02 worktree and the repository virtualenv.
Isolation environment used for tests:

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode/rl-home TMPDIR=/tmp/opencode \
  /home/lace/Documents/Doug/IdentityOS/.venv/bin/python -m pytest -q <paths>
```

## Focused regressions

```bash
pytest -q tests/test_action_protocol.py tests/test_verification.py \
         tests/test_principal_binding.py tests/test_evidence_portability.py \
         tests/test_memory_index.py tests/test_ouroboros_counterfactual.py \
         tests/test_reliability_recall.py tests/test_adoption_core.py \
         tests/test_public_api.py
```

## Full suite

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode/rl-home TMPDIR=/tmp/opencode \
  /home/lace/Documents/Doug/IdentityOS/.venv/bin/python -m pytest -q
```

`tests/test_phone.py` needs `pytest-asyncio`, which is present in CI `.[dev]`
and absent from the local venv; the same 7 environmental failures exist on the
baseline.

## Native report gate

```bash
# Action protocol, legacy context (the condition that reaches ≥5/6)
python docs/reliability/native_reports.py --repo . --out <dir> \
  --seeds 1129 2153 3179 4211 5233 6257 --model gemma3:4b \
  --action-protocol --max-context-tokens 600

# Compact context + action protocol (needs an explicit byte guard)
python docs/reliability/native_reports.py --repo . --out <dir> \
  --seeds 1129 2153 3179 4211 5233 6257 --model gemma3:4b \
  --context-profile compact --action-protocol --max-initial-bytes 8192

# Standard native tools (gemma3:4b refuses tools with HTTP 400)
python docs/reliability/native_reports.py --repo . --out <dir> \
  --seeds 1129 2153 3179 4211 5233 6257 --model gemma3:4b
```

## Retrieval scale

```bash
python docs/reliability/retrieval_scale.py --sizes 1000 10000 100000 \
  --queries 20 --out docs/reliability/mission-02/raw/retrieval_scale.json
```

## Augmentation

```bash
python benchmarks/augmentation.py run --model llama3.2:1b \
  --out /tmp/opencode/aug-diagnostic --seed 20261211 --per-family 2 --batch 2 \
  --timeout 120
python benchmarks/augmentation.py analyze --out /tmp/opencode/aug-diagnostic
```

The runner needs a clean committed checkout (`git status --porcelain
--untracked-files=no` must be empty) and a pinned exact Ollama tag.
