"""FastMCP server with the five StayMate tools (stateless Streamable HTTP, JSON responses).

Authentication happens in the ASGI router before a request reaches FastMCP; the router stores the
AuthContext in `scope["state"]["staymate_auth"]`, which tools read via `get_http_request()`.
"""

from __future__ import annotations

from typing import Annotated, Any, Awaitable, Callable, Literal, Optional

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_context, get_http_request
from pydantic import Field

from .auth import AuthContext
from .models import envelope
from .obs import Timer, log
from .security import new_trace_id
from .service import StayMateService

AUTH_STATE_KEY = "staymate_auth"

INSTRUCTIONS = (
    "Tools for StayMate Grand Hotel's phone receptionist. Every tool returns {ok, status, message, data, "
    "retryable}. Speak `message` naturally; never claim a booking or cancellation succeeded unless the tool "
    "returned status 'confirmed' or 'cancelled'. Dates are YYYY-MM-DD in the hotel's timezone (Asia/Kolkata)."
)

Handler = Callable[[StayMateService, AuthContext], Awaitable[dict[str, Any]]]


def _auth() -> AuthContext | None:
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    state = request.scope.get("state") or {}
    ctx = state.get(AUTH_STATE_KEY)
    return ctx if isinstance(ctx, AuthContext) else None


def _conversation_id() -> str | None:
    """Telnyx sends the conversation id in each tools/call request's `params._meta.telnyx_conversation_id`.
    Logged with every tool call so a call in the Portal can be matched to these logs. Never raises."""
    try:
        rc = get_context().request_context
        meta = getattr(rc, "meta", None) if rc is not None else None
        if meta is None:
            return None
        value = meta.get("telnyx_conversation_id") if isinstance(meta, dict) else (
            getattr(meta, "telnyx_conversation_id", None) or (getattr(meta, "model_extra", None) or {}).get(
                "telnyx_conversation_id"))
        return str(value)[:64] if value else None
    except Exception:  # noqa: BLE001 - correlation only; never affects the tool
        return None


