# Durable Principal Work — Implementation and Verification Report

Date: 2026-12-05
Branch: `mission02-principal-fetch`
Scope: turn an authenticated principal instruction into durable, receipt-backed
work instead of prose; replay the Ken / Operating Systems incident end to end
with synthetic data.

Commit scope: the change is self-contained and imports only tracked modules.
Unrelated built-in capability packages that are still untracked in the working
tree (`vision`, `native_browser`, `playstation`, `engineering_help`, `feather`)
are deliberately not registered by this commit; `core/capabilities/__init__.py`
therefore stays at its previous content in the commit even though the working
tree registers them.

## 1. What broke

The incident was not a comprehension failure. An authenticated principal asked
the identity to retrieve a specific email and forward its original attachment.
The runtime answered with prose, and in the failure path it could mark the
principal message `completed` without a task, a transport record, or an
attachment digest.

Root causes found by tracing the production path:

1. **No execution-first intake.** `OperationsEngine._process_principal_message`
   went from policy straight to model generation. Actionable instructions had no
   deterministic route to the Executive.
2. **No durable scheduling contract.** `Task` had no acceptance criteria,
   `not_before`, trigger, origin, or idempotency key, and the scheduler did not
   park future/event tasks.
3. **No completion evidence.** "Completed" was decided by the response path,
   not by observed capability results.
4. **Duplicate effect risk.** Re-sent instructions could create a second send or
   reminder; an interrupted send could be replayed.
5. **Attachment forwarding was filename-based.** There was no byte-level
   integrity proof, so a forward could silently substitute content.
6. **Classification gaps.** "Forward …" was classified as conversation, so the
   policy gate and the no-executor path did not apply.
7. **False completion on model outage.** A failed model call could still settle
   an action instruction as `completed` using an unrelated grounded fallback.

## 2. What changed

### Durable contract (`core/executive`)

- `models.py`: `Task.acceptance`, `origin`, `context`, `trigger`, `not_before`,
  `idempotency_key`; stable `TaskStep.step_id` with legacy `action` fallback.
- `acceptance.py`: declarative evidence checks resolved from persisted step
  results (`equals`, `one_of`, `contains`, presence).
- `engine.py`: trigger readiness, `mark_trigger_fired`, `fire_triggers`,
  `tasks_awaiting_trigger`, `find_by_idempotency_key`, and acceptance-gated
  completion. A task whose acceptance is unmet transitions to `failed` with
  `acceptance_unmet` evidence instead of `completed`.
- `executor.py`: `principal_email` and `notify_principal` handlers.
  `principal_email` is deliberately **not** in the replay policy registry,
  because a send can have an unknown outcome after interruption and must be
  reconciled, never blindly replayed.

### Execution-first planning (`core/operations/principal_work.py`)

A bounded, deterministic planner turns explicit instructions into tasks:

- reminders (`Remind me …`),
- inbox watches (`Watch my inbox … when … arrives`),
- email forwards with source matching by sender/subject/topic and attachment
  requirement,
- scheduled sends and scheduled forwards,
- follow-up updates and cancellation of the most recent outstanding task.

Times are parsed to UTC epoch seconds and displayed in the identity's configured
zone. Restart cannot shift a deadline. Re-registration uses an idempotency key so
a repeated instruction addresses the existing task instead of creating a second
one.

### Execution and integrity

- Email forwarding reads the source through `email.read_inbox`, retains
  `content_base64`, and verifies the sent attachment SHA-256 against the source.
  A mismatch fails the task; it never reports success.
- `Message` persists attachments; inbound file-mailbox and IMAP paths retain
  payload bytes, size, and digest.
- Recipient authorization is shared with the model tool path via
  `authorize_principal_email`. A configured `ASTER_PRINCIPAL_EMAIL_RECIPIENTS`
  allowlist always applies. With no allowlist, a recipient explicitly typed by
  the authenticated principal in durable work is authorized, while a
  model-chosen recipient is still denied. Content is always evaluated by
  `AuthorityPolicy`.
- A scheduled task that fails after dispatch produces one durable principal
  notification, deduped by task id.

### Operator loop

- `_advance_due_work()` runs due tasks from both the slow operator tick and the
  fast email-poll loop, so reminders and scheduled sends do not wait for the
  discovery cycle.
- `_fire_email_triggers()` fires registered inbox watches from the message that
  was actually fetched, inside the same locked ingest path used by polling and
  push.
- `_executive()` lazily creates and registers the Executive bound to the
  operator storage, because the CLI/operator construction historically did not.
- Action instructions that end in a model outage or an explicit "no execution"
  result are now deferred, not completed.

## 3. Verification

### Executable acceptance matrix

`tests/test_principal_work_acceptance_matrix.py` (19 cases, runtime-observed):

- 20 authorized routine instructions (10 forwards, 10 reminders): all
  completed, 20 distinct persisted tasks, no permission/confirmation text.
