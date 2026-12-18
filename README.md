# StayMate AI

An AI phone receptionist for a small hotel. A Telnyx Voice AI Assistant runs the call. It calls a Python Edge
Function (MCP tools and a dynamic-variables webhook), and that function uses a TypeScript HotelLedger Stateful
Actor for every reservation, with Telnyx KV for flags and caller context.

**Target users:** a small independent hotel (here the fictional StayMate Grand Hotel, 10 rooms, IST) whose front
desk cannot answer every call. Callers ask about availability and prices, book a room, and look up or cancel a
booking, on the phone, without touching an app.

## How this was built
Built with AI coding assistance; developed and validated across multiple sessions.

## What a caller can do
- Ask about availability and prices for Standard (5 rooms, 2 guests, ₹2,500 a night), Deluxe (3 rooms, 3 guests,
  ₹4,000) and Suite (2 rooms, 4 guests, ₹6,500). Stays are up to 14 nights, booked up to 365 days ahead. The
  hotel runs on IST and the checkout day is not charged.
- Book a room after hearing the details read back and saying yes. The caller gets a six-digit booking reference
  and a four-digit verification code, read digit by digit. Saying no, or asking to change something, revokes the
  read-back.
- Look up or cancel a booking with the reference and code; both are always required. References from earlier
  deployments (`SM` + six letters/digits, six-digit codes) still work. Cancellation is free until 24 h before
  14:00 IST on the check-in day.
- Ask hotel questions (check-in/out, parking, Wi-Fi, …) or ask for the front desk at any time.
- Returning callers hear only a generic "welcome back", because caller ID can be spoofed.

## Architecture

```
Caller ─ PSTN ─ Telnyx Voice AI Assistant "StayMate Receptionist"
                 (STT deepgram/flux · LLM zai-org/GLM-5.3-Flash · TTS Telnyx Ultra "Janvi" (en-IN)
                  · Conversation Workflow, 24–25 nodes)
                    │ assistant.initialization (signed)    │ MCP streamable HTTP (JSON), static Bearer
                    ▼                                      ▼
             staymate-cc-api  (Python Edge Function, ASGI + FastMCP)
               /dv  dynamic variables, 3500 ms internal deadline, fail-safe defaults
               /mcp 5 tools: check_room_availability · create_booking · get_booking_details
                             cancel_booking · get_hotel_information
               /health  /ready (per hop: config, KV, ledger)
                    │ HMAC-signed HTTP, bounded retries      │ KV REST (binding proxy)
                    ▼                                        ▼
             staymate-cc-ledger (TypeScript)           Telnyx KV  staymate-cc-kv
               HotelLedger actor "staymate-grand"       config/flags · hotel/info
               inventory · quotes · bookings ·          guest/<hash> · call/<ref>
               attempts · hourly caps — every
               multi-key write in one transaction
```

| Concern | Where it lives | Why |
|---|---|---|
| Inventory, quotes, bookings, lockouts, caps | HotelLedger actor (one instance) | Calls to one actor run one at a time and each transaction commits atomically, so the last room can't be sold twice |
| Booking flag, hotel info, caller snapshot, call context | KV | Fast reads required on every request or call; last-write-wins is acceptable for these |
| Validation, pricing, speech formatting, auth, retries | `staymate-cc-api` | Stateless logic, no data of its own |

A database is not used: one serialized actor instance per hotel covers the whole booking invariant, with no
extra service or connection pooling to manage.

### Safety properties
- **Idempotent booking.** `create_booking` takes a server-issued single-use `quote_id` (128-bit, valid 10 min),
  not dates. Retrying a quote returns the same reservation and code. Different details for it return `conflict`.
- **Unknown outcomes are never guessed.** A timeout is retried with the identical request (≤ 3 attempts, 8 s).
  If the result still can't be established, the caller hears "I can't tell whether it went through, please don't
  book again" and is handed to the front desk. They never hear a false "booked" or "not booked".
