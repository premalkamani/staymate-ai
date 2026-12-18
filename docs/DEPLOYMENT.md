# Live deployment guide — StayMate AI

From-scratch deployment path. Follow it once the owner has approved going live; every step that creates,
changes or bills a Telnyx resource is marked **LIVE**. Scripts in this repository default to a dry run that
validates and prints the plan without changing anything.

Legend: **[auto]** = a script in this repo does it · **[manual]** = Mission Control Portal or a phone ·
**[check]** = verification that must pass before the next step.

## 0. One-time local preparation (no Telnyx access needed)

```bash
cd /path/to/staymate-ai
(cd functions/ledger && npm ci)                    # ledger dependencies first: the integration suite needs them
python3 -m venv .venv && .venv/bin/pip install 'fastmcp>=4.1,<5' 'pydantic>=2.7,<3' 'httpx>=0.27,<1' \
    'cryptography>=42' pytest pytest-asyncio uvicorn
.venv/bin/python -m pytest -q && (cd functions/ledger && npm test && npx tsc --noEmit)
curl -LsSf https://astral.sh/uv/install.sh | sh      # uv: the Edge CLI resolves Python dependencies with it
```
[check] All tests pass (Python 485, ledger 87, `tsc` clean). `uv --version` works. `telnyx-edge ship` (CLI
v0.8.0) resolves the Python function's dependencies on this machine with `uv`; without it the api step cannot
ship, and the live preflight stops first. See https://docs.astral.sh/uv/ for other ways to install it.

