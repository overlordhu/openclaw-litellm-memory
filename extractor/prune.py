#!/usr/bin/env python3
"""LiteLLM memory pruning — remove entries past their per-category retention.

Retention (days), measured from metadata.captured_at (fallback: row updated_at),
is configured in ``prune.retention_days`` (see ``config.example.json``).
Defaults: status 60, fact 180, pref 180, decision 365, policy 365.

Every entry past its retention is deleted (with a log line), so the store stays
bounded. The deletion log is the review trail for decision/policy entries — they
are not silently dropped without a record.

The master key is read at runtime from the environment or a ``.env`` file.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

import memory_common


def req(url, key, method="GET"):
    headers = {"Authorization": "Bearer %s" % key}
    r = urllib.request.Request(url, method=method, headers=headers)
    with urllib.request.urlopen(r, timeout=60) as resp:
        if resp.status == 204:
            return None
        return json.loads(resp.read().decode())


def age_days(entry):
    md = entry.get("metadata") or {}
    ts = md.get("captured_at")
    if ts is None:
        raw = entry.get("updated_at")
        if raw:
            try:
                ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
    if not ts:
        return 0
    return (time.time() - float(ts)) / 86400.0


def list_all(key, cfg):
    """Fetch all memories (paginated; the API defaults to page_size 50)."""
    out = []
    page = 1
    while True:
        data = req(cfg["gateway"]["memory_url"] + "?page=%d&page_size=500" % page, key)
        items = data.get("memories") or []
        out.extend(items)
        if len(out) >= (data.get("total") or 0) or not items:
            break
        page += 1
    return out


def effective_retention_days(entry, cfg):
    """Usage-aware retention: recently-recalled -> keep (inf); used-before ->
    double grace; never-used -> base retention. Natural priority beyond age."""
    prune = cfg["prune"]
    md = entry.get("metadata") or {}
    base = prune["retention_days"].get(md.get("category") or "fact", prune["default_retention_days"])
    last = md.get("last_recalled_at")
    if last:
        try:
            if (time.time() - float(last)) / 86400.0 < prune["recent_use_window_days"]:
                return float("inf")
        except (TypeError, ValueError):
            pass
    count = md.get("recall_count")
    if count:
        try:
            if int(count) > 0:
                return base * 2
        except (TypeError, ValueError):
            pass
    return base


def main():
    cfg = memory_common.load_config()
    key = memory_common.master_key(cfg)

    entries = list_all(key, cfg)
    deleted = kept = 0
    for e in entries:
        cat = (e.get("metadata") or {}).get("category") or "fact"
        retention = effective_retention_days(e, cfg)
        age = age_days(e)
        if retention != float("inf") and age > retention:
            req(cfg["gateway"]["memory_url"] + "/" + urllib.parse.quote(e["key"], safe=""), key, "DELETE")
            deleted += 1
            print("DELETED %-28s [%s] age=%.0fd (retention %dd)" % (e.get("key"), cat, age, retention))
        else:
            kept += 1
    print("prune: deleted=%d kept=%d" % (deleted, kept))


if __name__ == "__main__":
    main()