- **Fail closed.** A new reservation needs a freshly read `booking_enabled = true`. If KV is down or the flag is
  off, booking is refused. Lookups, cancellations and recovery of already-committed bookings keep working.
- **Secrets.** Verification codes are stored only as salted, peppered HMACs. The derivation key can be rotated
  without breaking replays. Logs never carry phone numbers, codes, quote ids, names or tokens.
- **Two-phase writes with revocation.** The first booking or cancel call writes nothing and returns a
  read-back plus a signed token. Only a "yes" at least 6 s later, within 180 s, writes. A "no" or "change"
  stores a revocation watermark in the actor, so that token can never write afterwards.
- **Abuse limits.** Each reference locks for 15 min after 5 wrong codes, and the hotel-wide cap is 60 failed
  verifications per hour. Hotel-wide caps also allow 600 quote options and 30 new bookings per hour.

### Static MCP authentication (initial deployment)
One static bearer token is used for every call. It is stored in a Telnyx integration secret (the MCP server's
`api_key_ref`) and in the Edge secret `STAYMATE_CC_MCP_STATIC_TOKEN`. Requests without the right
`Authorization: Bearer …` header get 401 before any tool runs. The token is never logged.
**What it does and doesn't prove:** it proves the request comes from our Telnyx integration. It says nothing about
which customer is calling. Customer-level protection therefore comes from the capabilities above. Its limits:
quotes are not bound to a call; there is no per-caller lockout, only per reference; logs carry the Telnyx
`conversation_id` from MCP request metadata but there is no end-to-end trace; a leaked token is a full
integration credential until rotated. Per-call tokens, which remove these limits, are implemented behind
`STAYMATE_CC_MCP_AUTH_MODE` as a future enhancement and are not needed to deploy.

### Voice configuration
Source of truth: [scripts/assistant_config.py](scripts/assistant_config.py). It generates
[assistant/assistant.json](assistant/assistant.json) and [assistant/mcp_server.json](assistant/mcp_server.json),
plus [assistant/assistant_workflow_test.json](assistant/assistant_workflow_test.json): a standalone, backend-free
workflow-test assistant ([docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), optional workflow test). Every model, voice and
field name follows the Telnyx API reference; each can be overridden with `STAYMATE_CC_*` (reasons in
[ARCHITECTURE](docs/ARCHITECTURE.md), "Voice pipeline").

| Setting | Value |
|---|---|
| Assistant | StayMate Receptionist, for StayMate Grand Hotel; English; Asia/Kolkata; INR |
| LLM | `zai-org/GLM-5.3-Flash` (the documented fast default), fallback `zai-org/GLM-5.2` (documented as stronger at tool calls) |
| STT | `deepgram/flux`, language `en`, end-of-turn threshold 0.8 / timeout 5 s, key terms for room names and the NATO alphabet |
| TTS | Telnyx Ultra "Janvi - Steady Agent" `Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8` (Indian English, female), speed 1.0 |
| Turn-taking | barge-in on, opening (AI disclosure) not interruptible, Flux end-of-turn detection |
| Telephony | Krisp noise suppression, 15-min call limit, 45 s idle timeout |
| Webhook | `/dv`, 4000 ms timeout (3500 ms whole-request deadline in the API), safe defaults (`booking_enabled=false`) |
| Workflow | 25 nodes / 78 edges: routing-only intent nodes, two-phase booking/cancellation with status-expression routing of the caller's answer and of decline/change; the node that ran a tool speaks the server's message once, speak nodes announce verified outcomes (reference and code, unknown outcome) and serve "say it again" requests, a goodbye transition from every prompt node, transfer and hangup are shared tools. Without a transfer tool: 24 nodes / 77 edges and the handoff speaks the front desk number |

Indian English is not documented for any Telnyx STT engine or voice, so accent handling is a live-test item. The
prompts ask callers to spell names, read dates back with weekdays, and say amounts in rupees.

