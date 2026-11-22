#!/usr/bin/env python3
"""LiteLLM memory extractor — automatic memory capture (read/write side).

Reads the capture queue (JSONL of completion events produced by the
``memory_capture`` callback) and runs one LLM extraction pass per event to
distill durable knowledge: facts, decisions, policies, preferences, project
status.

Configuration comes from :mod:`memory_common` (a JSON config file + environment
variables). See ``config.example.json`` and the README for every knob.

Modes / flags:
  --dry-run (default): write proposed entries to a staging file only; no
                       /v1/memory writes.
  --live:              POST/PUT entries to /v1/memory with team/org scoping,
                       dedup and the overwrite policy:
                         - fact / pref / status: upsert (latest wins)
                         - decision / policy:    skip if the key already exists
  --rotate:            atomically rename the queue to a `.processing` file and
                       process that (so new callback appends go to a fresh
                       queue); delete it after. For scheduled runs.
  --limit N:           process at most N events (0 = all).
  --queue PATH:        override the queue path from config (diagnostics).

Semantic dedup: before extraction, existing entries for the event's scope
(its team + org) are fetched and passed into the prompt so the model does not
re-emit knowledge already stored.

The master key is read at runtime from the environment or a ``.env`` file
(see ``memory_common.master_key``) and is never persisted.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

import memory_common

SYSTEM_PROMPT = """\
You are a memory extractor for a company's agent swarm. Given one agent conversation turn, extract ONLY new, durable knowledge worth remembering across future sessions.

Durable = stable facts, decisions made, standing policies/rules, or preferences. NOT durable = ephemeral task detail, tool output, code, casual remarks, or anything already obvious from the conversation itself. Operational execution detail — commands run, scripts executed, tool usage, scheduled-job/automation procedure, skill-editing mechanics — is NOT durable knowledge and must not be extracted. Only emit something if it would still matter weeks from now. Do NOT re-emit knowledge already covered by the existing memory shown in the conversation context.

Respond with a JSON array of entries (or [] if nothing durable). Each entry:
{"tier": "team"|"org", "category": "fact"|"decision"|"policy"|"pref"|"status", "key": "kebab-case-slug", "value": "concise one-sentence markdown"}

- tier "org" ONLY for company-wide facts or policy; otherwise "team".
- key: short, stable, unique within its tier (it will be namespaced <tier>.<category>.<key>).
- value: one concise sentence; never include secrets, credentials, API keys, or code.

Output the JSON array only, nothing else."""


def _request(url, method, key, payload=None):
    headers = {"Authorization": "Bearer %s" % key, "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read().decode()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        body = e.read().decode() if hasattr(e, "read") else ""
        return e.code, (json.loads(body) if body else None)


def call_llm(messages, key, cfg):
    payload = {"messages": messages}
    model = cfg["extractor"]["model"]
    if model:
        payload["model"] = model
    status, data = _request(cfg["gateway"]["base_url"] + "/chat/completions", "POST", key, payload)
    if status != 200:
        raise RuntimeError("LLM call failed: HTTP %s" % status)
    return data["choices"][0]["message"]["content"]


def memory_get(key, master_key, cfg):
    status, data = _request(
        cfg["gateway"]["memory_url"] + "/" + urllib.parse.quote(key, safe=""), "GET", master_key
    )
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError("memory GET %s failed: HTTP %s" % (key, status))
    return data


def memory_post(entry, master_key, cfg):
    status, data = _request(cfg["gateway"]["memory_url"], "POST", master_key, entry)
    if status not in (200, 201):
        raise RuntimeError("memory POST %s failed: HTTP %s %s" % (entry.get("key"), status, data))
    return status


def memory_put(key, entry, master_key, cfg):
    status, data = _request(
        cfg["gateway"]["memory_url"] + "/" + urllib.parse.quote(key, safe=""), "PUT", master_key, entry
    )
    if status != 200:
        raise RuntimeError("memory PUT %s failed: HTTP %s %s" % (key, status, data))
    return status


def fetch_existing(team_id, master_key, cfg):
    """Return [(key, value), ...] already stored for this event's scope (team + org)."""
    prefixes = [team_id] if team_id else []
    prefixes.append("org")
    out = []
    seen = set()
    for p in prefixes:
        status, data = _request(
            cfg["gateway"]["memory_url"] + "?key_prefix=" + urllib.parse.quote(p), "GET", master_key
        )
        if status != 200:
            continue
        for it in (data.get("memories") or []):
            k = it.get("key")
            if k and k not in seen:
                seen.add(k)
                out.append((k, it.get("value") or ""))
    return out


def trim_messages(messages, tail=4):
    if not isinstance(messages, list):
        return []
    return messages[-tail:] if len(messages) > tail else messages


def fmt_msgs(messages):
    lines = []
    for m in messages:
        role = m.get("role", "?")
        content = m.get("content") or ""
        if isinstance(content, list):
            content = " ".join(
                str(p.get("text", "")) for p in content if isinstance(p, dict)
            )
        content = str(content)[:2000]
        lines.append("[%s] %s" % (role, content))
    return "\n".join(lines)


def parse_entries(raw):
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    start = raw.find("[")
    end = raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return [], raw
    try:
        parsed = json.loads(raw[start : end + 1])
        return (parsed if isinstance(parsed, list) else []), None
    except json.JSONDecodeError:
        return [], raw