def build_mcp(get_service: Callable[[], StayMateService]) -> FastMCP:
    mcp = FastMCP("StayMate Grand Hotel", instructions=INSTRUCTIONS, mask_error_details=True)

    async def run(tool: str, handler: Handler) -> dict[str, Any]:
        auth = _auth()
        if auth is None:  # defense in depth: the router already rejected unauthenticated requests
            return envelope("error", "Not authorized.", trace_id=new_trace_id())
        t = Timer()
        conv = _conversation_id()
        try:
            result = await handler(get_service(), auth)
        except Exception as e:  # never leak internals to the model
            log("tool_call", "error", tool=tool, status="error", error_code=type(e).__name__,
                trace_id=auth.trace_id, call_ref=auth.call_ref, conversation_id=conv, auth_mode=auth.mode,
                latency_ms=t.ms())
            return envelope("error", "Something went wrong on our side.", trace_id=auth.trace_id, retryable=True)
        log("tool_call", tool=tool, status=result["status"], trace_id=auth.trace_id, call_ref=auth.call_ref,
            conversation_id=conv, auth_mode=auth.mode, latency_ms=t.ms())
        return result

    @mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": False})
    async def check_room_availability(
        check_in: Annotated[str, Field(description="Check-in date, YYYY-MM-DD")],
        check_out: Annotated[str, Field(description="Check-out date, YYYY-MM-DD (the morning the guest leaves)")],
        guests: Annotated[int, Field(description="Number of guests in the room, 1-4, as the caller said it. If the "
                                               "caller has not said it, ask first: never assume", ge=1, le=4)],
        room_type: Annotated[Optional[Literal["standard", "deluxe", "suite"]],
                             Field(description="Preferred room type, or omit for all")] = None,
    ) -> dict[str, Any]:
        """Check availability and price for a stay. Returns options, each with a quote_id valid for 10
        minutes. Quotes do not hold the room."""
        args = {"check_in": check_in, "check_out": check_out, "guests": guests, "room_type": room_type}
        return await run("check_room_availability", lambda s, a: s.check_room_availability(args, a))

    @mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": True})
    async def create_booking(
        quote_id: Annotated[str, Field(description="quote_id of the option the caller chose")],
        guest_name: Annotated[str, Field(description="Guest's full name")],
        confirmation_token: Annotated[Optional[str], Field(
            description="Omit on the first call. On the answer to the confirmation question, pass the "
                        "confirmation_token from the first call's result")] = None,
        caller_confirmed: Annotated[bool, Field(description="With the confirmation_token: true only after a clear "
                                                            "yes to the confirmation question; false when the "
                                                            "caller says no")] = False,
        wants_changes: Annotated[bool, Field(description="With the confirmation_token and caller_confirmed false: "
                                                         "true if the caller wants to change the details")] = False,
    ) -> dict[str, Any]:
        """Two steps. First call (no confirmation_token): books nothing; returns needs_confirmation with the exact
        read-back and question to say. Second call, with the confirmation_token:
        caller_confirmed true after a clear yes books it (safe to retry: returns the same booking);
        caller_confirmed false records a no (declined, or change_requested with wants_changes) and the token
        can no longer be used. A yes to a name spelling is not a booking confirmation. When a result's message
        says Say exactly, say exactly that."""
        args = {"quote_id": quote_id, "guest_name": guest_name, "caller_confirmed": caller_confirmed,
                "confirmation_token": confirmation_token, "wants_changes": wants_changes}
        return await run("create_booking", lambda s, a: s.create_booking(args, a))

    @mcp.tool(annotations={"readOnlyHint": False})
    async def get_booking_details(
        reference: Annotated[str, Field(description="Booking reference: six digits, e.g. 583729 (older bookings: "
                                                    "SM followed by six letters and digits)")],
        verification_code: Annotated[str, Field(description="Verification code: four digits (six for older "
                                                            "bookings)")],
    ) -> dict[str, Any]:
        """Look up an existing booking. Requires both the reference and the verification code; there is no other
        way to find a booking."""
        args = {"reference": reference, "verification_code": verification_code}
        return await run("get_booking_details", lambda s, a: s.get_booking_details(args, a))

    @mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True})
    async def cancel_booking(
        reference: Annotated[str, Field(description="Booking reference (six digits; older bookings: SM + six)")],
        verification_code: Annotated[str, Field(description="Verification code (four digits; older: six)")],
        confirmation_token: Annotated[Optional[str], Field(
            description="Omit on the first call. On the answer to the cancellation question, pass the "
                        "confirmation_token from the first call's result")] = None,
        caller_confirmed: Annotated[bool, Field(description="With the confirmation_token: true only after a clear "
                                                            "yes to cancelling; false when the caller says no")] = False,
    ) -> dict[str, Any]:
        """Two steps. First call (no confirmation_token): cancels nothing; checks the reference and code and
        returns needs_confirmation with the exact read-back and question to say. Second call, with the
        confirmation_token: caller_confirmed true after a clear yes cancels it (safe to retry); caller_confirmed
        false records a no (declined: nothing changes) and the token can no longer be used."""
        args = {"reference": reference, "verification_code": verification_code, "caller_confirmed": caller_confirmed,
                "confirmation_token": confirmation_token}
        return await run("cancel_booking", lambda s, a: s.cancel_booking(args, a))

    @mcp.tool(annotations={"readOnlyHint": True})
    async def get_hotel_information(
        topic: Annotated[Literal["check_in_out", "cancellation", "amenities", "dining", "parking", "wifi", "pets",
                                 "location", "contact", "accessibility", "rooms"],
                         Field(description="Topic of the question")],
    ) -> dict[str, Any]:
        """Hotel facts: times, policies, amenities, dining, parking, Wi-Fi, pets, location, contact, rooms."""
        return await run("get_hotel_information", lambda s, a: s.get_hotel_information({"topic": topic}, a))

    return mcp
