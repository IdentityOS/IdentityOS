# Mara corrected-memory round trip: initial reference implementation

Status: **16/16 reference checks passed, twice with byte-identical output. Native runtime test NOT run.** No real/private user data, no model inference. This is a reference adapter and a native test driver, not a claim of completed runtime interoperability.

## Run

Python 3.10+; no dependencies for reference run:

```sh
python mara_bridge.py --out evidence
```

For the native run, obtain clean checkouts of the pinned revisions and install both projects' dependencies in an isolated environment. Then:

```sh
python native_roundtrip.py --ouroboros /path/to/ouroboros --identityos /path/to/IdentityOS --out native-evidence
```

The native driver is syntax-checked but unexecuted. It uses synthetic Chronicle records, real ChronicleStore publishing and reading, actual FactStore serialization, native portable export/import, and restores into a new Chronicle store after removing the disposable source. It separately probes the native correction path. It does **not** test native chat-journal source resolution, native room membership enforcement, model behavior or an evolution cycle. All generated files are synthetic; the reference policy flag is a trusted fixture assumption, not authenticated authorization. Do not use this bridge for private production records.

## Evidence

- `evidence/01-source.json`: synthetic source and two message records.
- `evidence/02-reference-envelope.json`: schema-shaped reference payload, not a native IdentityOS archive.
- `evidence/03-restored.json`: restored synthetic source.
- `evidence/04-results.json`: named assertions and canonical SHA-256 values.

The matching digest is `374946bad246051f0c07cb21a175876d9d7b6b92f4bec09a3560709acd6a634d`. This establishes exact preservation of the fixture in the reference adapter, not independently attested origin or authorship. Synthetic row hashes use this fixture's canonicalization, not Ouroboros native chat-row hashing.

## Source audit (pinned code)

- Ouroboros [`chronicle_store.py`](https://github.com/razzant/ouroboros/blob/06b34e2479846de1d1a5bb360582d023d98a89b4/ouroboros/chronicle_store.py#L808-L832): corrections are mind-authored append-only records targeting the original, not replacement facts. Distinguish human source of the correction from the mind that published it. [`_interpret`](https://github.com/razzant/ouroboros/blob/06b34e2479846de1d1a5bb360582d023d98a89b4/ouroboros/chronicle_store.py#L1241-L1261) retains original text and signed corrections.
- IdentityOS [`IdentityFact`](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/core/identity_facts.py#L70-L85) has an enum source and explicit supersession; human identity belongs in structured payload metadata. [`merge_or_reinforce`](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/core/identity_facts.py#L270-L305) can leave replacement pending after superseding the previous active fact; the native driver probes this separately.
- IdentityOS [`portability.py`](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/identityos/portability.py#L19-L100) exports allowlisted namespaces, including fact store but not evidence graph; secrets are scrubbed, not per-memory policy enforced. Raw archive access remains a security boundary. The reference negative control intentionally observes that the private synthetic text is visible in raw JSON. Fail closed for unverified destinations. No claim that room membership equals an ACL.

## Limitations and next stage

The record `value` embeds full synthetic provenance as a compatibility extension; the destination does not automatically enforce it. A real private record needs independently verified access policy or omission/quarantine and appropriately protected storage. Constitutional lineage, capability installation, machine permissions, and native evidence graph are outside this fixture. A production bridge must verify native source messages and authorization at event time, not trust embedded claims or self-generated hashes. Neither archive integrity nor restored behavior establishes consciousness or numerical identity. Run the native driver, fix any API incompatibilities openly, then extend to independently scored behavioral tasks and state ablation across runtimes.