## Live endpoints
These are the deployed endpoints of the live build:
- API base: `https://staymate-cc-api-e15dc095-a.telnyxcompute.com`
- MCP: `https://staymate-cc-api-e15dc095-a.telnyxcompute.com/mcp`
- Dynamic variables: `https://staymate-cc-api-e15dc095-a.telnyxcompute.com/dv`
- Health: `https://staymate-cc-api-e15dc095-a.telnyxcompute.com/health`
- Readiness: `https://staymate-cc-api-e15dc095-a.telnyxcompute.com/ready`
- Ledger health: `https://staymate-cc-ledger-24c7dea6-0.telnyxcompute.com/health`
- Demo phone number: `+1 224 502 7715`

## Run it locally
Prerequisites: Python ≥ 3.10, Node ≥ 22.18 (built-in TypeScript type stripping; developed on Python 3.10 and
Node 24), the `uv` installer (the Edge CLI resolves Python dependencies with it; only needed for deploying).
Runtime dependencies are pinned by range in `functions/api/pyproject.toml` (fastmcp ≥ 4.1 < 5, pydantic 2,
httpx < 1, cryptography ≥ 42) and `functions/ledger/package.json` (`@telnyx/edge-runtime`).

Install in this order — the pytest integration suite starts the ledger dev server, which needs the ledger's
dependencies in place first:

```bash
(cd functions/ledger && npm ci)      # 1. ledger dependencies first
python3 -m venv .venv                # 2. then the Python environment
.venv/bin/pip install 'fastmcp>=4.1,<5' 'pydantic>=2.7,<3' 'httpx>=0.27,<1' 'cryptography>=42' \
                      pytest pytest-asyncio uvicorn
.venv/bin/python -m pytest -q        # 3. 485 tests expected to pass
.venv/bin/python scripts/local_stack.py   # 4. api :8000 + ledger :8787, in-memory KV, booking enabled
```

In a second terminal:
```bash
export STAYMATE_CC_MCP_STATIC_TOKEN=local-static-token-not-for-production
.venv/bin/python scripts/smoke.py --api-url http://127.0.0.1:8000 --book   # 21 PASS lines expected   # health → tools/list → book → lookup → cancel
.venv/bin/python scripts/race.py  --api-url http://127.0.0.1:8000          # last-room race; each booking waits ~7 s for the token age: 1 confirmed / 9 sold_out
.venv/bin/python scripts/monitor.py --api-url http://127.0.0.1:8000 --interval 5
```

Every setting uses the `STAYMATE_CC_` prefix: Telnyx Edge secrets are org-scoped, so generic names would collide
with another deployment in the same org. `scripts/deploy.py`, `scripts/apply_assistant.py` and
`scripts/seed_kv.py` are **dry run by default**: they validate and print the plan. Their `--live` mode creates or
changes billable Telnyx resources and needs the owner's approval. Deployment from scratch:
[DEPLOYMENT.md](docs/DEPLOYMENT.md).

### Environment variables
All are Edge secrets with the `STAYMATE_CC_` prefix; `.env.example` lists them, `scripts/gen_secrets.py` makes
the random ones. Values are never logged.

| Name | Used by | Purpose |
|---|---|---|
| `LEDGER_HMAC_KEY` | both | Signs API → ledger requests |
| `LEDGER_ADMIN_KEY`, `VERIFICATION_PEPPER` | ledger | Admin routes; pepper for stored code hashes |
| `CODE_DERIVATION_KEY` (`_PREVIOUS` optional) | api | Derives the 4-digit codes; the previous key is kept for rotation |
| `CALLER_HASH_KEY` | api | Hashes caller numbers for snapshots and logs |
| `MCP_STATIC_TOKEN`, `MCP_AUTH_MODE` | api | The bearer the MCP registration presents; `static` |
| `DV_SIGNATURE_MODE`, `TELNYX_PUBLIC_KEY` | api | `/dv` signature verification |
| `DV_DEADLINE_MS` | api | `/dv` whole-request deadline, 3500 (≤ webhook timeout 4000 − 300) |
| `FRONT_DESK_NUMBER` | api | Spoken in the handoff when no transfer tool exists |
| `CONFIRM_MIN_AGE_S`, `CONFIRM_BOOK_TTL_S`, `CONFIRM_CANCEL_TTL_S` | api, optional | 6 / 180 / 180 s confirmation timing |
| `LEDGER_URL`, `KV_NAMESPACE_ID` | api | Filled in by `deploy.py` |
| `MCP_TOKEN_KEY`, `MCP_ENC_KEY` | api, optional | Only for the future per-call auth mode |

