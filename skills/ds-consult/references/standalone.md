# Standalone route

Use this outside T3 when running another provider's CLI directly is allowed. Check the installed CLI's help for flags and confirm your account can use the selected model. Keep existing authentication, sandbox, approval, and project rules.

Put the brief and output in the project's configured disposable-output location. Write a fresh, nonempty brief for each consult.

Consulting Claude, read-only:

```sh
claude -p --no-session-persistence --model MODEL --permission-mode plan --disallowedTools "Edit,Write" < BRIEF
```

Replace `MODEL` and `BRIEF` with checked values. In Codex, launch Claude through host escalation with a short justification and `prefix_rule: ["claude"]` where supported. Host permission doesn't widen Claude's own tool permissions. Scope the task and completion condition in the brief; don't add permission-bypass flags.

Consulting Codex, read-only:

```sh
codex exec --ephemeral --sandbox read-only --cd REPO --model gpt-6.3-astra -c 'model_reasoning_effort="high"' --output-last-message OUTPUT - < BRIEF
```

Use the exact repository and configured output paths. Apply any user-requested model or effort in place of these defaults. Keep user and project config active, and don't add ignore-config, ignore-rules, or bypass flags.

Consulting Antigravity (Gemini 4 Neon), read-only:

Use the installed Antigravity CLI (`agy`) or another Gemini CLI only if its checked `--help` output confirms support for the selected model (prefer `gemini-4-neon`) and a permitted read-only review. Otherwise report it unavailable.

Run one CLI process per consult and follow it to completion. Silence alone doesn't justify starting a second one. A consult counts only when the process exits successfully with the requested answer. Timeouts, interruptions, exhausted budgets, and partial streams don't count. Keep raw output in the configured output location and report findings that hold up after checking them.
