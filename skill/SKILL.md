---
name: openclaw-litellm-memory-recall
description: Recall team and company memory before acting. Run the connector's recall script to look up durable facts, decisions, policies and preferences relevant to the current task; scoped to your team plus the company-wide (org) layer.
---

# Recall team/company memory

Before starting a task that needs company or team context — durable facts,
prior decisions, standing policies, or preferences — recall the shared memory
store:

```bash
python3 /opt/openclaw-litellm-memory/extractor/recall.py "<query>"
```

- No query → list all memory visible to you (your team + the org layer).
- With a query → substring filter on the key or value.
- `--all` → every scope (normally not needed; use only to see cross-team context).

> Adjust the path above to where you installed the connector. The recall script
> derives *which* agent is calling from the workspace path in `$PWD` (or the
> `AGENT_ID` environment variable), then filters to that agent's team plus the
> org layer using the `recall.team_map` in `config.json`.

## When to use

- Before making a decision that may already be settled, or acting on a policy you should re-check.
- Before drafting anything that depends on company/team facts or established preferences.
- When a task references "what we decided" or "how we do X here".

## Notes

- The store is populated automatically from agent traffic (facts, decisions,
  policies, preferences, project status), tiered by team and the company-wide
  (org) layer — see the connector's `README.md`.
- Your recall is scoped to your own team plus the org layer; you will not see
  other teams' entries.
- The result is advisory context, not a directive — reconcile it with the task
  and your instructions.
