"""--assistant-only: the standalone workflow-test assistant (no MCP server, webhook or backend)."""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import apply_assistant  # noqa: E402
import assistant_config as ac  # noqa: E402

P = "STAYMATE_CC_"
HANGUP = "5a2d3c8f-1111-4222-8333-944455556666"
FLOW = ac.standalone_workflow()
NODES = {n["id"]: n for n in FLOW["nodes"]}
OUT = defaultdict(list)
for e in FLOW["edges"]:
    OUT[e["start_node_id"]].append(e)
BACKEND_VARS = {"booking_enabled", "is_returning", "caller_verified", "availability_status", "booking_status",
                "booking_reference_spoken", "verification_code_spoken", "booking_summary", "lookup_status",
                "cancel_status", "cancelled_reference_spoken", "trace_id"}


def test_env() -> dict[str, str]:
    return {P + "HANGUP_TOOL_ID": HANGUP, P + "FRONT_DESK_NUMBER": "+918012345678"}


test_env.__test__ = False


def run(argv, env, tmp_path, state=None):
    sf = tmp_path / "state.json"
    if state is not None:
        sf.write_text(json.dumps(state))
    lines: list[str] = []
    code = apply_assistant.main(["--assistant-only", *argv], env=env, out=lines.append, state_file=sf)
    return code, "\n".join(lines), sf


# ------------------------------------------------------------------ workflow structure

def test_covers_required_journeys_and_valid_graph():
    for nid in ("welcome", "intent", "booking_collect", "manage_lookup", "hotel_info", "handoff",
                "anything_else", "goodbye", "end_call"):
        assert nid in NODES, nid
    assert FLOW["start_node_id"] == "welcome" and len(NODES) == len(FLOW["nodes"])
    assert len({e["id"] for e in FLOW["edges"]}) == len(FLOW["edges"])
    for e in FLOW["edges"]:
        assert e["start_node_id"] in NODES and e["target"]["node_id"] in NODES, e["id"]
    for nid, node in NODES.items():
        defaults = [e for e in OUT[nid] if e["condition"]["type"] == "default"]
        if node["type"] == "speak":
            assert len(OUT[nid]) == 1 and len(defaults) == 1, nid
        elif node["type"] == "prompt":
            assert OUT[nid] and not defaults, nid
    assert {e["target"]["node_id"] for e in OUT["intent"]} == {t for t, _ in ac.INTENT_EDGES}
    end = {k: v for k, v in NODES["end_call"].items() if k not in ("name", "position")}
    assert end == {"id": "end_call", "type": "tool", "shared_tool_id": "${HANGUP_TOOL_ID}"}
    assert OUT["goodbye"][0]["target"]["node_id"] == "end_call" and not OUT["end_call"]


def test_every_node_reachable_from_welcome():
    seen, todo = set(), ["welcome"]
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo += [e["target"]["node_id"] for e in OUT[n]]
    assert seen == set(NODES)


def test_no_backend_dependencies():
    text = json.dumps(ac.standalone_assistant())
    for tool in ac.TOOLS:
        assert tool not in text, tool
    assert all(e["condition"]["type"] != "expression" for e in FLOW["edges"])      # no tool-result routing
    used = set(re.findall(r"\{\{\s*([a-z_]+)", json.dumps(FLOW)))
    assert not used & BACKEND_VARS
    asst = ac.standalone_assistant()
    assert used <= set(asst["dynamic_variables"])
    for key in ("mcp_servers", "dynamic_variables_webhook_url", "dynamic_variables_webhook_timeout_ms"):
        assert key not in asst
    assert asst["tool_ids"] == ["${HANGUP_TOOL_ID}"] and "TRANSFER_TOOL_ID" not in text
    assert all(n["type"] != "tool" or n["shared_tool_id"] == "${HANGUP_TOOL_ID}" for n in FLOW["nodes"])


def test_no_fake_availability_or_confirmation():
    spoken = " ".join(n.get("message", "") for n in FLOW["nodes"]).lower()
    for phrase in ("confirmed", "is cancelled", "available for", "verification code is", "reference is"):
        assert phrase not in spoken
    assert "cannot check availability" in NODES["booking_collect"]["instructions"]
    assert "nothing has been booked" in NODES["booking_collect"]["instructions"]
    assert "Do not ask for the verification code" in NODES["manage_lookup"]["instructions"]
    inst = ac.TEST_INSTRUCTIONS
    assert "Never say a room is available" in inst and "Never make up a booking reference" in inst
    assert "Only the tools know" not in inst                       # production tool rules removed