### MCP tools

| Tool | What it does |
|---|---|
| `check_room_availability` | Quotes for dates, guests and room type; each quote is a single-use id valid 10 min |
| `create_booking` | Phase one: read-back plus token. Phase two (`caller_confirmed:true` + token): books. With `caller_confirmed:false`: revokes the token; `wants_changes` returns to collection |
| `get_booking_details` | Booking by 6-digit reference + 4-digit code |
| `cancel_booking` | Same two phases as booking, with free-cancellation rules; a decline keeps the booking |
| `get_hotel_information` | Check-in/out, parking, Wi-Fi and other hotel facts from KV |

## Detecting a failure within one minute
Edge Functions only have HTTP triggers, so detection runs off-platform. `scripts/monitor.py` calls `GET /ready`
and — when `STAYMATE_CC_MCP_STATIC_TOKEN` is set — an authenticated MCP `tools/list` (otherwise the MCP check is
reported as skipped). Each cycle's wait is shortened by the time its checks took, so slow checks do not stretch
the cadence. After two consecutive failures it prints `ALERT` naming the failing hop and posts it to
`ALERT_WEBHOOK_URL` if that is set. The expected detection bound at the default timings (20 s interval, 8 s
request timeout) is ≈ 2 × 20 s + 2 × 8 s ≈ 56 s — sized to stay under one minute; it is a bound of the request
timings, not an unconditional wall-clock guarantee.
Local rehearsal: stopping the ledger process produced `"failing": ["ledger"]` twice, then the ALERT.

Signals available: one structured JSON log line per request (`tool_call`, `dv_request`, `kv_call`,
`ledger_call`, `flags_unavailable`, `ledger_retry`, `ledger_reconciled`, `ledger_write_unresolved`, …, all with
`trace_id` and never with credentials), `/ready` with the per-hop `config` / `kv` / `ledger` checks, and the
ledger's `GET /v1/stats` counters (quotes, bookings, replays, conflicts, sold_out, failed_verifications,
lockouts, rate_limited).

**When the alert fires, check in this order:**
1. **Which hop?** The ALERT's `failing`: `config`, `kv`, `ledger`, `mcp_tools_list` or `api_unreachable`.
2. **`/ready` reason.** `curl $API/ready`: `config.missing` lists secret *names*; ledger `http_401` means the
   bridge keys differ between the functions; a ledger timeout means the ledger is slow or down.
3. **Logs.** `telnyx-edge logs staymate-cc-api --since 10m --json`. Filter `level=error`, then follow one
   `trace_id` from `tool_call` to `ledger_call`. `tool_call` lines carry `conversation_id` (the Telnyx
   conversation), so a Portal conversation can be matched to its tool calls; see [DEBUGGING](docs/DEBUGGING.md).
4. **Typical causes.** `ledger_write_unresolved` / `ledger_retry` → ledger latency (callers hear "can't tell",
   then the front desk); `flags_unavailable` → KV (booking stays closed by design); `ledger_rate_limited` →
   hourly cap reached; `dv_request outcome=deadline` → KV latency (callers get safe defaults; `phase` and
   `reads_ms`/`writes_ms` show which step used the budget).
5. **Ledger state.** `GET /v1/stats` on the ledger (signed with the bridge key) returns its counters.

