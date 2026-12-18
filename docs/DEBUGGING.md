# Debugging a call (operator guide)

How to go from "a caller had a problem" to the cause, with the signals the system already produces. There is no
end-to-end tracing across Telnyx and our functions: a call is correlated by its **conversation id** (logged on
every MCP tool call) and, inside our backend, by `trace_id` (one per request, passed to the ledger). Both joins
were confirmed on a live call. `/dv` happens before the conversation id exists in our logs; match it by time
and `call_ref`.

```bash
cd staymate-ai && set -a && . ./.env && set +a        # TELNYX_API_KEY for the API calls; never echo it
export API=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['api_url'])")
```

## 1. Is the backend healthy?
```bash
curl -s $API/health                                   # {"status":"ok"} — process up
curl -s $API/ready | python3 -m json.tool            # config, KV and ledger hops with latency and reason
.venv/bin/python scripts/monitor.py --once           # same checks + MCP tools/list; exit 1 if anything fails
.venv/bin/python scripts/smoke.py                    # read-only checks (no --book: no reservation is made)
```
`/ready` names the failing hop (`kv.reason`, `ledger.reason`) without secret values. The monitor and smoke
script take the URL from `--api-url`, `STAYMATE_CC_API_URL` or `.deploy/state.json`; an empty URL is a usage
error. One-minute failure detection: run `scripts/monitor.py --interval 20` in the background; each wait is
shortened by the time its checks took, and after two consecutive failed checks it prints `ALERT` naming the
failing hop (expected bound ≈ 2 × 20 s + 2 × 8 s ≈ 56 s at the default request timings — sized to stay under
one minute, not an unconditional wall-clock guarantee) and posts it to `ALERT_WEBHOOK_URL` if set. The full
runbook — which hop failed, `/ready` reasons, log filters, typical causes — is in the README,
"Detecting a failure within one minute".

## 2. Find the conversation
- **Portal:** Mission Control → AI Assistants → StayMate Receptionist → conversations. Open the call:
  transcript, recording (recording is on for the production assistant), node path. Copy the **conversation id**.
- **API** (Telnyx Conversations API):
  ```bash
  CONV=<conversation-id>
  mkdir -p .deploy/logs && curl -gsS -H "Authorization: Bearer $TELNYX_API_KEY" \
    "https://api.telnyx.com/v2/ai/conversations/$CONV/messages?page[number]=1&page[size]=50" > .deploy/logs/conv_messages.json
  ```
  Exports contain the caller's speech, phone numbers and booking credentials: keep them out of Git
  (`.gitignore` covers `conversation*.json`, `call_review*/`, `*.zip`, `*.csv`) and delete them after review.

What to read in the export:
| Field | Tells you |
|---|---|
| `metadata.flow_transitions` | Node path with edge type: `(expression, edge …)` or `(llm, edge …)` |
| message `metadata.flow_node_id` | Which node spoke each line (a farewell outside `goodbye` = prompt-node farewell bug) |
| `tool_calls` on assistant messages | Exact MCP tool arguments (`caller_confirmed`, `wants_changes`) |
| tool message + `dynamic_variables_set` | Tool result and the variables it stored (`booking_status`, read-back, token) |
| `llm_first_token_duration_ms`, `end_user_perceived_latency_ms` | Per-turn latency (undocumented fields; after a tool they include the tool round trip) |

