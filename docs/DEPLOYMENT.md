# Live deployment guide — StayMate AI (Claude Code comparison build)

Follow this once Telnyx account access and limits are restored and the owner has approved going live. Every step
that creates, changes or bills a Telnyx resource is marked **LIVE**. Nothing in this repository has been deployed
yet, so each "expected output" below describes what to look for. None of it is a recorded result.

Legend: **[auto]** = a script in this repo does it · **[manual]** = Mission Control Portal or a phone ·
**[check]** = verification that must pass before the next step.

This build is the independent Claude comparison. Deploying it does not satisfy the challenge's
OpenCode/Telnyx-Inference requirement (R6).

---

## 0. One-time local preparation (no Telnyx access needed)

```bash
cd /path/to/staymate-ai
python3 -m venv .venv && .venv/bin/pip install 'fastmcp>=4.1,<5' 'pydantic>=2.7,<3' 'httpx>=0.27,<1' \
    'cryptography>=42' pytest pytest-asyncio uvicorn
(cd functions/ledger && npm ci)
curl -LsSf https://astral.sh/uv/install.sh | sh      # uv: the Edge CLI resolves Python dependencies with it
.venv/bin/python -m pytest -q && (cd functions/ledger && npm test && npx tsc --noEmit)
```
[check] All tests pass (248 Python, 63 ledger, tsc clean). `uv --version` works. `telnyx-edge ship` (CLI v0.8.0)
resolves the Python function's dependencies on this machine with `uv`; without it the api step cannot ship, so
the live preflight stops first. See https://docs.astral.sh/uv/ for other ways to install it.

## 1. Account access and permissions [manual]
1. Log in to Mission Control. Confirm the account is active and has a positive balance. Account level must
   allow Edge Compute, AI Assistants and voice numbers (some features need a verified/upgraded account. Upgrading
   is the owner's decision).
2. Make sure the user/API key you will use can manage: Edge Compute functions and secrets, KV storage,
   AI Assistants, Integration secrets, MCP servers, AI Tools, numbers.
3. Create or locate an API key (Portal → API Keys). Export it only in your shell: `export TELNYX_API_KEY=…`.
   It is used by `apply_assistant.py` and `seed_kv.py`. It is never uploaded as a secret.

## 2. Edge CLI authentication [auto/check]
```bash
telnyx-edge --version        # expected: v0.8.0 or newer
telnyx-edge auth status      # expected: OAuth valid, expiry in the future
telnyx-edge status           # expected: API reachable (HTTP 200)
```
If expired: `telnyx-edge auth login`. If the CLI is newer than 0.8.0, re-check the commands in VALIDATION V12.

## 3. Environment and secrets [manual + auto]
```bash
cp .env.example .env                       # .env is git-ignored
.venv/bin/python scripts/gen_secrets.py    # paste the six generated values into .env
```
Fill in by hand:
- `STAYMATE_CC_FRONT_DESK_NUMBER`: E.164 number of the human front desk (transfer target and spoken fallback).
- `STAYMATE_CC_TELNYX_PUBLIC_KEY`: the account's webhook public key (Portal → Keys & Credentials → Public Key,
  base64). Needed because `/dv` verifies signatures (`DV_SIGNATURE_MODE=enforce`).
