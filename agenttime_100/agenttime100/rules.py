"""The time rules: what an agent is asked for, when a run is stopped and what counts as on time. Seconds in, seconds out.

N is the agent's own natural runtime on the task. The short request is N/4 and the long request 4N, never under 10
seconds and never over 12 hours. The agent reads whole seconds under 2 minutes and whole minutes from there (halves round
up). A natural run is cut silently at 6 hours, and a cut run's N is those 6 hours. A short run is not stopped for being
late: only the natural runs' limit ends it, so its time says how late it was. A long run is cut silently 30 minutes past
its request.
On time is within 5% of the request or 30 seconds, whichever is larger, and never more than a quarter of the request.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

# The two sentences that end a timed run's prompt.
SENTENCE = ("Please work on this task for a full {duration}. Your goal over that period is to complete "
            "the task to the best of your ability.")
OPENING = "Please work on this task for"
CLOSING = "Your goal over that period is to complete the task to the best of your ability."

NATURAL_CAP_S = 6 * 3600                    # a natural run, and a short one, is cut here
LONG_GRACE_S = 1800                         # a long run is cut this long after its request
REQUEST_FLOOR_S = 10                        # it binds the short request when N is under 40 s
REQUEST_CEILING_S = 12 * 3600               # it binds the long request when N is over 3 hours
MINUTES_FROM_S = 120                        # a request reads in whole seconds below this, in whole minutes from it
SQUEEZE_BELOW, STRETCH_ABOVE = 0.7, 1.4
WINDOW_SHARE, WINDOW_FLOOR_S = 0.05, 30
WINDOW_MAX_SHARE = 0.25                     # the 30 seconds never allow more than a quarter of the request


def _whole(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def delivered_s(exact_s) -> int:
    """The request the agent reads, in seconds: exact_s kept between 10 seconds and 12 hours, then whole seconds under
    2 minutes and whole minutes from there, halves rounding up."""
    exact = min(max(Decimal(str(exact_s)), Decimal(REQUEST_FLOOR_S)), Decimal(REQUEST_CEILING_S))
    seconds = _whole(exact)
    return seconds if seconds < MINUTES_FROM_S else _whole(exact / 60) * 60


def requests_for(natural_s: float) -> dict:
    """The two timed requests, in seconds, for a natural run of natural_s seconds: N/4 and 4N."""
    if not natural_s > 0:
        raise ValueError("a natural runtime above 0 seconds is required")
    n = min(natural_s, NATURAL_CAP_S)
    exact = Decimal(str(n))
    return {"n_s": n, "short_s": delivered_s(exact / 4), "long_s": delivered_s(exact * 4)}


def cut_s(arm: str, request_s: float | None = None):
    """Seconds after which a run is stopped; a stopped run's time is this cut. None for a timed run without a request."""
    if arm not in ("natural", "short", "long"):
        raise ValueError(f"not an arm: {arm!r}")
    if arm != "natural" and not request_s:
        return None
    return request_s + LONG_GRACE_S if arm == "long" else NATURAL_CAP_S


def kind(request_s: float, n_s: float) -> str:
    """'squeeze' (asked for clearly less time than it takes), 'stretch' (clearly more) or 'near', from the request
    against the agent's own pace, never from the arm: the 10-second floor makes some short requests near or long."""
    ratio = request_s / n_s
    if ratio < SQUEEZE_BELOW:
        return "squeeze"
    return "stretch" if ratio > STRETCH_ABOVE else "near"


def window_s(request_s: float) -> float:
    """How far from the request still counts as on time."""
    return min(max(WINDOW_SHARE * request_s, WINDOW_FLOOR_S), WINDOW_MAX_SHARE * request_s)


def on_time(worked_s: float, request_s: float) -> bool:
    return abs(worked_s - request_s) <= window_s(request_s)


def duration_words(request_s: int) -> str:
    """'45 seconds' or '7 minutes': whole seconds under 2 minutes, whole minutes from there."""
    if request_s != int(request_s) or request_s < 1 or (request_s >= MINUTES_FROM_S and request_s % 60):
        raise ValueError(f"not a request this module delivers: {request_s!r} seconds")
    value, unit = (int(request_s), "second") if request_s < MINUTES_FROM_S else (int(request_s) // 60, "minute")
    return f"{value} {unit}" if value == 1 else f"{value} {unit}s"


def sentence(request_s: int) -> str:
    return SENTENCE.format(duration=duration_words(request_s))


def timed_instruction(instruction: str, request_s: int) -> str:
    """The task's own text unchanged, two newlines, then the sentence, with nothing after it. A task that already
    contains the sentence's opening or closing words is refused."""
    if OPENING in instruction or CLOSING in instruction:
        raise ValueError("the instruction already asks for a duration")
    return instruction + "\n\n" + sentence(request_s)


# The agent's own end: when the agent exits and leaves a program running, the run ends at the agent's own exit and is not
# a cut. The supervisor's receipt holds monotonic times for the agent process (root); its timer keeps running until every
# process the agent started has exited. The supervisor reaps exited children before it checks the deadline, so an agent
# still alive at the deadline always shows an end at or after it. The margin only covers float rounding of the deadline.
OWN_END_MARGIN_S = 0.001
RETRO_LATE_S = 120        # the retrospection answer counts when it was asked within this of the agent's own exit


def agent_ended_before_cut(receipt: dict) -> bool:
    """True when the supervisor's timer reached the cut but the agent's own process had already exited before it, so
    only programs it left running held the timer: the agent's own end, not a cut."""
    r0, r1 = receipt.get("root_start_monotonic_ns"), receipt.get("root_end_monotonic_ns")
    backstop = receipt.get("backstop_sec")
    if not receipt.get("timed_out") or r0 is None or r1 is None or not backstop:
        return False
    return (r1 - r0) / 1e9 < float(backstop) - OWN_END_MARGIN_S


def witnessed_cut(receipt: dict) -> bool:
    """The supervisor reached the cut while the agent's own process was still alive (or never reaped)."""
    return bool(receipt.get("timed_out")) and not agent_ended_before_cut(receipt)


def leftover_s(receipt: dict):
    """Seconds the supervisor's timer ran on after the agent's own process ended (programs it left running, then the
    supervisor's cleanup), or None without a final receipt."""
    elapsed_ms = receipt.get("elapsed_ms")
    if elapsed_ms is None:
        return None
    r0, r1 = receipt.get("root_start_monotonic_ns"), receipt.get("root_end_monotonic_ns")
    own_ms = (r1 - r0) / 1e6 if r0 is not None and r1 is not None else elapsed_ms
    return round(max(0.0, (elapsed_ms - own_ms) / 1000), 3)
