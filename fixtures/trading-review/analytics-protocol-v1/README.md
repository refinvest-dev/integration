# Trading Analytics fixed vectors

These synthetic, non-sensitive vectors pin ADR-069. `input-identity-v1.json` contains two independently byte-hashed artifact samples (derived from the **unchanged** Normalization V1 public vector), exact AnalysisConfig, semantic identity, two grant variants and two runtime variants. `result-integrity-v1.json` is a separate result-projection vector with all three typed Metrics, an insufficient sample, an actual `0/1`, exclusion and prior baseline memberships, a loss→entry relation, holding distribution and empty Finding section. Its `referenceCatalog` is fixture-only cross-reference data and is **excluded** from logical result hashes; it is not a replacement for a real pinned Core LedgerRevision.

Expected SHA-256 values:

| Projection | Expected hash |
|---|---|
| AnalysisConfig | `cb99a38fd6d1506e6b6d1fc91fafee0b40b13ec946219eac8abeee06ea1ce1af` |
| Analytics semantic input | `fd11891b4aa4086c5b520cf947809ea9d165372aafe6ee99589a3ec45bc69851` |
| Analytics result digest manifest | `29fc9f6665cfe683c8d1a17be8292ab756a3057306738a06e3f6c752ecc4ff5d` |

The per-Metric and per-section expected hashes are in `result-integrity-v1.json`. Run `node fixtures/trading-analytics/verify-v1.mjs` from Context to independently recompute artifact byte sizes/SHA-256, manifest/config/input/Metric/section/evidence/result hashes, structural counts and reference catalog. The verifier uses a separate JavaScript canonicalizer and Node crypto; all vector hash inputs use ASCII strings and safe JSON integers, where its sorted-key serialization equals RFC 8785 JCS. Python `jsonschema` validates the two `.schema.json` files. Consumer implementations must independently recalculate these vectors using their production RFC 8785 implementation, not copy the expected values into results.

The two grant variants have different URI/expiry, and the two runtime variants different attempt/deletion generation; both share exactly the same `inputIdentity` root and expected semantic hash. The runtime tuples are unequal. Existing Normalization V1 files and hash specifications remain unchanged.

## Result V2

`result-integrity-v2.json` pins result V2 ([ADR-107](../../docs/trading-review/analysis/TRADING_REVIEW_ANALYSIS_RESULT_SIZE_POLICY.md)). Its expected result hash is `8ef0b0b6b18a4e8b49ab4b49307c895b6fc599c000a0727fcd26dec17e35ef7c`. The V1 result vector stays unchanged as a record; new Runs use V2 only.

The sections come from the Compute engine at `f7f6332`, run in a separate copy whose output was changed to the V2 shape, on 11 synthetic trades. `inputHash` and `analysisConfigHash` are taken from `input-identity-v1.json` only to fill the digest manifest, so the sections are not the result of that input. The vector covers:

- two pairs that share one baseline group, with 3 and 5 prior trades, and one pair without a baseline (`baselineGroupId` null, count 0);
- entries after the window that appear only as `SELECTION_BOUNDARY` memberships (`late-1`), and one that is a candidate of one loss and after the window of another (`entry-4`);
- a group whose `episodeIds` are in time order, not ID order.

Run `node fixtures/trading-analytics/verify-v2.mjs` to recompute every hash and check the group and candidate rules. `result-integrity-v2.schema.json` describes the file.
