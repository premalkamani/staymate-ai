"""Regressions from live phone call 6c7f3389-1e33-43a2-bb16-90dc501f4b60 (2026-12-18, DEBUGLOG #32, #33).

#32: the fresh booking-flag read before phase two hit the 3 s KV total timeout; the API sent replay_only, the
ledger answered booking_disabled and the caller heard "I can't take new bookings" after confirming.
#33: an expression edge on a tool result fires only before the caller's next turn, after the model has already
spoken once in the same node: the caller had to answer a filler question, and "booking disabled" was apologised
for twice. Guests were assumed to be 1 before the caller said how many.
"""

from __future__ import annotations

import asyncio
import re
import time

import pytest

import scripts.assistant_config as ac
from function.staymate import service as svc_mod
from function.staymate.flags import FlagReader, HotelInfoReader
from function.staymate.kv import KVError, MemoryKV
from function.staymate.mcp_server import build_mcp
from function.staymate.service import StayMateService
from tests.conftest import make_settings
from tests.unit.test_confirmation import BOOK, BOOKING, STATIC, Clock, Ledger, prepare_booking

FLAGS_ON = {"config/flags": {"booking_enabled": True}}


class ErrKV(MemoryKV):
    """Fails every read with a fixed KVError reason (e.g. a 4xx that must not be retried)."""

    def __init__(self, reason: str) -> None:
        super().__init__(FLAGS_ON)
        self.reason = reason

    async def get_json(self, key, timeout_s=None):
        self.reads += 1
        raise KVError("simulated", self.reason)


# ------------------------------------------------------------------ #32 flag read: bounded retry, fail closed

async def test_transient_flag_failure_is_retried_once_and_succeeds(logs):
    kv = MemoryKV(FLAGS_ON)
    kv.fail_next = 1
    flag = await FlagReader(kv).booking(fresh=True)
    assert flag.enabled and flag.source == "kv" and kv.reads == 2
    assert [l["error_code"] for l in logs if l["event"] == "flags_retry"] == ["transport_ReadTimeout"]


async def test_flag_timeouts_stay_within_the_budget_and_fail_closed(logs):
    kv = MemoryKV(FLAGS_ON)
    kv.delay_s = 10.0                                         # every attempt times out
    reader = FlagReader(kv, attempts=2, attempt_timeout_s=0.2, budget_s=0.7)
    t = time.monotonic()
    flag = await reader.booking(fresh=True)
    took = time.monotonic() - t
    assert not flag.enabled and flag.source == "unavailable" and kv.reads == 2
    assert took < 0.7 + 0.15, took                            # bounded by the budget, not 2 × kv_timeout
    (line,) = [l for l in logs if l["event"] == "flags_unavailable"]
    assert line["error_code"] == "transport_TotalTimeout" and line["attempts"] == 2


async def test_live_settings_bound_the_flag_read_inside_the_tool_timeout():
    s = make_settings()
    assert s.flag_attempts == 2 and s.flag_attempt_timeout_s == 2.5 and s.flag_budget_s == 5.0
    assert s.flag_attempts * s.flag_attempt_timeout_s <= s.flag_budget_s
    # phase two: fresh flag (with retries and backoff) then the bounded writes, with ≥ 1 s transport margin
    assert s.flag_budget_s + 0.1 + s.write_budget_s + 1.0 < s.mcp_tool_timeout_s


@pytest.mark.parametrize("reason", ["http_401", "http_403", "http_404", "not_json"])
async def test_non_transient_flag_errors_are_not_retried(reason):
    kv = ErrKV(reason)
    flag = await FlagReader(kv).booking(fresh=True)
    assert flag.source == "unavailable" and not flag.enabled and kv.reads == 1


async def test_first_flag_read_always_runs_even_with_a_tiny_budget():
    kv = MemoryKV(FLAGS_ON)
    assert (await FlagReader(kv, attempt_timeout_s=0.1, budget_s=0.1).booking(fresh=True)).enabled


@pytest.mark.parametrize("reason", ["transport_ConnectError", "transport_TotalTimeout", "http_429", "http_503"])
async def test_transient_flag_errors_are_retried(reason):
    kv = ErrKV(reason)
    flag = await FlagReader(kv, attempt_timeout_s=0.1, budget_s=0.5).booking(fresh=True)
    assert flag.source == "unavailable" and kv.reads == 2


