"""Agents over HTTP: the row commission and agent cash top-ups need.

US-19 pays an agent 40% of every fee into the agent's own wallet, and US-05 lets
an agent hand a customer cash out of that wallet. Both need an `agents` row and an
`AGENT` wallet, and there was no route that made either: a demo inserted them with
psql. This is that route, and it answers with the wallet id the next two steps
need.

The route is thin, as everywhere else: the two rows, their transaction and the
audit record are `accounts.create_agent`.
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter

from src.api.deps import Connection
from src.api.schemas import AgentIn, AgentOut
from src.core import audit
from src.core.accounts import create_agent

router = APIRouter(prefix="/agents", tags=["agents"])


@router.post("", status_code=201, response_model=AgentOut)
def create(payload: AgentIn, conn: psycopg.Connection = Connection) -> AgentOut:
    """Create an agent and the wallet its commission lands in (US-19, US-05).

    409 when the phone number already belongs to an agent. The actor is the id the
    body claims, recorded as a claim (docs/api-gaps.md, gap 1).
    """
    agent = create_agent(
        conn,
        name=payload.name,
        phone=payload.phone,
        reason=payload.reason,
        actor=audit.Actor.admin(payload.actor_id),
    )
    return AgentOut.model_validate(agent)
