"""What the four mock biller services share: configuration, latency, money.

Each biller is its own process and its own container, started by
docker-compose.yml, because the brief asks for a Dockerfile per runnable
component and a compose file that starts the application, the database and the
mock billers. The other half of that pair is src/billers/remote.py: the adapters
that speak to these services over HTTP.

Nothing here imports src/. A biller service is the biller's side of the wire and
has to be able to run with the application absent: the same image, pointed at a
real biller's address instead of this mock, is what an integration would look
like.

Configuration, per service:

  MOCK_BILLER_PORT   the port to listen on (each module has its own default)
  MOCK_<NAME>_MODE   normal, or the failure mode that biller offers
  MOCK_<NAME>_*      that biller's own timings and directories
"""

from __future__ import annotations

import hashlib
import os
from decimal import Decimal

PORT_ENV = "MOCK_BILLER_PORT"
MONEY_PLACES = Decimal("0.01")


def mode_from(env_var: str, allowed: tuple[str, ...], default: str = "normal") -> str:
    """The mode this service runs in, refused loudly when it is not one of ours."""
    chosen = (os.environ.get(env_var) or default).strip().lower()
    if chosen not in allowed:
        raise ValueError(f"unknown mode {chosen!r} in {env_var}; expected one of {', '.join(allowed)}")
    return chosen


def seconds_from(env_var: str, default: float) -> float:
    """A duration from the environment, in seconds. Never negative."""
    raw = (os.environ.get(env_var) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{env_var} must be a number of seconds, not {raw!r}") from None
    if value < 0:
        raise ValueError(f"{env_var} must not be negative, not {value}")
    return value


def port_from_env(default: int) -> int:
    """The port to listen on: the environment's, or this service's own default."""
    raw = (os.environ.get(PORT_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{PORT_ENV} must be a whole port number, not {raw!r}") from None
    if not 1 <= value <= 65535:
        raise ValueError(f"{PORT_ENV} must be between 1 and 65535, not {value}")
    return value


def tail_of(account: str) -> int:
    """Last two digits of an account, so a bill is fixed per account and assertable.

    The same rule the in-process fakes use, so the two transports quote the same
    bill for the same meter.
    """
    digits = "".join(character for character in account if character.isdigit())
    return int(digits[-2:]) if digits else 0


def deterministic_reference(prefix: str, reference: str) -> str:
    """The biller's own reference for one of our references: same input, same output.

    Same algorithm as src/billers/common.py, which is what makes the biller's
    reference identical whichever transport asked for it.
    """
    digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()[:10].upper()
    return f"{prefix}{digest}"


def money(amount: Decimal | str) -> str:
    """An exact amount as the two-decimal string that travels on the wire."""
    return format(Decimal(amount).quantize(MONEY_PLACES), "f")


def run(app, default_port: int) -> None:
    """Serve one biller until it is stopped. The process's whole job.

    Logging is configured here so the biller's own lines - the callback it posted,
    the batch it settled - are in `docker compose logs topupnet` next to uvicorn's
    access log, which is where somebody watching a payment needs them.
    """
    import logging

    import uvicorn

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    uvicorn.run(app, host="0.0.0.0", port=port_from_env(default_port), log_level="info")