## 3. Backend logs for that call
```bash
mkdir -p .deploy/logs
telnyx-edge logs staymate-cc-api --since 30m --last 250 --json > .deploy/logs/api_runtime.json
telnyx-edge logs staymate-cc-api --since 30m --last 250 --json --type invocations > .deploy/logs/api_invocations.json
telnyx-edge logs staymate-cc-ledger --since 30m --last 250 --json > .deploy/logs/ledger_runtime.json
telnyx-edge logs staymate-cc-api --tail --json        # live, during a test call
```
(`--limit` does not exist; use `--last`/`-n`.) Tool calls of one conversation, then everything with their
trace ids:
```bash
python3 - "$CONV" .deploy/logs/api_runtime.json <<'PY'
import json, sys
conv, path = sys.argv[1], sys.argv[2]
rows = [json.loads(r["message"]) for r in json.load(open(path))["data"] if r["message"].startswith("{")]
traces = {r["trace_id"] for r in rows if r.get("event") == "tool_call" and r.get("conversation_id") == conv}
for r in rows:
    if r.get("trace_id") in traces:
        print(r["ts"][11:23], r["event"], r.get("tool", r.get("route", "")), r.get("status", r.get("outcome", "")),
              f'{r.get("latency_ms", "")}ms', r.get("error_code", ""))
PY
```
Events: `dv_request` (outcome, `booking_enabled`, `phase`, `reads_ms`/`writes_ms`), `ledger_warm`, `tool_call`
(tool, status, `latency_ms`, `conversation_id`), `ledger_call` (route, http status, latency), `kv_call`,
`confirmation_rejected` (reason only: `too_soon`, `expired`, `mismatch`, `revoked`), `confirmation_declined`
(`revoked` true/false), `decline_not_revoked`, `ledger_retry`, `ledger_reconciled`, `ledger_write_unresolved`,
`flags_unavailable`, `flags_retry`. The ledger logs `bridge_request` with the same `trace_id`. Logs never
contain tokens, verification codes, phone numbers or guest names.

One worked end-to-end example — a live call (conversation `6c7f3389-…-4b60`) where a transient KV timeout on
the fresh flags read (trace `t-d1065…fdf1`) was spoken as "booking switched off", and the conversation/trace
correlation plus the API log lines isolated the failing hop — is in the README, "Detecting a failure within
one minute → A real debugging trail".

## 4. Typical symptoms
| Symptom | Look at | Usual cause / fix |
|---|---|---|
| "Let me read that back: none" | the transition after the `needs_confirmation` tool result | Phase one is announced by the collecting step itself, and the caller's answer must leave it via `(expression …) → booking_confirm`. A route into `booking_readback` right after phase one (or an `(llm …)` edge there) means an old workflow is live: re-run `apply_assistant.py` |
| Booked without a read-back | `create_booking` calls and their node | Phase two outside `booking_confirm`; check `confirmation_rejected` / `too_soon` lines |
| Credentials announced twice | `flow_node_id` of the announcement | Prompt node spoke after the tool result; the speak node `booking_confirmed` should be the only one |
| Call does not hang up | last nodes | Farewell from a prompt node without the goodbye transition; `goodbye → end_call` hangs up right after its audio |
| "trouble reaching our reservation system" | `tool_call status=error`, `ledger_call`/`kv_call` errors | `/ready`; cold ledger (first call after idle); KV latency |
| Booking unavailable at call start | `dv_request outcome` | `deadline` → KV slow (webhook timeout 4000 ms, deadline 3500 ms); `booking_enabled=false` → flag off |
| Told "booking is switched off" after confirming | `kv_call`/`flags_retry`/`flags_unavailable` lines, then `booking_flag_unavailable` | Flag read failed (fail closed) — the deployed build retries transient failures and returns `temporarily_unavailable` there instead; if live traffic ever hits it, re-run every step of the README trail |
| Lookup "not found" for a correct booking | `confirmation_rejected`, `ledger_call /v1/lookup` status `locked` | Too many failed attempts: 15 min per-reference lock or the hotel-wide hourly cap |

## 5. Fix and verify
1. Reproduce locally: `.venv/bin/python scripts/local_stack.py`, then
   `smoke.py --api-url http://127.0.0.1:8000 --book`.
2. Write a failing test (unit for logic, `tests/integration` for the real ledger over HTTP), fix, run
   `.venv/bin/python -m pytest -q` and `cd functions/ledger && npm test && npx tsc --noEmit`.
3. Keep the evidence private and note the case (symptom, trace id, conversation id, root cause) in the
   operator's log kept outside the repository — exports and transcripts never go into Git. Deploy with the
   approved procedure in [DEPLOYMENT.md](DEPLOYMENT.md) ("Re-running after a change"); in mixed-version states
   keep booking off until everything matches, then re-enable it.