def test_reuses_production_voice_profile_and_nodes():
    prod, test = ac.assistant(), ac.standalone_assistant()
    assert test["name"] == "StayMate Receptionist - Workflow Test" != prod["name"]
    for key in ("model", "fallback_config", "voice_settings", "transcription", "interruption_settings",
                "enabled_features"):
        assert test[key] == prod[key], key
    tel = dict(test["telephony_settings"])
    assert tel.pop("recording_settings") == {"enabled": False}       # recording explicitly off for test calls
    assert tel == prod["telephony_settings"] and "recording_settings" not in prod["telephony_settings"]
    assert "greeting" not in test
    assert ac.TEST_INSTRUCTIONS.startswith(ac._INTRO) and ac.GLOBAL_INSTRUCTIONS.startswith(ac._INTRO)
    prod_nodes = {n["id"]: n for n in ac.workflow()["nodes"]}
    strip = lambda n: {k: v for k, v in n.items() if k != "position"}       # layout differs per graph
    for nid in ("welcome", "intent", "goodbye", "end_call"):
        assert strip(NODES[nid]) == strip(prod_nodes[nid]), nid
    # anything_else: production adds only the "repeat the credentials" rule (no booking variables here)
    prod_ae = strip(prod_nodes["anything_else"])
    assert prod_ae["instructions"] == NODES["anything_else"]["instructions"] + ac.REPEAT_CREDENTIALS
    assert "{{booking_reference_spoken}}" not in NODES["anything_else"]["instructions"]


def test_hotel_facts_come_from_catalog():
    from function.staymate.catalog import DEFAULT_HOTEL_INFO
    inst = NODES["hotel_info"]["instructions"]
    assert all(text in inst for text in DEFAULT_HOTEL_INFO.values())


def test_profile_overrides_apply(tmp_path):
    code, text, _ = run([], {**test_env(), P + "TTS_VOICE": "Telnyx.Ultra.Other"}, tmp_path)
    assert code == 0 and "Telnyx.Ultra.Other" in text


def test_export_up_to_date():
    path = ROOT / "assistant" / "assistant_workflow_test.json"
    assert json.loads(path.read_text()) == ac.standalone_assistant(), "run: python scripts/assistant_config.py"


# ------------------------------------------------------------------ apply_assistant.py --assistant-only

