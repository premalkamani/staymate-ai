# Demo script — StayMate AI

Two variants. **Local** (runs today, no Telnyx resources) shows the backend: tools, concurrency, fail-closed
flag and detection. **Live** (8–10 min) is the same story on a real number. It runs only after the owner
approves deployment and the deployment checks pass ([docs/DEPLOYMENT.md](DEPLOYMENT.md)). Never present local
output as live evidence.

## Local demo (≈ 6 min, no credits)
Setup: `.venv/bin/python scripts/local_stack.py`, then
`export STAYMATE_CC_MCP_STATIC_TOKEN=local-static-token-not-for-production` in a second terminal.

| # | Show | Command / action | Point to make |
|---|---|---|---|
| 1 | Tools are discoverable | `scripts/smoke.py --api-url http://127.0.0.1:8000` | 5 tools over MCP streamable HTTP (JSON). No identity argument in any schema. |
| 2 | A full booking | `scripts/smoke.py … --book` | Quote → read-back (phase one) → book → lookup → declined cancel (token revoked) → cancel. Six-digit reference, four-digit code, both read digit by digit. |
| 3 | Last-room race | `scripts/race.py --api-url http://127.0.0.1:8000` | 10 callers, 1 suite left → 1 `confirmed`, 9 `sold_out`; every booking goes through the real two-phase flow (a ~7 s token-age wait per attempt). The actor serializes calls, and one transaction covers every night of the stay. |
| 4 | Same race, broken on purpose | `cd functions/ledger && node --test --test-name-pattern "negative control" test/concurrency.test.ts` | With serialization disabled the race overbooks, which proves the test can detect an overbooking. Correctness rests on the platform's serialization guarantee, which the live race must confirm. |
| 5 | Lost response | `pytest tests/integration -k full_guest_journey` | Retrying the same quote returns the same reference and code. Different details for that quote → `conflict`. |
| 6 | Kill switch fails closed | `pytest tests/integration -k flag_off` | Flag off or KV down → `booking_disabled` for new bookings. Recovery of confirmed quotes, lookups and cancellations keep working. |
| 7 | Detection under a minute | Run `scripts/monitor.py --interval 5`, then stop the ledger process (by PID) | `"failing": ["ledger"]` twice → `ALERT`. Then `curl /ready` shows the failing hop and its reason. |
| 8 | Lost response after commit | `pytest tests/integration/test_phase6_integration.py -k lost_booking` | The response is dropped after the ledger committed. The retry finds the same reservation, so there is one booking and inventory counts once. If it can't tell, the caller hears "couldn't confirm, please don't book again" and goes to the front desk, never a false "not booked". |
| 9 | Logs | Read the stack's stdout | One JSON line per `/dv`, tool and ledger call. `trace_id` links a tool call to its ledger call; `conversation_id` (from the MCP request metadata) links tool calls to the Portal conversation. No phone numbers, codes or names appear. |

## Final voice validation
Call the production number from a phone (not a Google Meet dial-in: its "You're joining a call…" announcement
talks over the welcome). Synthetic guest details only. Keep
`telnyx-edge logs staymate-cc-api --tail --json` open. A scenario **passes only after the call was made and its
conversation export reviewed** (docs/DEBUGGING.md §2). Record results in the operator's private log — not in
this repository (exports contain caller speech). Every scenario also requires: one welcome, no farewell before
the Goodbye node, "Thank you for calling StayMate Grand Hotel. Goodbye." exactly once, hangup right after it
without saying "bye" again, no capability the backend lacks (lookup by name/phone/email, transfers, changes,
payments).

| # | Caller says (synthetic) | Expected path and checks |
|---|---|---|
| 1 Info + natural end | "What time is check-in?" → after the answer, "No, thank you." | `intent → hotel_info` (`get_hotel_information`) → `anything_else` → `goodbye → end_call`. Answer "from 2 PM"; no extra question after "No, thank you" |
| 2 Book, numeric credentials | "I'd like to book a deluxe room from <date> for two nights." (no guest count) → "Two guests." → pick it → "Asha Verma" → hear the read-back → "Yes, please confirm." → "Yes" (pen ready) → "That's all." | `booking_collect` **asks the number of guests before** `check_room_availability` (never `guests: 1` unasked) → `create_booking` without token → in the **same node** the assistant says "Here are the booking details: … in the name of Asha Verma, spelled A, S, H, A; V, E, R, M, A. Would you like me to confirm this booking?" (no separate spelling question) → caller's yes → `(expression) booking_confirm` → `create_booking caller_confirmed=true` → "Your booking is confirmed. Do you have a pen ready…?" → `(expression) booking_confirmed`: reference as six single digits, code as four, **once**. No booking before the read-back question was answered. Note the credentials for 3 and 5 |
| 3 Lookup | "I want to check my existing reservation." → give the six digits, then the four-digit code | `intent → manage_lookup` (intent asks for nothing itself) → `get_booking_details found` → `manage_options` reads the booking → "No, thank you" → goodbye |
| 4 Decline, change, fresh confirmation | Book as in 2, but at the question say "No." → then "Actually, I'd like to book after all, but three nights." → … "Yes." | "No" → `create_booking caller_confirmed=false` → `(expression) anything_else` ("nothing was booked"); the call does **not** end. New request → `booking_collect` re-checks availability → new read-back for 3 nights → yes → confirmed. Variant: at the question say "Can you change it to three nights?" → `wants_changes=true` → `change_requested` → `booking_collect`. Ledger: only one `/v1/book` with `confirmed` |
| 5 Cancel: decline, then confirm | "I'd like to cancel my booking." → credentials from 2 → hear the policy and the read-back → "No, keep it." → "Actually, please cancel it." → credentials if asked → "Yes, cancel it." | `manage_lookup → manage_options → cancel_policy` (ends "Shall I go ahead?") → yes → `cancel_prepare` says "Just to confirm, that's booking … Would you like me to cancel this booking now?" → `(expression) cancel_confirm`; "No" → `cancel_booking caller_confirmed=false` → `declined` → `anything_else`; booking still confirmed. Second request → fresh phase one → yes → "Your booking … is cancelled. Is there anything else…?" once → `(expression) anything_else`. `cancel_prepare → cancel_confirm` must show `(expression …)` |
| 6 Missing / wrong credentials | "Check my booking, I only have the reference." → give six digits, no code → then give a wrong code twice → "I don't have it." | Asks for the code and explains both are needed; never offers phone/email lookup. Wrong code → "couldn't find a booking with that reference and code" without saying which was wrong. Then the front desk number is given (no transfer claimed). Five wrong codes on one reference → `locked` → front desk |