def extract_from_event(event, key, cfg):
    team = event.get("team_id") or "(none)"
    user = event.get("user_id") or "(unknown)"
    model = event.get("model")
    conv = fmt_msgs(trim_messages(event.get("messages")))
    response = (event.get("response") or "")[:2000]

    existing = fetch_existing(event.get("team_id"), key, cfg)
    existing_str = "\n".join("- %s: %s" % (k, v[:160]) for k, v in existing) or "(none)"

    user_msg = (
        "Conversation context: team=%s, agent=%s, model=%s.\n\n"
        "Existing memory for this scope (do NOT re-emit):\n%s\n\n"
        "--- conversation (last messages) ---\n%s\n\n"
        "--- assistant reply ---\n%s\n"
        % (team, user, model, existing_str, conv, response)
    )
    raw = call_llm(
        [{"role": "system", "content": SYSTEM_PROMPT},
         {"role": "user", "content": user_msg}],
        key,
        cfg,
    )
    return parse_entries(raw)


def namespace_entry(entry, event):
    tier = entry.get("tier", "team")
    if tier not in ("org", "team"):
        tier = "team"
    if tier == "team" and event.get("team_id") is None:
        tier = "org"
    category = entry.get("category", "fact")
    key = (entry.get("key") or "").strip()
    value = (entry.get("value") or "").strip()
    if not key or not value:
        return None
    scope = "org" if tier == "org" else (event.get("team_id") or "team")
    full_key = "%s.%s.%s" % (scope, category, key)
    body = {
        "key": full_key,
        "value": value,
        "team_id": event.get("team_id") if tier == "team" else None,
        "metadata": {
            "category": category,
            "tier": tier,
            "source_agent": event.get("user_id"),
            "source_model": event.get("model"),
            "captured_at": event.get("ts"),
        },
    }
    if body["team_id"] is None:
        body.pop("team_id", None)
    return {"key": full_key, "value": value, "tier": tier, "category": category, "body": body}


def write_live(proposed, master_key, cfg):
    updatable = cfg["extractor"]["updatable_categories"]
    created = updated = skipped = errors = 0
    for p in proposed:
        key = p["key"]
        try:
            if memory_get(key, master_key, cfg) is not None:
                if p["category"] in updatable:
                    memory_put(key, p["body"], master_key, cfg)
                    updated += 1
                    print("  UPDATED %s" % key)
                else:
                    skipped += 1
                    print("  SKIPPED (existing %s) %s" % (p["category"], key))
            else:
                memory_post(p["body"], master_key, cfg)
                created += 1
                print("  CREATED %s" % key)
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print("  ERROR %s: %s" % (key, exc), file=sys.stderr)
    return created, updated, skipped, errors


def load_events(queue, rotate):
    if not rotate:
        if not os.path.exists(queue):
            return []
        return [json.loads(l) for l in open(queue) if l.strip()]

    proc_path = queue + ".processing"
    if os.path.exists(queue):
        os.rename(queue, proc_path)  # atomic; callback opens a fresh queue on next append
    if not os.path.exists(proc_path):
        return []
    events = [json.loads(l) for l in open(proc_path) if l.strip()]
    os.remove(proc_path)
    return events


def main():
    cfg = memory_common.load_config()

    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="write to /v1/memory; default dry-run")
    ap.add_argument("--rotate", action="store_true", help="atomically rotate the queue (scheduled runs)")
    ap.add_argument("--limit", type=int, default=0, help="process at most N events (0 = all)")
    ap.add_argument("--queue", default=None)
    args = ap.parse_args()

    queue = args.queue or cfg["extractor"]["queue_path"]
    staging = cfg["extractor"]["staging_path"]

    events = load_events(queue, args.rotate)
    if args.limit:
        events = events[-args.limit:]
    if not events:
        print("no events to process")
        return

    master_key = memory_common.master_key(cfg)
    proposed = []
    for i, ev in enumerate(events, 1):
        alias = ev.get("key_alias") or "?"
        try:
            entries, raw = extract_from_event(ev, master_key, cfg)
        except Exception as exc:  # noqa: BLE001
            print("[%d/%d] %s ERROR: %s" % (i, len(events), alias, exc), file=sys.stderr)
            continue
        if raw is not None:
            print("[%d/%d] %s unparseable: %r" % (i, len(events), alias, raw[:120]), file=sys.stderr)
        for e in entries:
            ns = namespace_entry(e, ev)
            if ns:
                proposed.append(ns)
        print("[%d/%d] %s -> %d entries" % (i, len(events), alias, len(entries)))

    if args.live:
        print("\nwriting %d entries to /v1/memory (live)...\n" % len(proposed))
        created, updated, skipped, errors = write_live(proposed, master_key, cfg)
        print("\nLIVE SUMMARY: created=%d updated=%d skipped=%d errors=%d" % (created, updated, skipped, errors))
    else:
        os.makedirs(os.path.dirname(staging), exist_ok=True)
        with open(staging, "w") as fh:
            for p in proposed:
                fh.write(json.dumps(p, ensure_ascii=False) + "\n")
        print("\nstaged %d proposed entries -> %s" % (len(proposed), staging))
        for p in proposed:
            print("  %-40s [%s/%s] %s" % (p["key"], p["category"], p["tier"], p["value"][:100]))


if __name__ == "__main__":
    main()
