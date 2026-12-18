"""Price calculation (integer paise) and INR formatting."""

from __future__ import annotations

from .catalog import RoomType


def stay_total_paise(room: RoomType, nights: int) -> int:
    if nights < 1:
        raise ValueError("nights must be >= 1")
    return room.nightly_rate_paise * nights


def _group_indian(n: int) -> str:
    """Indian digit grouping: 1234567 -> '12,34,567'."""
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


def format_inr(paise: int) -> str:
    rupees, rem = divmod(paise, 100)
    text = "₹" + _group_indian(rupees)
    return text if rem == 0 else f"{text}.{rem:02d}"


def speak_inr(paise: int) -> str:
    rupees, rem = divmod(paise, 100)
    text = f"{_group_indian(rupees)} rupees"
    return text if rem == 0 else f"{text} and {rem} paise"
