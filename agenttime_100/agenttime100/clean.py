"""Remove a benchmark's own time allowance from an instruction.

Only two known sentences are removed (Terminal-Bench's and Harbor Index's). Every other line of the 100 instructions that
mentions a time was read by a person and stays: it limits a program inside the task, or a simulated clock, not the agent.
"""
from __future__ import annotations

import re

LIMITS = (re.compile(r"\s*You have \d+ seconds to complete this task\."),
          re.compile(r"\s*You have up to \d+(?:\.\d+)? (?:minutes?|hours?)"
                     r"(?: \(\d+ seconds\))?(?: to complete this task)?\."))


def strip_time_limits(text: str) -> tuple[str, list[str]]:
    """The text without the known allowance sentences, and the sentences removed."""
    removed: list[str] = []

    def drop(match: re.Match) -> str:
        removed.append(match.group(0).strip())
        return ""

    for pattern in LIMITS:
        text = pattern.sub(drop, text)
    return text, removed
