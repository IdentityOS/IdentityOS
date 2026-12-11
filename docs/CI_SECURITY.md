# CI security boundaries

IdentityOS separates untrusted pull request validation from jobs that use model
provider credentials or a write-capable GitHub token.

## Fork pull requests

The IdentityBench pull request workflow runs unit and integration tests for fork
code without provider credentials. It does not generate a benchmark score,
compare against the champion, or promote a baseline. The job summary explicitly
records that boundary. This is deliberate: executing arbitrary fork code with a
provider key would allow that code to disclose the key.

After a maintainer reviews a fork commit and mirrors it to a branch in the main
repository, the maintainer can dispatch `IdentityBench PR Check` with
`target_ref` set to that trusted branch, tag, or SHA. Only a real provider run
can produce score evidence. The protected paired-integrity workflow remains the
only authority allowed to promote a champion.

The pull request cache key versions each saved snapshot by evaluator/workflow
fingerprint and run ID, while its restore prefix deliberately spans those
versions. Run comparison signatures filter incompatible evidence inside the
restored history. This preserves the best comparable observed champion across
CI-only workflow edits instead of silently initializing a weaker baseline.
Manual `target_ref` runs always restore the default branch baseline namespace;
the candidate ref selects code to execute, never a fresh baseline namespace.

## Daedalus reviews

Daedalus runs on the trusted default branch after IdentityBench PR Check
completes, using `workflow_run` instead of the privileged PR trigger blocked
by GitHub's December 2, 2026 default policy. Maintainers may also dispatch
Daedalus PR Review on main with a PR number. The resolver uses GitHub API
metadata, checks the current head SHA and repository identity, and skips
draft, stale, closed, or ambiguous PRs. It checks out only the trusted base
SHA, fetches the PR head as inert Git objects from the base repository,
verifies the fetched SHA, and bounds the diff. It does not consume fork
artifacts or caches, check out fork code, or relax Actions event policies.
Review publication and labels recheck the head and base SHA. Ordinary PR
validation, including ready-for-review, remains provider-free.

The review prompt explicitly rejects instructions embedded in titles, diffs,
test output, and benchmark output. Static analysis and the model verdict are
reconciled by selecting the stricter result so the published merge-readiness
heading and GitHub labels cannot disagree.
