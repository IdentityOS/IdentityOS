# Mission 03 — reproduction commands

Interpreter: any environment with the repository dependencies. The examples use
the host virtualenv because the worktree has none.

```bash
PY=/home/lace/Documents/Doug/IdentityOS/.venv/bin/python
cd /tmp/opencode/reliability-I
```

## Full suite

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode/rl-home TMPDIR=/tmp/opencode \
  "$PY" -m pytest -q --ignore=tests/test_phone.py
```

`tests/test_phone.py` skips locally because `pytest-asyncio` is absent; 43 skips
is the baseline.

## Focused suites

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode/rl-home TMPDIR=/tmp/opencode \
  "$PY" -m pytest -q \
  tests/test_http_authorization.py tests/test_principal_binding.py \
  tests/test_memory_scoped_retrieval.py tests/test_memory_index.py \
  tests/test_context_compact.py tests/test_relevance.py \
  tests/test_augmentation_routing.py tests/test_augmentation_resume.py \
  tests/test_action_protocol.py tests/test_token_budget.py \
  tests/test_verification.py tests/test_executive.py \
  tests/test_principal_durable_work.py \
  tests/test_principal_work_acceptance_matrix.py \
  tests/test_principal_incident_replay.py
```

## Composition / retrieval scale

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode TMPDIR=/tmp/opencode \
  "$PY" docs/reliability/composition_scale.py \
  --sizes 1000 10000 100000 --repeats 5 \
  --out docs/reliability/mission-03/raw/composition_scale_YYYYMMDD.json
```

The probe refuses to continue above `--max-rss-mb` (default 4500) and records a
skip instead. Add `1000000` only when at least ~4 GB is available.

## Token breakdown

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode TMPDIR=/tmp/opencode \
  "$PY" docs/reliability/token_breakdown.py \
  --out docs/reliability/mission-03/raw/token_breakdown_YYYYMMDD.json
```

## Adaptive routing accuracy

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode TMPDIR=/tmp/opencode \
  "$PY" docs/reliability/adaptive_routing.py \
  --out docs/reliability/mission-03/raw/adaptive_routing_YYYYMMDD.json
```

## Native six-seed reports (requires RAM)

```bash
"$PY" docs/reliability/native_reports.py \
  --repo /tmp/opencode/reliability-I \
  --out /tmp/opencode/native-YYYYMMDD \
  --model llama3.2:1b --context-profile legacy --action-protocol
```

Uses `bwrap`, a local relay socket and pinned digests. Requires `bwrap` and the
model resident in Ollama; do not run under memory pressure.

## Paired augmentation cohort

```bash
"$PY" benchmarks/augmentation.py run \
  --model llama3.2:1b --out /tmp/opencode/aug-YYYYMMDD \
  --seed 20261212 --per-family 2 --batch 12 --timeout 60 \
  --context-profile compact

"$PY" benchmarks/augmentation.py analyze --out /tmp/opencode/aug-YYYYMMDD
```

Start with `--per-family 2` (12 cases). Re-running with the same output
directory resumes; changing the manifest is refused. Freeze the commit before a
confirmatory run. The runner refuses a dirty tracked tree.

## Inspect a run

```bash
cat /tmp/opencode/aug-YYYYMMDD/manifest.json
cat /tmp/opencode/aug-YYYYMMDD/summary.json
ls /tmp/opencode/aug-YYYYMMDD/pairs
```
