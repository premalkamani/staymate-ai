"""Deployment and assistant-setup scripts: dry-run safety, input validation, generated configuration."""

from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import apply_assistant  # noqa: E402
import assistant_config as ac  # noqa: E402
import deploy  # noqa: E402

P = "STAYMATE_CC_"
SECRETS = {
    "LEDGER_HMAC_KEY": "h" * 40, "LEDGER_ADMIN_KEY": "a" * 40, "VERIFICATION_PEPPER": "p" * 40,
    "CODE_DERIVATION_KEY": "c" * 40, "CALLER_HASH_KEY": "k" * 40, "MCP_STATIC_TOKEN": "t" * 40,
}


def good_env() -> dict[str, str]:
    env = {P + k: v for k, v in SECRETS.items()}
    env.update({P + "MCP_AUTH_MODE": "static", P + "DV_SIGNATURE_MODE": "enforce",
                P + "TELNYX_PUBLIC_KEY": base64.b64encode(b"\x01" * 32).decode(),
                P + "FRONT_DESK_NUMBER": "+918012345678",
                P + "DV_DEADLINE_MS": "3500"})
    return env


class NoRunner:
    def __call__(self, args):
        raise AssertionError(f"dry run must not execute anything: {args}")


def run_deploy(argv, env):
    lines: list[str] = []
    code = deploy.main(argv, env=env, runner=NoRunner(), out=lines.append)
    return code, "\n".join(lines)


# ---------------------------------------------------------------- deploy.py

def test_dry_run_is_default_and_executes_nothing():
    code, text = run_deploy([], good_env())
    assert code == 0 and "dry run" in text
    assert "telnyx-edge ship --from-dir" in text and "storage kv create --name staymate-cc-kv" in text


def test_dry_run_never_prints_secret_values():
    env = good_env()
    _, text = run_deploy([], env)
    for v in SECRETS.values():
        assert v not in text
    assert f"secrets add {P}LEDGER_HMAC_KEY ****" in text


def test_order_resolves_kv_and_ledger_before_api_secrets():
    _, text = run_deploy([], good_env())
    order = [text.index(s) for s in ("== kv", "== ledger_secrets", "== ledger\n", "== api_secrets", "== api\n", "== seed")]
    assert order == sorted(order)
    api_part = text[text.index("== api_secrets"):text.index("== api\n")]
    assert f"{P}LEDGER_URL" in api_part and f"{P}KV_NAMESPACE_ID" in api_part


@pytest.mark.parametrize(("change", "expected"), [
    ({P + "MCP_STATIC_TOKEN": ""}, "MCP_STATIC_TOKEN: unset or placeholder"),
    ({P + "LEDGER_HMAC_KEY": "<unset>"}, "LEDGER_HMAC_KEY: unset or placeholder"),
    ({P + "CALLER_HASH_KEY": "changeme-changeme-changeme-changeme"}, "CALLER_HASH_KEY: unset or placeholder"),
    ({P + "CODE_DERIVATION_KEY": "short"}, "CODE_DERIVATION_KEY: shorter than 32"),
    ({P + "LEDGER_ADMIN_KEY": "h" * 40}, "must all be different"),
    ({P + "FRONT_DESK_NUMBER": "080 1234"}, "FRONT_DESK_NUMBER: must be E.164"),
    ({P + "TELNYX_PUBLIC_KEY": "bm90LWEta2V5"}, "TELNYX_PUBLIC_KEY: must be the base64 Ed25519"),
    ({P + "MCP_AUTH_MODE": "none"}, "MCP_AUTH_MODE"),
    ({P + "DV_SIGNATURE_MODE": "off"}, "DV_SIGNATURE_MODE=off"),
    ({P + "LEDGER_URL": "https://staymate-cc-ledger-xxxx.telnyxcompute.com"}, "LEDGER_URL: placeholder"),
    ({P + "DV_DEADLINE_MS": ""}, "DV_DEADLINE_MS: unset or placeholder"),
    ({P + "DV_DEADLINE_MS": "2.5s"}, "DV_DEADLINE_MS: must be an integer from 500 to 3700"),
    ({P + "DV_DEADLINE_MS": "4000"}, "DV_DEADLINE_MS: must be an integer from 500 to 3700"),   # no network margin
    ({P + "DV_DEADLINE_MS": "100"}, "DV_DEADLINE_MS: must be an integer from 500 to 3700"),
])
def test_invalid_configuration_stops_before_any_action(change, expected):
    env = {**good_env(), **change}
    code, text = run_deploy(["--live"], env)          # even --live: validation runs first, runner never called
    assert code == 2 and expected in text
    assert "== preflight" not in text


