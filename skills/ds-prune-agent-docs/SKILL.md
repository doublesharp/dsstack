---
name: "ds-prune-agent-docs"
description: "Use when asked to audit or prune repository instructions for agents, replace agent-facing prose with executable checks, or run a blinded context ablation."
---

# Which instructions earn their space?

Honor read-only or narrower requests. Save the original text and baseline counts outside the checkout before editing.

## Inventory and classify

Run the [inventory](scripts/inventory.py) from the repo root before and after edits. Pass additional paths for custom rules and committed PR screenshots.

```sh
python3 <skill>/scripts/inventory.py [paths...]
```

It scans tracked and non-ignored working files, reports filesystem dates and estimates incoming links. Check omissions, skipped links, custom loaders, implicit discovery and generated references. Include nested AGENTS.md, CLAUDE.md, skills, Cursor and other editor rules, plans and archives.

Record path, LOC, bytes, modification date, referring files and disposition. Classify every Markdown, rule and skill file, splitting mixed sections. Preserve human-facing content, licenses, required policies and unrelated edits. For agent text use four buckets.

1. **Dead work.** Match each open item in plans, archives and PR captures to shipped code or a live tracker issue. Keep unresolved material if coverage or access is missing. Verify Git can recover deletions.
2. **Restatement.** Point to the code, schema, type or test that already defines the behavior.
3. **Enforceable.** Reproduce a violation. Add the smallest type, lint, AST rule or CI test that rejects it and accepts valid code.
4. **Keep candidates.** Isolate unlintable design or copy taste, non-obvious traps, decision rationale (ADRs) and external operations boundaries.

## Enforce first

Put passing checks in place before removing covered text. Block newly tracked plan/archive directories in CI, including renames. Remove instructions to maintain plans in Git or append per-PR feature summaries. Delete verified dead material and redundant prose. Route from a minimal root using exact helper names, rules and pitfalls. Link every surviving vocabulary and rule doc.

## Blind comparison

Choose 1–2 real repo tasks with objective automated checks. Before running, record prompts, budgets, rubric and prune rule outside the snapshots. Default to 8 points from fixed probes (tests, types, lints, policy) and 2 from a judge. Average per-task medians equally. Start with C, then consider B and A in order. Replace the retained set only for a gain of at least 2 points.

Export three clean snapshots from identical post-enforcement code. Strip `.git`, branch names and commit SHAs. Diff snapshots to verify only the tested text differs.

- A includes all original instructions and docs.
- B includes the thin root and pruned domain guidance.
- C includes only the minimal root.

Run three fresh isolated sessions per task per condition in shuffled order. Fix prompt, worker model, tools and budget. Prevent inherited context and cross-run access. Run unchanged probes. Give a judge from another model family only the task, rubric and randomly labeled diffs or artifacts. Lock scores before revealing labels.

Audit transcripts for auto-loaded, explicitly opened and unopened files. Mark unknowns. Missing runs, isolation or independent grades leave experimental cuts pending. For the [default rule](scripts/score.py), supply combined grades, repeating `--task` for a second task.

```sh
python3 <skill>/scripts/score.py --task A1 A2 A3 B1 B2 B3 C1 C2 C3
```

Retain the winning guidance and delete tested text it excludes. Keep verified cleanup and enforcement. A group score cannot establish which individual document helped. Turn recurring failures into tests or lints. Recheck links and required gates.

Report before/after files, LOC, bytes and token impact, distinguishing measured usage from estimates. Show individual scores, medians, verdict, unopened docs and unresolved items.
