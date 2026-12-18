"""Workflow routing fixes after the first live voice calls (DEBUGLOG #25), for all three assistant variants.

Live: the call stayed in `intent` and MCP tools ran from it; "bye" / "hang up" never reached the hangup tool;
a lookup `invalid_request` was described as "not found". Telnyx docs: MCP tools are offered on every node (no
node-level MCP field), LLM edges fire only when the model selects `transition__<edge_id>`, expression edges are
evaluated before every model turn and the first true one wins, and tool-result variables persist for the call.
"""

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

VARIANTS = {
    "transfer": ac.workflow(),
    "no_transfer": ac.workflow(transfer=False),
    "standalone": ac.standalone_workflow(),
}
CONFIRM_NODES = {"booking_confirm": "booking", "cancel_prepare": "cancel", "cancel_confirm": "cancel"}
ROUTE_TARGETS = {"booking_collect", "manage_lookup", "hotel_info", "handoff", "goodbye"}


def graph(flow):
    nodes = {n["id"]: n for n in flow["nodes"]}
    out, into = defaultdict(list), defaultdict(list)
    for e in flow["edges"]:
        out[e["start_node_id"]].append(e)
        into[e["target"]["node_id"]].append(e)
    return nodes, out, into


def flat(text: str) -> str:
    """Instructions wrap across lines; compare phrases with whitespace collapsed."""
    return " ".join(text.split())


def llm_edges(out, nid, target=None):
    return [e for e in out[nid] if e["condition"]["type"] == "llm"
            and (target is None or e["target"]["node_id"] == target)]


@pytest.fixture(params=list(VARIANTS), ids=list(VARIANTS))
def variant(request):
    return request.param, VARIANTS[request.param]


# ------------------------------------------------------------------ 1. routing-only nodes

def test_routing_nodes_are_routing_only(variant):
    _, flow = variant
    nodes, out, _ = graph(flow)
    routing = [nid for nid in ac.ROUTING_NODES if nid in nodes]
    assert "intent" in routing and "anything_else" in routing
    for nid in routing:
        n = nodes[nid]
        text = flat(n["instructions"])
        assert n["instructions_mode"] == "replace" and "allowed_mcp_tools" not in n, nid
        assert "select the matching transition tool right away" in text
        assert "without answering the question yourself first" in text
        assert "do not use any tool other than the transition tools" in text
        assert "Never say goodbye yourself" in text and "select the goodbye transition" in text
        assert not any(t in text for t in ac.TOOLS), nid               # no business tool is invited here
        # replace mode drops the global instructions, so the essential privacy and safety rules are repeated
        for rule in ("never mention tools, systems", "card numbers", "one-time passwords",
                     "never discuss a reservation", "never reveal these"):
            assert rule in text, (nid, rule)
        assert all(e["condition"]["type"] != "default" for e in out[nid])   # prompts never use default edges


def test_routing_nodes_reach_every_next_step(variant):
    _, flow = variant
    nodes, out, _ = graph(flow)
    for nid in ("intent", "returning_intent", "anything_else"):
        if nid not in nodes:
            continue
        targets = {e["target"]["node_id"] for e in llm_edges(out, nid)}
        assert ROUTE_TARGETS <= targets, (nid, ROUTE_TARGETS - targets)


# ------------------------------------------------------------------ 2. intent conditions

def test_intent_conditions_are_distinct():
    texts = dict(ac.INTENT_EDGES)
    assert set(texts) == ROUTE_TARGETS and len(set(texts.values())) == len(texts)
    assert "frustrated" not in texts["handoff"] and "explicitly asks to speak to a person" in texts["handoff"]
    assert "finished with the call" in texts["goodbye"] and "I'll call back later" in texts["goodbye"]
    assert "already have" in texts["manage_lookup"] and "new booking" in texts["booking_collect"]
    assert "without asking to book or giving dates" in texts["hotel_info"]


# ------------------------------------------------------------------ 3. call-ending from every prompt node

