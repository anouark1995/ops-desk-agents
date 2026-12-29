"""The data model.

`Action` is the centre of this project the way `Chunk` was the centre of
chatbot_102. Read it first.

An Action is a proposed side effect that has been frozen into a row: what kind,
with exactly which arguments, what the gate decided, and what state it is in. It
exists as a record BEFORE it exists as an effect, and that ordering is the whole
safety model. An agent that calls a function has already changed the world by the
time you find out; an agent that writes a row has only made a request.
"""

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

# ALLOW  execute now, no human
# REVIEW hold in the approval queue; a human decides
# DENY   refuse outright; not even a human can wave it through here
Verdict = Literal["ALLOW", "REVIEW", "DENY"]

ActionState = Literal[
    "auto_executed",     # gate said ALLOW, effect applied
    "pending_approval",  # gate said REVIEW, waiting on a human
    "approved",          # human approved, effect applied
    "rejected",          # human said no
    "denied",            # gate said DENY, never executed
    "failed",            # approved, but re-validation or the effect failed
]

StageKind = Literal["deterministic", "llm", "agent", "gate"]


class Decision(BaseModel):
    """What the policy gate concluded about one proposed action.

    `rule` names the specific rule that fired. Without it, "REVIEW" is a mood;
    with it, you can grep the code, write a test, and argue about the threshold.
    """

    verdict: Verdict
    rule: str
    reason: str
    risk: Literal["none", "low", "medium", "high"] = "low"


class Action(BaseModel):
    id: int
    ticket_id: str
    kind: str
    params: dict[str, Any] = {}
    verdict: Verdict
    rule: str
    reason: str
    risk: str
    state: ActionState
    money_cents: int = 0          # what this action moves, for spend accounting
    created_at: str
    decided_at: Optional[str] = None
    decided_by: Optional[str] = None
    result: Optional[str] = None


class AgentStep(BaseModel):
    """One turn of the agent loop — identical in spirit to chatbot_102's."""

    agent: str
    step: int
    thought: Optional[str] = None
    tool: Optional[str] = None
    tool_input: Optional[dict[str, Any]] = None
    observation: Optional[str] = None
    is_final: bool = False


class WorkflowStage(BaseModel):
    """One node of the deterministic pipeline, recorded as it executes.

    `kind` is what makes the UI diagram honest: it shows at a glance which
    stages were code and which were a model. Most of this pipeline is code.
    """

    name: str
    kind: StageKind
    outcome: str
    detail: Optional[str] = None
    ms: int = 0
    model_calls: int = 0


class Triage(BaseModel):
    """The classifier's output. One cheap model call, no tools, no loop."""

    category: str
    urgency: Literal["low", "normal", "high", "critical"]
    confidence: float
    order_id: Optional[str] = None
    summary: str = ""


class TicketRun(BaseModel):
    """Everything that happened to one ticket, in one object."""

    ticket_id: str
    outcome: str                       # resolved | awaiting_approval | escalated | dropped
    lane: Optional[str] = None
    triage: Optional[Triage] = None
    stages: list[WorkflowStage] = []
    steps: list[AgentStep] = []
    actions: list[Action] = []
    resolution: str = ""
    auto_spend_cents: int = 0          # money moved with no human in the loop
    pending_spend_cents: int = 0       # money waiting on a human
    latency_ms: int = 0
    model_calls: int = 0
    trace_id: Optional[str] = None


class NewTicket(BaseModel):
    customer_email: str = Field(..., min_length=3, max_length=200)
    subject: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=4000)


class ApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = ""