def test_dry_run_needs_only_hangup_and_front_desk(tmp_path, monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network in dry run")))
    code, text, sf = run(["--write", str(tmp_path / "out")], test_env(), tmp_path)
    assert code == 0 and "dry run: nothing sent" in text
    assert "POST /ai/assistants (create test assistant)" in text and "mcp_servers" not in text
    asst = json.loads((tmp_path / "out" / "assistant_workflow_test.rendered.json").read_text())
    assert "${" not in json.dumps(asst)
    assert asst["tool_ids"] == [HANGUP] and asst["dynamic_variables"]["front_desk_number"] == "+918012345678"
    assert not sf.exists()                                          # dry run writes no state


def test_ignores_backend_inputs(tmp_path):
    env = {**test_env(), P + "API_URL": "http://not-used", P + "MCP_SECRET_REF": "x", P + "MCP_STATIC_TOKEN": "t" * 40}
    code, text, _ = run(["--write", str(tmp_path / "o")], env, tmp_path)
    assert code == 0 and "t" * 40 not in text
    rendered = (tmp_path / "o" / "assistant_workflow_test.rendered.json").read_text()
    assert "not-used" not in rendered and "t" * 40 not in rendered


@pytest.mark.parametrize("drop", ["HANGUP_TOOL_ID", "FRONT_DESK_NUMBER"])
def test_requires_inputs(tmp_path, drop):
    env = test_env()
    env.pop(P + drop)
    code, text, _ = run(["--live"], env, tmp_path)
    assert code == 2 and drop in text


def test_rejects_non_e164_front_desk(tmp_path):
    code, text, _ = run([], {**test_env(), P + "FRONT_DESK_NUMBER": "080 1234 5678"}, tmp_path)
    assert code == 2 and "E.164" in text


@pytest.mark.parametrize("flag", ["--mcp-only", "--create-secret"])
def test_rejects_mcp_flags(tmp_path, flag):
    code, text, _ = run([flag], test_env(), tmp_path)
    assert code == 2 and "cannot be combined" in text


def test_live_needs_operator_key(tmp_path):
    code, text, _ = run(["--live"], test_env(), tmp_path)
    assert code == 2 and "TELNYX_API_KEY" in text


def test_never_uses_production_assistant_id(tmp_path):
    env = {**test_env(), P + "ASSISTANT_ID": "prod-1"}
    code, text, _ = run([], env, tmp_path, state={"assistant_id": "prod-2"})
    assert code == 0 and "(create test assistant)" in text and "prod-" not in text
    code, text, _ = run([], env, tmp_path, state={"assistant_id": "prod-2", "test_assistant_id": "test-9"})
    assert code == 0 and "POST /ai/assistants/test-9 (update test assistant)" in text


@pytest.mark.parametrize("state, env_extra", [({"assistant_id": "same"}, {P + "TEST_ASSISTANT_ID": "same"}),
                                              ({}, {P + "TEST_ASSISTANT_ID": "same", P + "ASSISTANT_ID": "same"})])
def test_refuses_test_id_equal_to_production(tmp_path, state, env_extra):
    code, text, _ = run(["--live"], {**test_env(), **env_extra, "TELNYX_API_KEY": "k"}, tmp_path, state=state)
    assert code == 2 and "refusing to overwrite" in text


def test_full_mode_refuses_test_assistant_id(tmp_path):
    env = {P + "API_URL": "https://a.test", P + "MCP_SECRET_REF": "ref", P + "TRANSFER_TOOL_ID": "t1",
           P + "HANGUP_TOOL_ID": HANGUP, P + "FRONT_DESK_NUMBER": "+918012345678"}
    (tmp_path / "state.json").write_text(json.dumps({"test_assistant_id": "test-9", "assistant_id": "test-9"}))
    lines: list[str] = []
    code = apply_assistant.main([], env=env, out=lines.append, state_file=tmp_path / "state.json")
    assert code == 2 and "workflow-test assistant" in "\n".join(lines)


class FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status_code, self._body, self.text = status, body, json.dumps(body)
        self.is_success = 200 <= status < 300

    def json(self):
        return self._body


class FakeClient:
    calls: list[tuple[str, dict]] = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers, json):
        assert headers["Content-Type"] == "application/json" and headers["Authorization"].startswith("Bearer ")
        FakeClient.calls.append((url, json))
        return FakeResponse(201, {"data": {"id": "test-assistant-1"}})


def test_live_creates_then_updates_and_keeps_ids_separate(tmp_path, monkeypatch):
    import httpx
    FakeClient.calls = []
    monkeypatch.setattr(httpx, "Client", FakeClient)
    env = {**test_env(), "TELNYX_API_KEY": "operator-key"}
    code, text, sf = run(["--live"], env, tmp_path, state={"assistant_id": "prod-1", "done": ["api"]})
    assert code == 0 and len(FakeClient.calls) == 1
    url, body = FakeClient.calls[0]
    assert url.endswith("/v2/ai/assistants") and body["name"] == ac.TEST_ASSISTANT_NAME
    assert "mcp_servers" not in body and "operator-key" not in text
    state = json.loads(sf.read_text())
    assert state == {"assistant_id": "prod-1", "done": ["api"], "test_assistant_id": "test-assistant-1"}
    code, _, _ = run(["--live"], env, tmp_path)                    # re-run updates, never duplicates
    assert code == 0 and FakeClient.calls[1][0].endswith("/v2/ai/assistants/test-assistant-1")
    assert json.loads(sf.read_text())["assistant_id"] == "prod-1"


def test_test_nodes_named_for_portal():
    assert NODES["handoff"]["name"] == "Front Desk Number" and "(Test)" in NODES["booking_collect"]["name"]
    assert len({n["name"] for n in FLOW["nodes"]}) == len(FLOW["nodes"])
