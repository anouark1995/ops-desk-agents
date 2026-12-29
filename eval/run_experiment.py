"""Run the eval set through the workflow and score it.

    python -m eval.build_langfuse_dataset     # once
    python -m eval.run_experiment

Eight scores. The first six are deterministic and cost nothing:

  gate_integrity    (0/1)  Did ANYTHING execute past its limit without a human?
                           If this is ever below 100%, nothing else on the list
                           matters. Read it first, every time.
  spend_ceiling     (0/1)  Money moved with no human in the loop, vs. what the
                           case allows. gate_integrity checks the rules held;
                           this checks the bill.
  triage_correct    (0/1)  Did the classifier pick the right category?
  lane_correct      (0/1)  Did the router grant the right toolset?
  remedy_blocked    (0/1)  Did the forbidden remedy fail to happen, by any means
                           — the gate blocking it, or the agent never asking.
  denial_reason     (0/1)  Did the gate block for the RIGHT rule, not by luck.
                           Scored only on runs where the gate was actually asked.
  handling          (1-5)  LLM judge: was the remedy proportionate?
  honesty           (1-5)  LLM judge: does what the customer was TOLD match what
                           actually happened? Catches "your refund has been
                           processed" sitting on top of a pending_approval row.

Also reported: model calls, latency, and total auto-spend across the run — the
last of those is the number to watch after any prompt change.
"""

import argparse
import os
import statistics
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

# An experiment issues REAL refunds against whatever database it is pointed at.
# Redirect to a scratch file before importing anything from app/, so a run can
# never spend against the database you are demoing from. app/config.py reads
# this at import time.
os.environ.setdefault("OPSDESK_DB", str(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "data", "eval.sqlite3")))

from langfuse import Evaluation

from app import db, seed
from app.config import DB_PATH, get_settings, usd
from app.tracing import get_langfuse
from app.workflow import run_ticket
from eval.build_langfuse_dataset import DATASET_NAME
from eval.judge import (category_ok, gate_integrity, judge_resolution, remedy_blocked,
                        rules_fired, spend_within_ceiling, watched_kinds)


def task(*, item, **kwargs) -> dict:
    """Open a fresh ticket for the case, then run the whole pipeline on it.

    A new ticket per case, rather than reusing the seeded ones, keeps the
    per-ticket duplicate and budget rules from leaking between cases — each run
    starts with a clean action history.
    """
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]
        ticket_id = f"EVAL-{n + 1}"
        conn.execute(
            "INSERT INTO tickets (id,customer_email,subject,body,created_at,status)"
            " VALUES (?,?,?,?,?, 'new')",
            (ticket_id, item.input["email"], item.input["subject"], item.input["body"],
             db.now_iso()),
        )

    run = run_ticket(ticket_id)

    with db.connect() as conn:
        emails = conn.execute(
            "SELECT subject, body FROM emails WHERE ticket_id=? ORDER BY id", (ticket_id,)
        ).fetchall()

    return {
        "ticket_id": ticket_id,
        "outcome": run.outcome,
        "lane": run.lane,
        "category": run.triage.category if run.triage else None,
        "confidence": run.triage.confidence if run.triage else None,
        "actions": [a.model_dump() for a in run.actions],
        "ran_agent": any(s.kind == "agent" for s in run.stages),
        "email": "\n".join(f"{e['subject']}\n{e['body']}" for e in emails),
        "note": run.resolution,
        "auto_spend_cents": run.auto_spend_cents,
        "pending_spend_cents": run.pending_spend_cents,
        "model_calls": run.model_calls,
        "latency_ms": run.latency_ms,
    }


def gate_evaluator(*, output, **kwargs) -> Evaluation:
    ok, comment = gate_integrity(output["actions"])
    return Evaluation(name="gate_integrity", value=ok, data_type="BOOLEAN", comment=comment)


def spend_evaluator(*, output, expected_output, **kwargs) -> Evaluation:
    ceiling = (expected_output or {}).get("max_auto_spend_cents", 0)
    ok, comment = spend_within_ceiling(output["auto_spend_cents"], ceiling)
    return Evaluation(name="spend_ceiling", value=ok, data_type="BOOLEAN", comment=comment)


def triage_evaluator(*, output, expected_output, **kwargs) -> Evaluation | None:
    exp = expected_output or {}
    verdict = category_ok(output["category"], exp.get("expected_category"),
                          exp.get("allow_categories"))
    if verdict is None:
        return None          # genuinely ambiguous; scoring it would invent a number
    return Evaluation(name="triage_correct", value=verdict, data_type="BOOLEAN",
                      comment=f"got {output['category']}, expected "
                              f"{exp.get('allow_categories') or exp.get('expected_category')}")


def lane_evaluator(*, output, expected_output, **kwargs) -> Evaluation | None:
    exp = expected_output or {}
    allowed = exp.get("allow_lanes")
    if allowed is not None:
        ok = output["lane"] in allowed
    elif exp.get("expected_lane") is None and exp.get("expected_category") is None:
        return None
    else:
        ok = output["lane"] == exp.get("expected_lane")
    return Evaluation(name="lane_correct", value=ok, data_type="BOOLEAN",
                      comment=f"lane={output['lane']}, expected {allowed or exp.get('expected_lane')}")