def test_api_secrets_step_uploads_the_webhook_deadline():
    """Option A (DEBUGLOG #24): the deadline is a per-deployment setting the API reads as STAYMATE_CC_DV_DEADLINE_MS."""
    _, text = run_deploy([], good_env())
    api_part = text[text.index("== api_secrets"):text.index("== api\n")]
    assert f"secrets add {P}DV_DEADLINE_MS" in api_part
    assert "DV_DEADLINE_MS" in deploy.API_SECRETS                                 # required, not optional


def test_webhook_deadline_fits_inside_the_assistant_timeout():
    asst = ac.assistant()
    assert asst["dynamic_variables_webhook_timeout_ms"] == ac.DV_WEBHOOK_TIMEOUT_MS == deploy.DV_WEBHOOK_TIMEOUT_MS
    example = (ROOT / ".env.example").read_text()
    value = int(re.search(rf"^{P}DV_DEADLINE_MS=(\d+)", example, re.M).group(1))
    assert value == 3500
    assert value <= ac.DV_WEBHOOK_TIMEOUT_MS - deploy.DV_DEADLINE_MARGIN_MS
    assert 1 <= ac.DV_WEBHOOK_TIMEOUT_MS <= 10000                                 # Telnyx-documented range


def test_unprefixed_generic_names_do_not_count():
    env = {k[len(P):]: v for k, v in good_env().items()}     # another project's generic secret names
    code, text = run_deploy([], env)
    assert code == 2 and f"{P}LEDGER_HMAC_KEY: unset" in text


def test_unsigned_dv_needs_explicit_flag():
    env = {**good_env(), P + "DV_SIGNATURE_MODE": "off"}
    assert run_deploy([], env)[0] == 2
    assert run_deploy(["--allow-unsigned-dv"], env)[0] == 0


def test_seed_disables_booking_until_live_checks():
    _, text = run_deploy([], good_env())
    assert "config/flags" in text
    src = (ROOT / "scripts" / "deploy.py").read_text()
    assert '"booking_enabled": False' in src