- Leave `STAYMATE_CC_MCP_AUTH_MODE=static`.
- Leave `STAYMATE_CC_DV_DEADLINE_MS=2500`: the dynamic-variables webhook's whole-request deadline. It must stay
  below the assistant's webhook timeout (3000 ms) with ≥ 300 ms margin; the dry run refuses anything outside
  500–2700 (DEBUGLOG #24).

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/deploy.py         # dry run: validates every value, prints the plan, changes nothing
```
[check] The dry run ends with "dry run complete" and no "configuration problems". It refuses empty, `<…>`,
`xxxx`/`changeme`-style, short or duplicated values, non-E.164 numbers and malformed public keys.

## 4. Secret-name isolation (P11) [auto/check]
Edge secrets are org-scoped and injected into every function. This build uses only `STAYMATE_CC_*` names, the
function names `staymate-cc-api` / `staymate-cc-ledger` and the KV namespace `staymate-cc-kv` (D-017).
```bash
telnyx-edge secrets list --page-size 100   # [check] no STAYMATE_CC_* names that another project owns
telnyx-edge list                           # [check] note any existing staymate-* functions (OpenCode build)
telnyx-edge actors list                    # [check] see below
```
Actor types are account-scoped. If a `HotelLedger` type already exists (e.g. the OpenCode build), **stop**: shipping
would attach to or replace that project's ledger. `deploy.py` preflight stops automatically in that case. Fix it by
renaming this build's actor type (class + `telnyx.toml` `type`) or by deploying in a separate organization.
Owner decision required.

## 4a. Optional: standalone workflow test assistant (no backend) — **LIVE** [manual + auto]
Use this to try the voice profile and the conversation routing before steps 5–18. It needs no Edge Functions,
KV, actor, MCP server or dynamic-variables webhook. It creates a separate assistant, **StayMate Receptionist -
Workflow Test** (`assistant_config.standalone_assistant()`, export `assistant/assistant_workflow_test.json`):
- **Same as production:** LLM and fallback, STT and its settings, TTS voice and speed, noise suppression, time
  limits, interruption settings, the style rules in the instructions, and the `welcome`, `intent`,
  `anything_else`, `goodbye` and `end_call` nodes. Node ids match production, so the same intent edges run.
- **Different (9 nodes, 23 edges):**
  - New booking: collects the dates, guests, room preference and name, reads them back, then says this line
    cannot check availability, quote or book, and gives the front desk number.
  - Existing booking: asks for the reference, never the code, and says it cannot look up or cancel.
  - Hotel FAQ: answers from the bundled `catalog.py` facts. KV `hotel/info` overrides are not used.
  - Human assistance: speaks the front desk number. There is no transfer tool, so a test call never dials anyone.
  - Closing: `goodbye` → `end_call`, the shared hangup tool.
- **Recording off:** `telephony_settings.recording_settings.enabled: false` (recording is on by default).
  The shared welcome line still says the call "may be recorded".
- **Not included:** no MCP server or tools, no webhook, no expression edges on tool results, no returning-caller
  branch, no backend variables. The instructions forbid claiming availability, totals, bookings, cancellations
  or references.

**Environment.** Only these are read in this mode. `API_URL`, `MCP_*`, `TRANSFER_TOOL_ID` and `ASSISTANT_ID`
are ignored.

| Variable | Needed | Value |
|---|---|---|
| `TELNYX_API_KEY` | `--live` only | operator's API key (never printed) |
| `STAYMATE_CC_HANGUP_TOOL_ID` | yes | id of the shared hangup tool (below) |
| `STAYMATE_CC_FRONT_DESK_NUMBER` | yes | E.164, e.g. `+918012345678` (spoken to callers) |
| `STAYMATE_CC_TEST_ASSISTANT_ID` | no | update this test assistant instead of the saved one |
| `STAYMATE_CC_ASSISTANT_MODEL`, `…_STT_MODEL`, `…_TTS_VOICE`, … | no | same profile overrides as production |

**Portal, before the command** [manual]: Portal → AI, Storage and Compute → AI Tools → Create New Tool →
**Hangup**, name `end_call`. Copy its id into `.env` as `STAYMATE_CC_HANGUP_TOOL_ID`. Step 12 reuses this same
tool for production, so create it only once. The transfer tool is not needed yet.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/apply_assistant.py --assistant-only --write .deploy/rendered   # dry run (default)
.venv/bin/python scripts/apply_assistant.py --assistant-only --live                     # LIVE: creates the test assistant
```
[check] Dry run: `workflow: 9 nodes, 18 edges; tool_ids=['<hangup id>']`, `[dry-run] POST /ai/assistants (create
test assistant)`, exit 0; `.deploy/rendered/assistant_workflow_test.rendered.json` has no `${…}`. Live:
`test assistant: HTTP 200/201` and `test assistant id: …`.

**ID separation.** The id is saved as `test_assistant_id` in `.deploy/state.json`, never as `assistant_id`. A
re-run with `--assistant-only` updates the test assistant (`POST /v2/ai/assistants/{id}`). Step 12 (without the
flag) creates the production assistant separately. Each mode refuses to run when its target id equals the other
assistant's id. `--assistant-only` cannot be combined with `--mcp-only` or `--create-secret`.

**Portal, after the command** [manual]:
1. AI Assistants → **StayMate Receptionist - Workflow Test**. Check the model, voice, transcription, noise
   suppression and the Workflow tab (9 nodes from `welcome`). There should be no MCP server and no webhook. Tools
   should list only the hangup tool. Record differences in VALIDATION.md (first evidence for **P6**).
2. Call it with Test assistant (if offered), or assign a voice number. Assigning a number is **billable** and the
   owner's decision; move the number to the production assistant later.
3. Try each journey: book a room, ask about an existing booking, ask a hotel question (for example check-in time),
   ask for a person, then say goodbye. Expect:
   - one opening only (**P12**);
   - no availability, price for the stay, confirmation or reference made up;
   - the front desk number spoken where expected;
   - the call ends after goodbye (hangup tool node, part of **P10**).

**Cleanup:** delete the test assistant in the Portal and remove `test_assistant_id` from `.deploy/state.json`.
Nothing else was created.

## 5–9. Storage, ledger, API and readiness — **LIVE** [auto]
```bash
.venv/bin/python scripts/deploy.py --live
```
The script runs these steps in order and saves progress to `.deploy/state.json`. After a failure, re-run the same
command: finished steps are skipped and it continues where it stopped. To apply a change after a completed
deployment, use `--from-step` (see "Re-running after a change" below):

| Step | What happens | Expected / check |
|---|---|---|
| 5 `kv` | Reuses or creates KV namespace `staymate-cc-kv` and waits for `provision_ok` | namespace id stored in state |
| 6 `ledger_secrets` | Uploads `STAYMATE_CC_LEDGER_HMAC_KEY`, `_LEDGER_ADMIN_KEY`, `_VERIFICATION_PEPPER` | `+ telnyx-edge secrets add … ****` |
| 7 `ledger` | Creates the function once (`telnyx-edge new-func --actor --name staymate-cc-ledger` in `.deploy/newfunc/`), writes its `[edge_compute]` func_id into `functions/ledger/telnyx.toml`, then `ship --from-dir functions/ledger --yes --timeout 20m`, resolves its URL, `GET /health` | `{"status":"ok","service":"staymate-ledger"}` (P3 part 1) |
| 8 `api_secrets` | Uploads the API secrets **including the resolved** `LEDGER_URL` and `KV_NAMESPACE_ID` | |
| 8 `api` | Creates the function once (`new-func --language python --name staymate-cc-api`), writes its func_id into `functions/api/func.toml`, ships functions/api (dependencies from `pyproject.toml` via `uv`), resolves its URL, `GET /health`, `GET /ready` | `/ready` 200, `checks.config/kv/ledger.ok = true` (P1, P2) |
| 6 `seed` | Writes KV `hotel/info` and `config/flags` with **booking disabled** | |

**Function identity (CLI v0.8.0).** `ship` cannot create a function. It needs `[edge_compute] func_id` and
`func_name` in the manifest. The script creates each function once with `new-func` (a scaffold in the git-ignored
`.deploy/newfunc/`, not used otherwise), keeps the id as `func_ids` in `.deploy/state.json` and writes the
`[edge_compute]` block into the manifest. The id is account-specific, not a secret; the edited manifests show up
in `git status`. If a function with that name already exists but the script has no id for it, it stops rather
than create a duplicate: get the id from `telnyx-edge inspect <name>` and set `STAYMATE_CC_LEDGER_FUNC_ID` or
`STAYMATE_CC_API_FUNC_ID`.

**Applying the actor-pepper fix and the webhook deadline (Option A, 2026-12-15).** The deployment is complete,
so a plain re-run would skip everything. Add `STAYMATE_CC_DV_DEADLINE_MS=2500` to `.env`, re-source it, dry-run,
then `deploy.py --live --from-step ledger`: it re-ships the ledger (`[[secrets]]` pepper binding, DEBUGLOG #23),
uploads only the new/changed API secrets (`STAYMATE_CC_DV_DEADLINE_MS`; the rest are `unchanged, skipped`),
re-ships the API (whole-request deadline, DEBUGLOG #24) and re-seeds with booking **off**. Then turn booking on
(step 10) and run `smoke.py --book`. The assistant's 3000 ms webhook timeout is applied when the production
assistant is created in step 12 (`assistant/assistant.json`).

**Resuming after the api startup failure (2026-12-15).** `ledger` and `api_secrets` finished; the api function
exists (its id is in state and in `functions/api/func.toml`). Re-run `deploy.py --live` without `--from-step`: it
ships the fixed code to the same function (no `new-func`). If `ship` refuses because the function is in a failed
state (`deploy_failed`/`build_failed`), run `telnyx-edge reset-func staymate-cc-api` (keeps the function id,
name and config; allowed only from a failed state) and re-run.

**Resuming after the `compatibility_date` stop (2026-12-15).** `kv` and `ledger_secrets` finished; re-run the
same command without `--from-step`. Preflight runs again, the two finished steps are skipped and `ledger`
continues. Install `uv` first, or preflight stops (before anything is created).

If URL resolution fails, the script stops and says so. Find the URL with `telnyx-edge inspect staymate-cc-api`,
then set `STAYMATE_CC_API_URL` (or `_LEDGER_URL`) and re-run.

### Re-running after a change
A **normal re-run** (`deploy.py --live` with no flag) skips every step listed as done in `.deploy/state.json`.
Only `preflight` runs again. It is for resuming after a failure. **It does not apply changed source code,
`.env` values or secrets to a deployment that already finished.** The output shows `== <step>: already done, skipped`.

`--from-step <name>` runs that step **and every later step, to the end**, even if they are done:

| What changed since the last deployment | Command | Re-runs |
|---|---|---|
| Ledger code (`functions/ledger/`) | `--from-step ledger` | ledger ship, api_secrets, api ship, seed |
| A ledger secret (`LEDGER_HMAC_KEY`, `LEDGER_ADMIN_KEY`, `VERIFICATION_PEPPER`) | `--from-step ledger_secrets` | everything except kv |
| An API secret or `.env` value (`MCP_STATIC_TOKEN`, `FRONT_DESK_NUMBER`, `DV_DEADLINE_MS`, …) | `--from-step api_secrets` | api_secrets, api ship, seed |
| API code (`functions/api/`) only | `--from-step api` | api ship, seed |

Rules:
- **Secrets need a re-ship.** A function only sees a new secret value after it is shipped again. Each secrets step
  is therefore followed by its ship step. `LEDGER_HMAC_KEY` is used by both functions, so after changing it use
  `--from-step ledger_secrets`.
- **A secrets step uploads only values that changed.** It compares each `.env` value with the fingerprint of what
  `deploy.py` last uploaded (`secret …: unchanged, skipped`). It cannot see a secret changed outside `deploy.py`
  (for example `telnyx-edge secrets add` by hand). If you changed one by hand, restore it the same way, by hand,
  and re-ship (see the failure drill in step 18).
- **`--from-step` always ends with `seed`.** `seed` rewrites `hotel/info` and resets `config/flags` to **booking
  disabled**. Bookings and inventory in the ledger actor are not touched. After `/ready` is green, turn booking
  back on with `seed_kv.py --only config/flags --booking on --version <next> --live` (step 10). Before a demo,
  re-run only when needed.
- **`--from-step` skips `preflight`** (CLI authentication and actor-type collision checks). Check
  `telnyx-edge auth status` yourself first. Use `--from-step` only after one complete deployment. Steps before
  the named one are skipped even if they never ran.
- To see what would run, use the same command without `--live`. A dry run executes nothing.

**9. Readiness [check]**
```bash
API=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['api_url'])")
curl -s $API/health                  # {"status":"ok",...}
curl -s $API/ready | python3 -m json.tool   # status ready; config.missing == []; kv.ok; ledger.ok with ms
```
`/ready` 503 names the failing hop: `config.missing` lists missing secret *names*, ledger `http_401` means
`LEDGER_HMAC_KEY` differs between the functions, `kv` false means the namespace or `[telnyx]` binding is wrong.

## 10. MCP initialization, discovery and execution [auto/check]
```bash
export STAYMATE_CC_MCP_STATIC_TOKEN            # already in .env
.venv/bin/python scripts/smoke.py --api-url $API          # health, ready, initialize, tools/list (5), bad bearer → 401, FAQ
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 2 --live   # LIVE: enable booking
.venv/bin/python scripts/smoke.py --api-url $API --book   # LIVE data: availability → book → lookup → cancel
```
[check] `OK: 0 failure(s)`. This closes P1 (FastMCP lifespan bridge on Edge) and P2 (KV reads from the function).
`--book` creates and then cancels one demo reservation.

## 11. MCP server registration (static bearer) — **LIVE** [auto + manual]
```bash
.venv/bin/python scripts/apply_assistant.py --mcp-only --create-secret            # dry run first
.venv/bin/python scripts/apply_assistant.py --mcp-only --create-secret --live
```
This creates the integration secret `STAYMATE_CC_MCP_SECRET_REF` (type bearer, value = the static token, sent once
and never printed), then `POST /v2/ai/mcp_servers` (`type: "http"`, `url: $API/mcp`, `api_key_ref`, 5 allowed tools,
22 `store_fields_as_variables`; 10 before D-026 — refresh an existing registration with `--update-mcp`, step 16b). The server id is saved to `.deploy/state.json`.

[manual] Portal → Integrations → MCP Servers → `staymate-cc-tools`:
- Press the test (play) button. Expected: "MCP server connected successfully". That proves the secret is presented
  as a Bearer token (**P13**). If it fails, `telnyx-edge logs staymate-cc-api --since 10m` shows `mcp_rejected`
  with `error_code` `missing_bearer` / `bad_bearer`, never the token.
- Set **Tool timeout** to at least 10000 ms (**P14**: booking/cancel retries use up to 8 s). If the portal caps it
  lower, set `write_budget_s` below that cap and redeploy.

## 12. AI Assistant and Conversation Workflow — **LIVE** [manual + auto]
[manual] Portal → AI, Storage and Compute → AI Tools → Create New Tool, twice:
1. **Transfer** tool, name `front_desk_transfer`, target = the front desk number, from = the Telnyx number the
   assistant will use.
2. **Hangup** tool, name `end_call`.
Copy both tool ids into `.env` as `STAYMATE_CC_TRANSFER_TOOL_ID` and `STAYMATE_CC_HANGUP_TOOL_ID`. No API to create
shared tools was found in the docs (VALIDATION V11).

**Without a Telnyx number (Trial account).** The Portal's transfer tool requires a From number / SIP URI. Leave
`STAYMATE_CC_TRANSFER_TOOL_ID` empty (or unset) and reuse the existing hangup tool. `apply_assistant.py` then
deploys the no-transfer variant (D-024, `assistant/assistant_no_transfer.json`): 24 nodes (21 before D-026) — the `handoff` node is a
speak node that gives `{{front_desk_number}}` and returns to "anything else", and `handoff_failed` is dropped.
The 5 MCP tools, the dynamic-variables webhook and hangup are unchanged; the dry run prints
`transfer: none, the handoff node speaks the front desk number` and `tool_ids=[<hangup id>]`.
`STAYMATE_CC_EXPERIMENTAL_NODE_TOOLS=1` adds `tools_mode: "replace"` + empty `shared_tool_ids` to the three
routing-only nodes (probe P16, unverified); leave it unset for normal deployments. The dry run prints
`routing-node tools_mode: …`. Once a number
exists, create the transfer tool, set its id and re-run `--live`: the same assistant is updated to the 25-node
transfer workflow.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/apply_assistant.py --write .deploy/rendered      # dry run + rendered payloads for review
.venv/bin/python scripts/apply_assistant.py --live                        # creates "StayMate Receptionist"
```
Expected: `assistant: HTTP 200/201` and `assistant id: …` (saved). If the API rejects a field (**P6**), the error
is printed. Fix it in `scripts/assistant_config.py` (never in the JSON), run `python scripts/assistant_config.py`,
then re-run with `--live`. The re-run updates the same assistant (`POST /v2/ai/assistants/{id}`) instead of
creating another.

## 13. Portal configuration verification [manual/check]
Portal → AI Assistants → **StayMate Receptionist**:
- Agent tab: model `zai-org/GLM-5.2`, instructions start "You are the AI phone receptionist for StayMate Grand Hotel".
- Voice: `Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8` (Janvi - Steady Agent), speed 1.0. Transcription: `deepgram/flux`, English. Noise suppression: Krisp.
- Dynamic variables: webhook URL `…/dv`, timeout 3000 ms, defaults (`booking_enabled=false`, …).
- MCP servers: `staymate-cc-tools` attached with 5 tools. Tools: transfer + hangup (hangup only without a
  transfer tool).
- Workflow tab: 25 nodes (24 without a transfer tool) starting at `welcome`, no validation warnings.

Record anything the portal shows differently from `assistant/assistant.json` in VALIDATION.md.

## 14. Phone number — **LIVE, billable** [manual]
Buying a number is the owner's decision. With a voice-enabled Telnyx number, assign it to the assistant
(assistant settings → assign phone number, per the no-code quickstart). The API path is the assistant's
`telephony_settings.default_texml_app_id`. The inbound number → TeXML app binding is not documented in the pages
read, so use the portal. Put the number into `.env` (used as the transfer tool's "from").

## 15. First test call — **LIVE, billable** [manual]
Before using a real phone: Portal → the assistant → Test assistant → Inbound call (if offered). Then dial the
number. Keep `telnyx-edge logs staymate-cc-api --tail --json` open.

[check]
- Exactly **one** opening, the `welcome` speak node with the AI disclosure, not interrupted (**P12**). If a second,
  model-generated greeting appears, set `greeting` explicitly and re-apply. Record the outcome.
- Log line `dv_request` with `outcome: ok`, `phase: done` and `latency_ms` under the 2500 ms deadline (**P5**);
  record `reads_ms`/`writes_ms`. `outcome: deadline` means KV used the budget (`phase` says which step); booking
  stays off for that call. `dv_rejected` with
  `bad_signature` means the header names or public key differ: set `STAYMATE_CC_DV_SIGNATURE_MODE=off` only
  temporarily (deploy needs `--allow-unsigned-dv`), capture the headers, fix, re-enable.
- Speech recognition of Indian names, dates and spelled references; voice clarity and pace (**P15**). If poor, try
  `STAYMATE_CC_STT_MODEL=deepgram/nova-3` or a different voice and re-apply.

## 16. Functional call tests — **LIVE, billable** [manual]
| # | Say | Expected |
|---|---|---|
| a | "A deluxe room for two from <date> to <date+2>" | availability with weekday dates and a rupee total; one question at a time |
| b | Pick it, give a name, say yes | `booking_confirmed` reads the reference and code twice (**P8**: the expression edge fired) |
| c | Call again, "I want to check my booking" | returning greeting (generic), lookup with reference + code, details read |
| d | "Cancel it", yes | policy speak node, then `cancel_done` |
| e | "What time is check-in?" / "Is there parking?" | short FAQ answers |
| f | Wrong code 5 times | `locked` → transfer to the front desk (**P10**) |
| g | "Can I speak to a person?" | transfer; if it fails, the front-desk number is spoken (no transfer tool: the number is spoken, then "anything else?") |
| h | Flag off: `seed_kv.py --only config/flags --booking off --version 3 --live`, then try to book | "can't take new bookings by phone"; turn back on afterwards |
| i | "Thanks, bye" | goodbye → hangup |
Note when each expression edge fires relative to the tool result (**P9**). Log `trace_id` values for the demo.

### 16a. Workflow routing probes P16–P18 (browser calls; DEBUGLOG #25)
Keep `telnyx-edge logs staymate-cc-api --tail --json` open; the Portal conversation view shows the node path.
- **P18 routing:** "What time is check-in?" → the call leaves `Identify Intent` for `Answer Hotel FAQ` before any
  answer; `tool_call get_hotel_information` is logged from that node, not from intent. Same for a booking
  ("a room for two on <date>") and a lookup ("I want to check my booking").
- **P18 call ending:** say "bye" in each of: intent, collecting booking details, the booking read-back, the lookup,
  the FAQ answer → `Goodbye` → `End Call` (call ends). In "anything else?" say "no, thank you" → call ends. At
  "Shall I confirm this booking?" say "no" → back to "anything else?", call continues; same for "Would you like me
  to cancel this booking now?".
- **P17 variables:** after a booking, the `Booking Confirmed` speak node (not the model) reads the reference and
  code. Then in the same call book again: availability must be checked again before the read-back, and the old
  confirmation must not be repeated. Do a lookup with one wrong digit (`not_found`, one retry offered), then a
  correctly formatted lookup in the same call: it must not jump to System Trouble or the front desk.
- **invalid_request:** give a reference with a missing character → "didn't catch it correctly", read-back,
  ask again — never "not found".
- **P16 (experimental, only with approval):** apply once with `STAYMATE_CC_EXPERIMENTAL_NODE_TOOLS=1` and repeat
  the FAQ call: P16 passes if no business tool runs from `Identify Intent` and transitions still fire; if
  transitions stop or the API rejects the fields, re-apply without the flag.
Record each result (pass/fail, node path, `trace_id`) in VALIDATION.md.

### 16b. Two-phase confirmation and ledger warm-up (D-026/D-027) — **LIVE** [auto + manual]
Touches both functions, the MCP registration and the assistant. Run each LIVE line only after owner approval;
every script is a dry run without `--live`. No new secrets or environment variables (the confirmation-token key
is derived from `CODE_DERIVATION_KEY`). Model `zai-org/GLM-5.2`, fallback `zai-org/GLM-5.3-Flash` unchanged.

```bash
set -a; . ./.env; set +a
export API=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['api_url'])")
export STAYMATE_CC_KV_NAMESPACE_ID=${STAYMATE_CC_KV_NAMESPACE_ID:-$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['kv_namespace_id'])")}
telnyx-edge auth status                                              # --from-step skips preflight

# 1. Disable new bookings (flag only; hotel/info untouched)
.venv/bin/python scripts/seed_kv.py --only config/flags --booking off --version 10           # dry run
.venv/bin/python scripts/seed_kv.py --only config/flags --booking off --version 10 --live    # LIVE

# 2. Deploy ledger then API (ledger first: the new API calls /v1/quote/preview). Ends with seed → booking off
.venv/bin/python scripts/deploy.py --from-step ledger                # dry run
.venv/bin/python scripts/deploy.py --live --from-step ledger         # LIVE

# 3. Backend health, readiness, MCP discovery incl. the two-phase schema (no bookings made)
curl -s $API/health
curl -s $API/ready | python3 -m json.tool
.venv/bin/python scripts/smoke.py --api-url $API                     # expect "two-phase schema" PASS ×2
.venv/bin/python scripts/monitor.py --api-url $API --once

# 4. Refresh the existing MCP registration (GET → checks → snapshot → PUT → GET → verify)
.venv/bin/python scripts/apply_assistant.py --update-mcp --mcp-only                  # dry run
.venv/bin/python scripts/apply_assistant.py --update-mcp --mcp-only --live           # LIVE
#    [manual] Portal → MCP Servers → staymate-cc-tools: test button connects; Tool timeout still 15000 ms

# 5. Update the existing production assistant (snapshot → update → model/fallback verified)
.venv/bin/python scripts/apply_assistant.py --write .deploy/render             # dry run
.venv/bin/python scripts/apply_assistant.py --live                                    # LIVE
#    [manual] Portal: 24 nodes (no transfer tool) incl. Read Back Booking / Prepare Cancellation /
#    Read Back Cancellation; model GLM-5.2, fallback GLM-5.3-Flash

# 6. Enable bookings
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 11 --live    # LIVE

# 7. Full live booking smoke test (creates and cancels one demo reservation)
.venv/bin/python scripts/smoke.py --api-url $API --book              # expect OK: 0 failure(s), 16 PASS lines
```
8. **Voice tests P19–P21** (browser calls; `telnyx-edge logs staymate-cc-api --tail --json` open):
- **P21:** book a room; after the name-spelling "yes" nothing is booked (no `/v1/book` in the ledger log); "Read
  Back Booking" says the server's read-back and asks "Shall I confirm this booking?"; "yes" → `Booking Confirmed`
  reads reference + code. Repeat and answer "no" → "anything else?", no `/v1/book`. Then book again in the same
  call: availability is checked first and the new read-back is for the new choice. Same for a cancellation ("Read
  Back Cancellation"). `confirmation_rejected` lines name a refused token's reason, never the token.
- **P19:** the first phase-one call returns `needs_confirmation`; the Portal conversation shows
  `booking_readback`/`booking_confirmation_token` in `dynamic_variables_set`, and `none` again after the next
  availability check. If the assistant keeps sending `caller_confirmed` without ever getting a token, the old tool
  schema is cached: re-run step 4 and start a new call.
- **P20:** idle > 2 minutes, call and ask for availability at once. API log `ledger_warm outcome=cancelled` (or
  `ok`), ledger log `GET /v1/ping http=200` shortly after, first `/v1/quote` without ReadTimeout. If the ping never
  reaches the ledger after cancellation, the warm-up gives no benefit (nothing else changes).

**Rollback** (keep booking off while rolling back; newest change first):

| Failure | State | Action |
|---|---|---|
| Step 2 or 3 fails | new/partial backend, old MCP + assistant, booking off | Fix and re-run, or redeploy the previous API (below). The ledger change is additive (old API never calls the preview route) and actor state survives redeploys |
| Step 4: HTTP error, refusal or `CHECK FAILED` | registration unchanged (refusal / failed PUT) or changed | Inspect in the Portal. If changed: `apply_assistant.py --restore-mcp .deploy/mcp_server.before.<utc>.json` (dry run), then `--live` |
| Step 5: HTTP error or `CHECK FAILED` | assistant unchanged on HTTP error; new MCP fields are harmless to the old workflow | Booking stays off. Fix and re-run step 5, or roll back fully (below) |
| P19–P21 fail after step 6 | all new | Booking off first, then full rollback |

New API + old assistant never books (old workflow calls `create_booking` without a token → only
`needs_confirmation`), so booking must stay off in any mixed state. Full rollback to 1df38dd:
```bash
.venv/bin/python scripts/seed_kv.py --only config/flags --booking off --version 12 --live
git worktree add ../staymate-rollback 1df38dd && cp -r .deploy ../staymate-rollback/   # state: same ids, no secrets printed
(cd ../staymate-rollback && set -a && . ../staymate-ai/.env && set +a && \
  ../staymate-ai/.venv/bin/python scripts/apply_assistant.py --live)                  # previous workflow (dry run first)
.venv/bin/python scripts/apply_assistant.py --restore-mcp .deploy/mcp_server.before.<utc>.json --live
(cd ../staymate-rollback && set -a && . ../staymate-ai/.env && set +a && \
  ../staymate-ai/.venv/bin/python scripts/deploy.py --live --from-step api)            # previous API; ends booking off
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 13 --live
(cd ../staymate-rollback && STAYMATE_CC_MCP_STATIC_TOKEN=$STAYMATE_CC_MCP_STATIC_TOKEN \
  ../staymate-ai/.venv/bin/python scripts/smoke.py --api-url $API --book)          # the 1df38dd single-phase smoke
git worktree remove --force ../staymate-rollback                                    # its .deploy copy goes with it
```
The `.deploy/*.before.*.json` snapshots (git-ignored) hold the pre-update MCP registration and assistant.

### 16c. Final P1 fixes (D-028) — **LIVE** [auto + manual]
Touches the ledger, the API and the assistant. **The MCP registration is unchanged** (`store_fields_as_variables`
and `allowed_tools` are identical; the new `wants_changes` argument is discovered by `tools/list` at call start), so
no `--update-mcp`. No new secrets. `.env` must have `STAYMATE_CC_DV_DEADLINE_MS=3500` (≤ 4000 − 300; deploy.py
validates it). Model defaults are now GLM-5.3-Flash / GLM-5.2: do not set `STAYMATE_CC_ASSISTANT_MODEL` /
`STAYMATE_CC_FALLBACK_MODEL`. Run every LIVE line only after owner approval; each script is a dry run without `--live`.

```bash
set -a; . ./.env; set +a
export API=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['api_url'])")
export STAYMATE_CC_KV_NAMESPACE_ID=${STAYMATE_CC_KV_NAMESPACE_ID:-$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['kv_namespace_id'])")}
telnyx-edge auth status

# 1. Booking off while versions are mixed (use a version above the last one you set)
.venv/bin/python scripts/seed_kv.py --only config/flags --booking off --version 20 --live            # LIVE

# 2. Ledger first (accepts the old API unchanged), then the API (sends token_issued_ms, calls /v1/decline)
.venv/bin/python scripts/deploy.py --from-step ledger                                               # dry run
.venv/bin/python scripts/deploy.py --live --from-step ledger                                        # LIVE (ends booking off)

# 3. Backend checks (no reservation)
curl -s $API/health; curl -s $API/ready | python3 -m json.tool
.venv/bin/python scripts/smoke.py                       # expect PASS for both two-phase schemas (incl. wants_changes)
.venv/bin/python scripts/monitor.py --once

# 4. Assistant (snapshot → update → model/fallback verified): workflow D-028, webhook timeout 4000 ms
.venv/bin/python scripts/apply_assistant.py --write .deploy/render                            # dry run
.venv/bin/python scripts/apply_assistant.py --live                                                  # LIVE
#    expect "verified: model zai-org/GLM-5.3-Flash, fallback zai-org/GLM-5.2"; Portal: 24 nodes, booking_collect →
#    Read Back Booking is an expression edge (booking_status == needs_confirmation)

# 5. Booking on, then the full live smoke test (creates and cancels one synthetic reservation)
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 21 --live             # LIVE
.venv/bin/python scripts/smoke.py --book                # expect OK: 0 failure(s), 21 PASS lines
```
Then the final voice validation (docs/DEMO.md, scenarios 1–6).

**Compatibility.** Existing reservations are untouched (no reset, no migration): legacy `SM…` references and
six-digit codes keep working for lookup and cancellation. New ledger + old API: works (the old API sends no token
time and never declines), but bookings made in that window get numeric references the old API would read out
oddly — hence booking off. New API + old ledger: `book`/`cancel` are refused (`unknown field token_issued_ms`) and
declines cannot revoke — hence ledger first. New API + old assistant: still safe (the old workflow never sends
`caller_confirmed: false`), but booking stays off until step 4.

**Rollback** (booking off first; newest change first):
| Failure | Action |
|---|---|
| Step 2/3 | Fix and re-run, or redeploy the 47d7744 API (below). The ledger change is additive; actor state survives |
| Step 4 (`HTTP` error or `CHECK FAILED`) | Booking stays off. Re-run, or restore the previous workflow (below) |
| Voice validation fails after step 5 | Booking off, then full rollback |

Full rollback to the 47d7744 deployment (keeps GLM-5.3-Flash / GLM-5.2 through the env overrides):
```bash
.venv/bin/python scripts/seed_kv.py --only config/flags --booking off --version 22 --live
git worktree add ../staymate-rollback 47d7744 && cp -r .deploy ../staymate-rollback/
sed -i 's/^STAYMATE_CC_DV_DEADLINE_MS=.*/STAYMATE_CC_DV_DEADLINE_MS=2500/' .env   # old webhook timeout is 3000 ms
(cd ../staymate-rollback && set -a && . ../staymate-ai/.env && set +a &&   STAYMATE_CC_ASSISTANT_MODEL=zai-org/GLM-5.3-Flash STAYMATE_CC_FALLBACK_MODEL=zai-org/GLM-5.2   ../staymate-ai/.venv/bin/python scripts/apply_assistant.py --live)              # previous workflow
(cd ../staymate-rollback && set -a && . ../staymate-ai/.env && set +a &&   ../staymate-ai/.venv/bin/python scripts/deploy.py --live --from-step ledger)      # previous ledger + API
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 23 --live
git worktree remove --force ../staymate-rollback
```
After a rollback, bookings made with numeric references stay in the ledger, but the 47d7744 API rejects numeric
references for lookup (its format check is `SM…` only): those guests need the front desk until the fix is
redeployed. The `.deploy/assistant.before.<utc>.json` snapshot taken in step 4 records the pre-update assistant.

## 17. Live concurrency and persistence — **LIVE** [auto + manual]
```bash
.venv/bin/python scripts/race.py --api-url $API --days-ahead 60          # expect: 1 confirmed, 9 sold_out, exit 0 (P3)
telnyx-edge actors instances HotelLedger                                   # one instance (staymate-grand)
```
Persistence (**P4**): look up the race booking now, again after ≥ 30 min idle, and again after
`scripts/deploy.py --live --from-step ledger` (redeploy). The booking and inventory must be unchanged. That
command ends with `seed`, which turns booking off: re-enable it afterwards (step 10).

## 18. Observability and failure detection — **LIVE** [auto]
```bash
.venv/bin/python scripts/monitor.py --api-url $API          # one JSON line every 20 s; ALERT after 2 failures
```
Failure drill (owner approved, off-hours). Make the API's ledger URL wrong, then restore it:
```bash
telnyx-edge secrets add STAYMATE_CC_LEDGER_URL https://invalid.invalid && telnyx-edge ship --from-dir functions/api --yes
# expect within ~50 s: ALERT {"failing": ["ledger"], ...}; /ready → ledger timeout/transport error
# Restore by hand. deploy.py --from-step api_secrets would NOT: the .env/state value is unchanged, so it is skipped.
LEDGER=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['ledger_url'])")
telnyx-edge secrets add STAYMATE_CC_LEDGER_URL "$LEDGER" && telnyx-edge ship --from-dir functions/api --yes
curl -s $API/ready                                                           # ledger ok again; booking flag untouched
```
Detection runbook: README "Detecting a failure within one minute". In static mode logs give request-level
correlation only (SPEC §11). Join tool calls to a call using the Telnyx conversation record and timestamps.

---

## Troubleshooting
| Symptom | Likely cause | Fix |
|---|---|---|
| deploy.py: "configuration problems" | empty/placeholder/short/duplicate value | regenerate with gen_secrets.py; values are never printed, only names |
| deploy.py stops at preflight: actor type exists | another project's `HotelLedger` in this account | owner decision: rename the type or use another org |
| ship fails | build error, quota, auth | `telnyx-edge ship status`, `telnyx-edge deployments staymate-cc-api` |
| `/ready` config missing `STAYMATE_CC_…` | secret not uploaded, or the function was not redeployed after adding it | `deploy.py --live --from-step api_secrets`, then re-enable booking (ends with `seed`) |
| A change has no effect after `deploy.py --live` | a plain re-run skips finished steps | `--from-step` for the changed part ("Re-running after a change") |
| `/ready` ledger `http_401` | HMAC key differs between functions | re-upload `STAYMATE_CC_LEDGER_HMAC_KEY`, re-ship both |
| `/ready` kv false | wrong namespace id / missing `[telnyx]` binding | `telnyx-edge inspect staymate-cc-api`, `storage kv get <id>` |
| Portal MCP test fails | secret identifier ≠ `api_key_ref`, token mismatch | logs `mcp_rejected error_code=…`; recreate the integration secret |
| Assistant create 4xx | field not accepted (P6) | edit assistant_config.py, regenerate, re-apply |
| Caller hears "can't take new bookings" | flag off / KV unreadable / hourly cap reached | `seed_kv.py`; logs `flags_unavailable` / `ledger_rate_limited` |
| "couldn't confirm whether it went through" | ledger slow > budget (`ledger_write_unresolved`) | check ledger latency/metrics; reconcile via `/admin/export` |
| `/ready` kv false, `checks.kv.reason` `http_401` | KV called without the binding's proxy, or the org binding is invalid (DEBUGLOG #22) | check `checks.telnyx_binding.api_base_url` is true and the `ready_check` log's `kv_base` is the localhost proxy; `telnyx-edge bindings validate <id>` (id from `GET /v2/compute/bindings`) |
| Double greeting | P12 | set `greeting` explicitly in assistant_config.py, re-apply |

## Rollback and cleanup (all LIVE)
- Code: `telnyx-edge rollback staymate-cc-api` (see `telnyx-edge revisions`).
- Stop bookings immediately: `seed_kv.py --only config/flags --booking off --version N --live`.
- Remove: unassign the number, delete the assistant and any workflow-test assistant (Portal), then the MCP server (it cannot be deleted while an
  assistant version references it), `telnyx-edge delete-func staymate-cc-api` / `staymate-cc-ledger`,
  `telnyx-edge storage kv delete <id>`, `telnyx-edge secrets delete STAYMATE_CC_…`. Actor state is lost when its type
  is deleted. Export first: `GET $LEDGER/admin/export` signed with the admin key.
