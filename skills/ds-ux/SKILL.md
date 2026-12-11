---
name: "ds-ux"
description: "Use for exploratory UX concepts, a seven-category UX scorecard, or measured design iterations with independent council scoring. Routine interface edits use ds-web."
---

# Choose the requested design task

- **Explore.** Map the audience and primary task, compare alternatives using the supplied constraints, and return the requested sketches or recommendations. Leave the app unchanged. Score only if asked.
- **Score only.** Inspect the current experience and return the matrix with observations. A single evaluator submits their own ratings and stops. A coordinator combines the requested independent ratings and stops before implementation.
- **Improve.** Score the baseline, then compare each candidate with the retained best. A quick round means one implementation and verdict. For a full run use [targets and rounds](references/targets.md). Respect user limits and preserve essential content and working journeys.

## Establish the baseline

- Identify users, primary journey, and references. Read [the rubric](references/rubric.md) and [scoring procedure](references/scoring.md).
- Reuse the project's app, login, seeds, and browser tools. Confirm the checkout and journey before capture. After two failed setup fixes, report the gap.
- Capture 390×844, 768×1024, and 1440×900 CSS viewports. Check 360px width and actual browser 200% zoom as stress cases; a resized viewport is not zoom. Use matched capture conditions and the project's disposable-output location.
- Exercise relevant states and supported themes from the rubric. Check [branding and sharing](references/finishing.md) where applicable.
- For council scoring, use fresh independent Codex, Claude, and Antigravity (Gemini 4 Neon High) evaluators for the baseline and each pair unless the user changes the roster. Give them matched evidence and hide desired scores, author identity, and other verdicts. Use [score.py](scripts/score.py) to combine matrices. Show the baseline scorecard.

## Improve and score

- Rotate Codex, Claude, and Antigravity (Gemini 4 Neon High) implementers unless the user chooses another order (in T3, check `orchestrator_capabilities` and select Antigravity's `gemini-4-neon` with `thought_level: "high"`). Keep one writer at a time. Report unavailable requested providers without substituting a solo or partial run.
- Give each writer the retained best, last feedback, one priority, and remaining rounds. Build on shared components, styles, and theme tokens. Preserve a recoverable previous best and unrelated edits.
- Apply the [paired scoring acceptance rule](references/scoring.md#acceptance); missing evidence leaves the decision pending.
- A rejection keeps the best unchanged. Try a different candidate within the remaining budget; do not resubmit unchanged work. At finish, restore only your unaccepted changes.

Run fast covering checks per candidate and slow required checks once on the final retained version. A failed required check blocks completion. Show each verdict and scorecard. Hand off the retained version, gains, checks, gaps, and stop reason.
