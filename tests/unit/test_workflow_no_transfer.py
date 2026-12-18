"""Production assistant without a shared transfer tool (STAYMATE_CC_TRANSFER_TOOL_ID unset).

The Portal's transfer tool needs a Telnyx "from" number, which a Trial account cannot buy. The handoff then speaks
the front desk number; everything else (5 MCP tools, webhook, hangup, booking/lookup/cancel routing) is unchanged.
"""

import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import assistant_config as ac  # noqa: E402

FULL = ac.workflow()
FLOW = ac.workflow(transfer=False)
NODES = {n["id"]: n for n in FLOW["nodes"]}
OUT = defaultdict(list)
for e in FLOW["edges"]:
    OUT[e["start_node_id"]].append(e)


def _targets(nid):
    return [e["target"]["node_id"] for e in OUT[nid]]


def test_no_transfer_tool_is_referenced_anywhere():
    asst = ac.assistant(transfer=False)
    assert "TRANSFER_TOOL_ID" not in str(asst)
    assert asst["tool_ids"] == ["${HANGUP_TOOL_ID}"]
    assert all(n["type"] != "tool" or n["shared_tool_id"] == "${HANGUP_TOOL_ID}" for n in FLOW["nodes"])


def test_handoff_speaks_the_front_desk_number_and_returns_to_the_caller():
    h = NODES["handoff"]
    assert h["type"] == "speak" and "{{front_desk_number}}" in h["message"] and h["name"] == "Front Desk Number"
    assert len(OUT["handoff"]) == 1 and OUT["handoff"][0]["condition"] == {"type": "default"}
    assert _targets("handoff") == ["anything_else"]
    assert "handoff_failed" not in NODES                       # only reachable from the transfer tool


def test_routing_is_otherwise_unchanged():
    """Every edge of the transfer workflow survives except the transfer tool's own path."""
    key = lambda e: (e["start_node_id"], e["target"]["node_id"], str(e["condition"]))   # noqa: E731
    dropped = {key(e) for e in FULL["edges"]} - {key(e) for e in FLOW["edges"]}
    assert dropped == {("handoff", "handoff_failed", "{'type': 'default'}"),
                       ("handoff_failed", "goodbye", "{'type': 'default'}")}
    assert {n["id"] for n in FULL["nodes"]} - set(NODES) == {"handoff_failed"}
    assert len(FLOW["nodes"]) == 24 and len(FULL["nodes"]) == 25
    for nid in ("booking_unknown", "cancel_unknown", "system_trouble"):
        assert _targets(nid) == ["handoff"]                    # still routed to the front desk


def test_structure_is_valid():
    assert len({e["id"] for e in FLOW["edges"]}) == len(FLOW["edges"])
    for e in FLOW["edges"]:
        assert e["start_node_id"] in NODES and e["target"]["node_id"] in NODES, e["id"]
    for nid, node in NODES.items():
        defaults = [e for e in OUT[nid] if e["condition"]["type"] == "default"]
        if node["type"] == "speak":
            assert len(OUT[nid]) == 1 and len(defaults) == 1, nid
        elif node["type"] == "prompt":
            assert OUT[nid] and not defaults, nid
    assert OUT["end_call"] == []
    seen, stack = set(), [FLOW["start_node_id"]]
    while stack:
        n = stack.pop()
        if n not in seen:
            seen.add(n)
            stack += _targets(n)
    assert seen == set(NODES)


def test_no_node_promises_a_transfer():
    spoken = " ".join(n.get("message", "") + n.get("instructions", "") for n in FLOW["nodes"]).lower()
    assert "connect you" not in spoken and "connecting you" not in spoken and "offer to connect" not in spoken
    assert "connect them" not in ac.assistant(transfer=False)["instructions"]
    for nid in ("booking_unknown", "cancel_unknown"):
        assert "can't tell whether" in NODES[nid]["message"]   # unknown outcomes still never claim a result


def test_speak_variables_have_defaults():
    for node in FLOW["nodes"]:
        if node["type"] == "speak":
            for var in re.findall(r"{{\s*([a-z_]+)\s*}}", node["message"]):
                assert var in ac.DEFAULT_VARIABLES, var


def test_mcp_webhook_hangup_and_disclosure_are_preserved():
    a, b = ac.assistant(), ac.assistant(transfer=False)
    for k in ("mcp_servers", "dynamic_variables_webhook_url", "dynamic_variables_webhook_timeout_ms",
              "dynamic_variables", "voice_settings", "transcription", "telephony_settings", "model"):
        assert a[k] == b[k], k
    assert b["mcp_servers"][0]["allowed_tools"] == ac.TOOLS and len(ac.TOOLS) == 5
    assert NODES["welcome"] == next(n for n in FULL["nodes"] if n["id"] == "welcome")
    same = {"booking_collect", "booking_confirm", "booking_confirmed", "manage_lookup", "cancel_confirm", "goodbye"}
    full = {n["id"]: n for n in FULL["nodes"]}
    assert all(NODES[n] == full[n] for n in same)