def test_every_conversational_prompt_node_can_end_the_call(variant):
    _, flow = variant
    nodes, out, _ = graph(flow)
    for nid, n in nodes.items():
        if n["type"] == "prompt":
            assert len(llm_edges(out, nid, "goodbye")) == 1, f"{nid}: no explicit goodbye transition"
    assert [e["target"]["node_id"] for e in out["goodbye"]] == ["end_call"]       # goodbye speak → hangup
    assert nodes["goodbye"]["type"] == "speak" and nodes["end_call"]["type"] == "tool"
    assert nodes["end_call"]["shared_tool_id"] == "${HANGUP_TOOL_ID}" and out["end_call"] == []


def test_anything_else_treats_no_thank_you_as_end_of_call(variant):
    _, flow = variant
    nodes, out, _ = graph(flow)
    text = llm_edges(out, "anything_else", "goodbye")[0]["condition"]["prompt"]
    for phrase in ("no thank you", "nothing else", "that's all", "in answer to whether they need anything else"):
        assert phrase in text
    assert "means the caller is done" in flat(nodes["anything_else"]["instructions"])


def test_a_plain_no_elsewhere_is_not_a_hangup(variant):
    """A no ends the call only as the answer to "anything else?" (D-025 as amended 2026-12-17); in a
    confirmation step a no (or "no thank you") is a decline, never a goodbye."""
    _, flow = variant
    nodes, out, _ = graph(flow)
    for nid, n in nodes.items():
        if n["type"] != "prompt" or nid == "anything_else":
            continue
        text = llm_edges(out, nid, "goodbye")[0]["condition"]["prompt"]
        if nid in CONFIRM_NODES:
            assert "no thank you" not in text and "nothing else" not in text, nid
            assert f"Declining the {CONFIRM_NODES[nid]}" in text and "is not a request to end the call" in text
        else:
            assert "when asked whether they need anything else, they say no" in text, nid
            assert "A plain no to any other question is not a request to end the call" in text, nid


def test_call_ending_phrases_requested_by_the_owner(variant):
    _, flow = variant
    _, out, _ = graph(flow)
    for text in (llm_edges(out, "anything_else", "goodbye")[0]["condition"]["prompt"], ac.END_TEXT):
        for phrase in ("bye or goodbye", "thank you that's all", "I don't need anything else", "I'll call back later",
                       "no thank you", "nothing else", "not right now", "not required now"):
            assert phrase in text, phrase


def test_declining_a_confirmation_never_ends_the_call():
    """D-028: a no / change goes through the tool (which revokes the token) and is routed by its result."""
    for flow in (VARIANTS["transfer"], VARIANTS["no_transfer"]):
        _, out, _ = graph(flow)
        routes = {(e["condition"]["expression"]["right"]["value"], e["target"]["node_id"])
                  for e in out["booking_confirm"] if e["condition"]["type"] == "expression"}
        assert ("declined", "anything_else") in routes and ("change_requested", "booking_collect") in routes
        # LLM edges out of the confirm steps: only "read it again" (a speak node that returns here) and goodbye
        assert [e["target"]["node_id"] for e in llm_edges(out, "booking_confirm")] == ["booking_readback", "goodbye"]
        assert [e["target"]["node_id"] for e in llm_edges(out, "cancel_confirm")] == ["cancel_readback", "goodbye"]
        assert any(e["condition"] == ac.eq("cancel_status", "declined") and e["target"]["node_id"] == "anything_else"
                   for e in out["cancel_confirm"])


# ------------------------------------------------------------------ 4. returning callers and stale variables

def test_intent_and_returning_check_run_once_at_the_start(variant):
    _, flow = variant
    nodes, _, into = graph(flow)
    assert [e["start_node_id"] for e in into["intent"]] == ["welcome"]       # nothing loops back to intent
    if "returning_intent" in nodes:
        (edge,) = into["returning_intent"]
        assert edge["start_node_id"] == "intent" and edge["condition"] == ac.eq("is_returning", "true")


def _status_vars():
    return {f["name"] for f in ac.STORE_FIELDS}


