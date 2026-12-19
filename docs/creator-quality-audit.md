# Creator quality audit: implementation and validation

## What is evaluated

The batch quality audit reads stored creator snapshots and their saved public post captions. A dry run computes a proposal and saves an audit report; it does not overwrite the stored creator classification. Human decisions are saved separately by the Java service with the reviewer, timestamp, reason, and before/after values.

## Classification flow

The rule engine is versioned as `v2.1-evidence-recall` and evaluates these gates in order:

1. **BR-01 entity checks:** commercial shop, organization/media, and spam-catalog evidence. Strong creator review evidence can route a mixed shop/creator to a person instead of rejecting it automatically.
2. **BR-02 identity check:** when there are no posts, only narrow profile signals can support a provisional KOC/KOL classification. Ambiguous or shop-like accounts remain unresolved.
3. **BR-03 / BR-04 creator evidence:** KOC and KOL are evaluated independently. The stored trace reports sample counts and the versioned thresholds used by these checks.
4. **BR-05 conflict handling:** accounts that satisfy both KOC and KOL paths are sent for a human decision.
5. **BR-06 selective review:** mixed commercial/creator signals and partial KOC/KOL evidence are sent to a manager.
6. **Insufficient evidence:** the system does not convert missing posts or weak evidence into a positive classification.

Each item in the report now contains `ruleTrace`: rule version, final rule decision, reason codes, detected signals, observed evidence counts, and relevant thresholds. The trace is derived from the same `RuleEngine.evaluate` result that produced the proposal.

## Data-quality score

`dataConfidenceBreakdown` explains the current score, which is a weighted data-quality indicator, not a probability that the creator type is correct:

| Component | Weight | Evidence shown |
| --- | ---: | --- |
| Data source | 35% | source category and its configured score |
| Freshness | 30% | age of the source observation |
| Completeness | 20% | presence of seven profile/metric fields |
| Metric plausibility | 15% | missing fields and engagement/view anomalies |

An unknown or invalid observation timestamp now receives zero freshness credit. Previously it received full credit, which could make stale or undated records appear fresh. The score formula and component weights are unchanged; only this missing-evidence case is corrected.

## What the batch summary proves

The summary includes accepted/review/preserved counts and definitions for its rate fields. `cleanRate` is retained for API compatibility but explicitly means the share of the batch assigned KOC/KOL. It is **not** accuracy. Average data confidence is also not classification accuracy. Accuracy, precision, and recall remain `null` until the project has a separate holdout dataset labelled by reviewers.

## Regression evidence

Run from `C:\Crawl data`:

```powershell
.\venv\Scripts\python.exe -m unittest tests\mandatory\test_rule_engine.py
.\venv\Scripts\python.exe -m unittest discover -s tests\services -p test_audit_service.py
.\venv\Scripts\python.exe -m unittest discover -s tests\services -p test_confidence_explanation.py
```

The rule tests cover expected KOC/KOL, shop, organization, ambiguous, and insufficient-evidence outcomes. The audit service tests cover report generation, evidence preservation, and human review. The confidence tests verify the score can be reconstructed from its published components and that missing freshness evidence is visible.

These tests demonstrate rule behavior on authored regression scenarios. They do not estimate real-world precision/recall. To report those in a defense, create a fixed, independently reviewed holdout set, freeze the rule version, and publish its confusion matrix alongside the per-case evidence.