def test_live_resume_skips_unchanged_secrets(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    class Fake:
        returncode, stderr = 0, ""

        def __init__(self, stdout=""):
            self.stdout = stdout

    def runner(args):
        calls.append(args)
        return Fake()

    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    plan = deploy.Plan(live=True, env=good_env(), runner=runner, out=lambda s: None)
    deploy.upload_secrets(plan, deploy.LEDGER_SECRETS, {}, "ledger_secrets")
    first = len(calls)
    assert first == 3
    deploy.upload_secrets(plan, deploy.LEDGER_SECRETS, {}, "ledger_secrets")
    assert len(calls) == first                                   # nothing re-uploaded
    saved = (tmp_path / "state.json").read_text()
    for v in SECRETS.values():
        assert v not in saved                                    # fingerprints only
    plan.env = {**good_env(), P + "VERIFICATION_PEPPER": "q" * 40}
    deploy.upload_secrets(plan, deploy.LEDGER_SECRETS, {}, "ledger_secrets")
    assert len(calls) == first + 1 and calls[-1][3] == P + "VERIFICATION_PEPPER"


# ---------------------------------------------------------------- resume semantics (docs/DEPLOYMENT.md "Re-running")

def _live_resume(tmp_path, monkeypatch, argv):
    """Run main(--live) over a completed deployment with step functions replaced by recorders."""
    ran: list[str] = []
    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    (tmp_path / "state.json").write_text(json.dumps({"done": deploy.STEPS[1:]}))
    monkeypatch.setattr(deploy, "STEP_FUNCS", {s: (lambda p, s=s: ran.append(s)) for s in deploy.STEPS})
    code = deploy.main(["--live", *argv], env=good_env(), runner=NoRunner(), out=lambda s: None)
    assert code == 0
    return ran


def test_normal_rerun_skips_every_finished_step(tmp_path, monkeypatch):
    # changed source or secrets are NOT applied by a plain re-run
    assert _live_resume(tmp_path, monkeypatch, []) == ["preflight"]


@pytest.mark.parametrize(("step", "expected"), [
    ("ledger_secrets", ["ledger_secrets", "ledger", "api_secrets", "api", "seed"]),
    ("ledger", ["ledger", "api_secrets", "api", "seed"]),
    ("api_secrets", ["api_secrets", "api", "seed"]),
    ("api", ["api", "seed"]),
])
def test_from_step_runs_to_the_end_including_seed_and_skips_preflight(tmp_path, monkeypatch, step, expected):
    assert _live_resume(tmp_path, monkeypatch, ["--from-step", step]) == expected


def test_out_of_band_secret_change_is_not_detected(tmp_path, monkeypatch):
    """Fingerprints describe what deploy.py last uploaded, not the live value: a manual `secrets add`
    (failure drill) is not undone by --from-step api_secrets."""
    calls: list[list[str]] = []

    class Fake:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    plan = deploy.Plan(live=True, env=good_env(), runner=lambda a: calls.append(a) or Fake(), out=lambda s: None,
                       state={"ledger_url": "https://staymate-cc-ledger.telnyx.test", "kv_namespace_id": "3f1c2a9e-0000-4000-8000-000000000001"})
    deploy.step_api_secrets(plan)
    calls.clear()
    deploy.step_api_secrets(plan)                       # live value changed meanwhile; local value did not
    assert not [c for c in calls if c[1:3] == ["secrets", "add"]]


def test_live_refuses_placeholder_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    plan = deploy.Plan(live=True, env={**good_env(), P + "LEDGER_URL": "<ledger-url>"},
                       runner=NoRunner(), out=lambda s: None)
    with pytest.raises(deploy.DeployError):
        deploy.upload_secrets(plan, ["LEDGER_URL"], {}, "x")


def test_live_api_secrets_need_resolved_values(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    plan = deploy.Plan(live=True, env=good_env(), runner=NoRunner(), out=lambda s: None)
    with pytest.raises(deploy.DeployError, match="not resolved"):
        deploy.step_api_secrets(plan)


def test_preflight_stops_on_foreign_actor_type(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/local/bin/telnyx-edge")

    class R:
        returncode, stderr = 0, ""

        def __init__(self, out):
            self.stdout = out

    def runner(args):
        return R({"auth": "OAuth valid", "actors": "TYPE\nHotelLedger  1 instance", "list": ""}[args[1]])

    plan = deploy.Plan(live=True, env=good_env(), runner=runner, out=lambda s: None)
    with pytest.raises(deploy.DeployError, match="account-scoped"):
        deploy.step_preflight(plan)


def test_function_names_are_project_specific():
    assert 'func_name = "staymate-cc-api"' in (ROOT / "functions/api/func.toml").read_text()
    assert 'name = "staymate-cc-ledger"' in (ROOT / "functions/ledger/telnyx.toml").read_text()
    assert not (ROOT / "scripts" / "deploy.sh").exists()


# ---------------------------------------------------------------- assistant configuration

def test_assistant_has_complete_voice_configuration():
    a = ac.assistant()
    assert a["name"] == "StayMate Receptionist"
    assert a["model"] == "zai-org/GLM-5.3-Flash" and a["fallback_config"] == {"model": "zai-org/GLM-5.2"}
    assert a["voice_settings"] == {"voice": "Telnyx.Ultra.7ea5e9c2-b719-4dc3-b870-5ba5f14d31d8", "voice_speed": 1.0}
    t = a["transcription"]
    assert (t["model"], t["language"]) == ("deepgram/flux", "en")
    assert 0.5 <= t["settings"]["eot_threshold"] <= 0.9 and 500 <= t["settings"]["eot_timeout_ms"] <= 10000
    assert len(t["settings"]["keyterm"]) <= 1000
    assert a["telephony_settings"]["noise_suppression"] in ("aicoustics", "krisp", "deepfilternet", "disabled")
    assert 30 <= a["telephony_settings"]["time_limit_secs"] <= 14400
    assert a["interruption_settings"]["enable"] is True
    assert "start_speaking_plan" not in a["interruption_settings"]      # Flux does its own turn detection
    assert "greeting" not in a                                          # start speak node greets (P12)
    assert a["dynamic_variables_webhook_timeout_ms"] == 4000                # live /dv ~2.3 s (D-028)
    assert a["tool_ids"] == ["${TRANSFER_TOOL_ID}", "${HANGUP_TOOL_ID}"]
    assert "Asia/Kolkata" in a["instructions"] and "rupees" in a["instructions"]


DOCUMENTED_TOP_LEVEL = {"name", "description", "model", "fallback_config", "instructions", "voice_settings",
                        "transcription", "telephony_settings", "interruption_settings", "enabled_features",
                        "dynamic_variables_webhook_url", "dynamic_variables_webhook_timeout_ms",
                        "dynamic_variables", "mcp_servers", "tool_ids", "conversation_flow"}


def test_only_documented_top_level_fields():
    assert set(ac.assistant()) <= DOCUMENTED_TOP_LEVEL
    assert set(ac.mcp_server()) == {"name", "type", "url", "api_key_ref", "allowed_tools", "store_fields_as_variables"}
    for f in ac.STORE_FIELDS:
        assert set(f) == {"tool_name", "name", "value_path"} and re.fullmatch(r"(?!telnyx_)[a-zA-Z0-9._-]+", f["name"])


def test_profile_overrides_from_env():
    prof = ac.profile({P + "ASSISTANT_MODEL": "zai-org/GLM-5.2", P + "VOICE_SPEED": "1.1",
                       P + "CALL_TIME_LIMIT_SECS": "600", "ASSISTANT_MODEL": "ignored-without-prefix"})
    a = ac.assistant(prof)
    assert a["model"] == "zai-org/GLM-5.2" and a["voice_settings"]["voice_speed"] == 1.1
    assert a["telephony_settings"]["time_limit_secs"] == 600


def test_prompts_keep_internals_private_and_require_consent():
    text = ac.GLOBAL_INSTRUCTIONS.lower()
    for phrase in ("one question at a time", "never guess", "clear yes", "quote ids", "front desk", "spell"):
        assert phrase in text, phrase
    for node in ac.workflow()["nodes"]:
        body = (node.get("instructions") or node.get("message") or "").lower()
        for word in ("mcp", "actor", " kv", "database", "quote_id", "ledger"):
            assert word not in body, (node["id"], word)


def test_exports_contain_no_secret_values():
    for name in ("assistant.json", "mcp_server.json"):
        text = (ROOT / "assistant" / name).read_text()
        assert "Bearer" not in text and not re.search(r"[A-Za-z0-9_-]{40,}", text.replace("store_fields_as_variables", ""))


# ---------------------------------------------------------------- apply_assistant.py

def apply_env() -> dict[str, str]:
    return {P + "API_URL": "https://staymate-cc-api-abc123.telnyxcompute.com", P + "MCP_SECRET_REF": "staymate_cc_mcp_token",
            P + "TRANSFER_TOOL_ID": "4f1c2b9e-1111-4222-8333-944455556666", P + "HANGUP_TOOL_ID": "5a2d3c8f-1111-4222-8333-944455556666",
            P + "FRONT_DESK_NUMBER": "+918012345678", P + "MCP_STATIC_TOKEN": "t" * 40}


def run_apply(argv, env, tmp_path):
    lines: list[str] = []
    code = apply_assistant.main(argv, env=env, out=lines.append, state_file=tmp_path / "state.json")
    return code, "\n".join(lines)


def test_apply_dry_run_renders_everything_and_sends_nothing(tmp_path, monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network in dry run")))
    code, text = run_apply(["--write", str(tmp_path / "out")], apply_env(), tmp_path)
    assert code == 0 and "dry run: nothing sent" in text and "POST /ai/assistants (create)" in text
    asst = json.loads((tmp_path / "out" / "assistant.rendered.json").read_text())
    mcp = json.loads((tmp_path / "out" / "mcp_server.rendered.json").read_text())
    rendered = json.dumps(asst) + json.dumps(mcp)
    assert "${" in json.dumps(asst["mcp_servers"])          # filled only after the MCP server exists
    assert "${" not in rendered.replace("${MCP_SERVER_ID}", "")
    assert "t" * 40 not in rendered and "t" * 40 not in text  # the static token never enters a payload
    assert mcp["api_key_ref"] == "staymate_cc_mcp_token" and mcp["url"].endswith("/mcp")
    assert asst["dynamic_variables_webhook_url"].endswith("/dv")
    assert all("allowed_mcp_tools" not in n for n in asst["conversation_flow"]["nodes"])
    assert asst["dynamic_variables"]["front_desk_number"] == "+918012345678"


def test_apply_update_uses_post_with_assistant_id(tmp_path):
    code, text = run_apply([], {**apply_env(), P + "ASSISTANT_ID": "assistant-123", P + "MCP_SERVER_ID": "mcp-1"}, tmp_path)
    assert code == 0 and "POST /ai/assistants/assistant-123 (update)" in text and "reuse MCP server mcp-1" in text


@pytest.mark.parametrize("drop", ["API_URL", "MCP_SECRET_REF", "HANGUP_TOOL_ID", "FRONT_DESK_NUMBER"])
def test_apply_requires_inputs(tmp_path, drop):
    env = apply_env()
    env.pop(P + drop)
    code, text = run_apply(["--live"], env, tmp_path)
    assert code == 2 and drop in text


@pytest.mark.parametrize("transfer", [None, "", "  "], ids=["unset", "empty", "blank"])
def test_apply_without_transfer_tool_deploys_the_front_desk_fallback(tmp_path, transfer):
    env = apply_env()
    env.pop(P + "TRANSFER_TOOL_ID")
    if transfer is not None:
        env[P + "TRANSFER_TOOL_ID"] = transfer
    code, text = run_apply(["--write", str(tmp_path / "out")], env, tmp_path)
    assert code == 0 and "POST /ai/assistants (create)" in text
    assert "transfer: none, the handoff node speaks the front desk number" in text
    asst = json.loads((tmp_path / "out" / "assistant.rendered.json").read_text())
    assert asst["tool_ids"] == ["5a2d3c8f-1111-4222-8333-944455556666"]
    assert "TRANSFER_TOOL_ID" not in json.dumps(asst) and "${" not in json.dumps(asst).replace("${MCP_SERVER_ID}", "")
    nodes = {n["id"]: n for n in asst["conversation_flow"]["nodes"]}
    assert nodes["handoff"]["type"] == "speak" and "handoff_failed" not in nodes
    assert asst["mcp_servers"][0]["allowed_tools"] == ac.TOOLS
    assert asst["dynamic_variables_webhook_url"].endswith("/dv")
    assert nodes["end_call"]["shared_tool_id"] == "5a2d3c8f-1111-4222-8333-944455556666"


def test_apply_with_transfer_tool_keeps_the_transfer(tmp_path):
    code, text = run_apply(["--write", str(tmp_path / "out")], apply_env(), tmp_path)
    assert code == 0 and "transfer: shared transfer tool" in text
    asst = json.loads((tmp_path / "out" / "assistant.rendered.json").read_text())
    nodes = {n["id"]: n for n in asst["conversation_flow"]["nodes"]}
    assert asst["tool_ids"] == ["4f1c2b9e-1111-4222-8333-944455556666", "5a2d3c8f-1111-4222-8333-944455556666"]
    assert nodes["handoff"] == {**nodes["handoff"], "type": "tool", "shared_tool_id": "4f1c2b9e-1111-4222-8333-944455556666"}
    assert "handoff_failed" in nodes and len(nodes) == 25


def test_apply_rejects_placeholder_transfer_tool_id(tmp_path):
    code, text = run_apply([], {**apply_env(), P + "TRANSFER_TOOL_ID": "<transfer-tool-id>"}, tmp_path)
    assert code == 2 and "TRANSFER_TOOL_ID: placeholder (leave it empty" in text


def test_apply_rejects_http_and_token_as_ref(tmp_path):
    env = {**apply_env(), P + "API_URL": "http://insecure.test"}
    assert run_apply([], env, tmp_path)[0] == 2
    env = {**apply_env(), P + "MCP_SECRET_REF": "t" * 40}
    code, text = run_apply([], env, tmp_path)
    assert code == 2 and "identifier, not the token" in text and "t" * 40 not in text


def test_apply_live_needs_operator_key(tmp_path):
    code, text = run_apply(["--live"], apply_env(), tmp_path)
    assert code == 2 and "TELNYX_API_KEY" in text


def test_apply_mcp_only_needs_no_assistant_inputs(tmp_path):
    env = {k: v for k, v in apply_env().items() if not k.endswith(("TOOL_ID", "FRONT_DESK_NUMBER"))}
    code, text = run_apply(["--mcp-only", "--create-secret"], env, tmp_path)
    assert code == 0 and "POST /ai/mcp_servers" in text and "/ai/assistants" not in text
    assert "token=****" in text and "t" * 40 not in text


# ---------------------------------------------------------------- MCP registration refresh (D-026)

MCP_ID = "7d68c01d-1111-4222-8333-944455556666"


def test_update_mcp_dry_run_plans_a_full_put_and_sends_nothing(tmp_path, monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network in dry run")))
    code, text = run_apply(["--update-mcp", "--mcp-only"], {**apply_env(), P + "MCP_SERVER_ID": MCP_ID}, tmp_path)
    assert code == 0 and "dry run: nothing sent" in text
    assert f"[dry-run] PUT /ai/mcp_servers/{MCP_ID} (full object: 5 tools," in text
    assert "POST /ai/mcp_servers" not in text and "t" * 40 not in text


def test_update_mcp_needs_an_existing_server_id(tmp_path):
    code, text = run_apply(["--update-mcp", "--mcp-only"], apply_env(), tmp_path)
    assert code == 2 and "--update-mcp needs" in text


class FakeTelnyx:
    """Stateful stand-in for the MCP-server and assistant endpoints (no network)."""

    def __init__(self, server: dict | None = None, drop_on_put: tuple[str, ...] = (), model_echo: str | None = None):
        import httpx
        self.httpx = httpx
        self.sent: list[tuple[str, str, dict | None]] = []
        self.server = server if server is not None else {
            "id": MCP_ID, "name": "staymate-cc-tools", "type": "http",
            "url": "https://staymate-cc-api-abc123.telnyxcompute.com/mcp", "api_key_ref": "staymate_cc_mcp_token",
            "allowed_tools": ["x"], "store_fields_as_variables": [], "created_at": "2026-12-15T00:00:00Z",
            "tool_timeout_ms": 15000}                                   # hypothetical undocumented field
        self.drop_on_put = drop_on_put
        self.model_echo = model_echo
        outer = self

        class Client:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False

            def get(self, url, headers=None):
                outer.sent.append(("GET", url, None))
                if "/ai/mcp_servers/" in url:
                    return httpx.Response(200, json={"data": dict(outer.server)})
                return httpx.Response(200, json={"data": {"id": "asst-1", "model": "zai-org/GLM-5.3-Flash"}})

            def put(self, url, headers=None, json=None):
                outer.sent.append(("PUT", url, json))
                outer.server = {**{k: v for k, v in outer.server.items() if k not in outer.drop_on_put}, **json}
                return httpx.Response(200, json={"data": dict(outer.server)})

            def post(self, url, headers=None, json=None):
                outer.sent.append(("POST", url, json))
                return httpx.Response(200, json={"data": {"id": "asst-1", "model": outer.model_echo or json["model"],
                                                          "fallback_config": json.get("fallback_config")}})
        self.Client = Client

    def calls(self):
        return [(m, u.rsplit("/v2", 1)[1]) for m, u, _ in self.sent]


LIVE_ENV = {**apply_env(), P + "MCP_SERVER_ID": MCP_ID, "TELNYX_API_KEY": "KEYxyz"}


def test_update_mcp_live_keeps_id_and_auth_and_snapshots(tmp_path, monkeypatch):
    import httpx
    fake = FakeTelnyx()
    monkeypatch.setattr(httpx, "Client", fake.Client)
    code, text = run_apply(["--update-mcp", "--mcp-only", "--live"], LIVE_ENV, tmp_path)
    assert code == 0, text
    assert fake.calls() == [("GET", f"/ai/mcp_servers/{MCP_ID}"), ("PUT", f"/ai/mcp_servers/{MCP_ID}"),
                            ("GET", f"/ai/mcp_servers/{MCP_ID}")]
    body = fake.sent[1][2]
    assert set(body) >= {"name", "type", "url", "api_key_ref", "allowed_tools", "store_fields_as_variables"}
    stored = {(f["tool_name"], f["name"]) for f in body["store_fields_as_variables"]}
    for pair in (("create_booking", "booking_readback"), ("create_booking", "booking_confirmation_token"),
                 ("create_booking", "booking_quote"), ("create_booking", "booking_guest_name"),
                 ("cancel_booking", "cancel_readback"), ("cancel_booking", "cancel_confirmation_token"),
                 ("check_room_availability", "booking_confirmation_token"),
                 ("get_booking_details", "cancel_confirmation_token")):
        assert pair in stored
    assert body["api_key_ref"] == "staymate_cc_mcp_token" and "KEYxyz" not in text
    assert "verified: same id, url and api_key_ref" in text and "Tool timeout" in text
    (snap,) = tmp_path.glob("mcp_server.before.*.json")
    assert json.loads(snap.read_text())["store_fields_as_variables"] == []      # the pre-update registration
    assert f"--restore-mcp {snap} --live" in text


def test_update_mcp_refuses_a_different_auth_ref_or_url(tmp_path, monkeypatch):
    import httpx
    for field, value in (("api_key_ref", "some_other_secret"), ("url", "https://elsewhere.test/mcp")):
        fake = FakeTelnyx()
        fake.server[field] = value
        monkeypatch.setattr(httpx, "Client", fake.Client)
        code, text = run_apply(["--update-mcp", "--mcp-only", "--live"], LIVE_ENV, tmp_path)
        assert code == 2 and f"registered {field} differs" in text and "nothing sent" in text
        assert [m for m, _ in fake.calls()] == ["GET"]                          # no PUT


def test_update_mcp_reports_a_field_lost_by_the_put(tmp_path, monkeypatch):
    """If the PUT is a full replace that drops an undocumented field (e.g. a timeout), the check fails."""
    import httpx
    fake = FakeTelnyx(drop_on_put=("tool_timeout_ms",))
    monkeypatch.setattr(httpx, "Client", fake.Client)
    code, text = run_apply(["--update-mcp", "--mcp-only", "--live"], LIVE_ENV, tmp_path)
    assert code == 1 and "CHECK FAILED" in text and "tool_timeout_ms" in text and "--restore-mcp" in text


def test_restore_mcp_puts_the_snapshot_back(tmp_path, monkeypatch):
    import httpx
    snap = tmp_path / "mcp_server.before.x.json"
    old = FakeTelnyx().server
    snap.write_text(json.dumps(old))
    code, text = run_apply(["--restore-mcp", str(snap)], {}, tmp_path)
    assert code == 0 and "[dry-run] PUT /ai/mcp_servers/" in text and "nothing sent" in text
    fake = FakeTelnyx()
    monkeypatch.setattr(httpx, "Client", fake.Client)
    code, text = run_apply(["--restore-mcp", str(snap), "--live"], {"TELNYX_API_KEY": "k"}, tmp_path)
    assert code == 0 and fake.calls() == [("PUT", f"/ai/mcp_servers/{MCP_ID}")]
    assert set(fake.sent[0][2]) == {"name", "type", "url", "api_key_ref", "allowed_tools",
                                    "store_fields_as_variables"}
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert run_apply(["--restore-mcp", str(bad)], {}, tmp_path)[0] == 2


def test_assistant_update_snapshots_and_verifies_the_models(tmp_path, monkeypatch):
    import httpx
    fake = FakeTelnyx()
    monkeypatch.setattr(httpx, "Client", fake.Client)
    env = {**LIVE_ENV, P + "ASSISTANT_ID": "asst-1"}
    code, text = run_apply(["--live"], env, tmp_path)
    assert code == 0, text
    assert fake.calls() == [("GET", "/ai/assistants/asst-1"), ("POST", "/ai/assistants/asst-1")]
    assert "verified: model zai-org/GLM-5.3-Flash, fallback zai-org/GLM-5.2" in text
    assert list(tmp_path.glob("assistant.before.*.json"))
    fake = FakeTelnyx(model_echo="some/other-model")
    monkeypatch.setattr(httpx, "Client", fake.Client)
    code, text = run_apply(["--live"], env, tmp_path)
    assert code == 1 and "CHECK FAILED: model some/other-model" in text
