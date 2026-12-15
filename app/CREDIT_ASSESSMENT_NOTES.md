# Cooperative assessment engine — implementation notes

This ZIP adds a first, isolated rules engine at `app/credit/cooperative_assessment.py`.
It uses the proposed weights: harvest coverage 40, repayment history 25, data completeness 15, cooperative verification 10, cooperative performance 10. Rating bands are Strong (70–100), Moderate (50–69), and Weak (below 50).

## Important implementation boundary

This is the calculation engine only. It is not yet connected to an API route, database persistence, investor dashboard, or the CSV development records. No migration is required for this isolated first step.

## Explicit scoring interpretations used in this prototype

- Harvest coverage: `min(low-end harvest revenue / amount to repay, 1) * 40`. It requires both monetary inputs. The current package model contains `expected_return_min/max`, but those fields are not safely interchangeable with verified harvest revenue and contractual amount due, so the engine does not infer them.
- Repayment history: `settled / (settled + overdue) * 25`. If neither count exists, this component is unavailable, not zero.
- Data completeness: five Boolean checks supplied by the caller, each worth 3 points. The exact five fields must be agreed and explicitly mapped before production integration; this engine does not silently choose them.
- Cooperative verification: 10 points only when the verified flag is true; otherwise 0. Unknown remains unavailable.
- Cooperative performance: `completed packages / total packages * 10`. This is a provisional operational definition, not a definition found in the supplied product requirements. Confirm it with the product owner before production use.

## Missing data and decision safeguards

If any component cannot be assessed, the overall score and rating are `null`, and status is `INCOMPLETE`. Missing information is never converted to zero. The result explicitly says it is advisory; a human reviewer and financial partner retain the final decision.

## Before production integration

1. Confirm the five completeness checks.
2. Confirm whether completed-package ratio is the intended performance measure.
3. Define the source of verified low-end harvest revenue and amount legally/contractually due.
4. Confirm whether settlement records are the correct unit for counting prior package repayment history (the current Settlement model is farmer/package-level).
5. Agree how multiple farmers and packages are aggregated to one cooperative assessment.
6. Add an authenticated investor-facing route, persistence/versioning and tests against approved business rules.
