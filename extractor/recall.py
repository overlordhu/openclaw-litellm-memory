#!/usr/bin/env python3
"""LiteLLM memory recall — read side of the tiered memory subsystem (C4).

Queries ``/v1/memory`` and returns entries scoped to the CALLING AGENT's team
plus the org (company) layer.

Scoping is done client-side for robustness across LiteLLM versions: the
``/v1/memory`` route has historically been admin-only at the route gate, so
this reads with the master key and filters to org + the caller's team. Newer
LiteLLM releases expose native role-based visibility; the client-side filter is
a no-op on those versions and a correctness fallback on older ones.

The calling agent is derived from the workspace path in ``$PWD`` (fallback:
``--agent`` or ``AGENT_ID``). Team membership comes from the ``recall.team_map``
config (see ``config.example.json``).

Usage:
  recall.py                # list this agent's team + org memory
  recall.py <query>        # substring filter on key or value
  recall.py --all          # show all scopes (org + every team)
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import memory_common


def agent_id():
    explicit = os.environ.get("AGENT_ID") or os.environ.get("OPENCLAW_AGENT_ID")
    if explicit:
        return explicit
    m = re.search(r"/workspace/([^/]+)", os.getcwd())
    return m.group(1) if m else None


def list_memory(key, cfg):
    req = urllib.request.Request(
        cfg["gateway"]["memory_url"] + "?page_size=500",
        method="GET",
        headers={"Authorization": "Bearer %s" % key},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode())
    return data.get("memories") or []


def track_usage(entries, key, cfg):
    """Bump recall_count + last_recalled_at on each shown entry, so aging can
    favour frequently/recsantly used memories over never-used ones."""
    now = time.time()
    for e in entries:
        md = dict(e.get("metadata") or {})
        md["recall_count"] = int(md.get("recall_count", 0)) + 1
        md["last_recalled_at"] = now
        body = {"value": e.get("value"), "metadata": md}
        if e.get("team_id") is not None:
            body["team_id"] = e.get("team_id")
        try:
            req = urllib.request.Request(
                cfg["gateway"]["memory_url"] + "/" + urllib.parse.quote(e["key"], safe=""),
                data=json.dumps(body).encode(),
                method="PUT",
                headers={"Authorization": "Bearer %s" % key, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60):
                pass
        except Exception:
            pass  # usage tracking is best-effort


def main():
    cfg = memory_common.load_config()

    args = [a for a in sys.argv[1:]]
    show_all = "--all" in args
    args = [a for a in args if a != "--all"]

    agent = agent_id()
    if not agent:
        print("could not determine calling agent from $PWD; set AGENT_ID.", file=sys.stderr)
        sys.exit(1)

    query = None
    if args and not args[0].startswith("--"):
        query = args.pop(0)

    key = memory_common.master_key(cfg)
    entries = list_memory(key, cfg)

    team = cfg["recall"]["team_map"].get(agent)
    if not show_all:
        entries = [
            e for e in entries
            if (e.get("team_id") is None) or (team is not None and e.get("team_id") == team)
        ]

    if query:
        q = query.lower()
        entries = [
            e for e in entries
            if q in (e.get("key") or "").lower() or q in (e.get("value") or "").lower()
        ]

    limit = int(cfg["recall"]["limit"])
    scope = "all teams + org" if show_all else ("team=%s + org" % (team or "(none)"))
    # most recently updated first, capped so a large store can't bloat the context
    entries.sort(key=lambda e: e.get("updated_at") or "", reverse=True)
    total = len(entries)
    shown = entries[:limit]
    print("memory visible to %s (%s; %d entries):" % (agent, scope, total))
    for e in shown:
        print("- %s [team=%s] %s" % (e.get("key"), e.get("team_id"), (e.get("value") or "").strip()))
    if total > limit:
        print("  ...and %d more (narrow your query)" % (total - limit))
    track_usage(shown, key, cfg)


if __name__ == "__main__":
    main()