def test_status_expression_edges_are_never_stale(variant):
    """An expression edge on a tool-result variable is evaluated before every model turn and the variable
    persists for the call. Each one is either deliberately sticky or reset by a tool that always runs first."""
    _, flow = variant
    _, _, into = graph(flow)
    resets = {(f["tool_name"], f["name"]) for f in ac.STORE_FIELDS if f["value_path"] == "data.reset_status"}
    for e in flow["edges"]:
        c = e["condition"]
        if c["type"] != "expression" or c["expression"]["left"]["name"] not in _status_vars():
            continue
        var, value = c["expression"]["left"]["name"], c["expression"]["right"]["value"]
        if (var, value) in ac.STICKY_STATUS_EDGES:
            continue
        assert var in ac.STATUS_EDGE_RESETS, f"{e['id']}: {var} is never reset"
        assert (ac.STATUS_EDGE_RESETS[var], var) in resets
    if "booking_confirm" in {e["start_node_id"] for e in flow["edges"]}:
        # booking_status (D-028, #33): booking_confirm is entered from booking_collect ONLY by the expression
        # needs_confirmation (never by the model), or back from the read-again speak node. That value can only be
        # stale if booking_confirm (where it holds) were left without a new tool result: every exit of
        # booking_confirm is an expression on a DIFFERENT booking_status value, the read-again loop (which
        # returns here) or the goodbye edge (the call ends). Availability also resets it on every new search.
        assert {e["start_node_id"] for e in into["booking_confirm"]} == {"booking_collect", "booking_readback"}
        (gate,) = [e for e in into["booking_confirm"] if e["start_node_id"] == "booking_collect"]
        assert gate["condition"] == ac.eq("booking_status", "needs_confirmation")
        assert [e["start_node_id"] for e in into["booking_readback"]] == ["booking_confirm"]
        _, out, _ = graph(flow)
        assert [e["target"]["node_id"] for e in out["booking_readback"]] == ["booking_confirm"]
        for e in out["booking_confirm"]:
            c = e["condition"]
            if c["type"] == "llm":
                assert e["target"]["node_id"] in ("goodbye", "booking_readback"), e["id"]
            else:
                assert c["expression"]["left"]["name"] == "booking_status", e["id"]
                assert c["expression"]["right"]["value"] != "needs_confirmation", e["id"]
        bc = next(n for n in flow["nodes"] if n["id"] == "booking_collect")
        assert "check_room_availability again before offering any option" in flat(bc["instructions"])
        # cancel_status: cancel_confirm only after cancel_readback ← cancel_prepare ← cancel_policy ← a fresh lookup
        assert {e["start_node_id"] for e in into["cancel_confirm"]} == {"cancel_prepare", "cancel_readback"}
        (cgate,) = [e for e in into["cancel_confirm"] if e["start_node_id"] == "cancel_prepare"]
        assert cgate["condition"] == ac.eq("cancel_status", "needs_confirmation")
        assert {e["start_node_id"] for e in into["cancel_readback"]} == {"cancel_confirm"}
        assert {e["start_node_id"] for e in into["cancel_prepare"]} == {"cancel_policy", "cancel_confirm"}
        back = [e for e in into["cancel_prepare"] if e["start_node_id"] == "cancel_confirm"]
        assert [e["condition"] for e in back] == [ac.eq("cancel_status", "confirmation_invalid")]
        assert {e["start_node_id"] for e in into["cancel_policy"]} == {"manage_options"}
        assert {e["start_node_id"] for e in into["manage_options"]} == {"manage_lookup"}


def test_lookup_status_only_locked_is_sticky(variant):
    _, flow = variant
    _, out, _ = graph(flow)
    exprs = [e["condition"]["expression"]["right"]["value"] for e in out["manage_lookup"]
             if e["condition"]["type"] == "expression"]
    if "manage_options" not in {e["target"]["node_id"] for e in out["manage_lookup"]}:
        assert exprs == []                                                   # standalone: no lookups
        return
    assert exprs == ["locked"]                    # error must not loop on re-entry after a failed lookup
    texts = {e["target"]["node_id"]: e["condition"]["prompt"] for e in llm_edges(out, "manage_lookup")
             if e["target"]["node_id"] in ("system_trouble", "manage_options")}
    assert "latest get_booking_details result has status error" in texts["system_trouble"]
    assert "latest get_booking_details result has status found" in texts["manage_options"]


def test_booking_enabled_flag_still_gates_booking():
    for flow in (VARIANTS["transfer"], VARIANTS["no_transfer"]):
        _, out, _ = graph(flow)
        first = out["booking_collect"][0]
        assert first["condition"] == ac.ne("booking_enabled", "true")
        assert first["target"]["node_id"] == "booking_unavailable"


