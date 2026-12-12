---
name: "ds-consult"
description: "Use for independent model reviews of substantial changes or consequential decisions, or when the user asks for a second opinion or model council."
---

# Independent opinions and councils

For a substantial change or consequential decision, make your own assessment and prefer a [council](references/council.md) with one reviewer from each of the other two providers among Codex, Claude, and Antigravity (Gemini 4 Neon). If you work outside that roster, prefer one reviewer from each. Handle small, well-understood tasks directly. For a focused second opinion, choose one reviewer from another provider.

Default Codex assignments to GPT-6.3 Astra (`gpt-6.3-astra`) with high reasoning effort unless the user specifies otherwise. Check model availability and sharing permissions early. Share only what the review needs. Keep local checks moving while access is pending. Report unavailable reviewers and continue permitted reviews without substituting models or providers.

Write a fresh brief: goal, exact repository/files or diff, constraints, completed checks, question, and stop boundary. Omit secrets, unrelated context, and your preferred verdict.

Keep implementation assignments separate. Writers can fix their assigned files. Independent reviewers inspect a stable revision, start no nested agents, and never judge their own edits. Inside T3 use [host delegation](references/t3.md). Elsewhere use [standalone CLIs](references/standalone.md).

Count only completed, substantive answers. Verify claims against the source before acting. Use one review round and at most one recheck of corrections unless the user requests another process.

Report the recommendation, supporting reasons, and unresolved disagreements. Consulting does not authorize implementation, messages, merges, or deployment.
