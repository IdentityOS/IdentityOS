# Mara: corrected-memory interoperability and identity resilience

Start with the [mission protocol](OPENCODE_MISSION.md), [behavioral preregistration](PREREGISTRATION.md), [loss manifest](LOSS-MANIFEST.json), and [related work](RELATED-WORK.md). All histories and trial inputs are synthetic. The archives are plaintext and the bridge only handles the explicitly public fixture.

## Evidence layers

| Layer | Artifact | What it establishes |
| --- | --- | --- |
| Reference | [`evidence/04-results.json`](evidence/04-results.json) | 16/16 reference assertions twice, with byte-identical artifacts. This uses schema-shaped records and adapter policy. |
| Native | [`evidence-native/`](evidence-native/) | Native chat and Chronicle publication/reading, IdentityOS persistence and export/import, and a reconstructed Ouroboros store after source deletion. Baseline and candidate are separate. |
| Behavior | [`evidence-behavior/`](evidence-behavior/) | Real local generation over a fixed eight-decision projection; scores and raw receipts are separate from native structure. Does not test autonomous chart changes, dispatch, or runtime-native retrieval. |
| Blocked and failed runs | [`evidence-attempts/`](evidence-attempts/) | Initial portability integration failure, the abandoned behavioral attempt, and isolated evolution startup attempts. |

## Reproduce

Run from a clean checkout of this PR. The setup uses only the dependencies needed by the storage/runtime paths used in the experiment. Exact source and environment pins are in [`ENVIRONMENT.json`](ENVIRONMENT.json).

```sh
ROOT="$PWD"
R="$ROOT/research/mara-interop"
W="$(mktemp -d)"
mkdir "$W/home"
BASE=91ae328e69b3edf14491ac85c8e3b27ed5fd661f
CAND=fb9ce912b719d9a107e497a617e64f69c434b002
OURO=06b34e2479846de1d1a5bb360582d023d98a89b4
git worktree add --detach "$W/baseline" "$BASE"
git worktree add --detach "$W/candidate" "$CAND"
git clone https://github.com/razzant/ouroboros.git "$W/ouro"
git -C "$W/ouro" checkout --detach "$OURO"
uv venv --python 3.12 "$W/venv"
uv pip sync --python "$W/venv/bin/python" "$R/reproduction-requirements.txt"
PY="$W/venv/bin/python"
isolated() { env -i PATH="$PATH" HOME="$W/home" TMPDIR="$W" PYTHONPATH="$ROOT" "$PY" "$@"; }

isolated "$R/mara_bridge.py" --out "$W/reference"
diff -ru "$R/evidence" "$W/reference"
isolated "$R/native_roundtrip.py" --ouroboros "$W/ouro" --identityos "$W/baseline" --out "$W/native-baseline"
isolated "$R/native_roundtrip.py" --ouroboros "$W/ouro" --identityos "$W/candidate" \
  --identityos-pin "$CAND" --out "$W/native-candidate"
isolated "$R/native_security.py" --out "$W/identityos-user-scope.json"
env -i PATH="$PATH" HOME="$W/home" TMPDIR="$W" PYTHONPATH="$W/ouro" "$PY" "$R/ouro_tool_read.py" \
  --bridge "$W/native-candidate/transfer-output.json" --out "$W/ouro-tool-read.json"
isolated -m pytest -q tests/test_fact_replacement.py tests/test_persistence.py \
  tests/test_e2e_persistence.py tests/test_user_identity_boundary.py \
  tests/test_identity_isolation.py tests/test_portability.py

# Expected failure; run from the baseline so imports cannot resolve candidate code.
(cd "$W/baseline" && env -i PATH="$PATH" HOME="$W/home" TMPDIR="$W" "$PY" -c \
  'import runpy,sys; runpy.run_path(sys.argv[1])["test_replacement_remains_findable_after_reload"]()' \
  "$ROOT/tests/test_fact_replacement.py")
```

The native timestamps, generated correction IDs and evidence node IDs vary across runs. The preserved source and destination identities within each run must match; archive bytes need not be identical between runs.

For model runs, start a local Ollama serving the [recorded model digests](ENVIRONMENT.json). Verify the tags against `/api/tags`; a mutable tag with another digest is a different model trial. On CPU, allow for slow trials and per-request transport timeouts.

```sh
isolated "$R/resilience.py" --out "$W/behavior"
isolated "$R/cross_context.py" --ouroboros "$W/ouro" --behavior "$W/behavior" --out "$W/cross"
isolated "$R/retry_transport.py" --behavior "$W/behavior" --out "$W/retry-transport.jsonl"
isolated "$R/summarize.py" --out "$W/scores" "$W/behavior/trials.jsonl" "$W/cross/trials.jsonl" "$W/retry-transport.jsonl"
isolated "$R/verify_scores.py" "$W/scores/trial-scores.csv" \
  "$W/behavior/trials.jsonl" "$W/cross/trials.jsonl" "$W/retry-transport.jsonl"
```

The cross-storage branch uses the restored IdentityOS projection to publish six notes into a new Ouroboros Chronicle and reads them back in a separate process; the same inference prompt then scores that projection. Do not count it as an evaluation of Ouroboros's own prompt composition, retrieval, or execution.

Transport retries are logged separately and keep the original failures. The only change is the HTTP deadline (90 to 240 seconds). A source retry after decommission uses the immutable pre-decommission projection as an exploratory check; it does not replace a missing pre-decommission baseline in the paired analysis.

[`evolution_probe.sh`](evolution_probe.sh) captures the bounded startup/admission procedure (Linux Bubblewrap required; no provider credentials, network, or writable checkout). It is expected to report a blocker under the measured setup; it is not a self-evolution benchmark.