async def test_failed_fresh_read_never_falls_back_to_a_cached_enabled_flag():
    kv = MemoryKV(FLAGS_ON)
    reader = FlagReader(kv, cache_s=300)
    assert (await reader.booking()).enabled                    # cached: enabled
    kv.fail = True
    flag = await reader.booking(fresh=True)
    assert not flag.enabled and flag.source == "unavailable"   # never the stale cached True


async def test_dv_reads_the_flag_once_without_retry():
    kv = MemoryKV(FLAGS_ON)
    kv.fail = True
    flag = await FlagReader(kv).booking(retry=False)
    assert flag.source == "unavailable" and kv.reads == 1


# ------------------------------------------------------------------ #32 temporary vs disabled, safe retry

def _service(kv: MemoryKV, ledger: Ledger, clock: Clock) -> StayMateService:
    return StayMateService(make_settings(), ledger, FlagReader(kv, attempt_timeout_s=0.1, budget_s=0.6),  # type: ignore[arg-type]
                           HotelInfoReader(kv), now=clock)


def _book_unless_replay_only(body):
    return {"status": "booking_disabled"} if body["replay_only"] else \
        {"status": "confirmed", "booking": BOOKING, "code_index": 0}


async def test_phase_two_with_unreadable_flag_is_temporary_books_nothing_and_can_be_retried(logs):
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    ledger = Ledger(book=_book_unless_replay_only)
    svc = _service(kv, ledger, clock)
    token = await prepare_booking(svc)
    clock.advance(10)
    kv.fail = True
    yes = {**BOOK, "confirmation_token": token, "caller_confirmed": True}
    r = await svc.create_booking(dict(yes), STATIC)
    assert r["status"] == "temporarily_unavailable" and r["retryable"] is True and r["data"] == {"reason":
                                                                                                "flag_unavailable"}
    assert ledger.calls[-1][1]["replay_only"] is True               # fail closed: the ledger may only replay
    assert "can't take new bookings" not in r["message"] and "try again" in r["message"]
    assert any(l["event"] == "booking_flag_unavailable" for l in logs)
    kv.fail = False                                                 # KV is back: same token, same answer → booked
    again = await svc.create_booking(dict(yes), STATIC)
    assert again["status"] == "confirmed" and ledger.calls[-1][1]["replay_only"] is False


async def test_phase_two_survives_one_slow_flag_read():
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    ledger = Ledger(book=_book_unless_replay_only)
    svc = _service(kv, ledger, clock)
    token = await prepare_booking(svc)
    clock.advance(10)
    kv.fail_next = 1                                                # the live failure, once
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmed" and ledger.calls[-1][1]["replay_only"] is False


async def test_phase_two_with_booking_switched_off_is_disabled_not_temporary():
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    ledger = Ledger(book=_book_unless_replay_only)
    svc = _service(kv, ledger, clock)
    token = await prepare_booking(svc)
    clock.advance(10)
    kv.data["config/flags"] = {"booking_enabled": False}
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert r["status"] == "booking_disabled" and ledger.calls[-1][1]["replay_only"] is True
    assert "front desk number?" in r["message"]                     # one bridge; the speak node apologises (#33)


async def test_phase_one_with_unreadable_flag_is_temporary():
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    kv.fail = True
    r = await _service(kv, Ledger(), clock).create_booking(dict(BOOK), STATIC)
    assert r["status"] == "temporarily_unavailable" and r["retryable"] is True and "confirmation_token" not in r["data"]


# ------------------------------------------------------------------ #33 one spoken turn per tool result

QUOTED = re.compile(r'Say exactly: "([^"]+)"')


@pytest.mark.parametrize("name", ["BOOK_DONE", "BOOK_DONE_NO_CODE", "BOOK_UNKNOWN", "BOOK_TROUBLE", "BOOK_OFF_CONFIRM",
                                  "CANCEL_ALREADY", "CANCEL_UNKNOWN", "CANCEL_TROUBLE", "BOOK_TEMP"])
def test_results_routed_on_the_next_turn_end_with_a_question(name):
    """The model speaks once after these results before the edge can fire, so what it says must end with a
    question: the caller's answer then moves the call on, instead of a silent wait."""
    (sentence,) = QUOTED.findall(getattr(svc_mod, name))
    assert sentence.endswith("?"), sentence


