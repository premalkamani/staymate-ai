"""Static checks of the assistant/workflow definition against documented rules (V7) and the tool contracts."""

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import assistant_config as ac  # noqa: E402
from function.staymate.models import TOOL_STATUSES  # noqa: E402

FLOW = ac.workflow()
NODES = {n["id"]: n for n in FLOW["nodes"]}
OUT = defaultdict(list)
for e in FLOW["edges"]:
    OUT[e["start_node_id"]].append(e)
SYSTEM_VARS = {"telnyx_current_time", "telnyx_conversation_duration_secs"}


def test_ids_unique_and_references_valid():
    assert len(NODES) == len(FLOW["nodes"])
    assert len({e["id"] for e in FLOW["edges"]}) == len(FLOW["edges"])
    assert FLOW["start_node_id"] in NODES and NODES[FLOW["start_node_id"]]["type"] == "speak"
    for e in FLOW["edges"]:
        assert e["start_node_id"] in NODES and e["target"]["node_id"] in NODES, e["id"]


def test_speak_and_tool_node_edge_rules():
    for nid, node in NODES.items():
        edges = OUT[nid]
        defaults = [e for e in edges if e["condition"]["type"] == "default"]
        if node["type"] == "speak":
            assert len(edges) == 1 and len(defaults) == 1, nid       # exactly one default edge
        elif node["type"] == "prompt":
            assert not defaults, nid                                  # default only on speak/tool
            assert edges, f"{nid} is a dead end"
        elif node["type"] == "tool":
            assert len(edges) <= 1 and len(edges) == len(defaults), nid
    assert OUT["end_call"] == []                                      # hangup: no outgoing edges


def test_every_node_reachable_and_call_can_end():
    seen, stack = set(), [FLOW["start_node_id"]]
    while stack:
        n = stack.pop()
        if n not in seen:
            seen.add(n)
            stack += [e["target"]["node_id"] for e in OUT[n]]
    assert seen == set(NODES)
    assert "end_call" in seen and "handoff" in seen


def test_prompt_nodes_append_and_scope_tools():
    used = defaultdict(list)
    for nid, node in NODES.items():
        if node["type"] == "prompt":
            # routing-only nodes replace the global instructions (they keep their own privacy/safety rules)
            assert node["instructions_mode"] == ("replace" if nid in ac.ROUTING_NODES else "append"), nid
            assert "do not call any tool" not in node["instructions"].lower()  # LLM edges are tool calls on voice
            for t in node.get("allowed_mcp_tools", []):
                used[t].append(nid)
    # each tool on exactly one node, except the two-phase write tools: phase one and phase two (D-026)
    assert dict(used) == {"check_room_availability": ["booking_collect"],
                          "create_booking": ["booking_collect", "booking_confirm"],
                          "get_booking_details": ["manage_lookup"],
                          "cancel_booking": ["cancel_prepare", "cancel_confirm"],
                          "get_hotel_information": ["hotel_info"]}


def test_expression_edges_compare_known_values():
    var_tool = {}
    for f in ac.STORE_FIELDS:
        if f["value_path"] == "status":
            var_tool[f["name"]] = f["tool_name"]
    for e in FLOW["edges"]:
        c = e["condition"]
        if c["type"] != "expression":
            continue
        ex = c["expression"]
        name, value = ex["left"]["name"], ex["right"]["value"]
        assert ex["right"]["type"] == "string_literal"                  # voice compares strings
        assert name in ac.DEFAULT_VARIABLES, f"{name} needs an assistant default"
        if name in var_tool:
            assert value in TOOL_STATUSES[var_tool[name]], f"{e['id']}: {value} not a {var_tool[name]} status"
        else:
            assert value in ("true", "false"), e["id"]


def test_success_only_announced_after_success_status():
    into = defaultdict(list)
    for e in FLOW["edges"]:
        into[e["target"]["node_id"]].append(e)
    for node, var, value in (("booking_confirmed", "booking_status", "confirmed"),
                             ("booking_confirmed_no_code", "booking_status", "confirmed_code_unavailable"),
                             ("cancel_done", "cancel_status", "cancelled")):
        conds = [e["condition"] for e in into[node]]
        assert conds and all(c["type"] == "expression" and c["expression"]["left"]["name"] == var
                             and c["expression"]["right"]["value"] == value for c in conds)


def test_stale_status_reset_wiring():
    pairs = {(f["tool_name"], f["name"]) for f in ac.STORE_FIELDS if f["value_path"] == "data.reset_status"}
    assert ("check_room_availability", "booking_status") in pairs
    assert ("get_booking_details", "cancel_status") in pairs


def test_speak_variables_have_defaults():
    for node in NODES.values():
        if node["type"] == "speak":
            for var in re.findall(r"{{\s*([a-z_]+)\s*}}", node["message"]):
                assert var in ac.DEFAULT_VARIABLES or var in SYSTEM_VARS, var


def test_safe_defaults_and_disclosure():
    assert ac.DEFAULT_VARIABLES["booking_enabled"] == "false"          # C3
    assert ac.DEFAULT_VARIABLES["is_returning"] == "false"
    welcome = NODES["welcome"]["message"]
    assert "AI assistant" in welcome and "recorded" in welcome and "person" in welcome
    asst = ac.assistant()
    assert asst["dynamic_variables_webhook_timeout_ms"] == 4000


def test_exports_up_to_date():
    for name, data in (("assistant.json", ac.assistant()), ("assistant_no_transfer.json", ac.assistant(transfer=False)),
                       ("mcp_server.json", ac.mcp_server())):
        path = ROOT / "assistant" / name
        assert json.loads(path.read_text()) == data, f"run: python scripts/assistant_config.py ({name} stale)"


