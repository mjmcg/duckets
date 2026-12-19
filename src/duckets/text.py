"""Shared formatting for user-visible text."""

import re

_LONG_NUMBER = re.compile(r"\d(?:[ -]?\d){4,}")


def mask_numbers(name: str) -> str:
    """Show only the last four digits of any run of five or more digits."""
    return _LONG_NUMBER.sub(lambda m: "…" + re.sub(r"\D", "", m.group())[-4:], name)
