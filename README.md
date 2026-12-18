# StayMate AI

An AI phone receptionist for a small hotel. A Telnyx Voice AI Assistant runs the call. It calls a Python Edge
Function (MCP tools and a dynamic-variables webhook), and that function uses a TypeScript HotelLedger Stateful
Actor for every reservation, with Telnyx KV for flags and caller context.

## How this was built
<!-- Keep this section factual. Fill the two TO COMPLETE items with what actually happened, then delete these comments. -->
- The application code, tests and scripts were written with **Claude Code** (Anthropic) between 11 and
  19 December 2026, alongside a separate OpenCode build. This is the version that is deployed and was tested on
  live phone calls.
- OpenCode with the `@telnyx/opencode` plugin and Telnyx-hosted models was used for: TO COMPLETE (owner).
- This repository is a clean copy of commit `61cb365` of the development repository, whose full history is kept.
  Final cleanup and validation in this repository were done with OpenCode using TO COMPLETE (model, and what
  changed).
- The challenge asks for the whole solution to be built with Telnyx Inference via OpenCode. This codebase does not
  fully meet that requirement, and this section says so rather than implying otherwise.

## What a caller can do
- Ask about availability and prices for Standard (5 rooms, 2 guests, ₹2,500 a night), Deluxe (3 rooms, 3 guests,
  ₹4,000) and Suite (2 rooms, 4 guests, ₹6,500). Stays are up to 14 nights, booked up to 365 days ahead. The hotel
  runs on IST and the checkout day is not charged.
- Book a room after hearing the details read back and saying yes. The caller gets a six-digit booking reference
  and a four-digit verification code, read digit by digit. Saying no, or asking to change something, revokes the
  read-back (D-028).
- Look up or cancel a booking with the reference and code; both are always required. References from before
  D-028 (`SM` + six letters/digits, six-digit codes) still work. Cancellation is free until 24 h before 14:00 IST on
  the check-in day.
- Ask hotel questions (check-in/out, parking, Wi-Fi, …) or ask for the front desk at any time.
- Returning callers hear only a generic "welcome back", because caller ID can be spoofed.

## Architecture

```
Caller ─ PSTN ─ Telnyx Voice AI Assistant "StayMate Receptionist"
                (STT deepgram/flux · LLM zai-org/GLM-5.3-Flash · TTS Telnyx Ultra "Janvi" (en-IN) · Workflow, 24 nodes)
                   │ assistant.initialization (signed)   │ MCP streamable HTTP (JSON), static Bearer
                   ▼                                     ▼
            staymate-cc-api  (Python Edge Function, ASGI + FastMCP)
              /dv  dynamic variables, 3500 ms internal deadline, fail-safe defaults
              /mcp 5 tools: check_room_availability · create_booking · get_booking_details
                            cancel_booking · get_hotel_information
              /health  /ready (per hop: config, KV, ledger)
                   │ HMAC-signed HTTP, bounded retries   │ KV REST
                   ▼                                     ▼
            staymate-cc-ledger (TypeScript)        Telnyx KV  staymate-cc-kv
              HotelLedger actor "staymate-grand"     config/flags · hotel/info
              inventory · quotes · bookings ·        guest/<hash> · call/<ref>
              attempts · hourly caps — every
              multi-key write in one transaction
```

| Concern | Where it lives | Why |
|---|---|---|
| Inventory, quotes, bookings, lockouts, caps | HotelLedger actor (one instance) | Calls to one actor run one at a time and each transaction commits atomically, so the last room can't be sold twice |
| Booking flag, hotel info, caller snapshot, call context | KV | Fast reads; last-write-wins is acceptable for these |
| Validation, pricing, speech formatting, auth, retries | `staymate-cc-api` | Stateless |

Safety properties (SPEC §4–§7):
- **Idempotent booking.** `create_booking` takes a server-issued single-use `quote_id` (128-bit, valid 10 min),
  not dates. Retrying a quote returns the same reservation and code. Different details for it return `conflict`.
- **Unknown outcomes are never guessed.** A timeout is retried with the identical request (≤ 3 attempts, 8 s).
  If the result still can't be established, the caller hears "I can't tell whether it went through, please don't
  book again" and is handed to the front desk. They never hear a false "booked" or "not booked".
- **Fail closed.** A new reservation needs a freshly read `booking_enabled = true`. If KV is down or the flag is
  off, booking is refused. Lookups, cancellations and recovery of already-committed bookings keep working.
- **Secrets.** Verification codes are stored only as salted, peppered HMACs. The derivation key can be rotated
  without breaking replays. Logs never carry phone numbers, codes, quote ids, names or tokens.
