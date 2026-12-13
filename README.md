# openclaw-litellm-memory

**Automatic, tiered, self-aging shared memory for fleets of [OpenClaw](https://docs.openclaw.ai) agents running through a [LiteLLM](https://docs.litellm.ai) gateway.**

This repository is a thin, dependency-free connector that sits in the request path between OpenClaw and LiteLLM and turns the agents' own traffic into durable, **team-scoped, company-wide knowledge** — captured automatically at the proxy edge, distilled by a single LLM pass, written to LiteLLM's built-in `/v1/memory` store, recalled on demand, and automatically aged out so the store never grows without bound.

---

## Table of contents

1. [What this is, and what it is not](#what-this-is-and-what-it-is-not)
2. [Motivation and positioning](#motivation-and-positioning)
3. [The use case in one paragraph](#the-use-case-in-one-paragraph)
4. [Architecture](#architecture)
5. [Components](#components)
6. [The memory model](#the-memory-model)
7. [Configuration reference](#configuration-reference)
8. [Installation](#installation)
9. [Per-agent keys and traffic attribution](#per-agent-keys-and-traffic-attribution)
10. [Operations](#operations)
11. [Security and privacy](#security-and-privacy)
12. [Limitations and caveats](#limitations-and-caveats)
13. [Related work](#related-work)
14. [License](#license)

---

## What this is, and what it is not

**It is** the glue that makes a *fleet* of agents remember as an *organization*: durable facts, decisions, policies, preferences and project status are extracted automatically from live traffic and stored in a shared, team-tiered memory, then served back on demand.

**It is not** a new database, a vector store, or a replacement for either OpenClaw's or LiteLLM's own memory. It deliberately reuses two primitives you already have:

- **LiteLLM's custom-callback hook** (`log_success_event`), which observes every completion at the proxy edge.
- **LiteLLM's `/v1/memory` CRUD API** (available since LiteLLM v1.83.10), which provides user/team-scoped, PostgreSQL-backed key-value storage.

Everything in between — deciding *what* is worth remembering, *where* it belongs, *whether* it is already known, and *when* it should be forgotten — is implemented here in about five small, standard-library-only Python files.

---

## Motivation and positioning

Before describing the mechanism, it is worth being precise about why this exists, because the memory space in 2026 is crowded and the honest answer to "isn't this already built?" is: **the pieces exist, but the specific assembly does not.**

### 1. LiteLLM provides the store, not the intelligence

LiteLLM's [`/v1/memory`](https://docs.litellm.ai/docs/memory_management) endpoints are a clean CRUD store scoped by `user_id`/`team_id`, with role-based visibility and an audit trail. But the store is *passive*: nothing observes your traffic and writes to it, nothing deduplicates semantically-similar facts, and nothing ages entries out. A store is a prerequisite, not a memory system.

LiteLLM's [custom callbacks](https://docs.litellm.ai/docs/observability/custom_callback) give you a hook that fires on every completion. But a hook is not a memory system either — it just hands you the raw request/response. Connecting that hook to the store, with extraction, scoping, dedup and aging, is exactly the work this repository does.

> **Trend to watch.** LiteLLM's memory surface is evolving quickly. The [v1.83.14 release notes](https://docs.litellm.ai/release_notes/v1.83.14/v1-83-14) (May 2026) describe `/v1/memory` as "consumed by the new agent loop" with "LLM-as-a-Judge" assistance. If LiteLLM eventually ships a first-class extract-and-age pipeline, part of this connector may become redundant — that is a feature of building on a fast-moving platform, and we say so plainly rather than claiming to have invented the store.

### 2. OpenClaw remembers *an agent*, not *a team*

OpenClaw's [built-in memory engine](https://docs.openclaw.ai/concepts/memory-builtin) is sophisticated: it indexes `MEMORY.md`/`USER.md`/daily notes, does keyword + vector + hybrid search, and even runs a background "dreaming" pass that consolidates a single agent's episodic notes into its curated core, with provenance tracking and recall lanes ([memory architecture](https://docs.openclaw.ai/concepts/memory-architecture)).

Crucially, that whole pipeline is **per-agent**: it operates on *one* agent's workspace files and produces *that* agent's memory. It does not give you a *shared, team-tiered store* where what agent A learned is automatically visible to agent B on the same team. In a fleet model — several specialized agents, some grouped into teams, some standing outside any team — you need a second layer that spans agents. That is the layer this connector provides.

### 3. The dedicated frameworks solve a different problem

General-purpose agent-memory frameworks — [Mem0](https://mem0.ai), [Zep](https://www.getzep.com), [Letta](https://www.letta.com), [Cognee](https://www.cognee.ai), [LangMem](https://langchain-ai.github.io/langmem/) — are excellent, but they are *standalone stacks* with their own stores, vector indexes and APIs. The 2026 consensus framing is that there is "no single best memory provider, only the best fit for your access pattern": Mem0 for "what did the user tell me", Zep for "what was true, and when", Letta for "let the agent decide what to remember and show me every edit".

None of them plug into the *specific* constellation this project targets — **OpenClaw agents authenticating to a LiteLLM gateway through per-agent virtual keys** — in a way that reuses the gateway you already run, attributes every memory to the agent that produced it, and keeps the whole thing as a handful of dependency-free scripts. If your goal is a heavyweight semantic/temporal memory layer with a vector database, one of those frameworks is the right tool. If your goal is "make my existing OpenClaw + LiteLLM fleet share durable knowledge, with bounded storage, for zero new infrastructure", this connector is the right tool.

### What we do *not* claim

This project does **not** claim to have invented agent memory, or to be better than Mem0/Zep/Letta at their own game. It claims a narrower thing: a faithful, minimal, well-documented realization of the *hybrid recall* pattern — **capture at the proxy edge, serve at the agent layer** — built out of the two primitives the OpenClaw + LiteLLM stack already gives you.

---

## The use case in one paragraph

You run several agents in OpenClaw, all routing their model calls through one LiteLLM gateway. Because each agent authenticates with its **own virtual key**, the gateway can attribute every request to a specific agent and team, and you can measure each agent's traffic independently. Grouping agents into **teams** then buys something more than metrics: the connector turns each team's traffic into **team-scoped shared memory** — so the researcher's finding becomes visible to every other researcher, but not to the finance team — while company-wide facts and policy live in an **org tier** everyone sees. Finally, because memory is a living resource and storage is finite, the connector **ages entries out automatically**: status rots after weeks, facts and preferences after months, decisions and policies after a year, and memories that keep getting recalled are protected. Storage stays bounded, and the store stays relevant.

---

## Architecture

The connector is a two-stage, queue-decoupled pipeline. The stages are separated by a file queue so that extraction never runs in the request path and can lag safely under load.

```
                         ┌──────────────────────────────────────────────┐
  OpenClaw agents        │                LiteLLM gateway               │
  (per-agent keys)  ───▶ │   success event ──▶ memory_capture callback  │
                         └───────────────────────┬──────────────────────┘
                                                 │ append JSONL (non-blocking)
                                                 ▼
                                      capture queue (events.jsonl)
                                                 │
                                                 ▼
                         ┌──────────────────────────────────────────────┐
                         │  extractor worker  (host, scheduled 15 min)  │
                         │   LLM pass → {tier, category, key, value}    │
                         │   dedup + scoping + overwrite policy         │
                         └───────────────────────┬──────────────────────┘
                                                 │ POST/PUT
                                                 ▼
                                      LiteLLM /v1/memory
                                      (org / team / agent tiers)
                                                 ▲
                                                 │ GET (team + org filter)
                         ┌───────────────────────┴──────────────────────┐
                         │  recall  (on-demand, per agent)              │
                         │  prune   (weekly, usage-aware retention)     │
                         └──────────────────────────────────────────────┘
```

There are four numbered capabilities (C1–C4), which also map to the recommended phased rollout in [Installation](#installation):

- **C1 — capture.** `memory_capture.py` observes every successful completion and appends one JSON event to the queue. It is non-blocking, never calls an LLM, and swallows all exceptions so agent traffic can never fail because of it.
- **C2 — extract (dry-run).** `extract.py` reads the queue and runs one LLM extraction pass per event, writing *proposed* entries to a staging file so you can inspect quality before anything is persisted.
- **C3 — extract (live).** The same script, with `--live`, writes validated entries to `/v1/memory` with team/org scoping and dedup.
- **C4 — serve.** `recall.py` reads back entries scoped to the calling agent's team + org, and `prune.py` deletes entries past their retention.

---

## Components

| File | Role |
|---|---|
| `callbacks/memory_capture.py` | LiteLLM `CustomLogger`; appends JSON events to the queue; skips master-key, excluded-alias, tool-listing and automation traffic (C1). |
| `config.yaml` | LiteLLM proxy config that registers the callback. Custom callbacks load **only** from a config file, never from the DB `/config/update` overlay. |
| `docker-compose.quickstart.yml` | The LiteLLM quickstart stack (proxy + Postgres) extended with the callback mount, `--config`, and `MEMORY_CAPTURE_*` environment. |
| `extractor/memory_common.py` | Shared config loader + master-key helper (standard library only). The single source of runtime configuration for the host-side scripts. |
| `extractor/extract.py` | Extraction worker: LLM pass → tiered entries → `/v1/memory` with semantic dedup and overwrite policy (C2/C3). |
| `extractor/recall.py` | Read side: team + org scoped recall, capped, with usage tracking (C4). |
| `extractor/prune.py` | Retention cleanup with usage-aware grace (C4). |
| `extractor/verify.sh` | Post-upgrade / periodic smoke test. |
| `systemd/` | `litellm-memory-extractor.{service,timer}` (every 15 min) and `litellm-memory-prune.{service,timer}` (weekly). |
| `skill/SKILL.md` | An OpenClaw skill that teaches agents to run `recall.py` before acting on shared context. |
| `config.example.json` | Annotated example of the host-side config file. |

Each script is intentionally self-contained and readable; the extraction prompt and the overwrite/retention policies are plain text at the top of `extract.py` and `prune.py` so you can tune them without reading the plumbing.

---

## The memory model

### Tiers

`/v1/memory` scoping is single-level, not an inheritance tree. The connector maps three logical tiers onto it:

| Tier | LiteLLM scope | Meaning |
|---|---|---|
| **org** | no `team_id`, no `user_id` | Company-wide fact or policy; visible to everyone. |
| **team** | `team_id` set | Department/project scope; visible to that team. |
| (agent) | `user_id` set | Per-agent scope; **not used by the extractor in v1** (see [Limitations](#limitations-and-caveats)). |

Inheritance is implemented in the **read layer** (`recall.py`): an agent sees `org` entries plus its own team's entries, never another team's. This is the single most important design constraint of the whole system.

### Categories and overwrite policy

The extractor classifies every durable statement into one of five categories. The category determines whether a re-observation of the same key updates the value or is skipped:

| Category | Meaning | Overwrite policy |
|---|---|---|
| `fact` | stable, verifiable fact | **upsert** (latest wins) |
| `pref` | a preference | **upsert** (latest wins) |
| `status` | project/current state (churny) | **upsert** (latest wins) |
| `decision` | a decision (who/what/when/why) | **skip if key exists** (never silently overwrite) |
| `policy` | a standing rule or directive | **skip if key exists** (never silently overwrite) |

The set of upsertable categories is configurable (`extractor.updatable_categories`).

### Key namespacing

Because `/v1/memory` list filters match the **key string** (not the scope), scope is encoded as a key prefix:

```
<scope>.<category>.<slug>

org.fact.company_name
it.fact.llm_stack
marketing.fact.brand_voice
research.decision.model_choice
```

This makes prefix recall work with a single `?key_prefix=<team>.` query. The extractor namespaces keys automatically from the producing event's `team_id`; you never write these by hand.

### Retention and aging

`prune.py` deletes entries past a per-category retention, measured from `metadata.captured_at`:

| Category | Retention |
|---|---|
| `status` | 60 days |
| `fact` / `pref` | 180 days |
| `decision` / `policy` | 365 days |

Aging is **usage-aware**, not a pure countdown:

- recalled within the last 90 days → **protected** (kept indefinitely while it stays useful);
- recalled at least once → **doubled grace period**;
- never recalled → **base retention**.

`recall.py` bumps `recall_count` and `last_recalled_at` in each shown entry's metadata, so "useful" memories naturally outlive "written and forgotten" ones. This is what keeps storage bounded *and* relevant: churny status dies fast, rarely-used facts age out on schedule, and the memories agents actually lean on stick around.

---

## Configuration reference

The connector is config-driven. There is no behavior hard-coded that is specific to any one deployment; everything is a variable. This section is exhaustive — it is the "how do I set *this* value" reference.

### Two configuration surfaces

1. **Host-side `config.json`** — read by `extract.py`, `recall.py`, `prune.py` and `verify.sh` via `memory_common.py`.
2. **In-container environment variables** — read by `memory_capture.py`, because the callback runs *inside* the LiteLLM container and cannot see the host filesystem.

### Host config file (`config.json`)

Copy `config.example.json` to `config.json` and edit. The file is located by, in order: the `OPENCLAW_LITELLM_MEMORY_CONFIG` environment variable, then `./config.json`, then `~/.config/openclaw-litellm-memory/config.json`, then `/etc/openclaw-litellm-memory/config.json`.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `gateway.base_url` | string | `http://localhost:4000/v1` | LiteLLM's OpenAI-compatible base URL. `extract.py` appends `/chat/completions` to run the extraction pass. |
| `gateway.memory_url` | string | `http://localhost:4000/v1/memory` | LiteLLM's `/v1/memory` CRUD base URL. |
| `auth.master_key_env` | string | `LITELLM_MASTER_KEY` | Name of the environment variable that holds the LiteLLM master key. |
| `auth.env_file` | string\|null | `null` | Path to a `.env`-style file to read `master_key_env` from when it is not in the environment. Set this to LiteLLM's `.env` (e.g. `./.env` in the quickstart layout). |
| `extractor.model` | string\|null | `null` | Model used for the extraction pass, served by the gateway named in `gateway.base_url`. `null` means "let the gateway pick its default". Choose the cheapest model you trust with language judgment. |
| `extractor.queue_path` | string | `./capture/events.jsonl` | **Host** path of the capture queue. Must resolve to the same directory the container writes to (see [Paths](#paths)). Use an absolute path when running under systemd. |
| `extractor.staging_path` | string | `./capture/staging/proposed.jsonl` | Where `--dry-run` writes proposed entries (no `/v1/memory` writes). |
| `extractor.updatable_categories` | array | `["fact","pref","status"]` | Categories that are upserted (latest wins) instead of skip-if-exists. |
| `recall.limit` | int | `20` | Maximum number of entries `recall.py` prints (bounds the context you hand the agent). |
| `recall.team_map` | object | `{}` | Map of **agent identifier → team identifier**. Agents absent are team-less (org/guardian tier) and only see org entries. See [Team map](#team-map). |
| `prune.retention_days` | object | see [table](#retention-and-aging) | Retention in days per category. |
| `prune.default_retention_days` | int | `180` | Retention for a category not present in `retention_days`. |
| `prune.recent_use_window_days` | int | `90` | Entries recalled within this many days are protected from pruning. |

### Host environment overrides

For containerised or one-off runs, a few hot keys can be overridden by environment variables without editing the file. All are optional; the config file wins where both would apply (env overrides are applied last, so **env wins** over the file):

| Environment variable | Overrides |
|---|---|
| `OPENCLAW_LLM_BASE_URL` | `gateway.base_url` |
| `OPENCLAW_LLM_MEMORY_URL` | `gateway.memory_url` |
| `OPENCLAW_LLM_EXTRACT_MODEL` | `extractor.model` |
| `OPENCLAW_LLM_QUEUE` | `extractor.queue_path` |
| `OPENCLAW_LLM_STAGING` | `extractor.staging_path` |
| `OPENCLAW_LLM_RECALL_LIMIT` | `recall.limit` |
| `OPENCLAW_LITELLM_MEMORY_CONFIG` | the config file path itself |

The master key is read from `LITELLM_MASTER_KEY` (or `auth.master_key_env`) in the environment, or from `auth.env_file`. It is **never** stored in `config.json`.

### Callback environment variables (in-container)

Set these in `docker-compose.quickstart.yml` (or however you run the proxy). They are read once at callback import time:

| Environment variable | Default | Meaning |
|---|---|---|
| `MEMORY_CAPTURE_QUEUE` | `/app/capture/events.jsonl` | In-container queue path (the directory is a writable bind mount). |
| `MEMORY_CAPTURE_AUTOMATION_MARKERS` | *(empty)* | Comma-separated prompt substrings. Completions whose prompt contains any marker are skipped, so scheduled/operational run chatter doesn't become "durable knowledge". |
| `MEMORY_CAPTURE_EXCLUDED_ALIASES` | *(empty)* | Comma-separated key aliases whose traffic is never captured (e.g. a meta/overseer agent). |
| `MEMORY_CAPTURE_EXCLUDED_MODEL_PREFIXES` | `MCP:` | Comma-separated model prefixes to skip (LiteLLM reports tool/function listing as model names prefixed `MCP:`). |

### `verify.sh` environment variables

| Environment variable | Meaning |
|---|---|
| `OPENCLAW_LLM_TEST_KEY` | A per-agent virtual key used to trigger one test completion, proving the capture callback still fires. If unset, that check is skipped. |
| `OPENCLAW_LLM_TEST_MODEL` | Model name for that test completion. |

### Team map

The `recall.team_map` maps an **agent identifier** (the OpenClaw agent id, or whatever `$PWD`/`AGENT_ID` resolves to) to a **team identifier**. Example:

```json
"team_map": {
  "agent-researcher": "research",
  "agent-writer": "content",
  "agent-dev": "engineering"
}
```

Agents **not** listed are treated as team-less: they only see `org`-tier entries. Use this to model "guardian" agents that sit outside the department chart. Keep this map in sync with the `team_id` values you assign on LiteLLM virtual keys (see the next section).

### Paths

The one genuinely easy mistake is the **queue path**. Three places must agree:

1. The in-container path the callback writes (`MEMORY_CAPTURE_QUEUE`, default `/app/capture/events.jsonl`).
2. The bind mount in `docker-compose.quickstart.yml` (`./capture:/app/capture`).
3. The host path the extractor reads (`extractor.queue_path`).

In the quickstart layout, run everything from the repository root: the container writes `/app/capture/events.jsonl` which is the host's `./capture/events.jsonl`, and `extractor.queue_path` defaults to `./capture/events.jsonl`. For a systemd install under `/opt/openclaw-litellm-memory`, the unit files set `WorkingDirectory` there and pass an absolute `OPENCLAW_LITELLM_MEMORY_CONFIG`, so relative paths still resolve correctly.

There is a second, equally silent failure: **ownership**. The `berriai/litellm` image runs as **`nonroot` (uid 65532)** in recent releases, and the callback writes the queue *inside* the container, so the host `./capture/` directory must be writable by that uid. If it isn't, the callback fails with a swallowed `PermissionError` and the store stops updating with no error anywhere. Fix: `chown 65532:65532 ./capture/` (the host-side extractor runs as root, so the read/rotate side is unaffected). Re-check after any LiteLLM image upgrade, since the runtime uid is image-specific.

---

## Installation

### Prerequisites

- A running **LiteLLM** proxy with **PostgreSQL** connected (the `/v1/memory` endpoints require Postgres; the `LiteLLM_MemoryTable` is created automatically).
- **OpenClaw** with agents whose model calls route through that LiteLLM gateway.
- Python 3.9+ on the host (standard library only — no `pip install` needed).

### Quickstart (compose-local)

```bash
git clone https://github.com/<owner>/openclaw-litellm-memory.git
cd openclaw-litellm-memory

# 1. LiteLLM master key + salt (do NOT regenerate the salt later)
printf 'LITELLM_MASTER_KEY=sk-%s\nLITELLM_SALT_KEY=sk-%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env

# 2. Start LiteLLM + Postgres with the capture callback mounted
docker compose -f docker-compose.quickstart.yml up -d

# 3. Config for the host-side scripts
cp config.example.json config.json
#    edit config.json: set extractor.model to a model your gateway serves,
#    and populate recall.team_map

# 4. Dry-run the extractor to inspect what it would write
python3 extractor/extract.py --limit 10

# 5. When you're happy with the quality, go live
python3 extractor/extract.py --live --rotate
```

Then schedule `extract.py` (every ~15 minutes) and `prune.py` (weekly) with the provided systemd units or your own scheduler.

> **`quickstart.sh` overwrites this compose.** If you also manage the gateway through LiteLLM's official `quickstart.sh` wrapper, its `update` action (and a fresh install) re-downloads the *stock* `docker-compose.quickstart.yml` over this repo's custom one, silently dropping the callback wiring — see [Limitations](#limitations-and-caveats).

### systemd

```bash
sudo cp systemd/litellm-memory-*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now litellm-memory-extractor.timer litellm-memory-prune.timer
```

The unit files assume an install at `/opt/openclaw-litellm-memory`; adjust `WorkingDirectory`, `ExecStart`, and `Environment` to match your layout.

### Smoke test

```bash
sudo -n bash extractor/verify.sh
```

With `OPENCLAW_LLM_TEST_KEY` set to a per-agent key, it also proves the callback still fires after a LiteLLM upgrade.

---

## Per-agent keys and traffic attribution

This connector leans on one property of the OpenClaw + LiteLLM setup: **every agent authenticates with its own virtual key**, which the gateway turns into `user_api_key_user_id`, `user_api_key_team_id`, and `user_api_key_alias` metadata on every request. That metadata is:

- what `memory_capture.py` uses to tag each event with its **source agent and team**;
- what `extract.py` uses to **scope** each memory to the right team;
- what gives you **independent per-agent traffic measurement** in LiteLLM's spend/logs, regardless of memory.

To set it up, create one virtual key per agent (and a team per team) on LiteLLM, and wire each OpenClaw agent to its key:

```bash
# create a team (before team-scoped memory)
curl -sS -X POST http://localhost:4000/team/new \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"team_id":"research","team_alias":"research"}'

# create a per-agent virtual key
curl -sS -X POST http://localhost:4000/key/generate \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" \
  -d '{"key_alias":"agent-researcher","team_id":"research","user_id":"agent-researcher",
       "metadata":{"name":"Researcher","role":"analyst"}}'
```

Then point each OpenClaw agent at that key (as a per-agent auth profile, not a shared `apiKey`) so all of its traffic is attributed to `agent-researcher`. The exact OpenClaw wiring is version-dependent; the essential invariant is that a real agent turn must show `user=<agent-id>` in LiteLLM's spend logs.

**Why teams, beyond metrics?** Attribution gives you measurement; teams give you *shared knowledge*. Two agents with the same `team_id` write into the same team tier and read each other's durable findings through `recall.py`, while agents in other teams (and team-less agents) are filtered out. The team map in `config.json` mirrors the `team_id` values you set on the keys.

---

## Operations

```bash
# recall: run from an agent's workspace (derives the agent from $PWD)
python3 /path/to/extractor/recall.py "query"     # team + org, capped
python3 /path/to/extractor/recall.py --all       # every scope (admin view)

# extraction: always dry-run first
python3 extractor/extract.py                     # stage proposed entries
python3 extractor/extract.py --live --rotate     # write live + rotate queue
python3 extractor/extract.py --limit 5 --live    # process at most 5 events

# pruning
python3 extractor/prune.py                       # deletes past-retention entries

# health / post-upgrade
sudo -n bash extractor/verify.sh
```

The recommended cadence is **extract every 15 minutes** (low latency from observation to memory) and **prune weekly** (aging is not time-critical). The systemd units encode these defaults.

---

## Security and privacy

- **The master key is the only credential this project reads.** It is read at runtime from the environment or a `.env` file and never persisted, printed, or committed. `recall.py`, `extract.py`, and `prune.py` all use it because LiteLLM's `/v1/memory` route has historically been admin-only at the route gate; team scoping is therefore enforced client-side (see [Limitations](#limitations-and-caveats)).
- **The capture queue contains raw conversation.** `capture/` is gitignored and should live on a private volume. It is rotated (deleted after processing) by `--rotate`. Never commit it.
- **The extractor is instructed never to emit secrets.** The extraction prompt explicitly forbids secrets, credentials, API keys and code. Treat this as a soft guarantee: the queue is raw, so keep it private regardless.
- **`config.yaml` ships `trusted_proxy_ranges: 0.0.0.0/0`** (the Docker default bridge) for a frictionless single-node evaluation. Narrow it to your actual subnet in production.
- **Memory poisoning.** Any system that re-injects remembered text is an injection surface (see OWASP Agentic Applications ASI06 and the MINJA line of research, arXiv:2503.03704). This connector's mitigation is conservative: it only *auto-writes* what the extractor's prompt allows, it never re-emits knowledge already stored (dedup), and decision/policy entries are never silently overwritten. It does **not** implement OpenClaw's provenance-gating; if you need structural trust boundaries for untrusted content, that belongs in the orchestrator layer.

---

## Limitations and caveats

1. **Read scoping depends on LiteLLM version.** On LiteLLM releases where `/v1/memory` is admin-only at the route gate, per-agent keys cannot read memory at all, so `recall.py` reads with the master key and filters to org + the caller's team client-side. On newer releases that expose native role-based visibility, this filter is a harmless no-op. Either way the observable behavior is the same; server-side team isolation (so a compromised agent key genuinely cannot list another team's entries) requires a LiteLLM version with that visibility model, or a custom proxy in front of it.
2. **`team_map` is manual.** When an agent joins or changes team, update both its LiteLLM `team_id` and `recall.team_map`. There is deliberately no sync between them.
3. **LiteLLM API drift.** If you run the `latest` image, callback signatures or `/v1/memory` shapes can change. Run `verify.sh` after any upgrade; a breakage shows up as an empty queue or a read failure.
4. **Extraction quality is prompt-bound.** The prompt rejects operational chatter, but prompt-based filters are soft. If noise recurs, tighten the prompt or add more `MEMORY_CAPTURE_AUTOMATION_MARKERS`.
5. **The agent tier is unused in v1.** The extractor writes org and team tiers only; per-agent (`user_id`) memory is intentionally deferred.
6. **Best-effort writes.** Capture and usage-tracking failures are swallowed by design so they can never block an agent turn. The tradeoff is that a broken capture path fails silently — `verify.sh` is how you notice (an empty queue is most often the `./capture/` ownership/uid-65532 issue described under [Paths](#paths)).
7. **LiteLLM's `quickstart.sh` overwrites this compose.** If you run the gateway through LiteLLM's official `quickstart.sh` wrapper (the menu-driven script that downloads `docker-compose.quickstart.yml`), its `update` action — and a fresh install on a new host — re-downloads the *stock* compose over this repo's custom one, silently dropping the three bind mounts and the `--config` flag. The capture callback then stops firing, and the systemd units are lost on a host move. Use one or the other: manage the gateway with this repo's compose, or re-apply the compose changes and reinstall the systemd units after every `quickstart.sh update` / machine move. `verify.sh` detects the breakage (empty queue, failed callback check).

---

## Related work

- LiteLLM [`/v1/memory`](https://docs.litellm.ai/docs/memory_management) — the store this project writes to.
- LiteLLM [custom callbacks](https://docs.litellm.ai/docs/observability/custom_callback) — the hook this project observes through.
- OpenClaw [built-in memory engine](https://docs.openclaw.ai/concepts/memory-builtin) and [memory architecture](https://docs.openclaw.ai/concepts/memory-architecture) — per-agent memory, complementary to this cross-agent layer.
- Mem0, [State of AI Agent Memory 2026](https://mem0.ai/blog/state-of-ai-agent-memory-2026); Zep; Letta; Cognee; LangMem — general-purpose agent-memory frameworks with their own stores and vector indexes.
- O'Reilly, [The AI Agents Stack (2026 Edition)](https://www.oreilly.com/radar/the-ai-agents-stack-2026-edition/) — "add agentic memory management only when your agent needs it".

**Scholarly anchors** (as cited in the OpenClaw memory documentation): *LongMemEval* (arXiv:2410.10813) on retrieval quality depending more on what was written than how it is indexed; *Generative Agents* (arXiv:2304.03442) on recency/importance/relevance weighting; sleep-time compute (arXiv:2504.13171) on offline consolidation; *PrefEval* (ICLR 2025) on preference adherence; MINJA (arXiv:2503.03704) and OWASP ASI06 on memory injection.

---

## License

[MIT](LICENSE) © 2026 OneWeb Kft.
