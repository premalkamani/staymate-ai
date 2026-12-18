# Architecture

Overview of the HotelLedger architecture: contracts, statuses and acceptance criteria live in the code
(`functions/api/function/staymate/`, `functions/ledger/src/core.ts`) and the tests. Behaviour that was not
exercised on the live platform is listed in the README ("Verification status").

```mermaid
flowchart LR
  C[Caller] -->|PSTN| A[Telnyx AI Assistant<br/>Conversation Workflow]
  A -->|signed assistant.initialization ≤4 s| DV
  A -->|MCP Streamable HTTP JSON<br/>static Bearer (integration secret)| MCP
  subgraph API[staymate-cc-api · Python Edge Function]
    DV[/POST /dv/]
    MCP[/POST /mcp · 5 tools/]
    RDY[/GET /ready/]
  end
  DV -->|REST| KV[(Telnyx KV<br/>flags · hotel info · guest snapshots · call context)]
  MCP -->|REST| KV
  MCP -->|HTTPS + HMAC + X-Trace-Id| BR
  RDY --> KV
  RDY --> BR
  subgraph LED[staymate-cc-ledger · TypeScript Edge Function]
    BR[/HMAC bridge/] -->|idFromName staymate-grand| HL[[HotelLedger actor<br/>inventory · quotes · reservations · attempts]]
  end
  API --> O[JSON logs · metrics]
  LED --> O
  M[External monitor 20 s] --> RDY
  DV -.->|warm-up ping, cancelled at response| BR
```

## Why each primitive

| Piece of state / logic | Primitive | Reason |
|---|---|---|
| Inventory, quotes, reservations, attempt counters | Actor | One entity (the hotel's ledger) whose invariant needs serialized read-modify-write and atomic multi-key commit |
| Flags, hotel info | KV | Read-mostly configuration, edited without redeploy |
| Returning-caller snapshot, call context | KV with TTL | Hints and debugging context; last-write-wins is acceptable |
| Validation, pricing, auth, formatting | Function code (Python) | Stateless |

## Call lifecycle

1. Telnyx POSTs `assistant.initialization` to `/dv`. The function verifies the signature, reads flags and the
   guest snapshot from KV in parallel (3500 ms whole-request deadline; assistant webhook timeout 4000 ms),
   records call context, and returns string variables. Failure → safe defaults (booking disabled, new caller).
   Meanwhile a signed ledger ping starts the ledger's cold start; it is cancelled when the KV work ends, so it
   never delays the response.
2. `welcome` speak node (AI disclosure) → `intent`; returning callers are routed deterministically to
   `returning_intent`.
3. Tools run on `/mcp`. Each call authenticates the bearer, validates input, enforces the booking flag (booking
   tools), calls the ledger with HMAC and `X-Trace-Id`, and returns the standard envelope.
4. Tool status fields become variables. The node that called the tool speaks the server's message once; the
   caller's answer is routed by status-expression edges, and verified outcomes go to speak nodes (reference and
   code, unknown) that announce them verbatim. Availability reads the flag and quotes in parallel (8 s quote timeout).
5. Bookings and cancellations are two-phase: the first `create_booking`/`cancel_booking` call writes nothing
   and returns the server's read-back plus a signed token bound to that exact operation; the collecting step
   reads it back and asks the question (the read-back speak nodes serve only "say it again" requests); only the
   second call, with the token and an explicit yes, writes.
6. Declining or asking for changes at the confirm step is a tool call too: the same tool with the token and
   `caller_confirmed:false`. The API checks the token, then the ledger stores a revocation watermark
   (`declined_upto` on the quote, `cancel_declined_upto` on the booking). Any token issued at or before it is
   refused later, so a stale "yes" can never write. A status expression then routes to `anything_else`
   (declined) or back to `booking_collect` (change requested). The confirm nodes have no LLM decline edge.
7. The call ends via `goodbye` → hangup, or `handoff` (transfer) with a spoken fallback if transfer fails.

## Failure behavior