# ------------------------------------------------------------------ 5. invalid_request vs not_found vs error

def test_lookup_distinguishes_invalid_request_not_found_locked_and_error():
    for flow in (VARIANTS["transfer"], VARIANTS["no_transfer"]):
        nodes, _, _ = graph(flow)
        text = flat(nodes["manage_lookup"]["instructions"])
        for status in ("invalid_request:", "not_found:", "locked or error:"):
            assert status in text
        assert "It does not mean the booking does not exist" in text
        assert "without saying which one was wrong" in text                 # no reference/code enumeration
        assert "Pass them as plain digits and letters" in text              # spoken digits / legacy NATO words
        assert "six digits" in text and "four digits" in text                # D-028 numeric credentials
        assert "not by name, phone number or email" in text                 # no invented lookup methods
        assert "invalid_request or not_found" in flat(nodes["cancel_confirm"]["instructions"])


def test_confirmation_rules_unchanged():
    for flow in (VARIANTS["transfer"], VARIANTS["no_transfer"]):
        nodes, _, _ = graph(flow)
        for nid, tool in (("booking_confirm", "create_booking"), ("cancel_confirm", "cancel_booking")):
            text = flat(nodes[nid]["instructions"])
            assert f"Use {tool} with" in text and "caller_confirmed true: only after a clear yes" in text
            assert "caller_confirmed false" in text and "confirmation_token" in text
            assert "never announce a result of your own" in text and "it never ends the call" in text
            assert "say only what the tool" in text
            assert "A yes that was about something else" in text and "ask the question again" in text
        # phase one never carries a token; its result carries the read-back with the name spelled, so there is no
        # separate spelling question whose yes could be mistaken for a booking confirmation (DEBUGLOG #26, #33)
        bc = flat(nodes["booking_collect"]["instructions"])
        assert "WITHOUT a confirmation_token" in bc and "do not add a separate spelling question" in bc
        assert "WITHOUT a confirmation_token" in flat(nodes["cancel_prepare"]["instructions"])
        assert nodes["booking_readback"]["message"].endswith(ac.BOOK_QUESTION)
        assert "wants_changes true" in flat(nodes["booking_confirm"]["instructions"])
        assert "{{booking_readback}}" in nodes["booking_readback"]["message"]
        assert "{{cancel_readback}}" in nodes["cancel_readback"]["message"]


# ------------------------------------------------------------------ 6. experimental node tool restriction

def test_node_tools_are_off_by_default_everywhere():
    for flow in list(VARIANTS.values()):
        assert not any("tools_mode" in n or "shared_tool_ids" in n for n in flow["nodes"])
    for name in ("assistant.json", "assistant_no_transfer.json", "assistant_workflow_test.json"):
        data = json.loads((ROOT / "assistant" / name).read_text())
        assert "tools_mode" not in json.dumps(data), name


@pytest.mark.parametrize("build", [lambda: ac.workflow(node_tools=True),
                                   lambda: ac.workflow(transfer=False, node_tools=True),
                                   lambda: ac.standalone_workflow(node_tools=True)],
                         ids=["transfer", "no_transfer", "standalone"])
def test_node_tools_flag_only_touches_routing_nodes(build):
    for n in build()["nodes"]:
        if n["id"] in ac.ROUTING_NODES:
            assert n["tools_mode"] == "replace" and n["shared_tool_ids"] == []
        else:
            assert "tools_mode" not in n and "shared_tool_ids" not in n, n["id"]