def test_api_payload_strips_doc_fields():
    clean = ac.export_portal_view(FLOW)
    assert all("allowed_mcp_tools" not in n for n in clean["nodes"])


def test_unknown_outcomes_never_claim_a_result_and_hand_off():
    for node, var in (("booking_unknown", "booking_status"), ("cancel_unknown", "cancel_status")):
        msg = NODES[node]["message"].lower()
        assert "can't tell whether" in msg and "is confirmed" not in msg and "is cancelled" not in msg
        assert [e["target"]["node_id"] for e in OUT[node]] == ["handoff"]
        into = [e for e in FLOW["edges"] if e["target"]["node_id"] == node]
        assert [e["condition"]["expression"]["right"]["value"] for e in into] == ["unknown_outcome"]


def test_code_unavailable_node_never_speaks_a_code():
    assert "verification_code_spoken" not in NODES["booking_confirmed_no_code"]["message"]


def test_every_tool_status_is_routed_or_handled_by_llm():
    """Each phase-two create_booking / cancel_booking status (other than invalid_request / not_found, which
    the LLM handles, and needs_confirmation, which only phase one returns) has an expression edge out of the
    confirming node. Phase one: both cancel_prepare and booking_collect route needs_confirmation by expression
    (D-028; cancel_status is reset by the lookup, booking_status by availability and by every confirm result)."""
    def routed(node):
        return {e["condition"]["expression"]["right"]["value"] for e in OUT[node]
                if e["condition"]["type"] == "expression"}
    for node, tool in (("booking_confirm", "create_booking"), ("cancel_confirm", "cancel_booking")):
        # temporarily_unavailable stays in the step on purpose: the caller can retry with the same token (#32)
        assert TOOL_STATUSES[tool] - {"invalid_request", "not_found", "needs_confirmation",
                                      "temporarily_unavailable"} <= routed(node), node
        assert "temporarily_unavailable" not in routed(node)
        assert "needs_confirmation" not in routed(node)
    assert {"needs_confirmation", "cancelled", "locked", "error"} <= routed("cancel_prepare")
    # The model can never move a booking into the confirm step: only the needs_confirmation result can (D-028, #33)
    assert not {"booking_readback", "booking_confirm"} & {e["target"]["node_id"] for e in OUT["booking_collect"]
                                                          if e["condition"]["type"] == "llm"}
    assert [e["target"]["node_id"] for e in OUT["booking_collect"] if e["condition"]["type"] == "expression"
            and e["condition"]["expression"]["left"]["name"] == "booking_status"] == ["booking_confirm"]


def test_enabled_features_use_schema_enum():
    # create-assistant schema: enabled_features items enum telephony | messaging (lowercase); "TELEPHONY" → 400 (P6)
    for asst in (ac.assistant(), ac.standalone_assistant()):
        assert asst["enabled_features"] == ["telephony"]


# Node/condition field sets from the create-assistant schema (SpeakNodeReq, ToolNodeReq, FlowNodeReq,
# DefaultCondition) and the workflow docs (hangup tool node: no outgoing edges; speak: exactly one default edge).
NODE_FIELDS = {
    "speak": {"id", "type", "message", "name", "position"},
    "tool": {"id", "type", "shared_tool_id", "message", "name", "position"},
    "prompt": {"id", "type", "instructions", "instructions_mode", "name", "position", "tools_mode", "shared_tool_ids"},
}


@pytest.mark.parametrize("flow", [ac.export_portal_view(ac.workflow()),
                                  ac.export_portal_view(ac.workflow(transfer=False)),
                                  ac.export_portal_view(ac.standalone_workflow()),
                                  ac.export_portal_view(ac.workflow(node_tools=True))],
                         ids=["production", "production_no_transfer", "standalone", "production_node_tools"])
def test_node_and_edge_schema(flow):
    out = defaultdict(list)
    for e in flow["edges"]:
        out[e["start_node_id"]].append(e)
        assert set(e) == {"id", "start_node_id", "target", "condition"} and e["target"]["type"] == "node"
        if e["condition"]["type"] == "default":
            assert e["condition"] == {"type": "default"}
    for n in flow["nodes"]:
        assert set(n) <= NODE_FIELDS[n["type"]], n["id"]
        assert n["name"].strip() and set(n["position"]) == {"x", "y"}
        if n["type"] == "speak":
            assert n["message"].strip()
        if n["type"] == "tool":
            assert isinstance(n["shared_tool_id"], str) and ("message" not in n or n["message"].strip())
            defaults = [e for e in out[n["id"]] if e["condition"]["type"] == "default"]
            assert not out[n["id"]] or len(defaults) == 1, n["id"]
    end_call = next(n for n in flow["nodes"] if n["id"] == "end_call")
    assert end_call["shared_tool_id"] == "${HANGUP_TOOL_ID}" and not out["end_call"]   # hangup: no edges
    assert len({(n["position"]["x"], n["position"]["y"]) for n in flow["nodes"]}) == len(flow["nodes"])
    json.dumps(flow, allow_nan=False)                                    # serializable as httpx sends it


def test_intent_conditions_separate_general_prices_from_booking():
    edges = dict(ac.INTENT_EDGES)
    assert "particular dates" in edges["booking_collect"] and "book" in edges["booking_collect"]
    assert "standard nightly rates" in edges["hotel_info"] and "without asking to book" in edges["hotel_info"]
    assert "prices" not in edges["booking_collect"]