Fail examples: "none" or "null" spoken; a booking/cancellation without the final yes; credentials read twice
unasked; the same apology or question twice in a row; a silent wait after a tool result; the guest count
assumed; a goodbye from any node other than Goodbye; the call staying open after the farewell; "transferring
you". Timing rule behind the expected paths: after each tool result the assistant speaks once in the same
node, and the expression edge fires when the caller answers.

## Live demo (8–10 min, after approval)

**1. Opening (30 s).** Show the architecture diagram in the README. There are two functions, one actor and KV,
and nothing else. Explain why: the actor owns all inventory, so booking needs no database lock.

**2. New caller books (2 min).** Dial the number.
- `welcome` speak node: AI disclosure. `/dv` has already set `is_returning=false` and `booking_enabled=true`.
- "I'd like a deluxe room for two from the 20th to the 22nd" → `intent` → `booking_collect`, which calls
  `check_room_availability` and reads back ₹8,000 for 2 nights.
- Pick the room, name "Arjun Mehta" → `create_booking` phase one (writes nothing) → the assistant says the
  server's read-back, with the name spelled, and "Would you like me to confirm this booking?" → "Yes" →
  expression edge `booking_status == "needs_confirmation"` → `booking_confirm` → phase two with the signed
  token → "Your booking is confirmed. Do you have a pen ready…?" → expression edge
  `booking_status == "confirmed"` → `booking_confirmed` speaks the six-digit reference and the four-digit code
  once.
- Show a decline: repeat, answer "No" → `declined` → the token is revoked at the actor (`/v1/decline`).
- On screen: `telnyx-edge logs` filtered by the call's `trace_id`, showing `dv_request` → `tool_call` × 2 →
  `ledger_call`.

**3. Returning caller manages the booking (2 min).** Call again from the same number.
- The expression edge `is_returning == "true"` routes to `returning_intent`. The greeting is generic: no name,
  no booking details, because caller ID can be spoofed.
- "Cancel my booking" → `manage_lookup` (reference + code) → `manage_options` → `cancel_policy` →
  `cancel_confirm` → `cancel_done`.
- Negative case: give a wrong code 5 times → `lookup_status == "locked"` → `handoff` to the front desk.

**4. Kill switch without a redeploy (1 min).** `scripts/seed_kv.py --only config/flags --booking off --version 2
--live` (approved action). Call → `booking_unavailable`. A cached flag value can delay the change by up to
30 s. Then turn the flag back on.

**5. Concurrency proof (2 min).** `scripts/race.py --api-url <live>` → exactly 1 confirmed and 9 sold_out
(two-phase flow, a ~7 s token-age wait inside every attempt).

**6. Failure + detection (1.5 min).** Monitor running. Run the failure drill in [DEPLOYMENT.md](DEPLOYMENT.md)
step 18 (wrong ledger URL, approved). The ALERT names `ledger`, and a call reaches `system_trouble` →
`handoff`. Restore it.

**7. Close (1 min).** Walk through the debugging trail in the README (a live KV timeout that was spoken as
"booking switched off") and the remaining trade-offs (limitations in the README, voice scenarios above).

## Questions to be ready for
- Why an actor and not Postgres: one hotel, single-writer semantics, atomic transactions and no extra service.
  The catch: if the platform's serialization guarantee failed, it would overbook, which is why the negative
  control and the live race exist.
- Why quote ids: idempotency across lost responses, and the LLM never re-sends dates when it books.
- Why `append` instructions and per-step tool lists: prompt nodes append their step's rules to the global
  instructions, and each step's prompt names the tools it must use. MCP tools are offered on every node (the
  per-node `allowed_mcp_tools` list is documentation-only), so the instructions, not the platform, enforce the
  step's tool set; only shared tools (hangup, transfer) are wired to specific tool nodes.
- Why fail closed: a missed booking costs less than a double-sold room or a booking taken while the hotel said
  stop.
- Why a single static MCP token: it authenticates the Telnyx integration, not the guest. Guest safety comes
  from single-use, expiring quotes, reference plus code with lockouts, and hotel-wide caps. Its limits are
  that quotes are not bound to a call, there is no per-caller lockout, and logs are linked per request, not
  per call. Per-call tokens are the planned upgrade.
- Why "I can't tell whether it went through": a timeout is not a failure. The system retries the same
  idempotent request first, and it never tells a caller "not booked" when the booking may exist.