| Failure | Effect |
|---|---|
| `/dv` slow or down | Defaults: booking disabled, generic welcome; FAQ and human help still work (static MCP auth) |
| KV down | Booking tools report a temporary fault and offer a retry (fresh-read flag fails closed; cached values are never used after a failed fresh read); hotel info falls back to bundled text |
| Ledger unreachable (never sent) | Up to 3 attempts, then `error` ("not confirmed") → `system_trouble` → handoff |
| Ledger slow / response lost | The same idempotent request is retried within 8 s; a committed write is found and reported once. Still unresolved → `unknown_outcome`: "can't tell whether it went through, please don't book again" → handoff |
| Flag turned off | Next `create_booking` reads the flag fresh → no new reservation; committed ones are still returned |
| Ledger cold (idle) | `/dv` warm-up ping starts it; quotes allow 8 s; a timeout is a retryable `error` (a quote holds no inventory) |
| Model calls a write tool early (e.g. after a spelling "yes") | Without a phase-one token it only gets the read-back; a token younger than 6 s → `needs_confirmation` (read it back again); expired, revoked by a decline, or for other parameters → `confirmation_invalid`; nothing written |
| Derivation key rotated | Previous key kept; replays speak the code that matches the stored hash, or none |
| Code guessing | Per-reference lockout (5 → 15 min); hotel-wide cap of 60 failed verifications per hour, after which lookups report locked (a 4-digit code is a demo-grade secret); per-caller lockout only with per-call auth |
| Leaked integration token / looping assistant | Hotel-wide caps: 600 quote options, 30 bookings per hour |

## Authentication (initial deployment: static bearer)

One MCP server registration presents one static bearer (Telnyx integration secret → `Authorization: Bearer`)
for every call. It proves the request comes from our Telnyx integration — not who the caller is. Customer-level
safety therefore does not depend on it: bookings need an unguessable single-use quote that expires in 10 minutes,
reservations need a 6-digit reference plus a 4-digit verification code, with attempt limits, and the ledger caps
hotel-wide volume. No tool accepts identity from the model. Limits: quotes are not bound to a call, no
per-caller lockout, and no caller-level authentication. Tool logs do carry the Telnyx `conversation_id` from MCP
request metadata, so a call can be found in the logs; there is no end-to-end trace across Telnyx and both
functions. The per-call token mode that removes them is implemented but kept as a future enhancement.

## Voice pipeline (Telnyx-managed; configured in scripts/assistant_config.py)

Telnyx Voice AI runs STT → LLM → TTS; this project only configures it. Every name comes from the Telnyx API
reference and can be overridden via `STAYMATE_CC_*`:

| Stage | Choice | Why |
|---|---|---|
| LLM | `zai-org/GLM-5.3-Flash`, fallback `zai-org/GLM-5.2` | Telnyx-hosted (no external key or extra hop). GLM-5.3-Flash is the documented fast default and was faster on live calls; GLM-5.2 (documented as stronger at tool calls) is the fallback. Booking and cancellation routing uses status expressions rather than LLM edges, which lowers the dependence on the model choosing transitions. |
| STT | `deepgram/flux`, language `en`, `eot_threshold` 0.8, `eot_timeout_ms` 5000, keyterms (room names, NATO words) | Platform default with built-in end-of-turn detection, which is what decides barge-in and turn-taking on a phone line; English documented. The generous timeout lets callers read six-digit references with pauses. en-IN is not documented for any engine; alternatives if accents suffer: `deepgram/nova-3` (documented lowest latency) or `azure/fast` with a locale. |
| TTS | Telnyx Ultra "Janvi - Steady Agent" `Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8`, speed 1.0 | Telnyx Ultra is documented as sub-100 ms. Janvi is an en-IN female voice from `GET /v2/text-to-speech/voices`, described as calm with slow, steady delivery for customer support, which suits reading codes. |
| Telephony | Krisp noise suppression, 15-min call limit, 45 s idle timeout | Phone audio from busy places; bounded calls. |
| Turn-taking | interruption enabled, opening not interruptible, no `start_speaking_plan` | Callers can barge in; the AI disclosure is always heard; Flux ignores the endpointing plan (documented). |
| Language | English only | Owner decision; prompts handle Indian names (spelling read-back) and rupee amounts. |
