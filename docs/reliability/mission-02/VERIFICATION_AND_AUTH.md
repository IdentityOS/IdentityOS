# Verification, principal binding, evidence portability, Ouroboros

## Independent verification primitives

`core/verification.py` separates two facts the runtime previously conflated:

* a capability receipt proves a call happened;
* an independent condition proves the effect matches the request.

`verify_completion(receipts, conditions)` returns `executed_but_unverified` when
a receipt exists but no condition does. Callers supply the condition. The module
never knows a benchmark's expected answer and never derives a digest from one.

Primitives: existence (symlinks refused), integrity by SHA-256, unchanged input,
destination containment, CSV header+row comparison (order- and newline-
insensitive), JSON required-field/schema checks, state-transition membership,
receipt field presence, and effect-id idempotency.

Tests: `tests/test_verification.py` (6 tests).

## Authenticated principal → user/identity binding

`core/principal_auth.py` plus the HTTP middleware in `runtime/main.py`.

* Only a SHA-256 of the credential is stored; the raw key never touches disk.
* A supplied `user_id` must match the credential's binding. A spoofed value gets
  the same generic 403 as an unknown or revoked credential, so principal
  existence is not leaked.
* Revocation is terminal. Re-adding the same key creates a fresh binding with no
  grants; grants do not silently return.
* Malformed binding state fails closed.
* No binding file means `legacy_local_unauthenticated`, explicitly marked, so
  existing local development keeps working.

Tests: `tests/test_principal_binding.py` (8 tests, including HTTP spoofing and
revocation after a new store instance) and the existing public-API suite.

## Evidence-graph ownership and portability

`identityos/portability.py` now audits `source_ids` / `evidence_ids` before an
export. A reference that resolves inside the exported scope is preserved
verbatim. A reference that points outside it makes the export refuse unless
`allow_quarantine=True`; then the reference is preserved and listed as
`unresolved_source_ids`. No foreign record is fetched, invented or followed, so
the archive cannot leak another principal's existence.

Tests: `tests/test_evidence_portability.py` — resolved export, refused export,
explicit quarantine, tamper rejection, and quarantine surviving import plus a
fresh store.

## Ouroboros counterfactual

`tests/test_ouroboros_counterfactual.py`.

The identity, goal, shared memories and persisted store are built once and
copied. The only difference between the two runs is one authorized history row
(`2025,111` vs `2025,222`). The request's persona, instruction and user are
identical. A deterministic reader adapter returns the row it finds.

Observed:

* the two composed requests are byte-identical after normalising only the
  differing row value (and runtime-generated lifecycle event UUIDs, which are
  not artifacts);
* output follows each run's row;
* the row value appears nowhere in persona, goal, instruction or identity id;
* a foreign-user canary row never reaches either request.

This proves the retrieval/continuity mechanism. It is not a claim about model
quality; the reader is deterministic by design.
