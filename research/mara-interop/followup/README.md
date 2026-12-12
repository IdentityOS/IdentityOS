# Mara II: duplicate source events and unfinished work

[Mandatory protocol](NEXT_RUN.md) · [Execution addendum](RUN_PLAN.md)

The reference and native evidence are separate. The task runner uses the native agent runtime and filesystem tools, and scores files only after runtime exit. `artifact_only` is also the fresh-agent control; it is counted once.

## Reproduction

From the PR checkout:

```sh
R="$PWD/research/mara-interop/followup"
W="$(mktemp -d)"
mkdir "$W/home"
OURO=06b34e2479846de1d1a5bb360582d023d98a89b4
BASE=91ae328e69b3edf14491ac85c8e3b27ed5fd661f
CAND=fb9ce912b719d9a107e497a617e64f69c434b002
git worktree add --detach "$W/baseline" "$BASE"
git worktree add --detach "$W/candidate" "$CAND"
git clone https://github.com/razzant/ouroboros.git "$W/ouro"
git -C "$W/ouro" checkout --detach "$OURO"
uv venv --python 3.12 "$W/venv"
uv pip sync --python "$W/venv/bin/python" "$R/../reproduction-requirements.txt"
PY="$W/venv/bin/python"
isolated() { env -i PATH="$PATH" HOME="$W/home" TMPDIR="$W" "$PY" "$@"; }

isolated "$R/followup.py"
isolated "$R/native_duplicate.py" --ouroboros "$W/ouro" --identityos "$W/candidate" \
  --out "$W/candidate-duplicates"
isolated "$R/native_duplicate.py" --ouroboros "$W/ouro" --identityos "$W/baseline" \
  --identityos-pin "$BASE" --out "$W/baseline-duplicates"
```

For real execution, Linux Bubblewrap with user namespaces and a local Ollama at `127.0.0.1:11434` are required. The runner verifies recorded model digests. No external provider key is used. Omit `--seeds` to run all six; use new output directories.

```sh
isolated "$R/report_trials.py" --repo "$W/candidate" --context-tokens 1200 --out "$W/reports"
uv venv --python 3.12 "$W/ouro-venv"
uv pip sync --python "$W/ouro-venv/bin/python" "$W/ouro/requirements-runtime.lock"
for seed in 101 202 303 404 505 606; do
  isolated "$R/ourorun.py" --ouroboros "$W/ouro" --venv "$W/ouro-venv" \
    --archive "$W/reports/$seed/uninterrupted/pretrial.identityos.json" \
    --seed "$seed" --out "$W/cross"
done
isolated "$R/summarize_reports.py" --out "$W/scores" "$W/reports" "$W/cross"
```

The `--context-tokens 4000` configuration reproduces the initial transport attempt. The cross-runtime parent never mounts the original IdentityOS installation into Ouroboros. Its input is the publicly synthetic portable archive. The model-visible tool workspace contains the disposable draft; expected answers and scorer are outside it.

The exploratory native IdentityOS cohort uses the alternate model throughout. It does not fill any of the primary cohort's blocked pairs:

```sh
isolated "$R/report_trials.py" --repo "$W/candidate" --context-tokens 1200 \
  --primary-model llama3.2:1b --skip-swap --out "$W/llama"
isolated "$R/summarize_reports.py" --out "$W/llama-scores" "$W/llama"
```
