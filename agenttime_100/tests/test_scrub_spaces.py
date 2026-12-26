"""The scrub on lines padded with spaces: it ends, and it takes out what the plainer pattern, which backtracks, took out.
"""
import random
import re
import time

from agenttime100 import scrub

PLAIN = re.compile(r"(?i)[ \t]*[,;]?[ \t]*\b" + scrub._LABELS + r"[ \t]*[:=]?[ \t]*[~≈]?[ \t]*\(?" + scrub._RM + r"\)?"
                   r"(?:[ \t]+(?:effort|period|window|session|interval|seconds?|minutes?|s)\b)?")


def test_the_faster_pattern_removes_the_same_text():
    rng = random.Random(1)
    parts = [" ", "  ", "\t", ",", ";", ":", "=", "~", "≈", "(", ")", "[removed]", "[removed]", "at", "started", "Started at",
             "end", "time", "took", "in", "for", "the full", "seconds", "s", "x", "12", "up to", "wall time", "\n", "."]
    changed = 0
    for _ in range(40000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(2, 12)))
        old = PLAIN.sub("", text)
        assert scrub._LABEL_SHELL.sub("", text) == old, repr(text)
        changed += old != text
    assert changed > 1000


def test_a_line_padded_with_thousands_of_spaces_ends():
    line = "DATE    = [removed]" + " " * 60 + "END" + " " * 2600 + "x"
    began = time.monotonic()
    assert scrub._LABEL_SHELL.sub("", line).endswith("x")
    assert time.monotonic() - began < 5
