# Paired UX scoring

## Judge briefs

Give each evaluator its own prior matrix for the retained best, never another provider's. Ask for both current matrices (previous best and candidate) and an observation for each changed score. Vary the pair's presentation order across evaluators and rotate which provider sees the candidate first across rounds; current paired observations take precedence over prior ratings.

## Capture conditions

Match browser, zoom, theme, display scale, route, data, scroll, state, loaded fonts, and settled animations between versions. Label captures so each comparison can be traced to its route and state.

## Reference comparisons

When the user supplies competitor examples or asks to beat another product, retain a fixed set of reference screenshots alongside the original baseline and current pair. Agree on relevant surfaces and capture conditions before scoring; do not choose weaker examples as the candidate improves. Judge visible reference design with the same categories, keeping partial observations separate from the app's journey scores. Missing competitor interaction evidence does not imply a working journey.

Have each evaluator compare the candidate, previous best, and references in the same pass. Report paired gains and reference rankings separately. A higher score for an unchanged reference is calibration drift, not product progress. Keep historical rows intact, explain changed ratings with observations, and use current paired comparisons rather than subtracting scores from different rounds. A changed reference set starts a separate comparison series within the remaining budget. Keep brand names out of image labels when practical.

## Retain the best

Pipe one JSON object to `python3 <skill>/scripts/score.py`. The [calculator](../scripts/score.py) takes the lowest independent score per cell and compares the 70/30 aggregates before rounding. Keep observations with the individual matrices.

- For baseline scoring, send `{"baseline": {"codex": MATRIX, "claude": MATRIX, "antigravity": MATRIX}}`. Replace each MATRIX with that reviewer's ratings. Each row lists mobile, tablet, then desktop. Example of one matrix:

```json
{
  "typography": [7, 8, 8], "hierarchy": [8, 8, 9], "spacing": [6, 7.5, 8],
  "contrast": [8, 8, 8], "iconography": [6.5, 7, 7], "polish": [6, 7, 8], "clarity": [7, 7, 8]
}
```

- For a pair, use the freshly paired previous best in `baseline`. Add `candidate` in the same shape, `recommendations` keyed by reviewer with `ACCEPT` or `REVISE`, and booleans `checks` and `journey` for passing fast checks and intact journeys/content. Send `null` for missing evidence. Read the returned `decision`, including `PENDING`. The exit status only indicates that the calculator ran.
- Only for an explicitly changed roster, repeat `--reviewer NAME` for each selected reviewer. Never drop a missing evaluator or substitute a writer's score.

Use each council's paired previous-best/candidate delta to decide progress. Keep the earlier score rows intact. Target checks use the retained best's combined matrix, including the baseline; a rejected candidate cannot satisfy the target. Disagreements feed the next implementation round; do not add debate or tie-break review loops.

The coordinator checks requested competitor rankings as well as the numeric target. Every council evaluator scores every candidate; a partial or single-model screening score cannot accept work or satisfy the target. If quota prevents the full council, report the blocker and stop within the remaining round budget instead of silently reducing the roster.

Keep a short record of the retained best and each failed hypothesis so the next provider tries a different fix rather than repeating a rejected candidate. Never change the rubric, hide essential content, or weaken journey checks to raise the score.

## Acceptance

ACCEPT requires a higher unrounded council aggregate, no category/device regression in any evaluator's matrix, unanimous ACCEPT recommendations from all council evaluators, passing fast covering checks, and an intact journey and essential content. Missing scoring-device, journey, or covering-check evidence leaves the decision pending. Unavailable stress checks are reported gaps unless required for acceptance by the ask. A regression means REVISE; request a decision only if deliberately pursuing that specific tradeoff.

## Reporting

After baseline scoring and each verdict, show the seven-category scorecard and update one compact table: round, implementer, council device totals/aggregate, paired delta, lowest category/device, decision, and accepted best. Distinguish pending/rejected scores from accepted progress. Explain subtle visual gains with matched crops or callouts when needed.