- **Two-phase writes with revocation (D-026, D-028).** The first booking or cancel call writes nothing and returns a
  read-back plus a signed token. Only a "yes" at least 6 s later, within 180 s, writes. A "no" or "change" stores a
  revocation watermark in the actor, so that token can never write afterwards.
- **Abuse limits.** Each reference locks for 15 min after 5 wrong codes, and the hotel-wide cap is 60 failed
  verifications per hour. Hotel-wide caps also allow 600 quote options and 30 new bookings per hour.

### Static MCP authentication (initial deployment)
One static bearer token is used for every call. It is stored in a Telnyx integration secret (the MCP server's
`api_key_ref`) and in the Edge secret `STAYMATE_CC_MCP_STATIC_TOKEN`. Requests without the right
`Authorization: Bearer …` header get 401 before any tool runs. The token is never logged.
**What it does and doesn't prove:** it proves the request comes from our Telnyx integration. It says nothing about
which customer is calling. Customer-level protection therefore comes from the capabilities above. Its limitations:
- quotes are not bound to a call;
- there is no per-caller lockout, only per reference;
- logs carry the Telnyx `conversation_id` from MCP request metadata, but there is no end-to-end trace;
- a leaked token is a full integration credential until it is rotated.

Per-call tokens, which remove these limits, are implemented behind `STAYMATE_CC_MCP_AUTH_MODE` as a future
enhancement and are not needed to deploy.

### Voice configuration
Source of truth: [scripts/assistant_config.py](scripts/assistant_config.py). It generates
[assistant/assistant.json](assistant/assistant.json) and [assistant/mcp_server.json](assistant/mcp_server.json),
plus [assistant/assistant_workflow_test.json](assistant/assistant_workflow_test.json): a standalone, backend-free
workflow-test assistant (`apply_assistant.py --assistant-only`, docs/DEPLOYMENT.md step 4a).
Every model, voice and field name comes from the Telnyx docs (docs/VALIDATION.md V11). Each can be overridden
with `STAYMATE_CC_*`; the reasons are in [ARCHITECTURE](docs/ARCHITECTURE.md) ("Voice pipeline").

| Setting | Value |
|---|---|
| Assistant | StayMate Receptionist, for StayMate Grand Hotel; English; Asia/Kolkata; INR |
| LLM | `zai-org/GLM-5.3-Flash` (fastest; owner decision 2026-12-17), fallback `zai-org/GLM-5.2` (stronger tool calls) |
| STT | `deepgram/flux`, language `en`, end-of-turn threshold 0.8 / timeout 5 s, key terms for room names and the NATO alphabet |
| TTS | Telnyx Ultra "Janvi - Steady Agent" `Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8` (Indian English, female), speed 1.0 |
| Turn-taking | barge-in on, opening (AI disclosure) not interruptible, Flux end-of-turn detection |
| Telephony | Krisp noise suppression, 15-min call limit, 45 s idle timeout |
| Webhook | `/dv`, 4000 ms timeout (3500 ms whole-request deadline in the API), safe defaults (`booking_enabled=false`) |
| Workflow | 25 nodes / 78 edges: routing-only intent nodes (D-025), two-phase booking/cancellation with server read-back nodes (D-026) and status-expression decline/change routing (D-028); the assistant speaks the server text once after each tool result (D-029), a goodbye transition from every prompt node, speak nodes announce results, expression edges route on tool status, transfer and hangup are shared tools. Without a transfer tool (Trial account, no number): 24 nodes / 77 edges, the handoff speaks the front desk number (D-024) |

Indian English is not documented for any Telnyx STT engine or voice, so accent handling is a live-test item
(P15). The prompts ask callers to spell names, read dates back with weekdays, and say amounts in rupees.

Design records: [ARCHITECTURE](docs/ARCHITECTURE.md) · [DECISIONS](docs/DECISIONS.md) (D-010…D-028) ·
[CHALLENGE](docs/CHALLENGE.md) (R1–R7) · [DEPLOYMENT](docs/DEPLOYMENT.md) · [VALIDATION](docs/VALIDATION.md) ·
[DEBUGLOG](docs/DEBUGLOG.md) · [DEBUGGING](docs/DEBUGGING.md) · [WALKTHROUGH](docs/WALKTHROUGH.md) · [DEMO](docs/DEMO.md) · progress: [reports/implementation-progress.md](reports/implementation-progress.md).

