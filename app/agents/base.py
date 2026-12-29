"""The agent loop. Deliberately almost identical to chatbot_102's.

    while steps remain:
        ask the model what to do next
        if it asked for a tool:  run it, append the result, loop
        if it gave an answer:    stop

If you have read chatbot_102/app/agents/base.py, you have read most of this
file, and that is the point worth taking away: going from a retrieval agent to
an agent that spends money changes NOTHING about the loop. The loop does not
know what a refund is. All the safety lives in what is in the tool registry
(app/agents/support.py) and in what each tool does before it acts
(app/policy.py).

That is the honest answer to "how do I make my agent safe?" — you do not make
the loop safe. You make the loop's reach small and its actions reviewable.

One genuine addition over chatbot_102: `Tool.writes`. It marks a tool as
side-effecting, which the UI uses to colour the trace and, more importantly,
which `render_tools` uses to tell the model which of its tools change the world.
A model that knows which calls are reversible plans better.
"""

import json
from dataclasses import dataclass
from typing import Callable

from langfuse import get_client, observe

from app.client import get_openai_client
from app.config import get_settings
from app.schemas import AgentStep


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, str]
    run: Callable[..., str]
    writes: bool = False      # does calling this change the world?

    def render(self) -> str:
        params = "\n".join(f"      - {k}: {v}" for k, v in self.parameters.items()) or "      (none)"
        tag = "  [CHANGES THE WORLD - goes through the policy gate]" if self.writes else "  [read-only]"
        return f"  {self.name}{tag}\n    {self.description}\n    parameters:\n{params}"


def render_tools(tools: dict[str, Tool]) -> str:
    return "\n\n".join(tool.render() for tool in tools.values())


def _schema(tool_names: list[str]) -> dict:
    """The reply contract. `tool_input` is a JSON-encoded STRING for the same
    reason as in chatbot_102: strict schema mode wants every property declared
    up front, and each tool takes different arguments."""
    return {
        "type": "object",
        "properties": {
            "thought": {"type": "string", "description": "One sentence: what you are doing and why."},
            "tool": {"type": ["string", "null"], "enum": [*tool_names, None]},
            "tool_input": {"type": ["string", "null"], "description": "JSON-encoded arguments object."},
            "answer": {
                "type": ["string", "null"],
                "description": "Your final internal summary for the ops team, or null if calling a tool.",
            },
            "resolved": {
                "type": ["boolean", "null"],
                "description": (
                    "When answering: true if the customer's problem is fully handled, false if "
                    "anything is still outstanding (waiting on approval, escalated, or refused)."
                ),
            },
        },
        "required": ["thought", "tool", "tool_input", "answer", "resolved"],
        "additionalProperties": False,
    }


def _parse_args(raw: str | None, tool: "Tool | None" = None) -> dict:
    """Turn the model's `tool_input` into keyword arguments, liberally.

    Same forgiveness as chatbot_102 — accept an object, a double-encoded object,
    or a bare scalar bound to the first parameter — with one extra rule that
    matters far more here than it did there: coerce money to int. A model that
    sends `"amount_cents": "2350"` or `23.50` must not reach the gate with a
    string, because `"2350" > 5000` raises in Python 3 and a float refund is a
    rounding bug waiting to happen. Normalise at the boundary, so the gate only
    ever compares integers.
    """
    if raw is None:
        return {}

    parsed: object = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = text

    if isinstance(parsed, str):
        try:
            inner = json.loads(parsed)
            if isinstance(inner, dict):
                parsed = inner
        except json.JSONDecodeError:
            pass

    if isinstance(parsed, dict):
        return _coerce(parsed)

    if tool and tool.parameters:
        return _coerce({next(iter(tool.parameters)): parsed})
    return {}


def _coerce(args: dict) -> dict:
    out = dict(args)
    for key in ("amount_cents",):
        if key in out and out[key] is not None:
            try:
                out[key] = int(round(float(out[key])))
            except (TypeError, ValueError):
                pass   # leave it; the gate will DENY it as non-positive
    if "order_id" in out and out["order_id"] is not None:
        out["order_id"] = str(out["order_id"]).strip().upper()
    return out


