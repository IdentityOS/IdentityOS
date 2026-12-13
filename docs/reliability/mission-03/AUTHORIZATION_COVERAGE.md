# Mission 03 — HTTP authorization coverage

Model: an API key authenticates the caller. The binding file decides the
principal's user and identity allowlist. Caller-supplied ids never *define*
scope; they only have to be inside it.

- Empty bound identity list → user-scoped wildcard.
- Non-empty → identity allowlist.
- Empty capability grant list → no principal-level capability restriction.
- Capability strings match `*`, `browser`, `browser:*`, `process:execute`, …

Failure rules: unknown, revoked, foreign and malformed scopes all return a
generic 403. A foreign session and an unknown session both return 404 to an
authenticated caller, so foreign existence is not disclosed. `/process` and
`/chat` may create a new unregistered session but reject an existing foreign
one.

## Endpoint matrix

| Endpoint | Method | Scope enforced | Foreign subject | Omitted subject | Test |
|----------|--------|----------------|-----------------|-----------------|------|
| `/process` | POST | user + identity; session ownership | 403 / 404 | bound to principal | `test_every_identity_scoped_endpoint_refuses_a_foreign_identity`, `test_session_reads_and_reuse_are_scoped` |
| `/chat` | POST | user + identity; session ownership | 403 / 404 | bound to principal | same |
| `/memory` | POST | identity write scope | 403 | bound | same |
| `/goal` | POST | identity write scope | 403 | bound | same |
| `/relationship` | POST | identity write scope | 403 | bound | same |
| `/timeline` | POST | identity write scope | 403 | bound | same |
| `/constitution` | POST | identity write scope | 403 | bound | same |
| `/export` | POST | identity read/export scope | 403 | bound | same |
| `/context` | POST | identity read scope | 403 | bound | same |
| `/evaluate` | POST | identity read scope | 403 | bound | same |
| `/identity` | POST | identity + user scope | 403 | bound | same |
| `/identity` | GET | listing filtered by binding | filtered | n/a | `test_identity_listing_is_scoped_to_the_binding` |
| `/identity/{identity_id}` | GET | identity read scope | 403 | n/a | `test_every_identity_scoped_endpoint_refuses_a_foreign_identity` |
| `/memories/{user_id}/{identity_id}` | GET | path user + identity | 403 | n/a | `test_path_and_query_subjects_cannot_be_spoofed` |
| `/memories/{user_id}/{identity_id}` | DELETE | path user + identity | 403 | n/a | same |
| `/session/{session_id}` | GET | session ownership | 404 | n/a | `test_session_reads_and_reuse_are_scoped` |

## Additional invariants

| Invariant | Test |
|-----------|------|
| Path and query ids cannot override the principal | `test_path_and_query_subjects_cannot_be_spoofed` |
| Omitted `user_id` is bound to the authenticated principal | `test_omitted_user_is_bound_to_the_authenticated_principal` |
| Revocation survives a runtime restart for every endpoint | `test_revocation_survives_restart_for_every_endpoint` |
| Explicit local single-user mode still works when no binding exists | `test_legacy_local_mode_keeps_explicit_single_user_compatibility` |
| Grant semantics (`*`, capability, `capability:*`, exact permission) | `test_capability_grant_allowlist_semantics` |
| Grants filter both the offered catalog and pre-execution recheck | `test_principal_capability_grants_filter_catalog_and_execution` |
| Health and root stay unauthenticated (no identity data) | by inspection, `runtime/main.py` |

Integration tests use a real HTTP server and multiple synthetic principals
(`tests/test_http_authorization.py`, 9 tests). No production identity state is
read or modified.
