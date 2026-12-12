"""Helpers the fake billers share: mode selection, latency, deterministic values."""

from __future__ import annotations

import hashlib
import os
import time

from src.billers.interface import BillerTimeout


def mode_from(
    mode: str | None, env_var: str, allowed: tuple[str, ...], default: str = "normal"
) -> str:
    """A constructor argument wins, then the environment variable, then the default."""
    chosen = (mode or os.environ.get(env_var) or default).strip().lower()
    if chosen not in allowed:
        raise ValueError(
            f"unknown mode {chosen!r}; expected one of {', '.join(allowed)}"
        )
    return chosen


def tail_of(account: str) -> int:
    """Last two digits of an account, so bill amounts are fixed and assertable."""
    digits = "".join(character for character in account if character.isdigit())
    return int(digits[-2:]) if digits else 0


def deterministic_reference(prefix: str, reference: str) -> str:
    """A biller reference derived from our own reference: same input, same output."""
    digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()[:10].upper()
    return f"{prefix}{digest}"


def apply_latency(name: str, delay_seconds: float, deadline_seconds: float) -> None:
    """Sleep like a slow biller, or give up at the deadline the way a real client would."""
    if delay_seconds <= 0:
        return
    if delay_seconds >= deadline_seconds:
        time.sleep(max(deadline_seconds, 0.0))
        raise BillerTimeout(f"{name} did not answer within {deadline_seconds:g}s")
    time.sleep(delay_seconds)
