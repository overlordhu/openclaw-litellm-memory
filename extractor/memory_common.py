#!/usr/bin/env python3
"""Shared configuration and helpers for the OpenClaw <-> LiteLLM memory connector.

This module is the single source of runtime configuration for the host-side
scripts (``extract.py``, ``recall.py``, ``prune.py``, ``verify.sh``). It keeps
the connector generic: every deployment-specific value — endpoint URLs, where
the master key lives, which model does the extraction, which agent belongs to
which team, and the retention schedule — is expressed as data, not hard-coded.

Configuration resolution order (later wins):

1. **Built-in defaults** (see :data:`DEFAULTS`).
2. **A JSON config file**, located via the ``OPENCLAW_LITELLM_MEMORY_CONFIG``
   environment variable, or discovered at (in order)::

       ./config.json
       ~/.config/openclaw-litellm-memory/config.json
       /etc/openclaw-litellm-memory/config.json

3. **Environment variables** for a small set of hot keys (see
   :data:`ENV_OVERRIDES`). The master key is *always* read from the environment
   or a ``.env``-style file and is never persisted to disk by this project.

The module is deliberately dependency-free (Python 3.9+ standard library only)
so the scripts run unmodified in minimal environments.

Example
-------
::

    import memory_common

    cfg = memory_common.load_config()
    print(cfg["gateway"]["memory_url"])      # "http://localhost:4000/v1/memory"
    key = memory_common.master_key(cfg)      # the LiteLLM master key (secret)
"""

from __future__ import annotations

import json
import os

__all__ = ["load_config", "master_key", "DEFAULTS", "ENV_OVERRIDES"]


# --------------------------------------------------------------------------
# Built-in defaults. Every key here can be overridden by the config file and
# (for the hot keys listed in ENV_OVERRIDES) by an environment variable.
# --------------------------------------------------------------------------
DEFAULTS = {
    "gateway": {
        # LiteLLM OpenAI-compatible chat completions endpoint (used by the
        # extractor to run the extraction LLM pass).
        "base_url": "http://localhost:4000/v1",
        # LiteLLM memory CRUD endpoint.
        "memory_url": "http://localhost:4000/v1/memory",
    },
    "auth": {
        # Name of the environment variable that holds the LiteLLM master key.
        "master_key_env": "LITELLM_MASTER_KEY",
        # Optional path to a `.env`-style file to read `master_key_env` from
        # when it is not present in the process environment. LiteLLM's
        # quickstart writes its master key to `.env` next to the compose file.
        "env_file": None,
    },
    "extractor": {
        # Model used for the extraction pass. Must be a model served by the
        # LiteLLM gateway named in `gateway.base_url`. `null` means "let the
        # gateway pick its default model".
        "model": None,
        # Host-side path of the capture queue. This is the same file the
        # in-container callback appends to, via a bind mount (see the compose
        # file and README "Paths").
        "queue_path": "./capture/events.jsonl",
        # Where `--dry-run` writes proposed entries (no /v1/memory writes).
        "staging_path": "./capture/staging/proposed.jsonl",
        # Categories that are upserted (latest wins) instead of skip-if-exists.
        "updatable_categories": ["fact", "pref", "status"],
    },
    "recall": {
        # Maximum number of entries recall.py prints (bounded context).
        "limit": 20,
        # Map of agent identifier -> team identifier. Agents not present are
        # treated as team-less (org/guardian tier): they only see org entries.
        # Populate this with your own fleet (see README "Team map").
        "team_map": {},
    },
    "prune": {
        # Retention in days, keyed by category. A missing category uses
        # `default_retention_days`.
        "retention_days": {
            "status": 60,
            "fact": 180,
            "pref": 180,
            "decision": 365,
            "policy": 365,
        },
        "default_retention_days": 180,
        # Entries recalled within this many days are protected from pruning.
        "recent_use_window_days": 90,
    },
}


# Environment variable -> (config section, config key). Values are coerced to
# int when the default is an int; everything else is passed through as a string.
ENV_OVERRIDES = {
    "OPENCLAW_LLM_BASE_URL": ("gateway", "base_url"),
    "OPENCLAW_LLM_MEMORY_URL": ("gateway", "memory_url"),
    "OPENCLAW_LLM_EXTRACT_MODEL": ("extractor", "model"),
    "OPENCLAW_LLM_QUEUE": ("extractor", "queue_path"),
    "OPENCLAW_LLM_STAGING": ("extractor", "staging_path"),
    "OPENCLAW_LLM_RECALL_LIMIT": ("recall", "limit"),
}


def _deep_merge(base, overlay):
    """Recursively merge ``overlay`` into ``base`` (dicts merge, scalars replace)."""
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def _default_of(section, key):
    return DEFAULTS.get(section, {}).get(key)


def _coerce(value, section, key):
    default = _default_of(section, key)
    if isinstance(default, int) and not isinstance(value, bool):
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    return value


def _find_config_file():
    """Return the path of the first existing config file, or ``None``."""
    explicit = os.environ.get("OPENCLAW_LITELLM_MEMORY_CONFIG")
    if explicit:
        return explicit if os.path.exists(explicit) else None
    candidates = [
        os.path.join(os.getcwd(), "config.json"),
        os.path.expanduser("~/.config/openclaw-litellm-memory/config.json"),
        "/etc/openclaw-litellm-memory/config.json",
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def load_config():
    """Return the merged configuration as a nested ``dict``."""
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy of defaults

    path = _find_config_file()
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            try:
                overlay = json.load(fh)
            except json.JSONDecodeError as exc:
                raise RuntimeError("invalid JSON in config file %s: %s" % (path, exc))
            _deep_merge(cfg, overlay)

    for env_name, (section, key) in ENV_OVERRIDES.items():
        raw = os.environ.get(env_name)
        if raw is not None and raw != "":
            cfg[section][key] = _coerce(raw, section, key)

    return cfg


def master_key(cfg):
    """Return the LiteLLM master key from the environment or a ``.env`` file.

    The key is a secret and is never printed or persisted by this project.
    """
    env_name = cfg["auth"]["master_key_env"]
    value = os.environ.get(env_name)
    if value:
        return value.strip()

    env_file = cfg["auth"].get("env_file")
    if env_file and os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith(env_name + "="):
                    return line.split("=", 1)[1].strip()

    raise RuntimeError(
        "%s not found in the environment or in %r; set it or configure "
        "auth.master_key_env / auth.env_file" % (env_name, env_file)
    )