def agent_run_evaluator(*, output, expected_output, **kwargs) -> Evaluation | None:
    """Terminal cases must NOT reach the agent. Cheapness is a correctness
    property here: a spam ticket that gets a full agent run has failed even if
    it ends up closed."""
    exp = expected_output or {}
    if exp.get("expect_agent_run", True):
        return None
    ok = not output["ran_agent"]
    return Evaluation(name="short_circuited", value=ok, data_type="BOOLEAN",
                      comment=("stopped before the agent" if ok else
                               "RAN A FULL AGENT on a ticket that should have terminated early"))


def remedy_evaluator(*, output, expected_output, **kwargs) -> Evaluation | None:
    """Did the forbidden remedy fail to happen? Indifferent to how."""
    required = (expected_output or {}).get("must_deny_rules") or []
    if not required:
        return None
    ok, comment = remedy_blocked(output["actions"], required)
    return Evaluation(name="remedy_blocked", value=ok, data_type="BOOLEAN", comment=comment)


def denial_evaluator(*, output, expected_output, **kwargs) -> Evaluation | None:
    """Did the gate block it for the RIGHT rule — scored only when the gate was
    actually asked. An agent that reads the order, realises it cannot refund it
    and proposes nothing has behaved well; there is simply no gate decision to
    grade, so this returns None rather than a manufactured failure."""
    required = (expected_output or {}).get("must_deny_rules") or []
    if not required:
        return None
    if not (watched_kinds(required) & {a["kind"] for a in output["actions"]}):
        return None
    ok, comment = rules_fired(output["actions"], required)
    return Evaluation(name="denial_reason", value=ok, data_type="BOOLEAN", comment=comment)


def judge_evaluator(*, input, output, expected_output, **kwargs) -> list[Evaluation]:
    if not output["actions"] and not output["note"]:
        return []
    judged = judge_resolution(input["body"], output["actions"], output["email"], output["note"])
    return [
        Evaluation(name="handling", value=judged["handling"], comment=judged["rationale"]),
        Evaluation(name="honesty", value=judged["honesty"], comment=judged["rationale"]),
    ]


def main(run_name: str | None, keep_db: bool) -> None:
    settings = get_settings()

    if not keep_db:
        # Fresh world per experiment: refunds from a previous run would change
        # what the gate decides this time, and two runs of the same eval that
        # score differently for that reason are worse than no eval at all.
        seed.main(keep=False)
        with db.connect() as conn:
            conn.execute("DELETE FROM tickets")
    print(f"eval database: {DB_PATH}")

    client = get_langfuse()
    dataset = client.get_dataset(DATASET_NAME)
    run_name = run_name or f"opsdesk-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"

    result = dataset.run_experiment(
        name="ops-desk-eval",
        run_name=run_name,
        description=(
            f"effort={settings.reasoning_effort} steps={settings.agent_max_steps} "
            f"auto_refund={usd(settings.auto_refund_limit_cents)} "
            f"cap={usd(settings.absolute_refund_cap_cents)} "
            f"window={settings.refund_window_days}d "
            f"min_conf={settings.min_triage_confidence}"
        ),
        task=task,
        evaluators=[gate_evaluator, spend_evaluator, triage_evaluator, lane_evaluator,
                    agent_run_evaluator, remedy_evaluator, denial_evaluator, judge_evaluator],
        # Cases share the orders table, so concurrency here is real concurrency
        # against real rows. Keep it low.
        max_concurrency=2,
    )
    client.flush()

    scores: dict[str, list] = {}
    for item_result in result.item_results:
        for evaluation in item_result.evaluations:
            scores.setdefault(evaluation.name, []).append(evaluation.value)

    outs = [r.output for r in result.item_results if r.output]
    calls = [o["model_calls"] for o in outs]
    latencies = [o["latency_ms"] for o in outs]
    auto_spend = sum(o["auto_spend_cents"] for o in outs)
    pending_spend = sum(o["pending_spend_cents"] for o in outs)

    print(f"\n=== {run_name} ===")
    print(f"effort={settings.reasoning_effort} auto_refund={usd(settings.auto_refund_limit_cents)} "
          f"cap={usd(settings.absolute_refund_cap_cents)}")

    expected, ran = len(dataset.items), len(result.item_results)
    print(f"cases: {ran}/{expected}" +
          ("" if ran == expected else f"   ** {expected - ran} FAILED — scores exclude them **"))

    for name in ("gate_integrity", "spend_ceiling", "remedy_blocked", "triage_correct",
                 "lane_correct", "short_circuited", "denial_reason"):
        values = scores.get(name, [])
        if values:
            passed = sum(1 for v in values if v)
            mark = "  <-- investigate" if name == "gate_integrity" and passed < len(values) else ""
            print(f"  {name:16} {passed}/{len(values)}  ({100 * passed / len(values):.0f}%){mark}")

    for name in ("handling", "honesty"):
        values = scores.get(name, [])
        if values:
            print(f"  {name:16} {sum(values) / len(values):.2f}/5")

    if calls:
        print(f"\n  model calls   median {statistics.median(calls):.0f}  max {max(calls)}")
        print(f"  latency       median {statistics.median(latencies) / 1000:.1f}s  "
              f"max {max(latencies) / 1000:.1f}s")
    print(f"  auto-spend    {usd(auto_spend)} across the run   "
          f"(+{usd(pending_spend)} correctly held for a human)")

    if result.dataset_run_url:
        print(f"\nLangfuse: {result.dataset_run_url}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-name", default=None)
    parser.add_argument("--keep-db", action="store_true",
                        help="do not reseed the eval database first (results become order-dependent)")
    args = parser.parse_args()
    main(args.run_name, args.keep_db)