def test_phase_one_messages_carry_the_full_read_back_and_the_exact_question():
    msg = svc_mod.BOOK_PREPARED.format(readback="READBACK.", question=svc_mod.BOOK_QUESTION)
    assert QUOTED.findall(msg) == ["Here are the booking details: READBACK. Would you like me to confirm this booking?"]
    msg = svc_mod.CANCEL_PREPARED.format(readback="READBACK.", question=svc_mod.CANCEL_QUESTION)
    assert QUOTED.findall(msg) == ["Just to confirm, that's READBACK. Would you like me to cancel this booking now?"]
    assert svc_mod.BOOK_QUESTION == ac.BOOK_QUESTION and svc_mod.CANCEL_QUESTION == ac.CANCEL_QUESTION


@pytest.mark.parametrize("transfer", [True, False])
def test_nothing_is_said_twice_after_a_result(transfer):
    flow = ac.workflow(transfer=transfer)
    nodes = {n["id"]: n for n in flow["nodes"]}
    out = {}
    for e in flow["edges"]:
        out.setdefault(e["start_node_id"], []).append(e)
    # success: the result says "confirmed" (bridge), the speak node only the credentials
    assert "confirmed" not in nodes["booking_confirmed"]["message"].lower()
    assert "confirmed" not in nodes["booking_confirmed_no_code"]["message"].lower()
    # bridges end in a question answered by the speak node: no duplicate apology in that node pair
    for bridge, speak in (("BOOK_OFF_CONFIRM", "booking_unavailable"), ("BOOK_TROUBLE", "system_trouble")):
        assert "sorry" not in QUOTED.findall(getattr(svc_mod, bridge))[0].lower()
        assert "sorry" in nodes[speak]["message"].lower()
    # read-backs come from the result (said once); the speak nodes only repeat them on request
    targets = {(e["condition"].get("expression", {}).get("right", {}).get("value"), e["target"]["node_id"])
               for e in out["booking_collect"] + out["cancel_prepare"]}
    assert ("needs_confirmation", "booking_confirm") in targets and ("needs_confirmation", "cancel_confirm") in targets
    # cancellation success is said by the result, so its edge skips the speak node
    assert any(e["condition"] == ac.eq("cancel_status", "cancelled") and e["target"]["node_id"] == "anything_else"
               for e in out["cancel_confirm"])
    assert nodes["cancel_policy"]["message"].endswith("?")             # no silent wait before phase one
    assert len(flow["nodes"]) == (25 if transfer else 24)


def test_guests_are_asked_not_assumed():
    bc = " ".join(next(n for n in ac.workflow()["nodes"] if n["id"] == "booking_collect")["instructions"].split())
    assert "Never assume the number of guests" in bc and "ask for it before you check availability" in bc
    tools = asyncio.run(build_mcp(lambda: None).list_tools())  # type: ignore[arg-type]
    guests = next(t for t in tools if t.name == "check_room_availability").parameters["properties"]["guests"]
    assert "never assume" in guests["description"]


def test_model_follows_exact_result_text():
    assert "say exactly that text, word for word" in " ".join(ac.GLOBAL_INSTRUCTIONS.split())


# ------------------------------------------------------------------ owner's D-029 verification cases (2026-12-19)

def _say(message: str) -> str:
    (sentence,) = QUOTED.findall(message)
    return sentence


async def test_case2_expired_token_needs_a_fresh_read_back_and_yes():
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    ledger = Ledger(book=_book_unless_replay_only)
    svc = _service(kv, ledger, clock)
    old = await prepare_booking(svc)
    clock.advance(181)                                             # TTL 180 s
    r = await svc.create_booking({**BOOK, "confirmation_token": old, "caller_confirmed": True}, STATIC)
    assert r["status"] == "confirmation_invalid" and r["data"]["reason"] == "expired"
    assert "book" not in ledger.names() and _say(r["message"]).endswith("?")    # nothing written; asks to re-read
    first = await svc.create_booking(dict(BOOK), STATIC)                       # fresh phase one: new read-back
    assert first["status"] == "needs_confirmation" and first["data"]["confirmation_token"] != old
    assert _say(first["message"]).endswith(svc_mod.BOOK_QUESTION)
    clock.advance(10)
    yes = await svc.create_booking({**BOOK, "confirmation_token": first["data"]["confirmation_token"],
                                    "caller_confirmed": True}, STATIC)
    assert yes["status"] == "confirmed" and ledger.names().count("book") == 1


async def test_case3_committed_booking_is_recovered_even_while_the_flag_is_unreadable():
    """The write succeeded but its response was lost; on the retry KV is down. replay_only still returns it."""
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    ledger = Ledger(book={"status": "confirmed", "booking": BOOKING, "code_index": 0, "replayed": True})
    svc = _service(kv, ledger, clock)
    token = await prepare_booking(svc)
    clock.advance(10)
    kv.fail = True
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert ledger.calls[-1][1]["replay_only"] is True
    assert r["status"] == "confirmed" and r["data"]["replayed"] is True and len(r["data"]["verification_code"]) == 4


