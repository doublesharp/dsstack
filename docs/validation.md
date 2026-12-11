# Validation

## Installer and bundle checks

After changing the installer, bundle assembly, profiles, or skill references, run the test suite and `doctor` from the repository root. Set `TMPDIR` to an existing task-owned directory under the repository's output policy.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
python3 scripts/dsstack.py doctor
```

The tests cover link ownership and conflicts, read-only previews, bundle isolation, private additions, metadata, references, and resource preflight. `doctor` checks skill metadata and local references. In the source checkout it also checks `Skills:` declarations in the decision scenarios. Pass `--dest` to check the links in a host's skill directory. [Decision scenarios](../evals/scenarios.md)

## Provider checks

Use `--dest` with the owning bundle for link ownership. Use `--scan` for each additional provider root, or on its own to compare mixed installations.

```sh
python3 scripts/dsstack.py doctor --scan ~/.agents/skills --scan ~/.codex/skills --scan ~/.claude/skills
```

Supply existing skill directories. The read-only scan checks immediate child skills by declared name, including optional and separately installed skills. It flags broken directory links, duplicate names within a root, and different entrypoints, references, scripts, assets, or agent metadata across roots. Identical copies and links to the same source across hosts are fine. A host can omit optional skills. Check host configuration for disabled entries before changing files.

## Skill behavior checks

1. Choose a recurring request, a small fixture, and a run budget. Remove private details. Define observable outcomes before starting.
2. Give fresh agents the request alone with the old catalog, candidate catalog, and a control without the skill. Keep the task, model, tools, and budget fixed. Hide the scenario title, expected result, other runs, and `Skills:` line. Record which skills each agent chooses before supplying the matching instructions.
3. Have each agent complete the task on a fresh fixture. Grade the result blind to the variant. Check missed defects, working behavior, necessary checks, unnecessary actions, corrections, and where work stopped. Compare token use when the host reports it.
4. Separate discovery misses from execution mistakes. For an ambiguous miss, supply the skill directly in a fresh trial. Keep cuts that preserve required behavior and additions that correct a demonstrated failure.

Use these trials for changes to skill behavior. Keep raw outputs in the configured disposable directory and report the outcome briefly. [Design rationale](focus.md)
