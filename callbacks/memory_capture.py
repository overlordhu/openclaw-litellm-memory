"""LiteLLM custom callback — automatic memory capture (C1: capture-only).

Observes every successful completion at the proxy edge and appends one JSON
event to the capture queue. A separate host-side worker (``extractor/extract.py``)
consumes that queue and writes durable facts to LiteLLM's ``/v1/memory``.

This callback is deliberately minimal:

- it never calls an LLM (no inline latency);
- it never fails agent traffic (all exceptions are swallowed);
- it records caller attribution from the per-agent virtual key
  (``user_api_key_user_id`` / ``user_api_key_team_id`` / ``user_api_key_alias``).

It runs *inside* the LiteLLM container, so its configuration is expressed as
environment variables (set in ``docker-compose.quickstart.yml``), not the host
config file:

- ``MEMORY_CAPTURE_QUEUE``                 queue path (default ``/app/capture/events.jsonl``)
- ``MEMORY_CAPTURE_AUTOMATION_MARKERS``    comma-separated substrings; completions whose
                                           prompt contains any marker are skipped
- ``MEMORY_CAPTURE_EXCLUDED_ALIASES``      comma-separated key aliases to skip
- ``MEMORY_CAPTURE_EXCLUDED_MODEL_PREFIXES`` comma-separated model prefixes to skip
                                           (default ``MCP:``)
"""

import json
import os
import threading
import time

from litellm.integrations.custom_logger import CustomLogger

QUEUE_PATH = os.environ.get("MEMORY_CAPTURE_QUEUE", "/app/capture/events.jsonl")

_write_lock = threading.Lock()


def _csv_env(name, default=()):
    """Split a comma-separated env var into a tuple of non-empty strings."""
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


# Operational run chatter that should not feed the memory pipeline. Scheduled
# automation jobs usually run through the same agent keys as normal turns, so
# they cannot be told apart by key or metadata; their prompts carry distinctive
# markers instead. Skip those completions so routine operational chatter does
# not become "durable knowledge". The run data itself stays traceable in the
# orchestrator's own run history.
AUTOMATION_MARKERS = _csv_env("MEMORY_CAPTURE_AUTOMATION_MARKERS")

# Key aliases whose traffic must never be captured (e.g. a meta/overseer agent
# whose own activity would otherwise feed back into memory). Purely optional.
EXCLUDED_ALIASES = _csv_env("MEMORY_CAPTURE_EXCLUDED_ALIASES")

# Model prefixes to skip. LiteLLM reports tool/function listing as model names
# prefixed with "MCP:"; those are not real completions.
EXCLUDED_MODEL_PREFIXES = _csv_env("MEMORY_CAPTURE_EXCLUDED_MODEL_PREFIXES", ("MCP:",))


def _dump(obj):
    """Best-effort serialization: pydantic models, dicts, lists/tuples, scalars."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:
            pass
    if hasattr(obj, "dict"):
        try:
            return obj.dict()
        except Exception:
            pass
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_dump(item) for item in obj]
    return None


def _is_automation(messages):
    if not isinstance(messages, list):
        return False
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list):
            content = " ".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
        content = str(content or "")
        for marker in AUTOMATION_MARKERS:
            if marker in content:
                return True
    return False


class MemoryCapture(CustomLogger):
    def _build_event(self, kwargs, response_obj, start_time, end_time):
        litellm_params = kwargs.get("litellm_params") or {}
        metadata = litellm_params.get("metadata") or {}
        model = kwargs.get("model") or ""

        # Skip the extractor's own LLM calls (master key has no key_alias) so
        # extraction never feeds back into the queue; skip excluded aliases and
        # excluded model prefixes; skip automation chatter.
        if not metadata.get("user_api_key_alias"):
            return None
        if metadata.get("user_api_key_alias") in EXCLUDED_ALIASES:
            return None
        if any(str(model).startswith(prefix) for prefix in EXCLUDED_MODEL_PREFIXES):
            return None
        if _is_automation(kwargs.get("messages")):
            return None

        response = _dump(response_obj)
        content = None
        usage = None
        if isinstance(response, dict):
            choices = response.get("choices") or []
            if choices:
                content = (choices[0].get("message") or {}).get("content")
            usage = response.get("usage")

        return {
            "ts": time.time(),
            "start": start_time,
            "end": end_time,
            "model": kwargs.get("model"),
            "user_id": metadata.get("user_api_key_user_id"),
            "team_id": metadata.get("user_api_key_team_id"),
            "key_alias": metadata.get("user_api_key_alias"),
            "messages": _dump(kwargs.get("messages")),
            "response": content,
            "usage": usage,
        }

    def _enqueue(self, event):
        line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
        queue_dir = os.path.dirname(QUEUE_PATH)
        if queue_dir:
            os.makedirs(queue_dir, exist_ok=True)
        with _write_lock:
            with open(QUEUE_PATH, "a") as fh:
                fh.write(line)
                fh.flush()

    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            event = self._build_event(kwargs, response_obj, start_time, end_time)
            if event is not None:
                self._enqueue(event)
        except Exception:
            pass

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            event = self._build_event(kwargs, response_obj, start_time, end_time)
            if event is not None:
                self._enqueue(event)
        except Exception:
            pass


capture_handler = MemoryCapture()