- 10 unauthorized instructions: all `permission_required`, no task created.
- 10 multi-message follow-ups: each updates the same task, 10 reminders total.
- 10 scheduled tasks: all fire once after a real process-view restart, no
  duplicate notifications.
- 10 attachment forwards: every delivered SHA-256 matches the source bytes.
- 10 simulated failures: all `failed`, no `completed`, no outbox record.
- Recipient allowlist tests: blocked recipient leaves the outbox empty and the
  reply states the exact blocker; allowed recipient executes.
- Consequential content is held before any task is created.
- A scheduled failure surfaces exactly one durable notification.

### Incident replay

`tests/test_principal_incident_replay.py` (5 cases) replays the incident with a
synthetic mailbox and synthetic attachment bytes:

- Forward completes, acceptance passes, one transport record, exact digest,
  reply cites the task id and the real transport message id.
- Operator restart before handling resumes and forwards exactly once.
- Simulated SMTP outage: task `failed`, no completion claim, empty outbox.
- Digest mismatch: task `failed`, no completion claim.
- Scheduled forward after restart fires once with the correct bytes.

### Rehearsal (offline, local fixtures only)

`scripts/principal_work_rehearsal.py` runs the same 20-instruction corpus with
the planner disabled (control) and enabled (durable), plus restart and incident
rehearsals. Latest evidence:
`.backups/mission04-rehearsal-20261205T063412Z.json`.

| Path | Outcomes | Tasks | Forwards | Digests | Dispatch p50 / p95 |
| --- | --- | --- | --- | --- | --- |
| Control (planner disabled) | 20 deferred | 0 | 0 | no | 0.002 s / 0.003 s |
| Durable | 20 completed | 20 | 10 | all match | 0.046 s / 0.135 s |

Restart rehearsal: 10 registered, 10 completed after restart, 0 duplicate
notifications. Incident rehearsal: completed, acceptance satisfied, digest
match, reply cites the task.

The control run is the genuine pre-change behavior: every instruction ends
deferred with no task and no send. It is not a remembered claim; the harness
executes it with the planner removed.

### Regression

Verified from a detached clean worktree at the commit itself (not the working
tree, which also contains unrelated untracked capabilities):

`python3 -m pytest tests -q --ignore=tests/test_capability_conformance.py`

Result: **1817 passed, 32 skipped, 6 failed**. All 6 failures are
`tests/test_aster_push.py`, caused by `py_vapid` not being installed in this
environment (`ModuleNotFoundError`). No failure is attributable to this change.

An earlier working-tree run (which included additional untracked test files)
reported 2007 passed, 70 skipped, 8 failed. The two extra failures were
`tests/test_third_party_sdk.py` duplicate memory IDs during identity
export/restore; that failure reproduces with the `HEAD` version of
`runtime/persistence.py`, and it did not appear in the clean checkout above.

Focused suites:

- `tests/test_principal_durable_work.py` — 8 passed
- `tests/test_principal_work_acceptance_matrix.py` — 19 passed
- `tests/test_principal_incident_replay.py` — 5 passed
- `tests/test_principal_tools.py` — 11 passed
- `tests/test_principal_acceptance.py` — 11 passed
- `tests/test_principal_recovery.py` — 6 passed
- `tests/test_aster_control.py`, `tests/test_foundational_closure.py`,
  `tests/test_operations_engine.py` — all passed

## 4. Security and boundaries

- No live email was read, sent, replayed, or induced for this work. All
  rehearsals use a local file mailbox and synthetic bytes.
- Recipient disclosure is bounded by the authenticated instruction and the
  configured allowlist; model-chosen recipients still require the allowlist.
- Consequential/binding content is held before any durable task is created.
- No secrets are printed or persisted in identity state.
- An interrupted send is not replayed; it is left for reconciliation.

## 5. Limitations and open items

- **Live provider acceptance remains partial.** Previous live evidence was 7/8
  under a temporary free-tier model. This report does not claim a full live
  8/8.
- **Physical iPhone verification remains pending.**
- **Live transport rehearsal** is intentionally excluded by the autonomous
  communication boundary. Production readiness is demonstrated with the real
  engine, real Executive, real email capability, and local transports.
- **Cross-process message read/modify/write** still lacks a shared
  transaction/CAS. The operator store is single-writer by process convention.
- **Interrupted non-idempotent effects** beyond email send have no generic
  transport reconciliation yet.
- The deployed runtime copy differs from the workspace in
  `core/capabilities/email/backends.py`; a blind copy is unsafe. Deploy through
  the normal backup-and-verify procedure.

## 6. Production readiness

The mechanism is ready for a controlled deployment:

- It does not require a model call to register or execute a well-understood
  instruction.
- It preserves existing policy and allowlists.
- It records durable task ids, capability receipts, transport ids, and
  attachment digests.
- It recovers future work across restart without duplication.
- It fails honestly and notifies the principal when a scheduled task cannot
  complete.

Deployment should use the standard backup step, restart the operator service
only when explicitly requested, and verify the first live task's persisted task
id and transport receipt before claiming production success.
