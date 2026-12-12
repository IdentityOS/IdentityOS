# Indexed retrieval: design and scale evidence

Raw data: `raw/retrieval_scale.json`. Reproduce with:

```bash
python docs/reliability/retrieval_scale.py --sizes 1000 10000 100000 --queries 20 \
  --out docs/reliability/mission-02/raw/retrieval_scale.json
```

The probe is in-process, synthetic, and model-free. It does not touch a provider
or production identity state. It measures an inverted lexical index, not
embeddings; describing it as semantic search would be false.

## Design

* `MemoryStore` maintains `token -> {fragment_id}` and updates it on add,
  remove and replacement. `PersistentMemoryStore` warms the same index once from
  a single table read after a restart.
* A query expands known general synonyms (`finish/finalize/complete`,
  `summary/report`, `remove/delete`, `buy/purchase`, `remember/recall`). These
  are general lexical equivalences, not benchmark answers.
* Candidate generation starts from the rarest query tokens. A token present in
  more than 20% of records is treated as non-discriminating and cannot force
  corpus-wide expansion. The candidate set is capped at 2000. All query terms
  still score the candidates; only lookup is narrowed.
* Scope filtering happens before scoring: a record from another identity or
  another user is never a candidate.

## Measured scaling

| Records | Cold index build | p50 query | p95 query | Recall@5 | Precision@5 | RSS |
|--------:|-----------------:|----------:|----------:|---------:|------------:|----:|
| 1 000 | 0.016 s | 0.11 ms | 0.14 ms | 1.00 | 1.00 | 19 MB |
| 10 000 | 0.180 s | 0.13 ms | 0.15 ms | 1.00 | 1.00 | 30 MB |
| 100 000 | 4.30 s | 0.12 ms | 1.11 ms | 1.00 | 1.00 | 154 MB |

Restart (SQLite, 1 000 records): first query 74.8 ms (one bounded table read),
then warm p50 0.13 ms / p95 0.80 ms; the first query already reaches the planted
target. DB file 1.47 MB.

Correction chains: both the older and the correcting record are returned in
every size tested. Foreign-scope records returned: 0 in every size tested.

One million records was **not** measured. The host has 7 GB of RAM and was
running a live runtime plus llama-server (~2.8 GB) during the probe. The probe
refuses to start a size whose current RSS already exceeds its guard. This is a
resource limitation, not a result; `--sizes 1000000` is supported for a machine
with headroom.

## Before / after

The same probe at 100k records, with the index present but before the
discriminating-token bound, measured p50 1609 ms and p95 2901 ms: a query term
present in every record expanded the candidate set to the whole corpus. After
the bound, p50 is 0.12 ms and p95 1.11 ms with unchanged recall and precision on
the planted targets. The bound, not the dictionary, was the decisive fix.

## Honest limits

* Recall is measured on planted targets containing a rare marker term. It is not
  a general IR benchmark.
* The bounded fallback means a query composed only of non-discriminating words
  can miss a relevant record; it can never scan the corpus.
* Synonym expansion is a small curated general map, not a learned thesaurus.
* Per-record tokenisation is recomputed on replacement, which costs on writes;
  reads are the measured hot path.