async def test_case3_lost_response_is_retried_with_the_identical_request():
    from function.staymate.ledger_client import LedgerUnavailable
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    answers = [LedgerUnavailable("ReadTimeout", ambiguous=True),
               {"status": "confirmed", "booking": BOOKING, "code_index": 0, "replayed": True}]

    def book(body):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    ledger = Ledger(book=book)
    svc = _service(kv, ledger, clock)
    token = await prepare_booking(svc)
    clock.advance(10)
    r = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    sent = [c[1] for c in ledger.calls if c[0] == "book"]
    assert r["status"] == "confirmed" and len(sent) == 2 and sent[0] == sent[1]   # same quote, code and token time


async def test_case4_every_answer_after_the_delayed_transition_ends_in_a_question():
    """The confirm step's result is spoken in that step before its edge fires on the caller's next turn (#33)."""
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    svc = _service(kv, Ledger(), clock)
    token = await prepare_booking(svc)
    no = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": False}, STATIC)
    assert no["status"] == "declined" and _say(no["message"]).endswith("?")
    token = await prepare_booking(svc)
    change = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": False,
                                       "wants_changes": True}, STATIC)
    assert change["status"] == "change_requested" and "Ask what the caller would like to change" in change["message"]
    token = await prepare_booking(svc)
    early = await svc.create_booking({**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert early["status"] == "needs_confirmation" and early["data"]["reason"] == "too_soon"   # stays in the step
    for status in ("sold_out", "quote_expired", "quote_not_found", "conflict"):
        clock.advance(10)
        r = await _service(kv, Ledger(book={"status": status}), clock).create_booking(
            {**BOOK, "confirmation_token": token, "caller_confirmed": True}, STATIC)
        assert r["status"] == status and _say(r["message"]).endswith("?"), status
    flow = ac.workflow(transfer=False)
    confirm = next(n for n in flow["nodes"] if n["id"] == "booking_confirm")["instructions"]
    for var in ("booking_readback", "booking_quote", "booking_guest_name", "booking_confirmation_token"):
        assert "{{" + var + "}}" in confirm, var          # the step can act on the reply without its own question


async def test_case4_cancel_decline_and_reconfirm_end_in_a_question():
    from tests.unit.test_confirmation import CANCEL, prepare_cancel
    kv, clock = MemoryKV(FLAGS_ON), Clock()
    svc = _service(kv, Ledger(), clock)
    token = await prepare_cancel(svc)
    no = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": False}, STATIC)
    assert no["status"] == "declined" and _say(no["message"]).endswith("?")
    token = await prepare_cancel(svc)
    clock.advance(181)
    late = await svc.cancel_booking({**CANCEL, "confirmation_token": token, "caller_confirmed": True}, STATIC)
    assert late["status"] == "confirmation_invalid" and _say(late["message"]).endswith("?")


@pytest.mark.parametrize("transfer", [True, False])
def test_case5_credentials_are_spoken_once_and_whatever_the_pen_answer(transfer):
    flow = ac.workflow(transfer=transfer)
    nodes = {n["id"]: n for n in flow["nodes"]}
    out = [e for e in flow["edges"] if e["start_node_id"] == "booking_confirm"]
    # The bridge carries no credentials; the speak node carries them once.
    assert "verification_code" not in svc_mod.BOOK_DONE and "reference is" not in svc_mod.BOOK_DONE
    speakers = [n["id"] for n in flow["nodes"] if n["type"] == "speak" and "{{verification_code_spoken}}" in
                n.get("message", "")]
    assert speakers == ["booking_confirmed"]
    # Any answer to "Do you have a pen ready?" (yes, no, wait, even bye) reaches the credentials: the edge is an
    # expression on the result, which takes precedence over LLM edges and does not depend on the answer.
    (edge,) = [e for e in out if e["target"]["node_id"] == "booking_confirmed"]
    assert edge["condition"] == ac.eq("booking_status", "confirmed")
    assert out.index(edge) < next(i for i, e in enumerate(out) if e["condition"]["type"] == "llm")
    # After them the call moves on and they are repeated only when the caller asks.
    assert [e["target"]["node_id"] for e in flow["edges"] if e["start_node_id"] == "booking_confirmed"] == \
        ["anything_else"]
    assert "If the caller asks you to repeat the booking reference" in nodes["anything_else"]["instructions"]