## Repository layout
```
functions/api/            Python Edge Function staymate-cc-api (func.toml, pyproject.toml)
  function/func.py        Edge entry: new() → ASGI handle
  function/staymate/      app, mcp_server, service, webhook, auth, ledger_client, kv, flags, security, obs, …
functions/ledger/         TypeScript staymate-cc-ledger: HotelLedger actor + HMAC bridge (the only TypeScript, D-011)
  src/                    core.ts (all state logic), hotel-ledger.ts, bridge.ts, index.ts
  dev/                    sim.ts / server.ts: local simulated actor runtime (not platform evidence)
  test/                   node:test suites
assistant/                generated assistant + MCP server payloads (do not edit by hand)
scripts/                  assistant_config, apply_assistant, deploy, seed_kv, gen_secrets,
                          local_stack, smoke, race, monitor
tests/                    unit/ · integration/ (Python ⇄ real ledger over HTTP) · acceptance/ (caller journeys)
```

## Run it locally
Requirements: Python ≥ 3.10 (developed on 3.10), Node ≥ 22.18 (built-in TypeScript type stripping; developed on 24).
Runtime dependencies are pinned by range in `functions/api/pyproject.toml` (fastmcp ≥ 4.1 < 5, pydantic 2,
httpx < 1, cryptography ≥ 42) and `functions/ledger/package.json` (`@telnyx/edge-runtime`).

```bash
python3 -m venv .venv
.venv/bin/pip install 'fastmcp>=4.1,<5' 'pydantic>=2.7,<3' 'httpx>=0.27,<1' 'cryptography>=42' \
                      pytest pytest-asyncio uvicorn
(cd functions/ledger && npm ci)
.venv/bin/python scripts/local_stack.py           # api :8000 + ledger :8787, in-memory KV, booking enabled
```

In a second terminal:
```bash
export STAYMATE_CC_MCP_STATIC_TOKEN=local-static-token-not-for-production
.venv/bin/python scripts/smoke.py --api-url http://127.0.0.1:8000 --book   # 21 PASS lines expected   # health → tools/list → book → lookup → cancel
.venv/bin/python scripts/race.py  --api-url http://127.0.0.1:8000          # 10 callers, last suite: 1 confirmed / 9 sold_out
.venv/bin/python scripts/monitor.py --api-url http://127.0.0.1:8000 --interval 5
```

Every setting uses the `STAYMATE_CC_` prefix. Edge secrets are org-scoped, so generic names would collide with
another deployment (P11, D-017). `scripts/deploy.py`, `scripts/apply_assistant.py` and `scripts/seed_kv.py` are
**dry run by default**: they validate and print the plan. Their `--live` mode creates or changes billable Telnyx
resources and needs the owner's approval.

### Environment variables
All are Edge secrets with the `STAYMATE_CC_` prefix; `.env.example` lists them, `scripts/gen_secrets.py` makes the
random ones. Values are never logged.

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

## Known limitations
- **Not the submission:** this build does not meet R6 (OpenCode with Telnyx Inference).
- **4-digit codes are demo-grade.** Guessing is limited by the per-reference lockout and the hotel-wide failure cap
  (D-028), but a production hotel would use a longer secret or caller authentication.
- **Expression edges on MCP status variables are not proven live** for the D-028 decline routing (P17).
- **No per-node interruption setting.** Barge-in is assistant-wide; the opening is protected by
  `disable_greeting_interruption`, which may not cover the `welcome` speak node (unverified).
- **Silence during tools.** Tool turns took 4–6.5 s on live calls (V14); there are no filler messages.
- **No end-to-end tracing.** `trace_id` links tool and ledger calls and `conversation_id` links tool calls to a
  Telnyx conversation; nothing links all hops in one trace.
- **Clock skew fails closed:** a confirmation can be refused, never wrongly accepted.
- Meeting-bot announcements (e.g. a browser-call recorder) are ignored by prompt only.

## Tests
```bash
.venv/bin/python -m pytest -q                       # unit + integration + acceptance (starts the ledger dev server itself)
(cd functions/ledger && npm test && npx tsc --noEmit)
```