def execute(tools: dict[str, Tool], name: str, arguments: dict) -> str:
    """Run a tool. Every failure comes back as readable text, never an exception."""
    tool = tools.get(name)
    if tool is None:
        return f"Error: no tool named {name!r}. Available: {', '.join(tools)}."
    try:
        return tool.run(**arguments)
    except TypeError as exc:
        return f"Error: bad arguments for {name}: {exc}. Expected keys: {list(tool.parameters)}."
    except Exception as exc:  # noqa: BLE001
        return f"Error running {name}: {type(exc).__name__}: {exc}"


@dataclass
class AgentRun:
    answer: str
    resolved: bool
    steps: list[AgentStep]
    model_calls: int


def run_agent(
    *,
    agent_name: str,
    model: str,
    system_prompt: str,
    task: str,
    tools: dict[str, Tool],
    max_steps: int,
) -> AgentRun:
    """Drive one agent to a final answer."""
    client = get_client()
    tool_names = list(tools)
    schema = _schema(tool_names)

    # The tool catalogue goes in the PROMPT, as text. The JSON schema's enum
    # constrains which names are legal, but an enum carries no descriptions and
    # no parameter names — a model that can only see `["issue_refund", ...]` has
    # to guess what arguments to send, and it guesses badly. (chatbot_102 has
    # this exact gap: it defines render_tools and never calls it, which is why
    # its _parse_args needs to be so forgiving about malformed arguments.)
    messages: list[dict] = [
        {"role": "system", "content": f"{system_prompt}\n\nYour tools:\n\n{render_tools(tools)}"},
        {"role": "user", "content": task},
    ]
    steps: list[AgentStep] = []
    model_calls = 0
    answer, resolved = "", False

    @observe(name=f"{agent_name}_decide", as_type="generation")
    def decide() -> dict:
        """One model call. Returns a decision dict, never raises.

        Structured outputs can come back EMPTY when reasoning tokens eat the
        whole budget. Try once, retry with more room, then degrade to a terminal
        decision rather than taking the run down — an agent that gives up
        cleanly beats one that raises, and here it also means an agent that
        stops rather than one that retries a refund.
        """
        for budget in (6000, 12000):
            completion = get_openai_client().chat.completions.create(
                model=model,
                messages=messages,
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "agent_step", "schema": schema, "strict": True},
                },
                reasoning_effort=get_settings().reasoning_effort,
                max_completion_tokens=budget,
            )
            content = (completion.choices[0].message.content or "").strip()
            if content:
                try:
                    return json.loads(content)
                except json.JSONDecodeError:
                    pass
        return {
            "thought": "the model returned no parseable decision (token budget exhausted)",
            "tool": None, "answer": "", "resolved": False, "tool_input": None,
        }

    for step_number in range(1, max_steps + 1):
        decision = decide()
        model_calls += 1
        thought = decision.get("thought") or ""

        if not decision.get("tool"):
            answer = decision.get("answer") or ""
            resolved = bool(decision.get("resolved"))
            steps.append(AgentStep(agent=agent_name, step=step_number, thought=thought, is_final=True))
            break

        tool_name = decision["tool"]
        arguments = _parse_args(decision.get("tool_input"), tools.get(tool_name))

        with client.start_as_current_observation(name=tool_name, as_type="tool") as span:
            observation = execute(tools, tool_name, arguments)
            span.update(input=arguments, output=observation[:2000])

        steps.append(AgentStep(
            agent=agent_name, step=step_number, thought=thought, tool=tool_name,
            tool_input=arguments, observation=observation[:1500],
        ))

        # The transcript is the agent's memory. Drop these two appends and it
        # proposes the same refund forever, because from its point of view it
        # never proposed one.
        messages.append({"role": "assistant", "content": json.dumps(decision)})
        messages.append({"role": "user", "content": f"Result of {tool_name}:\n\n{observation}"})
    else:
        messages.append({
            "role": "user",
            "content": (
                "You have run out of tool calls. Summarise now for the ops team: what you did, "
                "what is still outstanding, and what a human needs to pick up."
            ),
        })
        final = decide()
        model_calls += 1
        answer = final.get("answer") or "Ran out of steps before resolving the ticket."
        resolved = bool(final.get("resolved"))
        steps.append(AgentStep(agent=agent_name, step=max_steps + 1,
                               thought="step limit reached", is_final=True))

    return AgentRun(answer=answer, resolved=resolved, steps=steps, model_calls=model_calls)