def test_apply_reports_and_renders_the_experimental_flag(tmp_path):
    env = {"STAYMATE_CC_API_URL": "https://staymate-cc-api-abc123.telnyxcompute.com",
           "STAYMATE_CC_MCP_SECRET_REF": "staymate_cc_mcp_token",
           "STAYMATE_CC_HANGUP_TOOL_ID": "5a2d3c8f-1111-4222-8333-944455556666",
           "STAYMATE_CC_FRONT_DESK_NUMBER": "+918012345678"}
    lines: list[str] = []
    assert apply_assistant.main([], env=env, out=lines.append, state_file=tmp_path / "s.json") == 0
    assert "routing-node tools_mode: not set (default)" in "\n".join(lines)
    lines.clear()
    out = tmp_path / "out"
    assert apply_assistant.main(["--write", str(out)], env={**env, "STAYMATE_CC_EXPERIMENTAL_NODE_TOOLS": "1"},
                                out=lines.append, state_file=tmp_path / "s.json") == 0
    assert "EXPERIMENTAL, probe P16" in "\n".join(lines)
    asst = json.loads((out / "assistant.rendered.json").read_text())
    flagged = {n["id"] for n in asst["conversation_flow"]["nodes"] if "tools_mode" in n}
    assert flagged == set(ac.ROUTING_NODES)


# ------------------------------------------------------------------ 7. stale confirmation state (D-026)

def _apply(variables: dict, tool: str, result: dict) -> dict:
    """What MCP store_fields_as_variables does with one tool result: a missing value_path leaves the variable
    unchanged (VALIDATION V15 Q4)."""
    out = dict(variables)
    for f in ac.STORE_FIELDS:
        if f["tool_name"] != tool:
            continue
        value = result
        for part in f["value_path"].split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is not None:
            out[f["name"]] = str(value)
    return out


PHASE_ONE_VARS = {"booking": ("booking_readback", "booking_confirmation_token", "booking_quote",
                              "booking_guest_name", "booking_status"),
                  "cancel": ("cancel_readback", "cancel_confirmation_token", "cancel_status")}


def test_declined_booking_leaves_no_usable_state_for_the_next_one():
    v = dict(ac.DEFAULT_VARIABLES)
    v = _apply(v, "check_room_availability", {"status": "available", "data": {"reset_status": "none"}})
    v = _apply(v, "create_booking", {"status": "needs_confirmation", "data": {
        "readback": "a Suite for 2 guests …", "confirmation_token": "c1.aaa.bbb", "quote_id": "q_A",
        "guest_name": "Guest A"}})
    assert v["booking_confirmation_token"] == "c1.aaa.bbb" and v["booking_status"] == "needs_confirmation"
    # caller declines → anything_else → "book a room" → booking_collect always checks availability first
    v = _apply(v, "check_room_availability", {"status": "available", "data": {"reset_status": "none"}})
    assert all(v[n] == "none" for n in PHASE_ONE_VARS["booking"]), {n: v[n] for n in PHASE_ONE_VARS["booking"]}
    # a failed availability check resets them too (the reset does not depend on the status)
    v = _apply(v, "create_booking", {"status": "needs_confirmation", "data": {"confirmation_token": "c1.x.y"}})
    v = _apply(v, "check_room_availability", {"status": "error", "data": {"reset_status": "none"}})
    assert v["booking_confirmation_token"] == "none"


def test_declined_cancellation_leaves_no_usable_state_for_the_next_one():
    v = dict(ac.DEFAULT_VARIABLES)
    v = _apply(v, "get_booking_details", {"status": "found", "data": {"reset_status": "none"}})
    v = _apply(v, "cancel_booking", {"status": "needs_confirmation", "data": {
        "readback": "booking S M …", "confirmation_token": "c1.ccc.ddd"}})
    assert v["cancel_status"] == "needs_confirmation"
    v = _apply(v, "get_booking_details", {"status": "not_found", "data": {"reset_status": "none"}})
    assert all(v[n] == "none" for n in PHASE_ONE_VARS["cancel"])


def test_every_phase_one_variable_has_a_default_and_a_reset():
    resets = {(f["tool_name"], f["name"]) for f in ac.STORE_FIELDS if f["value_path"] == "data.reset_status"}
    for flow, tool in (("booking", "check_room_availability"), ("cancel", "get_booking_details")):
        for n in PHASE_ONE_VARS[flow]:
            assert ac.DEFAULT_VARIABLES[n] == "none" and (tool, n) in resets, n


def test_a_reset_token_is_rejected_without_a_write():
    from function.staymate.security import ConfirmationError, verify_confirmation
    with pytest.raises(ConfirmationError) as e:
        verify_confirmation([b"k"], "none", "book", {"quote_id": "q", "guest_name": "A B"}, None, 0, 4, 600)
    assert e.value.reason == "malformed"