### A real debugging trail (from a live call)
**Symptom.** On a live phone call (conversation `6c7f3389-…-4b60`), the caller confirmed the
read-back ("yes, please") and was then told booking was switched off — the call reported `booking_disabled` for
phase two and no reservation existed. Availability and phase one had worked minutes earlier.

**Signal that found it.** The Portal conversation id matched the API's `tool_call` log lines by
`conversation_id`; trace `t-d1065…fdf1` joined that tool call to its ledger request. The tool call had
taken ~4 s and returned `booking_disabled`; the API log around it showed the fresh `config/flags` read failing
with a `TotalTimeout` after ~3 s. So the flag had not been read as "off" — it had not been read at all.

**Root cause.** `create_booking` phase two re-reads the booking flag fresh (a booking must not slip in after the
hotel switches booking off) with a single KV call bounded at 3 s. KV through the Edge `[telnyx]` binding proxy is
usually about 1 s, but is sometimes slower. On a failed fresh read the reader returns "unavailable", the fail-closed
path sent `replay_only`, and with no committed booking for that quote the ledger correctly answered
`booking_disabled` — a transient KV failure was spoken as "booking is switched off". Safety held (nothing was
written); the UX and wording were wrong.

**Fix.** Tool flag reads (not `/dv`) now retry transient failures only: up to 2 attempts of ≤ 2.5 s within a 5 s
budget, retrying transport errors, timeouts, 429 and 5xx, and never falling back to a cached value after a failed
fresh read. An unreadable flag yields `temporarily_unavailable` (with no workflow edge on it) instead of
`booking_disabled`, so the call stays in the step and the caller can retry with the same token (TTL 180 s). The
budget fits the tool timeout: 5 s flags + 8 s writes + 1 s margin < 15 s MCP tool timeout.

**Regression tests.** `tests/unit/test_live_call_fixes.py`, `tests/unit/test_total_timeouts.py` and
`tests/integration/test_end_to_end.py` pin the retry with the same token, the budget, real-socket bounds and
the recovery of a committed booking with KV down.

## Verification status
**Verified live (deployed, owner-run):** both Edge Functions ship and answer `/health` and `/ready`; KV REST
from inside the function (via the `[telnyx]` binding proxy) reads and writes; the FastMCP lifespan bridge runs on
Edge; the generated assistant payload is accepted (its Portal MCP test button connects: the integration secret
is presented as `Authorization: Bearer`); the assistant runs the 24-node workflow with the five MCP tools on live
calls; `/dv` returns `booking_enabled` from KV; `conversation_id` and `trace_id` correlation was confirmed on a
real call; the deployed smoke (`smoke.py --book`) passed 21/21; a phone call completed intent routing,
availability checks and a phase-one read-back.

**Verified live on the current deployed build (this tree):** the API and assistant fixes that followed the
first live calls — the retrying flag read with its `temporarily_unavailable` result, "speak once after each tool
result", the guest count question, the decline and change expression edges — were deployed, and successful
phone calls were made against that deployment afterwards. Verified on those calls: availability with its
phase-one read-back; a booking end to end (the read-back, the caller's confirmation, the reference and code
given); a decline or change at the read-back question, handled without a wrong booking; and a booking lookup or
cancellation with reference and code. The decline/change handling is observed live behaviour: the specific
expression-edge transitions behind it were not checked against a conversation export, so no specific
transition is claimed here — that export review is pending (below).

**Tested locally only:** the failure-injection paths that back those fixes — KV stalls and outages
(`temporarily_unavailable`), lost responses, ambiguous ledger replies, lockouts — plus the suites and drills
that pin them: Python 485 passed; ledger 87 passed; `tsc` clean; local smoke 21/21; `race.py` through MCP
(two-phase) and through the local bridge sim each gave 1 confirmed / 9 sold_out. Those paths are deployed, but
the failure modes were exercised by deliberate local fault injection, not by triggering them on the live system.