| Kind | Latest result | Where recorded |
|---|---|---|
| Local automated (this tree, D-028) | Python 429 passed; ledger 87 passed; `tsc` clean; local smoke 21/21 | VALIDATION V16 |
| Deployed smoke (47d7744) | 16 PASS against the live API (owner run) | VALIDATION V15b |
| Voice calls | Five browser calls on ba201fb (V14); GLM-5.3-Flash calls (DEBUGLOG #29); the six D-028 scenarios in docs/DEMO.md are **not run** | VALIDATION V14, DEMO |

Earlier local runs: `race.py` through MCP and through the bridge each gave 1 confirmed / 9 sold out.
- Ledger [Sim]:
  - races, duplicates, atomicity, a negative control (overbooks without serialization), lockouts, the cutoff and export hygiene;
  - code-key rotation, which reports only which code matches;
  - hourly caps, which leave inventory untouched;
  - env-name isolation.
- Python [Unit / Local-HTTP]:
  - static bearer accepted, and missing/wrong/`Basic`/per-call tokens → 401 without leaking the token;
  - the flag turned off while cached → no new booking, with a committed one still recovered;
  - KV failure, quote expiry and reuse, retries and ambiguous outcomes (a committed booking whose response was
    lost is reconciled to exactly one reservation against the real ledger), and every failure classification;
  - workflow node/edge rules, assistant generation, required-configuration validation, and deploy/apply dry-run
    safety (nothing executed, no secret printed).

## Detecting a failure within one minute
Edge Functions only have HTTP triggers, so detection runs off-platform. `scripts/monitor.py` calls `GET /ready`
and an authenticated MCP `tools/list` every 20 s. After two consecutive failures it prints `ALERT` naming the
failing hop and posts it to `ALERT_WEBHOOK_URL` if that is set. Worst case ≈ 2 × 20 s + 8 s timeout ≈ 50 s.
Local rehearsal [Local-HTTP]: stopping the ledger produced `"failing": ["ledger"]` twice, then the ALERT.

**When the alert fires, check in this order:**
1. **Which hop?** The ALERT's `failing`: `config`, `kv`, `ledger`, `mcp_tools_list` or `api_unreachable`.
2. **`/ready` reason.** `curl $API/ready`:
   - `config.missing` lists secret *names*;
   - ledger `http_401` means the bridge keys differ between the functions;
   - a ledger timeout means the ledger is slow or down.
3. **Logs.** `telnyx-edge logs staymate-cc-api --since 10m --json`. Filter `level=error`, then follow one
   `trace_id` from `tool_call` to `ledger_call`. `tool_call` lines carry `conversation_id` (the Telnyx
   conversation), so a Portal conversation can be matched to its tool calls; see docs/DEBUGGING.md.
4. **Typical causes.**
   - `ledger_write_unresolved` or `ledger_retry` → ledger latency (callers hear "can't tell", then the front desk);
   - `flags_unavailable` → KV (booking stays closed by design);
   - `ledger_rate_limited` → hourly cap reached;
   - `dv_request outcome=deadline` → KV latency (callers get safe defaults); `phase` and `reads_ms`/`writes_ms` show which KV step used the budget.
5. **Ledger state.** `GET /v1/stats` on the ledger (signed with the bridge key) returns its counters.

## Pending platform probes
These are proven only by a live deployment that the owner has approved. [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
names the step that closes each one.

| | Probe | Required |
|---|---|---|
| P1 | Python ASGI + FastMCP lifespan bridge runs on Edge | yes |
| P2 | KV REST from inside the function (keys with `/`, latency, flag read-after-write) | yes |
| P3 | Ledger ships (actor entry shape, `.ts` specifiers) + **live 10-way race** | yes |
| P4 | Actor state persists after idle, recycle and redeploy | yes |
| P5 | `/dv` signature header names; p95 latency vs the 4000 ms webhook timeout | yes |
| P6 | The API accepts the generated assistant payload (some fields known only from a schema summary) | yes |
| P8 | `store_fields_as_variables` → expression edges on voice | yes |
| P9 | When expression edges are evaluated | yes |
| P10 | Transfer/hangup shared-tool nodes | yes |
| P11 | Org/account scoping: prefixed secrets and function names in place; the deploy preflight stops if a `HotelLedger` actor type from another project exists | yes |
| P12 | No `greeting` + start speak node → exactly one opening | yes |
| P13 | Static `api_key_ref` presented as `Authorization: Bearer` (Portal MCP test) | yes |
| P14 | MCP tool timeout ≥ the 8 s write budget | yes |
| P15 | STT/TTS quality with Indian-English callers | yes |
| P16 | Per-node `tools_mode`/`shared_tool_ids` effect on MCP tools (experimental flag) | yes |
| P17 | MCP result variables visible to expression edges in the same turn; no stale re-fire | yes |
| P18 | Routing nodes transition; goodbye reaches hangup; declines do not end the call | yes |
| P7 | Per-call encrypted `api_key_ref` | only if per-call auth is enabled later |

## Sharing the project
Create a clean archive of the committed tree. It excludes `.venv`, `node_modules`, `.env`, `.deploy` and caches,
because those are ignored and never committed:
```bash
git archive --format=zip --prefix=staymate-ai/ -o staymate-ai-claude.zip HEAD
```
