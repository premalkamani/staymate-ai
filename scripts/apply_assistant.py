"""Register the MCP server and create/update the Telnyx AI Assistant from scripts/assistant_config.py.

DRY RUN by default: renders every payload from the environment, validates it and prints a redacted summary.
`--live` calls the Telnyx REST API (owner approval required, D-009). Endpoints, from the API reference
(docs/VALIDATION.md V11):
  POST /v2/integration_secrets               {identifier, type: "bearer", token}   (--create-secret)
  POST /v2/ai/mcp_servers                    → MCPServer object, id at top level
  GET  /v2/ai/mcp_servers/{id}               MCPServer: id, name, type, url, api_key_ref, allowed_tools,
                                             created_at, store_fields_as_variables (no timeout field documented)
  PUT  /v2/ai/mcp_servers/{id}               update (--update-mcp): name, type, url, api_key_ref, allowed_tools,
                                             store_fields_as_variables. Full vs partial replacement is not
                                             documented, so the full rendered object is always sent
  GET  /v2/ai/assistants/{assistant_id}      snapshot before an assistant update (rollback material)

--update-mcp (live): GET the registration first and refuse if its url or api_key_ref differs from the rendered
one (the update must keep the same server id and authentication); save the GET result to
.deploy/mcp_server.before.<utc>.json; PUT; GET again and report every field that changed. The Portal's MCP "Tool
timeout" is not a documented API field: check it in the Portal after the update. --restore-mcp FILE PUTs the
documented fields of such a snapshot back to its server id (rollback). Assistant updates likewise save
.deploy/assistant.before.<utc>.json and verify the model and fallback model in the response.
  POST /v2/ai/assistants                     create
  POST /v2/ai/assistants/{assistant_id}      update (POST, not PATCH; saves a new version, promoted to main)

Inputs (STAYMATE_CC_ prefix; .env.example):
  API_URL            public URL of staymate-cc-api (from scripts/deploy.py; read from .deploy/state.json)
  MCP_SECRET_REF     integration-secret identifier holding the static MCP bearer (e.g. staymate_cc_mcp_token)
  MCP_STATIC_TOKEN   only with --create-secret (sent once in the request body, never printed)
  TRANSFER_TOOL_ID   optional shared transfer tool (Portal → AI Tools; no documented create API) → front desk.
                     Unset or empty: the handoff node speaks FRONT_DESK_NUMBER instead (assistant_config
                     _without_transfer; the Portal's transfer tool needs a Telnyx "from" number)
  HANGUP_TOOL_ID     shared hangup tool (Portal → AI Tools)
  FRONT_DESK_NUMBER  spoken fallback number (E.164)
  MCP_SERVER_ID      optional: reuse an existing MCP server instead of creating one; with --update-mcp, the
                     registration to refresh (e.g. after store_fields_as_variables changed, D-026)
  ASSISTANT_ID       optional: update this assistant instead of creating one
  EXPERIMENTAL_NODE_TOOLS  "1": add tools_mode "replace" + empty shared_tool_ids to the routing-only nodes
                     (intent, returning_intent, anything_else). Effect on MCP tools unverified (probe P16); off
                     by default
  profile overrides  ASSISTANT_MODEL, FALLBACK_MODEL, STT_MODEL, STT_LANGUAGE, TTS_VOICE, VOICE_SPEED, …
TELNYX_API_KEY (unprefixed, the operator's key) is needed only with --live.
Created ids are saved to .deploy/state.json so a re-run updates instead of duplicating.

--assistant-only: the standalone "StayMate Receptionist - Workflow Test" assistant (assistant_config.
standalone_assistant): same voice profile, no MCP server, no webhook, no backend. Needs only HANGUP_TOOL_ID and
FRONT_DESK_NUMBER (+ TELNYX_API_KEY with --live). Its id is kept as `test_assistant_id` in .deploy/state.json
(override: STAYMATE_CC_TEST_ASSISTANT_ID), never as the production `assistant_id`, so neither mode can update
the other's assistant.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))
from assistant_config import (  # noqa: E402
    ENV_PREFIX, assistant, export_portal_view, mcp_server, profile, standalone_assistant)

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = ROOT / ".deploy" / "state.json"
PLACEHOLDER = re.compile(r"\$\{([A-Z_]+)\}")
API = "https://api.telnyx.com/v2"
REQUIRED = ["API_URL", "MCP_SECRET_REF", "HANGUP_TOOL_ID", "FRONT_DESK_NUMBER"]
BAD_VALUE = re.compile(r"^$|^<.*>$|x{4,}|example|changeme|placeholder", re.I)
TEST_REQUIRED = ["HANGUP_TOOL_ID", "FRONT_DESK_NUMBER"]
E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def render(obj: Any, values: Mapping[str, str], missing: set[str]) -> Any:
    if isinstance(obj, str):
        def sub(m: re.Match) -> str:
            if m.group(1) not in values:
                missing.add(m.group(1))
                return m.group(0)
            return values[m.group(1)]
        return PLACEHOLDER.sub(sub, obj)
    if isinstance(obj, list):
        return [render(x, values, missing) for x in obj]
    if isinstance(obj, dict):
        return {k: render(v, values, missing) for k, v in obj.items()}
    return obj


def inputs(env: Mapping[str, str], state: Mapping[str, Any]) -> tuple[dict[str, str], list[str]]:
    values = {k[len(ENV_PREFIX):]: v for k, v in env.items() if k.startswith(ENV_PREFIX)}
    if "API_URL" not in values and state.get("api_url"):
        values["API_URL"] = state["api_url"]
    for key, skey in (("MCP_SERVER_ID", "mcp_server_id"), ("ASSISTANT_ID", "assistant_id")):
        if key not in values and state.get(skey):
            values[key] = state[skey]
    problems = [f"{ENV_PREFIX}{k}: unset or placeholder" for k in REQUIRED if BAD_VALUE.search(values.get(k, ""))]
    transfer = values.get("TRANSFER_TOOL_ID", "").strip()
    if not transfer:
        values.pop("TRANSFER_TOOL_ID", None)                  # optional: no transfer tool (front desk number spoken)
    elif BAD_VALUE.search(transfer):
        problems.append(f"{ENV_PREFIX}TRANSFER_TOOL_ID: placeholder (leave it empty to deploy without a transfer tool)")
    if values.get("API_URL") and not values["API_URL"].startswith("https://"):
        problems.append(f"{ENV_PREFIX}API_URL: must be https (Telnyx calls it from the internet)")
    values["API_URL"] = values.get("API_URL", "").rstrip("/")
    if values.get("ASSISTANT_ID") and values["ASSISTANT_ID"] == state.get("test_assistant_id"):
        problems.append(f"{ENV_PREFIX}ASSISTANT_ID is the workflow-test assistant; use a separate production assistant")
    ref = values.get("MCP_SECRET_REF", "")
    if ref and values.get("MCP_STATIC_TOKEN") and ref == values["MCP_STATIC_TOKEN"]:
        problems.append(f"{ENV_PREFIX}MCP_SECRET_REF must be the secret's identifier, not the token itself")
    return values, problems


def node_tools(env: Mapping[str, str]) -> bool:
    return env.get(ENV_PREFIX + "EXPERIMENTAL_NODE_TOOLS", "").strip().lower() in ("1", "true", "on", "yes")


def has_transfer(values: Mapping[str, str]) -> bool:
    return bool(values.get("TRANSFER_TOOL_ID"))


def build(env: Mapping[str, str], state: Mapping[str, Any]) -> tuple[dict, dict, set[str], list[str]]:
    values, problems = inputs(env, state)
    values.pop("MCP_STATIC_TOKEN", None)          # never rendered into any payload
    missing: set[str] = set()
    mcp = render(mcp_server(), values, missing)
    asst = assistant(profile(env), transfer=has_transfer(values), node_tools=node_tools(env))
    asst["conversation_flow"] = export_portal_view(asst["conversation_flow"])
    asst = render(asst, values, missing)
    return mcp, asst, missing, problems


def build_test(env: Mapping[str, str], state: Mapping[str, Any]) -> tuple[dict, dict[str, str], list[str]]:
    """Standalone workflow-test assistant: reads only its own inputs, never API_URL/MCP_*/ASSISTANT_ID."""
    values = {k[len(ENV_PREFIX):]: v for k, v in env.items() if k.startswith(ENV_PREFIX)}
    values = {k: values[k] for k in (*TEST_REQUIRED, "TEST_ASSISTANT_ID") if k in values}
    if "TEST_ASSISTANT_ID" not in values and state.get("test_assistant_id"):
        values["TEST_ASSISTANT_ID"] = state["test_assistant_id"]
    problems = [f"{ENV_PREFIX}{k}: unset or placeholder" for k in TEST_REQUIRED if BAD_VALUE.search(values.get(k, ""))]
    if values.get("FRONT_DESK_NUMBER") and not E164.match(values["FRONT_DESK_NUMBER"]):
        problems.append(f"{ENV_PREFIX}FRONT_DESK_NUMBER: must be E.164, e.g. +918012345678")
    prod_ids = {env.get(ENV_PREFIX + "ASSISTANT_ID"), state.get("assistant_id")} - {None, ""}
    if values.get("TEST_ASSISTANT_ID") in prod_ids:
        problems.append(f"{ENV_PREFIX}TEST_ASSISTANT_ID is the production assistant id; refusing to overwrite it")
    missing: set[str] = set()
    asst = standalone_assistant(profile(env), node_tools=node_tools(env))
    asst["conversation_flow"] = export_portal_view(asst["conversation_flow"])
    asst = render(asst, values, missing)
    if missing:
        problems.append(f"unresolved placeholders: {sorted(missing)}")
    return asst, values, problems


def summary_test(asst: dict) -> str:
    flow = asst["conversation_flow"]
    return "\n".join([
        f"Test assistant: {asst['name']} model={asst['model']} (fallback {asst['fallback_config']['model']})",
        f"  STT {asst['transcription']['model']}/{asst['transcription']['language']}  "
        f"TTS {asst['voice_settings']['voice']} x{asst['voice_settings']['voice_speed']}  "
        f"noise={asst['telephony_settings']['noise_suppression']}",
        "  no MCP server, no dynamic-variables webhook (backend not needed)",
        f"  workflow: {len(flow['nodes'])} nodes, {len(flow['edges'])} edges; tool_ids={asst['tool_ids']}",
    ])


def main_test(a: argparse.Namespace, env: Mapping[str, str], state: dict, out: Callable[[str], None],
              state_file: Path) -> int:
    if a.mcp_only or a.create_secret:
        out("--assistant-only cannot be combined with --mcp-only or --create-secret (it uses no MCP server)")
        return 2
    asst, values, problems = build_test(env, state)
    out(summary_test(asst))
    if a.write and not problems:
        a.write.mkdir(parents=True, exist_ok=True)
        (a.write / "assistant_workflow_test.rendered.json").write_text(
            json.dumps(asst, indent=2, ensure_ascii=False) + "\n")
        out(f"rendered payload written to {a.write}")
    if problems:
        out("configuration problems:")
        for p in problems:
            out(f"  - {p}")
        return 2
    tid = values.get("TEST_ASSISTANT_ID")
    step = f"POST /ai/assistants/{tid} (update test assistant)" if tid else "POST /ai/assistants (create test assistant)"
    out(("[dry-run] " if not a.live else "+ ") + step)
    if not a.live:
        out("dry run: nothing sent (use --live after owner approval)")
        return 0
    if not env.get("TELNYX_API_KEY"):
        out("TELNYX_API_KEY is required for --live")
        return 2
    import httpx

    headers = {"Authorization": f"Bearer {env['TELNYX_API_KEY']}", "Content-Type": "application/json"}
    with httpx.Client(timeout=30) as c:
        r = c.post(f"{API}/ai/assistants/{tid}" if tid else f"{API}/ai/assistants", headers=headers, json=asst)
    out(f"test assistant: HTTP {r.status_code} {r.text[:500] if not r.is_success else ''}")
    if not r.is_success:
        return 1
    body = r.json()
    state["test_assistant_id"] = (body.get("data") or body).get("id", tid)
    state_file.parent.mkdir(exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2) + "\n")
    out(f"test assistant id: {state['test_assistant_id']} (saved as test_assistant_id) — inspect it in "
        "Mission Control → AI Assistants (docs/DEPLOYMENT.md, workflow test)")
    return 0


def summary(mcp: dict, asst: dict) -> str:
    flow = asst["conversation_flow"]
    return "\n".join([
        f"MCP server: name={mcp['name']} type={mcp['type']} url={mcp['url']} api_key_ref={mcp['api_key_ref']}",
        f"  tools={mcp['allowed_tools']} store_fields={len(mcp['store_fields_as_variables'])}",
        f"Assistant: {asst['name']} model={asst['model']} (fallback {asst['fallback_config']['model']})",
        f"  STT {asst['transcription']['model']}/{asst['transcription']['language']}  "
        f"TTS {asst['voice_settings']['voice']} x{asst['voice_settings']['voice_speed']}  "
        f"noise={asst['telephony_settings']['noise_suppression']}",
        f"  webhook={asst['dynamic_variables_webhook_url']} ({asst['dynamic_variables_webhook_timeout_ms']} ms)",
        f"  workflow: {len(flow['nodes'])} nodes, {len(flow['edges'])} edges; tool_ids={asst['tool_ids']}",
        "  transfer: " + ("shared transfer tool" if len(asst["tool_ids"]) > 1
                          else "none, the handoff node speaks the front desk number"),
        "  routing-node tools_mode: " + ("replace + empty shared_tool_ids (EXPERIMENTAL, probe P16)"
                                          if any("tools_mode" in n for n in flow["nodes"]) else "not set (default)"),
    ])


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None,
         out: Callable[[str], None] = print, state_file: Path = STATE_FILE) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="perform real API calls (owner approval required)")
    ap.add_argument("--create-secret", action="store_true",
                    help="also create the integration secret MCP_SECRET_REF from MCP_STATIC_TOKEN")
    ap.add_argument("--mcp-only", action="store_true",
                    help="stop after the MCP server (test it in the Portal before creating the assistant)")
    ap.add_argument("--assistant-only", action="store_true",
                    help="standalone workflow-test assistant: no MCP server, webhook or backend")
    ap.add_argument("--update-mcp", action="store_true",
                    help="PUT the full rendered MCP server object to the existing MCP_SERVER_ID (refresh its "
                         "url, tools and store_fields_as_variables)")
    ap.add_argument("--restore-mcp", type=Path, metavar="SNAPSHOT",
                    help="rollback: PUT the documented fields of a .deploy/mcp_server.before.*.json snapshot back")
    ap.add_argument("--write", type=Path, help="write the rendered payloads (no secrets) to this directory")
    a = ap.parse_args(argv)
    env = dict(os.environ if env is None else env)
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if a.restore_mcp:
        return restore_mcp(a.restore_mcp, a.live, env, out)
    if a.assistant_only:
        return main_test(a, env, state, out, state_file)

    mcp, asst, missing, problems = build(env, state)
    token = env.get(ENV_PREFIX + "MCP_STATIC_TOKEN")
    shown = {**mcp, "api_key_ref": "****"} if token and mcp["api_key_ref"] == token else mcp
    out(summary(shown, asst))
    if a.mcp_only:                                 # assistant-only inputs are not needed yet
        problems = [p for p in problems if not any(k in p for k in ("TRANSFER_TOOL_ID", "HANGUP_TOOL_ID", "FRONT_DESK"))]
        missing = {m for m in missing if m not in ("TRANSFER_TOOL_ID", "HANGUP_TOOL_ID", "FRONT_DESK_NUMBER")}
    unresolved = missing - {"MCP_SERVER_ID"}
    if unresolved:
        problems.append(f"unresolved placeholders: {sorted(unresolved)}")
    if a.create_secret and len(env.get(ENV_PREFIX + "MCP_STATIC_TOKEN", "")) < 32:
        problems.append(f"{ENV_PREFIX}MCP_STATIC_TOKEN: needed (>= 32 chars) for --create-secret")
    if a.write and not problems:
        a.write.mkdir(parents=True, exist_ok=True)
        (a.write / "mcp_server.rendered.json").write_text(json.dumps(mcp, indent=2) + "\n")
        (a.write / "assistant.rendered.json").write_text(json.dumps(asst, indent=2, ensure_ascii=False) + "\n")
        out(f"rendered payloads written to {a.write}")
    if problems:
        out("configuration problems:")
        for p in problems:
            out(f"  - {p}")
        return 2
    values, _ = inputs(env, state)
    if a.update_mcp and not values.get("MCP_SERVER_ID"):
        out(f"--update-mcp needs {ENV_PREFIX}MCP_SERVER_ID (or mcp_server_id in .deploy/state.json)")
        return 2
    plan = []
    if a.create_secret:
        plan.append(f"POST /integration_secrets identifier={values['MCP_SECRET_REF']} type=bearer token=****")
    if a.update_mcp:
        plan.append(f"PUT /ai/mcp_servers/{values['MCP_SERVER_ID']} (full object: "
                    f"{len(mcp.get('allowed_tools') or [])} tools, "
                    f"{len(mcp.get('store_fields_as_variables') or [])} stored fields)")
    else:
        plan.append("reuse MCP server " + values["MCP_SERVER_ID"] if values.get("MCP_SERVER_ID")
                    else "POST /ai/mcp_servers")
    if not a.mcp_only:
        plan.append(f"POST /ai/assistants/{values['ASSISTANT_ID']} (update)" if values.get("ASSISTANT_ID")
                    else "POST /ai/assistants (create)")
    for step in plan:
        out(("[dry-run] " if not a.live else "+ ") + step)
    if not a.live:
        out("dry run: nothing sent (use --live after owner approval)")
        return 0
    if not env.get("TELNYX_API_KEY"):
        out("TELNYX_API_KEY is required for --live")
        return 2
    return apply_live(env, values, mcp, asst, a.create_secret, state, out, state_file, a.mcp_only, a.update_mcp)


MCP_MUTABLE = ("name", "type", "url", "api_key_ref", "allowed_tools", "store_fields_as_variables")


def _data(r: Any) -> dict:
    body = r.json()
    return body.get("data", body) if isinstance(body, dict) else {}


def _snapshot(state_file: Path, kind: str, obj: dict) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = state_file.parent / f"{kind}.before.{stamp}.json"
    state_file.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    return path


def _changed(before: dict, after: dict) -> list[str]:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def restore_mcp(path: Path, live: bool, env: Mapping[str, str], out: Callable[[str], None]) -> int:
    snap = json.loads(path.read_text())
    sid = snap.get("id")
    if not sid or not snap.get("url"):
        out(f"{path}: not an MCP server snapshot (needs id and url)")
        return 2
    body = {k: snap[k] for k in MCP_MUTABLE if k in snap}
    out(f"{'+' if live else '[dry-run]'} PUT /ai/mcp_servers/{sid} from {path.name}: "
        f"{len(body.get('allowed_tools') or [])} tools, {len(body.get('store_fields_as_variables') or [])} "
        f"stored fields, api_key_ref={body.get('api_key_ref')}")
    if not live:
        out("dry run: nothing sent (use --live after owner approval)")
        return 0
    if not env.get("TELNYX_API_KEY"):
        out("TELNYX_API_KEY is required for --live")
        return 2
    import httpx
    headers = {"Authorization": f"Bearer {env['TELNYX_API_KEY']}", "Content-Type": "application/json"}
    with httpx.Client(timeout=30) as c:
        r = c.put(f"{API}/ai/mcp_servers/{sid}", headers=headers, json=body)
        out(f"mcp_servers restore: HTTP {r.status_code} {r.text[:300] if not r.is_success else ''}")
        return 0 if r.is_success else 1


def apply_live(env: Mapping[str, str], values: dict[str, str], mcp: dict, asst: dict, create_secret: bool,
               state: dict, out: Callable[[str], None], state_file: Path, mcp_only: bool = False,
               update_mcp: bool = False) -> int:
    import httpx

    headers = {"Authorization": f"Bearer {env['TELNYX_API_KEY']}", "Content-Type": "application/json"}

    def save() -> None:
        state_file.parent.mkdir(exist_ok=True)
        state_file.write_text(json.dumps(state, indent=2) + "\n")

    with httpx.Client(timeout=30) as c:
        if create_secret:
            r = c.post(f"{API}/integration_secrets", headers=headers, json={
                "identifier": values["MCP_SECRET_REF"], "type": "bearer",
                "token": env[ENV_PREFIX + "MCP_STATIC_TOKEN"]})
            out(f"integration_secrets: HTTP {r.status_code}")
            if not r.is_success:
                out("  (if the identifier already exists, re-run without --create-secret)")
                return 1
        if update_mcp:
            sid = values["MCP_SERVER_ID"]
            r = c.get(f"{API}/ai/mcp_servers/{sid}", headers=headers)
            out(f"mcp_servers get (before): HTTP {r.status_code}")
            if not r.is_success:
                return 1
            before = _data(r)
            for k in ("url", "api_key_ref"):          # same server, same authentication — or stop
                if before.get(k) != mcp.get(k):
                    out(f"refusing to update: registered {k} differs from the rendered one "
                        f"({before.get(k)!r} vs {mcp.get(k)!r}); nothing sent")
                    return 2
            snap = _snapshot(state_file, "mcp_server", before)
            out(f"snapshot: {snap} (rollback: apply_assistant.py --restore-mcp {snap} --live)")
            r = c.put(f"{API}/ai/mcp_servers/{sid}", headers=headers, json=mcp)
            out(f"mcp_servers update: HTTP {r.status_code} {r.text[:300] if not r.is_success else ''}")
            if not r.is_success:
                return 1
            r = c.get(f"{API}/ai/mcp_servers/{sid}", headers=headers)
            after = _data(r) if r.is_success else {}
            changed = _changed(before, after)
            out(f"mcp_servers get (after): HTTP {r.status_code}; changed fields: {', '.join(changed) or 'none'}")
            problems = [k for k in ("id", "url", "api_key_ref") if after.get(k) != before.get(k)]
            problems += [k for k in ("allowed_tools", "store_fields_as_variables") if after.get(k) != mcp.get(k)]
            unexpected = [k for k in changed if k not in MCP_MUTABLE and k not in ("updated_at",)]
            if problems or unexpected or not r.is_success:
                out(f"CHECK FAILED: {problems + unexpected or ['GET after update failed']} — inspect the Portal; "
                    f"rollback: apply_assistant.py --restore-mcp {snap} --live")
                return 1
            out("verified: same id, url and api_key_ref; tools and stored fields as rendered. Now check the "
                "Portal → MCP Servers → Tool timeout is still 15000 ms (not an API field).")
        elif not values.get("MCP_SERVER_ID"):
            r = c.post(f"{API}/ai/mcp_servers", headers=headers, json=mcp)
            out(f"mcp_servers: HTTP {r.status_code} {r.text[:300] if not r.is_success else ''}")
            if not r.is_success:
                return 1
            body = r.json()
            state["mcp_server_id"] = (body.get("data") or body)["id"]
            save()
            asst = render(asst, {"MCP_SERVER_ID": state["mcp_server_id"]}, set())
        if mcp_only:
            out(f"MCP server id: {state.get('mcp_server_id', values.get('MCP_SERVER_ID'))} — test it in Portal → "
                "Integrations → MCP Servers (docs/DEPLOYMENT.md step 11)")
            return 0
        aid = values.get("ASSISTANT_ID")
        url = f"{API}/ai/assistants/{aid}" if aid else f"{API}/ai/assistants"
        if aid:
            g = c.get(url, headers=headers)
            out(f"assistant get (before): HTTP {g.status_code}")
            if not g.is_success:
                return 1
            snap = _snapshot(state_file, "assistant", _data(g))
            out(f"snapshot: {snap} (previous model {_data(g).get('model')})")
        r = c.post(url, headers=headers, json=asst)
        out(f"assistant: HTTP {r.status_code} {r.text[:500] if not r.is_success else ''}")
        if not r.is_success:
            return 1
        got = _data(r)
        fallback = (got.get("fallback_config") or {}).get("model")
        if got.get("model") != asst.get("model") or fallback != (asst.get("fallback_config") or {}).get("model"):
            out(f"CHECK FAILED: model {got.get('model')} / fallback {fallback} differ from the rendered "
                f"{asst.get('model')} / {(asst.get('fallback_config') or {}).get('model')}")
            return 1
        out(f"verified: model {got.get('model')}, fallback {fallback}")
        body = r.json()
        state["assistant_id"] = (body.get("data") or body).get("id", aid)
        save()
        out(f"assistant id: {state['assistant_id']} — inspect it in Mission Control → AI Assistants "
            "(docs/DEPLOYMENT.md step 13)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