**Still pending (need the owner to approve and run live):** a live 10-way race on the platform; a live failure
drill on the deployed system; ledger persistence across idle, recycle and redeploy; the remaining
[DEMO.md](docs/DEMO.md) voice review — the hotel-info and wrong-credentials scenarios, and the formal
conversation-export pass over all six, which is also what verifies the specific expression-edge transitions
(the behaviours above were each exercised on the post-deployment calls); Indian-English accent quality on
live calls; whether the ledger warm-up actually lands after the `/dv` response is returned; per-node
`tools_mode` (experimental, off); the per-call MCP token mode.

## Known limitations
- **4-digit codes are demo-grade.** Guessing is limited by the per-reference lockout and the hotel-wide failure
  cap, but a production hotel would use a longer secret or caller authentication.
- **No per-node interruption setting.** Barge-in is assistant-wide; the opening is protected by
  `disable_greeting_interruption`, which may not cover the `welcome` speak node (unverified).
- **Silence during tools.** Tool turns took 4–6.5 s on the first live calls; there are no filler messages.
- **No end-to-end tracing.** `trace_id` links tool and ledger calls and `conversation_id` links tool calls to a
  Telnyx conversation; nothing links all hops in one trace. `/dv` is matched only by time and `call_ref`.
- **Clock skew fails closed:** a confirmation can be refused, never wrongly accepted.
- Meeting-bot announcements (e.g. a browser-call recorder) are ignored by prompt only.

## Repository layout
```
functions/api/            Python Edge Function staymate-cc-api (func.toml, pyproject.toml)
  function/func.py        Edge entry: new() → ASGI handle
  function/staymate/      app, mcp_server, service, webhook, auth, ledger_client, kv, flags, security, obs, …
functions/ledger/         TypeScript staymate-cc-ledger: HotelLedger actor + HMAC bridge (the only TypeScript)
  src/                    core.ts (all state logic), hotel-ledger.ts, bridge.ts, index.ts, crypto.ts, types.ts
  dev/                    sim.ts / server.ts: local simulated actor runtime (not platform evidence)
  test/                   node:test suites
assistant/                generated assistant + MCP server payloads (do not edit by hand)
scripts/                  assistant_config, apply_assistant, deploy, seed_kv, gen_secrets,
                          local_stack, smoke, race, monitor, api_url
tests/                    unit/ · integration/ (Python ⇄ real ledger over HTTP) · acceptance/ (caller journeys)
opencode.jsonc            OpenCode configuration (Telnyx Inference plugin and model)
```

## Tests
```bash
.venv/bin/python -m pytest -q                       # unit + integration + acceptance (starts the ledger dev server itself)
(cd functions/ledger && npm test && npx tsc --noEmit)
```

What the suites cover, at each level:
- Ledger [Sim]: races, duplicates, atomicity, a negative control (overbooks without serialization), lockouts,
  the cancellation cutoff, code-key rotation and export hygiene; hourly caps leave inventory untouched; the
  pepper source and secret-name isolation.
- Python [Unit / Local-HTTP]: static bearer accepted and missing/wrong/`Basic`/per-call tokens → 401 without
  leaking the token; the flag off or KV down → no new booking, with a committed one still recovered; quote
  expiry and reuse; retries and ambiguous outcomes (a committed booking whose response was lost reconciles to
  exactly one reservation against the real ledger); every failure classification; workflow node/edge rules;
  assistant generation; required-configuration validation; deploy/apply dry-run safety (nothing executed, no
  secret printed).
- Acceptance [Local-HTTP]: caller journeys through MCP against the real ledger dev server.

## Sharing the project
Create a clean archive of the committed tree. It excludes `.venv`, `node_modules`, `.env`, `.deploy` and caches,
because those are ignored and never committed:
```bash
git archive --format=zip --prefix=staymate-ai/ -o staymate-ai.zip HEAD
```
