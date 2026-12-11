---
name: "ds-review"
description: "Use for a diff review, an application review for bugs, missed cases or performance problems, or independent review before handoff."
---

# Review for what breaks

Identify the requested scope, revision, and project rules.

- **Change review.** Read the full target diff, including staged and untracked changes when reviewing the working tree. Trace affected callers and dependencies.
- **Application review.** Start with the main user journeys, even on a clean checkout. Follow inputs through execution, storage, and the result shown to the user. Interrupt, retry, or change an input while work is pending. Check that the displayed, submitted, and saved state still agree. When revisiting a review, try a failure path the earlier checks missed. For performance claims, measure the same workload and check output equivalence.

- **Must fix:** a demonstrated violation of the ask or project requirements, regression, or security, data-loss, or fund-loss path. Rarity does not lower severity.
- **Follow-up:** improvements outside that boundary.

Give each finding's location, trigger, impact, and suggested fix. Reproduce it or trace the complete failure path and preconditions. Separate open questions from confirmed defects.

When fixes are requested, search the changed code once for the same root cause and reuse reproductions as regression checks. Do not expand that search into unrelated cleanup.

Honor requested reviewers and project requirements. For substantial changes prefer a cross-provider council with `ds-consult` when available. Give reviewers the ask, scope, and checks without suggesting a verdict. Reviewers inspect only and start no nested reviews.

Review once and recheck must-fix corrections once. Fix any new defect inside a correction without another review round unless requested. Finish with findings and remaining gaps; a review alone does not authorize edits or release.