## 1. Account access and permissions [manual]
1. Log in to Mission Control. Confirm the account is active, has a positive balance, and allows Edge Compute,
   AI Assistants and voice numbers (some features need a verified/upgraded account — the owner's decision).
2. Make sure the user/API key you will use can manage: Edge Compute functions and secrets, KV storage, AI
   Assistants, Integration secrets, MCP servers, AI Tools, numbers.
3. Create or locate an API key (Portal → API Keys). Export it only in your shell: `export TELNYX_API_KEY=…`.
   It is used by `apply_assistant.py` and `seed_kv.py` with `--live`. It is never uploaded as a secret.

## 2. Edge CLI authentication [auto/check]
```bash
telnyx-edge --version        # expected: v0.8.0 or newer
telnyx-edge auth status      # expected: OAuth valid, expiry in the future
telnyx-edge status           # expected: API reachable (HTTP 200)
```
If expired: `telnyx-edge auth login`. If your CLI is newer than 0.8.0, re-check the commands against its
`--help`; this guide was written for 0.8.0.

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
- Leave `STAYMATE_CC_DV_DEADLINE_MS=3500`: the dynamic-variables webhook's whole-request deadline. It must stay
  below the assistant's webhook timeout (`scripts/assistant_config.py`: 4000 ms) with ≥ 300 ms margin; the dry
  run refuses values outside 500–3700.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/deploy.py         # dry run: validates every value, prints the plan, changes nothing
```
[check] The dry run ends with "dry run complete" and no "configuration problems". It refuses empty, `<…>`,
`xxxx`/`changeme`-style, short or duplicated values, non-E.164 numbers and malformed public keys.

## 4. Secret-name isolation [auto/check]
Edge secrets are org-scoped and injected into every function. This build uses only `STAYMATE_CC_*` names, the
function names `staymate-cc-api` / `staymate-cc-ledger` and the KV namespace `staymate-cc-kv`.
```bash
telnyx-edge secrets list --page-size 100   # [check] no STAYMATE_CC_* names that another project owns
telnyx-edge list                           # [check] note any existing staymate-* functions
telnyx-edge actors list                    # [check] see below
```
Actor types are account-scoped. If a `HotelLedger` type already exists, **stop**: shipping would attach to or
replace that project's ledger. `deploy.py` preflight stops automatically in that case. Fix it by renaming this
build's actor type (class + `telnyx.toml` `type`) or by deploying in a separate organization. Owner decision
required.

## 4a. Optional: standalone workflow test assistant (no backend) — **LIVE** [manual + auto]
Use this to try the voice profile and the conversation routing before deploying the backend. It needs no Edge
Functions, KV, actor, MCP server or dynamic-variables webhook. It creates a separate assistant, **StayMate
Receptionist - Workflow Test** (`assistant_config.standalone_assistant()`, export
`assistant/assistant_workflow_test.json`):
- **Same as production:** LLM and fallback, STT and its settings, TTS voice and speed, noise suppression, time
  limits, interruption settings, the style rules in the instructions, and the `welcome`, `intent`,
  `anything_else`, `goodbye` and `end_call` nodes. Node ids match production, so the same intent edges run.
- **Different (9 nodes, 23 edges):** booking collects details then says this line cannot check availability,
  quote or book, and gives the front desk number; existing booking asks for the reference, never the code, and
  says it cannot look up or cancel; hotel FAQ answers from the bundled `catalog.py` facts; human assistance
  speaks the front desk number (no transfer tool, so a test call never dials anyone); closing uses the shared
  hangup tool.
- **Recording off** (`telephony_settings.recording_settings.enabled: false`), though the shared welcome line
  still says the call "may be recorded".
- No MCP server or tools, no webhook, no expression edges on tool results, no returning-caller branch, no
  backend variables; its instructions forbid claiming availability, totals, bookings, cancellations or
  references.

**Portal, before the command** [manual]: Portal → AI, Storage and Compute → AI Tools → Create New Tool →
**Hangup**, name `end_call`. Copy its id into `.env` as `STAYMATE_CC_HANGUP_TOOL_ID`. Step 12 reuses this same
tool for production, so create it only once. The transfer tool is not needed yet.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/apply_assistant.py --assistant-only --write .deploy/rendered   # dry run (default)
.venv/bin/python scripts/apply_assistant.py --assistant-only --live                    # LIVE
```
[check] Portal → AI Assistants → **StayMate Receptionist - Workflow Test**: check the model, voice,
transcription, noise suppression and the Workflow tab (9 nodes from `welcome`); no MCP server, no webhook, only
the hangup tool. Call it and expect: one opening only; no availability, price, confirmation or reference made
up; the front desk number spoken where expected; the call ends after goodbye.

**ID separation.** The id is saved as `test_assistant_id` in `.deploy/state.json`, never as `assistant_id`.
Re-runs update the test assistant; step 12 (without the flag) creates the production assistant separately.
Each mode refuses to run when its target id equals the other assistant's id. `--assistant-only` cannot be
combined with `--mcp-only` or `--create-secret`.

**Cleanup:** delete the test assistant in the Portal and remove `test_assistant_id` from `.deploy/state.json`.

## 5–9. Storage, ledger, API and readiness — **LIVE** [auto]
```bash
.venv/bin/python scripts/deploy.py --live
```
The script runs these steps in order and saves progress to `.deploy/state.json` (git-ignored). After a failure,
re-run the same command: finished steps are skipped and it continues where it stopped.

| Step | What happens | Expected / check |
|---|---|---|
| 5 `kv` | Reuses or creates KV namespace `staymate-cc-kv` and waits for `provision_ok` | namespace id stored in state |
| 6 `ledger_secrets` | Uploads `STAYMATE_CC_LEDGER_HMAC_KEY`, `_LEDGER_ADMIN_KEY`, `_VERIFICATION_PEPPER` | `+ telnyx-edge secrets add … ****` |
| 7 `ledger` | Creates the function once (`telnyx-edge new-func --actor --name staymate-cc-ledger` in `.deploy/newfunc/`), writes its `[edge_compute]` func_id into `functions/ledger/telnyx.toml`, then `ship --from-dir functions/ledger --yes --timeout 20m`, resolves its URL, `GET /health` | `{"status":"ok","service":"staymate-ledger"}` |
| 8 `api_secrets` | Uploads the API secrets **including the resolved** `LEDGER_URL` and `KV_NAMESPACE_ID` | |
| 8 `api` | Creates the function once (`new-func --language python --name staymate-cc-api`), writes its func_id into `functions/api/func.toml`, ships functions/api (dependencies from `pyproject.toml` via `uv`), resolves its URL, `GET /health`, `GET /ready` | `/ready` 200, `checks.config/kv/ledger.ok = true` |
| 6 `seed` | Writes KV `hotel/info` and `config/flags` with **booking disabled** | |

**Function identity (CLI v0.8.0).** `ship` cannot create a function. It needs `[edge_compute] func_id` and
`func_name` in the manifest. The script creates each function once with `new-func` (a scaffold in the
git-ignored `.deploy/newfunc/`, not used otherwise), keeps the id as `func_ids` in `.deploy/state.json` and
writes the `[edge_compute]` block into the manifest. The id is account-specific, not a secret; the edited
manifests show up in `git status`. If a function with that name already exists but the script has no id for it,
it stops rather than create a duplicate: get the id from `telnyx-edge inspect <name>` and set
`STAYMATE_CC_LEDGER_FUNC_ID` or `STAYMATE_CC_API_FUNC_ID`.

If URL resolution fails, the script stops and says so. Find the URL with
`telnyx-edge inspect staymate-cc-api`, then set `STAYMATE_CC_API_URL` (or `_LEDGER_URL`) and re-run.

**Readiness [check]**
```bash
API=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['api_url'])")
curl -s $API/health                  # {"status":"ok",...}
curl -s $API/ready | python3 -m json.tool   # status ready; config.missing == []; kv.ok; ledger.ok with ms
```
`/ready` 503 names the failing hop: `config.missing` lists missing secret *names*, ledger `http_401` means
`LEDGER_HMAC_KEY` differs between the functions, `kv` false means the namespace or `[telnyx]` binding is wrong.

## 10. MCP discovery [auto/check]
```bash
export STAYMATE_CC_MCP_STATIC_TOKEN            # already in .env
.venv/bin/python scripts/smoke.py --api-url $API          # health, ready, initialize, tools/list (5), bad bearer → 401, FAQ
.venv/bin/python scripts/seed_kv.py --only config/flags --booking on --version 2 --live   # LIVE: enable booking
.venv/bin/python scripts/smoke.py --api-url $API --book   # LIVE data: availability → book → lookup → cancel
```
[check] `OK: 0 failure(s)` and 21 PASS lines with `--book` (creates and then cancels one demo reservation).

## 11. MCP server registration (static bearer) — **LIVE** [auto + manual]
```bash
.venv/bin/python scripts/apply_assistant.py --mcp-only --create-secret            # dry run first
.venv/bin/python scripts/apply_assistant.py --mcp-only --create-secret --live
```
This creates the integration secret `STAYMATE_CC_MCP_SECRET_REF` (type bearer, value = the static token, sent
once and never printed), then `POST /v2/ai/mcp_servers` (`type: "http"`, `url: $API/mcp`, `api_key_ref`, 5
allowed tools, 22 `store_fields_as_variables`). The server id is saved to `.deploy/state.json`.

[manual] Portal → Integrations → MCP Servers → `staymate-cc-tools`:
- Press the test (play) button. Expected: "MCP server connected successfully". That proves the secret is
  presented as a Bearer token. If it fails, `telnyx-edge logs staymate-cc-api --since 10m` shows `mcp_rejected`
  with `error_code` `missing_bearer` / `bad_bearer`, never the token.
- Set **Tool timeout** to at least 10000 ms (booking/cancel retries use up to 8 s). If the Portal caps it lower,
  set `write_budget_s` below that cap and redeploy.

## 12. AI Assistant and Conversation Workflow — **LIVE** [manual + auto]
[manual] Portal → AI, Storage and Compute → AI Tools → Create New Tool, twice:
1. **Transfer** tool, name `front_desk_transfer`, target = the front desk number, from = the Telnyx number the
   assistant will use.
2. **Hangup** tool, name `end_call`.
Copy both tool ids into `.env` as `STAYMATE_CC_TRANSFER_TOOL_ID` and `STAYMATE_CC_HANGUP_TOOL_ID`. No API to
create shared tools was found in the docs.

**Without a Telnyx number (Trial account).** The Portal's transfer tool requires a From number / SIP URI. Leave
`STAYMATE_CC_TRANSFER_TOOL_ID` empty (or unset) and reuse the existing hangup tool. `apply_assistant.py` then
deploys the no-transfer variant (`assistant/assistant_no_transfer.json`): 24 nodes — the `handoff` node is a
speak node that gives `{{front_desk_number}}` and returns to "anything else", and `handoff_failed` is dropped.
The 5 MCP tools, the dynamic-variables webhook and hangup are unchanged; the dry run prints
`transfer: none, the handoff node speaks the front desk number` and `tool_ids=[<hangup id>]`.
`STAYMATE_CC_EXPERIMENTAL_NODE_TOOLS=1` adds `tools_mode: "replace"` + empty `shared_tool_ids` to the three
routing-only nodes (experimental; their effect on MCP tools is unverified); leave it unset for normal
deployments. Once a number exists, create the transfer tool, set its id and re-run `--live`: the same assistant
is updated to the 25-node transfer workflow.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/apply_assistant.py --write .deploy/rendered      # dry run + rendered payloads for review
.venv/bin/python scripts/apply_assistant.py --live                        # creates "StayMate Receptionist"
```
Expected: `assistant: HTTP 200/201`, then `verified: model zai-org/GLM-5.3-Flash, fallback zai-org/GLM-5.2` and
`assistant id: …` (saved). If the API rejects a field, the error is printed: fix it in
`scripts/assistant_config.py` (never in the JSON), run `python scripts/assistant_config.py`, then re-run with
`--live`. A re-run updates the same assistant instead of creating another.

## 13. Portal configuration verification [manual/check]
Portal → AI Assistants → **StayMate Receptionist**:
- Agent tab: model `zai-org/GLM-5.3-Flash` with fallback `zai-org/GLM-5.2`; instructions start "You are the AI
  phone receptionist for StayMate Grand Hotel".
- Voice: `Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8` (Janvi - Steady Agent), speed 1.0. Transcription:
  `deepgram/flux`, English. Noise suppression: Krisp.
- Dynamic variables: webhook URL `…/dv`, timeout 4000 ms, defaults (`booking_enabled=false`, …).
- MCP servers: `staymate-cc-tools` attached with 5 tools. Tools: transfer + hangup (hangup only without a
  transfer tool).
- Workflow tab: 25 nodes (24 without a transfer tool) starting at `welcome`, no validation warnings.
- Compare everything against `assistant/assistant.json`; a mismatch describes itself in the create/update error.

## 14. Phone number — **LIVE, billable** [manual]
Buying a number is the owner's decision. With a voice-enabled Telnyx number, assign it to the assistant
(assistant settings → assign phone number). Put the number into `.env` (used as the transfer tool's "from").
After assigning, verify the inbound number actually reaches this assistant with one test call before the demo.

## 15. First test call — **LIVE, billable** [manual]
Before using a real phone: Portal → the assistant → Test assistant → Inbound call (if offered). Then dial the
number. Keep `telnyx-edge logs staymate-cc-api --tail --json` open.

[check]
- Exactly **one** opening, the `welcome` speak node with the AI disclosure, not interrupted. If a second,
  model-generated greeting appears, set `greeting` explicitly in `assistant_config.py` and re-apply.
- Log line `dv_request` with `outcome: ok`, `phase: done` and `latency_ms` under the 3500 ms deadline; record
  `reads_ms`/`writes_ms`. `outcome: deadline` means KV used the budget (`phase` says which step); booking stays
  off for that call. `dv_rejected` with `bad_signature` means the header names or public key differ: set
  `STAYMATE_CC_DV_SIGNATURE_MODE=off` only temporarily (deploy needs `--allow-unsigned-dv`), capture the
  headers, fix, re-enable.
- Speech recognition of Indian names, dates and spelled references; voice clarity and pace. If poor, try
  `STAYMATE_CC_STT_MODEL=deepgram/nova-3` or a different voice and re-apply.

## 16. Functional call tests — **LIVE, billable** [manual]
| # | Say | Expected |
|---|---|---|
| a | "A deluxe room for two from <date> to <date+2>" | availability with weekday dates and a rupee total; one question at a time |
| b | Pick it, give a name, say yes | the read-back in the collecting step, then after a clear yes: `booking_confirmed` speaks the reference and code **once** (the expression edge fired) |
| c | Call again, "I want to check my booking" | returning greeting (generic), lookup with reference + code, details read |
| d | "Cancel it", yes | policy speak node → `cancel_prepare` announces the read-back → clear yes → the confirm step announces the cancelled result in place → `(expression)` → `anything_else` (`cancel_done` speaks only for a booking already cancelled) |
| e | "What time is check-in?" / "Is there parking?" | short FAQ answers |
| f | Wrong code 5 times | `locked` → transfer to the front desk (or the spoken number without a transfer tool) |
| g | "Can I speak to a person?" | transfer; if it fails, the front-desk number is spoken (no transfer tool: the number is spoken, then "anything else?") |
| h | Flag off: `seed_kv.py --only config/flags --booking off --version 3 --live`, then try to book | "can't take new bookings by phone"; turn back on afterwards |
| i | "Thanks, bye" | goodbye → hangup |

Routing and conversation quality checks while calling (watch the Portal conversation view and the logs):
- **Routing only from intent:** a hotel question, a booking and a lookup each leave `Identify Intent` for their
  step before any answer; the `tool_call` is logged from that step, not from intent.
- **Call ending:** "bye" in each step → `Goodbye` → `End Call`. In "anything else?" a plain "no, thank you"
  ends the call. At "Shall I confirm this booking?" a "no" continues the call (back to "anything else?"), same
  for the cancellation question.
- **No stale announcements:** after a booking, in the same call, a new booking re-checks availability and does
  not repeat the old confirmation. A malformed reference gives "didn't catch it correctly" (never "not
  found").
- **Two-phase behaviour:** a "yes" to a name spelling books nothing (no write in the ledger log); the read-back
  and confirmation question come from the server's tool result; a "no" at the question revokes the token (the
  ledger log shows the decline); a later replay of that token is refused.
Record pass/fail per row with the `trace_id` from the logs (conversation ids carry caller speech — keep them
in `.deploy/logs/`, which is git-ignored, and delete them after review).

## 17. Live concurrency and persistence — **LIVE** [auto + manual]
```bash
.venv/bin/python scripts/race.py --api-url $API --days-ahead 60          # expect: 1 confirmed, 9 sold_out, exit 0 (two-phase; ~20 s)
telnyx-edge actors instances HotelLedger                                   # one instance (staymate-grand)
```
Persistence: look up the race booking now, again after ≥ 30 min idle, and again after
`scripts/deploy.py --live --from-step ledger` (redeploy). The booking and inventory must be unchanged. That
command ends with `seed`, which turns booking off: re-enable it afterwards (step 10).

## 18. Observability and failure detection — **LIVE** [auto]
```bash
.venv/bin/python scripts/monitor.py --api-url $API          # one JSON line every 20 s; ALERT after 2 failures
```
Failure drill (owner approved, off-hours). Make the API's ledger URL wrong, then restore it:
```bash
telnyx-edge secrets add STAYMATE_CC_LEDGER_URL https://invalid.invalid && telnyx-edge ship --from-dir functions/api --yes
# expect within ~56 s: ALERT {"failing": ["ledger"], ...}; /ready → ledger timeout/transport error
# Restore by hand. deploy.py --from-step api_secrets would NOT: the .env/state value is unchanged, so it is skipped.
LEDGER=$(python3 -c "import json;print(json.load(open('.deploy/state.json'))['ledger_url'])")
telnyx-edge secrets add STAYMATE_CC_LEDGER_URL "$LEDGER" && telnyx-edge ship --from-dir functions/api --yes
curl -s $API/ready                                                           # ledger ok again; booking flag untouched
```
Detection runbook: README "Detecting a failure within one minute". In static mode logs give request-level
correlation only. Join tool calls to a call using the Telnyx conversation record and timestamps.

---

## Re-running after a change
A **normal re-run** (`deploy.py --live` with no flag) skips every step listed as done in `.deploy/state.json`.
Only `preflight` runs again. It is for resuming after a failure. **It does not apply changed source code,
`.env` values or secrets to a deployment that already finished.** The output shows
`== <step>: already done, skipped`.

`--from-step <name>` runs that step **and every later step, to the end**, even if they are done:

| What changed since the last deployment | Command | Re-runs |
|---|---|---|
| Ledger code (`functions/ledger/`) | `--from-step ledger` | ledger ship, api_secrets, api ship, seed |
| A ledger secret (`LEDGER_HMAC_KEY`, `LEDGER_ADMIN_KEY`, `VERIFICATION_PEPPER`) | `--from-step ledger_secrets` | everything except kv |
| An API secret or `.env` value (`MCP_STATIC_TOKEN`, `FRONT_DESK_NUMBER`, `DV_DEADLINE_MS`, …) | `--from-step api_secrets` | api_secrets, api ship, seed |
| API code (`functions/api/`) only | `--from-step api` | api ship, seed |

Rules:
- **Secrets need a re-ship.** A function only sees a new secret value after it is shipped again. Each secrets
  step is therefore followed by its ship step. `LEDGER_HMAC_KEY` is used by both functions, so after changing
  it use `--from-step ledger_secrets`.
- **A secrets step uploads only values that changed.** It compares each `.env` value with the fingerprint of
  what `deploy.py` last uploaded (`secret …: unchanged, skipped`). It cannot see a secret changed outside
  `deploy.py` (for example `telnyx-edge secrets add` by hand). If you changed one by hand, restore it the same
  way, by hand, and re-ship (see the failure drill in step 18).
- **`--from-step` always ends with `seed`.** `seed` rewrites `hotel/info` and resets `config/flags` to
  **booking disabled**. Bookings and inventory in the ledger actor are not touched. After `/ready` is green,
  turn booking back on with `seed_kv.py --only config/flags --booking on --version <next> --live` (step 10).
- **`--from-step` skips `preflight`** (CLI authentication and actor-type collision checks). Check
  `telnyx-edge auth status` yourself first. Use `--from-step` only after one complete deployment.
- To see what would run, use the same command without `--live`. A dry run executes nothing.
- MCP registration changes (`store_fields_as_variables`, `allowed_tools`) go through
  `apply_assistant.py --update-mcp --mcp-only` (dry run first). It snapshots the current registration to
  `.deploy/mcp_server.before.<utc>.json`, verifies id/url/api_key_ref are unchanged, then PUTs the full
  object. `--restore-mcp <snapshot>` puts a snapshot back. Assistant updates snapshot to
  `.deploy/assistant.before.<utc>.json` and verify the model and fallback in the response.

## Rollback (generic)
Keep booking off while rolling back; restore the newest change first. The `.deploy/*.before.<utc>.json`
snapshots (git-ignored) hold the pre-change MCP registration and assistant for `--restore-mcp` and manual
restore; `deploy.py` state (`.deploy/state.json`) keeps the resource ids.

1. **Stop the bleeding:** `scripts/seed_kv.py --only config/flags --booking off --version <next> --live`.
   No new bookings are taken; lookups and cancellations keep working.
2. **Assistant/workflow:** re-run `apply_assistant.py --live` from the source you want (dry run first) — it
   updates the existing assistant (keeping its id), or restore the fields you changed from the latest
   `.deploy/assistant.before.<utc>.json` snapshot in the Portal.
3. **MCP registration:** `scripts/apply_assistant.py --restore-mcp .deploy/mcp_server.before.<utc>.json
   --live` (dry run first).
4. **Functions:** `telnyx-edge rollback <function>` (see `telnyx-edge revisions`) or re-run
   `deploy.py --live --from-step <step>` from the source revision you want (it ends with `seed`: booking off).
5. **Mixed versions are safe by design:** an old assistant never books without a phase-one token (it only gets
   the read-back), and the flag check blocks new bookings in every combination — but keep booking off until the
   assistant, MCP registration, API and ledger are all back at the same revision.
6. Verify: `curl -s $API/ready`, `smoke.py --api-url $API` (no `--book`), then re-enable booking (step 10) and
   re-run the demo scenarios.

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
| `/ready` kv false, `checks.kv.reason` `http_401` | KV called without the binding's proxy, or the org binding is invalid | check `checks.telnyx_binding.api_base_url` is true and the `ready_check` log's `kv_base` is the localhost proxy; `telnyx-edge bindings validate <id>` (id from `GET /v2/compute/bindings`) |
| Portal MCP test fails | secret identifier ≠ `api_key_ref`, token mismatch | logs `mcp_rejected error_code=…`; recreate the integration secret |
| Assistant create 4xx | field not accepted | edit assistant_config.py, regenerate (`python scripts/assistant_config.py`), re-apply |
| Caller hears "can't take new bookings" | flag off / KV unreadable / hourly cap reached | `seed_kv.py`; logs `flags_unavailable` / `ledger_rate_limited` |
| "couldn't confirm whether it went through" | ledger slow > budget (`ledger_write_unresolved`) | check ledger latency/metrics; reconcile via `/admin/export` |
| Double greeting | opening duplicated | set `greeting` explicitly in assistant_config.py, re-apply |

## Cleanup (all LIVE)
- Stop bookings immediately: `seed_kv.py --only config/flags --booking off --version N --live`.
- Remove: unassign the number, delete the assistant and any workflow-test assistant (Portal), then the MCP
  server (it cannot be deleted while an assistant version references it), `telnyx-edge delete-func
  staymate-cc-api` / `staymate-cc-ledger`, `telnyx-edge storage kv delete <id>`,
  `telnyx-edge secrets delete STAYMATE_CC_…`. Actor state is lost when its type is deleted. Export first:
  `GET $LEDGER/admin/export` signed with the admin key.
