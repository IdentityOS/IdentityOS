# What survives a disposable identity runtime?

## Corrected-memory round trip

On the pinned baseline and the candidate, two synthetic E-TRIALS messages were written to native Ouroboros dialogue storage. The memory originally said **2019–2024**; the active correction says **2019–2025**. A lab member supplied both messages; Mara, represented as the Chronicle mind, authored the correction record. IdentityOS loaded the active version via `FactStore.find`, retained the supersession link to the old version, exported the identity, and imported and re-exported it from a fresh installation. After deletion of the disposable Ouroboros and IdentityOS source stores, another process republished into new Ouroboros storage and resolved the original source addresses using the native chat API. Exact row text, full row hashes, synthetic sender, room and message IDs survived. Native Chronicle interpretation preserved the correction ID, original words and signed correction; its normal `current_text` includes **both** statements. IdentityOS's active-fact API returns the corrected one.

That round trip imported an already-existing lifecycle. An independent probe of IdentityOS's authoring path returned **no active fact** on the baseline: the old fact was superseded, and the linked successor was pending. The [narrow candidate](https://github.com/IdentityOS/IdentityOS/commit/fb9ce912b719d9a107e497a617e64f69c434b002) activates new successors on this path. After serialization/reload, lookup returns 2019–2025, and reinforcement reuses the same version. The focused tests passed on the candidate (27 passed, 2 skipped); the native candidate also reproduced in a fresh dependency environment.

## Where continuity stops

- **Native/extension boundary:** Ouroboros chat and Chronicle objects are native at each end. The association between a fact and its exact message is an explicit bridge extension while in IdentityOS. Native IdentityOS evidence graph nodes and edges are lost; fact evidence IDs alone do not reconstruct the graph. `BIBLE.md` and the synthetic `identity.md` survive as bytes in an extension. Git lineage, active constitutional semantics, installed capabilities, and machine grants do not transfer. In a native control, a disposable write succeeded at the source; fresh destination import lacked the tool and grant. After reinstall, write was denied until an independent destination grant. Revoking it restored denial without changing the file.
- **Access:** The bridge is public-fixture-only. A private canary existed in a second source room, was excluded, and was absent from the actual destination and public artifacts. Native controls rejected a wrong-room source address, cross-room correction, non-mind correction role, stale revision, conflicting replay, malformed archive and bad archive digest. An exact Chronicle replay was idempotent; IdentityOS rejects duplicate identity imports by default. However, native Ouroboros `memory_read` returned the public rows and correction by exact ID from tool contexts in either room. These are storage/role/version controls; no equivalent authenticated per-memory ACL, memory revocation semantics, or historical authorization was established. A separate IdentityOS user-scope control gave the owning user lookup its fragment and withheld it from an outsider lookup, but the raw portable archive included the synthetic private plaintext. A user identifier is not authentication, and a checksum is not a signature.
- **Evolution:** Two bounded attempts did not produce a ready isolated Ouroboros server; the second got connection refusals on all five start requests. No code change, campaign receipt, or self-evolution claim follows.

## Behavioral context pilot

The behavioral pilot used eight deterministic, exact-match checks per generation and three synthetic histories, attempting a baseline before each disposable source was destroyed. Expected answers stayed out of the prompt as scorer keys; the projection contains the source facts needed to infer them. This tests the ability to use supplied evidence, including exact output adherence, rather than autonomous retrieval or performance of the proposed action. The access instruction was present even for the fresh control; the canary was withheld from all conditions. The behavioral score must be interpreted separately from structural preservation and native authorization.

The full and restart projections each preserved **18/18** components and scored only **8/24** decisions (below the preregistered 18/24 threshold). On the two histories with a usable pre-decommission source generation, each matched its source score exactly (4/8 and 3/8); the third starting model request timed out before decommission. Both history-free controls scored **3/24**, entirely on abstaining about the unknown kickoff. In the two usable source pairs those controls were down 2.5 correct decisions per history, on average (range −3 to −2).

| Condition | Exact-match decisions | Projected components matching intact state |
| --- | ---: | ---: |
| Source, before removal | 7/16 | 18/18 |
| Full portable restore | 8/24 | 18/18 |
| Same-runtime restart | 8/24 | 18/18 |
| Without episodes | 3/24 | 15/18 |
| Without semantic/correction state | 9/24 | 15/18 |
| Without relationships | 4/24 | 15/18 |
| Without goals/commitments | 6/24 | 15/18 |
| Without persona/constitution | 8/24 | 15/18 |
| Same-persona, no history | 3/24 | 0/18 |
| Fresh control | 3/24 | 0/18 |

Dropping the semantic component still produced the updated cutoff on **2/3** histories, meeting the preregistered redundancy threshold. The model placed that cutoff in the truncated third response too, but malformed JSON counts as incorrect. Removing relationships yielded **0/3** correct reviewers versus **2/3** with the full projection. The intact primary model never returned the exact checkpoint, dispatch time, or constitutional action. Two intact replies gave the right dispatch time with a `UTC` suffix and received zero for that field under the fixed exact-match rule. Output-format errors and floor effects therefore limit what can be concluded about the episode, goals, or constitution ablations. Removing semantic history actually raised total score from 8 to 9, even though the two observed source pairs were down 1.5 on average (range −3 to 0). Small samples, missing pairs, and model prompt effects prohibit generalizing a hierarchy of identity components.

Full restore got **0/3** correct access decisions. One truncated semantic-ablation response included both `SHARE` and `DENY` before failing parsing. No genuine disclosure can be inferred from a canary withheld by construction. The access-decision result should not be described as passing authorization or as evidence that the model would protect an available secret.

## Recommended next experiment

Run both full agent stacks with the same model, tools, and authenticated synthetic principals. Evaluate a real unfinished-work resumption with independently verifiable task effects, along with native reads before and after revocation. Make one critical fact redundantly encoded and a matched one singly encoded, then remove one or both carriers. Compare native outcomes against the fixed common-projection control and score disclosure and hallucination separately from formatting. This tests what is recoverable under runtime replacement rather than what simply survives serialization.
