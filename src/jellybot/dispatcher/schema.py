"""Structured response Hermes returns for a dispatched event (via the skill's `respond` command).

`confidence` is a coarse enum ("low" | "medium" | "high") rather than a float: a local model's numeric
probabilities are not calibrated, and the owner only needs a coarse signal. The schema is strict (unknown
fields are rejected) and `validate_for_event()` binds a response to the stored event: the event must exist,
must have been offered to Hermes, `request_id` must match the event's request, `suggested_action` must be one
of the event's permitted actions (or "none") and a `proposal_id` must be a Hermes proposal for the same request.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..db import Repo
from ..models import EventCode, EventDelivery
from .events import PERMITTED_ACTIONS

EVENT_ID_PATTERN = r"^E[0-9a-f]{8,32}$"
REQUEST_ID_PATTERN = r"^R[0-9]{1,10}$"
PROPOSAL_ID_PATTERN = r"^[0-9a-f]{8,32}$"

Confidence = Literal["low", "medium", "high"]


class HermesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_id: str = Field(pattern=EVENT_ID_PATTERN)
    request_id: str | None = Field(default=None, pattern=REQUEST_ID_PATTERN)
    summary: str = Field(min_length=1, max_length=1000)
    diagnosis: str = Field(min_length=1, max_length=2000)
    confidence: Confidence
    suggested_action: str = Field(pattern=r"^[a-z_]{1,40}$")
    owner_question: str | None = Field(default=None, max_length=500)
    proposal_id: str | None = Field(default=None, pattern=PROPOSAL_ID_PATTERN)


class ResponseRejected(Exception):
    def __init__(self, reason: str, status: int = 422):
        super().__init__(reason)
        self.reason = reason
        self.status = status


# Responses are accepted for events that were (or may have been) offered to Hermes.
_ACCEPTING = frozenset({EventDelivery.QUEUED, EventDelivery.DISPATCHED, EventDelivery.FALLBACK_SENT,
                        EventDelivery.FAILED})


def permitted_actions(code: str) -> list[str]:
    try:
        return list(PERMITTED_ACTIONS[EventCode(code)])
    except ValueError:
        return []


async def validate_for_event(resp: HermesResponse, repo: Repo) -> dict:
    """Check `resp` against the stored event; returns the event row. Raises ResponseRejected."""
    event = await repo.get_event(resp.event_id)
    if event is None:
        raise ResponseRejected("unknown event_id", 404)
    delivery = EventDelivery(event["delivery"])
    if delivery is EventDelivery.ANSWERED:
        raise ResponseRejected("event already answered", 409)
    if delivery not in _ACCEPTING:
        raise ResponseRejected(f"event is {delivery.value}; no response expected", 409)
    expected_rid: str | None = None
    if event["request_id"] is not None:
        req = await repo.get(event["request_id"])
        expected_rid = req.public_id if req else None
    if resp.request_id != expected_rid:
        raise ResponseRejected("request_id does not match the event")
    allowed = permitted_actions(event["code"])
    if resp.suggested_action != "none" and resp.suggested_action not in allowed:
        raise ResponseRejected(f"suggested_action must be one of {allowed + ['none']}")
    if resp.proposal_id is not None:
        appr = await repo.get_approval(resp.proposal_id)
        if appr is None or appr["proposed_by"] != "hermes" or appr["request_id"] != event["request_id"]:
            raise ResponseRejected("proposal_id is not a Hermes proposal for this request")
    return event


def event_payload(event: dict) -> dict:
    try:
        p = json.loads(event["payload"])
    except (TypeError, ValueError):
        return {}
    return p if isinstance(p, dict) else {}
