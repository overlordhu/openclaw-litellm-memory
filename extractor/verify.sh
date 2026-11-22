#!/usr/bin/env bash
# Post-upgrade / periodic smoke test for the OpenClaw <-> LiteLLM memory connector.
#
# Verifies: LiteLLM health, /v1/memory readable, the capture callback fires,
# recall + prune scripts run, and both systemd timers are active.
#
# Usage:
#   sudo -n bash extractor/verify.sh
#
# Optional environment:
#   OPENCLAW_LLM_TEST_KEY     a per-agent virtual key used to trigger one test
#                             completion (proves the capture callback fires)
#   OPENCLAW_LLM_TEST_MODEL   model name for that test completion
#
# The master key is read via the shared config module and is never printed.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
export OPENCLAW_LITELLM_MEMORY_CONFIG="${OPENCLAW_LITELLM_MEMORY_CONFIG:-$ROOT_DIR/config.json}"

pycfg() {
  # $1 = Python expression over the loaded config dict; prints its value.
  PYTHONPATH="$SCRIPT_DIR" python3 -c "import memory_common; c=memory_common.load_config(); print($1)" 2>/dev/null
}

BASE_URL="$(pycfg "c['gateway']['base_url']")"
MEMORY_URL="$(pycfg "c['gateway']['memory_url']")"
MASTER_KEY="$(pycfg "memory_common.master_key(c)")"
QUEUE="$(pycfg "c['extractor']['queue_path']")"
QUEUE_DIR="$(dirname "$QUEUE")"

PASS=0; FAIL=0
ok()  { echo "  PASS: $1"; PASS=$((PASS+1)); }
bad() { echo "  FAIL: $1"; FAIL=$((FAIL+1)); }

# 1. LiteLLM health
curl -sS --max-time 5 -f http://localhost:4000/health/liveliness >/dev/null 2>&1 && ok "LiteLLM health" || bad "LiteLLM health"

# 2. /v1/memory readable (admin)
[ -n "$MASTER_KEY" ] && curl -sS --max-time 8 -f -H "Authorization: Bearer $MASTER_KEY" "$MEMORY_URL" >/dev/null 2>&1 \
  && ok "/v1/memory readable" || bad "/v1/memory readable"

# 3. systemd timers active
systemctl is-active --quiet litellm-memory-extractor.timer 2>/dev/null && ok "extractor timer active" || bad "extractor timer active"
systemctl is-active --quiet litellm-memory-prune.timer 2>/dev/null && ok "prune timer active" || bad "prune timer active"

# 4. recall + prune scripts run
python3 "$SCRIPT_DIR/recall.py" --all >/dev/null 2>&1 && ok "recall.py runs" || bad "recall.py runs"
python3 "$SCRIPT_DIR/prune.py" >/dev/null 2>&1 && ok "prune.py runs" || bad "prune.py runs"

# 5. capture callback fires (optional: needs a per-agent test key)
if [ -n "${OPENCLAW_LLM_TEST_KEY:-}" ]; then
  TEST_MODEL="${OPENCLAW_LLM_TEST_MODEL:-}"
  mkdir -p "$QUEUE_DIR"
  BEFORE=$(wc -l < "$QUEUE" 2>/dev/null || echo 0)
  MODEL_FLAG=""
  [ -n "$TEST_MODEL" ] && MODEL_FLAG=$(printf '"model":"%s",' "$TEST_MODEL")
  curl -sS --max-time 30 -o /dev/null -H "Authorization: Bearer $OPENCLAW_LLM_TEST_KEY" -H "Content-Type: application/json" \
    -d "{$MODEL_FLAG\"messages\":[{\"role\":\"user\",\"content\":\"verify: reply ok\"}]}" \
    "$BASE_URL/chat/completions"
  sleep 2
  AFTER=$(wc -l < "$QUEUE" 2>/dev/null || echo 0)
  if [ "${AFTER:-0}" -gt "${BEFORE:-0}" ]; then ok "capture callback fires (queue grew)"; else bad "capture callback fires (queue did not grow)"; fi
else
  echo "  SKIP: capture callback test (set OPENCLAW_LLM_TEST_KEY to enable)"
fi

echo "---"
echo "verify: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
