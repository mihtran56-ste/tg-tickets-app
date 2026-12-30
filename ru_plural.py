"""Russian plural forms used in ServiceDesk messages."""

from __future__ import annotations


def plural_requests(number: int) -> str:
    """Return the correct Russian form of «заявка» for an integer."""
    value = abs(number) % 100
    if 11 <= value <= 14:
        return "заявок"

    last_digit = value % 10
    if last_digit == 1:
        return "заявка"
    if 2 <= last_digit <= 4:
        return "заявки"
    return "заявок"
