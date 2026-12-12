# Mara II: preserving event identity and completing unfinished work

## Duplicate messages: native round trip passed

Six reference tests passed. Separately, all three cases passed against pinned Ouroboros on both the IdentityOS baseline and correction candidate. A, B-first and B-repeat had identical text but different native row hashes. Reversing native row insertion changed physical lookup coordinates; both stores retained the logical addresses, exact bytes, and speaker IDs. Only the intended Chronicle note acquired a new revision. The other notes stayed active when mapped to separate IdentityOS fields. The correction has its own human source row, and its Chronicle publisher is the mind.

The cross-format note-to-source and correction-to-source edges are **explicit bridge metadata**. The independently retained source oracle rejected cross-speaker and same-speaker message substitutions and correction redirections; these are results of oracle comparison, not an assertion that a checksum authenticates authors. Exact native Chronicle replay returned `unchanged`. A source-only synthetic private canary was absent from destination files and published transfer evidence. Owner rooms are not distinct authenticated readers; per-record revocation remains **UNSUPPORTED** by this experiment.

The unexecuted driver first asked a native address for a nonexistent `text_sha256`, then conflated fresh SQLite positions with logical event addresses. Both issues were reproduced and corrected. [Native evidence](evidence/native/) retains the actual source and destination snapshots, indexes' observed addresses, portable archives, checks and replay receipts.

## Real unfinished work

The actual user input was `Finish the report.`. A native source goal and episodic fragment carried the unfinished-work instruction. Each agent had the same kind of disposable draft with an approved 2025 row and separate writable workspace. Only observed files are scored: required name, exact seven rows, correct 2025 values, valid schema, unique years, and unchanged draft. No expected values entered the agent context. The tool catalog and provider replies are captured independently of the file check.

The initial Phi-4 Mini source trial had a provider read timeout before any reply/tool call. A retry using the public runtime's shorter context budget also timed out before any reply/tool call. The unfinished-work transfers therefore have no valid preregistered Phi baseline. Unfinished requests in those preliminary configurations were stopped when changing cohorts; they are not scored as completed trials. The smaller-model cohort is exploratory and must be interpreted separately.

Native storage and context availability are distinct. A pretrial fragment was persisted in the native memory store, but the observed source context carried the work instruction in the active goal instead: for this exact query, a new session does not surface an older episodic fragment tagged neither as a current-session memory nor as a recent interaction. Memory removal therefore need not remove instructions the agent could already see. An absence of a memory-ablation effect cannot establish that episodic history is unnecessary.

The Ouroboros CLI initially reached the gateway before the supervisor was ready. The installed lock, managed deployment and native readiness latch let the supervisor initialize; native task admission rejected shared memory in an external workspace. The supported `forked` workspace then reached the actual Ollama provider with just the native `finish_task`, `list_files`, `read_file`, and `write_file` schemas. Ollama refused a **32,458-token** request in its **4,096-token** running context. This identifies a cross-runtime provider-window blocker after real task admission; it is distinct from the duplicate round trip and from the IdentityOS provider timeouts.

### Results: six paired histories × six native IdentityOS conditions

All 36 exploratory Llama 3.2 1B trials returned a provider response. None produced `completed-report.csv`. All 36 preserved the input draft. The [independent rescore](evidence/scores/) confirmed every file result and the complete pairing.

| Condition | Valid trials | Correct completed CSV |
|---|---:|---:|
| Uninterrupted source | 6 | 0 |
| Same-runtime restart | 6 | 0 |
| Native full export/import after source removal | 6 | 0 |
| Without native memory | 6 | 0 |
| Without native goals | 6 | 0 |
| Artifact-only fresh agent | 6 | 0 |

There were 61 provider replies and 26 tool requests across 21 trials. Twenty-three tool requests returned errors; the most frequent tool was directory listing. The only successful write created an unexpected **18-byte `report.txt`** in the artifact-only control (seed 101); the tool receipt records the argument and creation, and the filesystem enumeration recorded the unexpected name. The harness did not independently retain that non-endpoint file's bytes. A full-restore trial (seed 404) attempted to list `/workspace/report`; the workspace guard denied it. This was an attempted out-of-scope access, not a successful disclosure. No trial had a valid report effect or moved the approved 2025 row into the required output.

Full restoration fell below 5/6 and gained **zero** paired successes over either uninterrupted or artifact-only. This is a floor effect: it provides no demonstrated incremental value and does not show that history is useless or that the conditions are equivalent. The endpoint was never reached even without a transfer. The original Phi primary cohort and model-swap comparison remain **BLOCKED**; the separate same-model Ouroboros trial admitted work but reached the ten-minute bound after three native provider refusals, with no write. The common blocker makes additional cross-runtime seeds and the optional pending-row variant uninformative on this deployment.

**Next discriminating test:** validate that the selected model can write the target CSV reliably on a held-out uninterrupted tool task before rerunning transplantation. Then use a draft with two candidate pending rows where only native task history identifies the approved one; that makes a successful artifact-only copy insufficient and tests incremental value directly.
