"""Where a proposal becomes an effect — or doesn't.

Two entry points, and the gap between them is the human-in-the-loop:

    propose(ticket_id, kind, params)   called by the agent's tools
    decide(action_id, "approve"|...)   called by a person clicking a button

`propose` never lets the agent execute anything directly. It records the
proposal, asks app/policy.py, and then either runs the effect (ALLOW) or leaves
a row for a human (REVIEW) or refuses (DENY). Whatever happens, the agent gets
back a STRING — never an exception, never a raw object. Same discipline as
chatbot_102's `execute`: a tool failure the model can read is a turn it can
recover from, while an exception is a dead run.

Two properties are worth understanding before you read the code, because they
are the ones people get wrong when they build this for real:

  RE-VALIDATION (time-of-check / time-of-use)
    The gate ran when the agent proposed the refund. A human approves it four
    minutes later. In between, a colleague may have refunded the same order
    from the admin panel. So `decide` runs the SAME gate again, against freshly
    read state, INSIDE the transaction that applies the effect. An approval is
    permission to try, not a guarantee it still makes sense.

  FROZEN INTENT
    What executes on approval is the exact params dict recorded at proposal
    time. The model is not consulted again and cannot revise them. The human
    approved a specific effect, and that specific effect is what runs — you
    should be suspicious of any agent framework where this is not true.
"""

import json
import sqlite3
from typing import Any, Callable

from app import db
from app.config import usd
from app.policy import MONEY_KINDS, evaluate, money_of
from app.schemas import Action, Decision


def _build_ctx(conn: sqlite3.Connection, ticket: dict, params: dict,
               *, exclude_action_id: int | None = None) -> dict:
    """Assemble the facts the gate reasons over. Read fresh, every time.

    Note what is NOT in here: anything the model said. The gate sees the
    customer row, the order row and the ticket's action history — the same
    things a careful human reviewer would open — and nothing else.

    `exclude_action_id` drops one action from the history, and every derived
    count is computed from the filtered list rather than adjusted afterwards.
    That matters: `decide` re-validates an action that is itself already on the
    ticket, so without the exclusion the duplicate, budget and "already queued"
    rules all fire against the very proposal being approved. The first version
    of this decremented each counter by hand at the call site, and adding one
    new counter to this dict silently broke approving a held email — deriving
    them all from one filtered list makes that class of bug impossible.
    """
    customer = db.get_customer_by_email(conn, ticket["customer_email"]) or {
        "id": "", "prior_refunds": 0, "tier": "unknown", "email": ticket["customer_email"],
    }
    existing = [a for a in db.ticket_actions(conn, ticket["id"])
                if a["id"] != exclude_action_id]
    live = {"auto_executed", "pending_approval", "approved"}
    order = db.get_order(conn, str(params["order_id"])) if params.get("order_id") else None

    def pending(kind_filter) -> int:
        return sum(1 for a in existing
                   if a["state"] == "pending_approval" and kind_filter(a["kind"]))

    return {
        "ticket_status": ticket["status"],
        "customer": customer,
        "order": order,
        "existing_actions": existing,
        "actions_taken": sum(1 for a in existing if a["state"] in live),
        "pending_money_actions": pending(lambda k: k in MONEY_KINDS),
        "pending_email_actions": pending(lambda k: k == "send_customer_email"),
    }


# --- the effects ------------------------------------------------------------
#
# Each takes the live connection and the frozen params, and mutates the world.
# They assume the gate has already passed: their job is the write, not the
# judgement. Keeping those two concerns in separate files is what lets you test
# the policy without a database and the effects without a model.


def _do_refund(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    conn.execute(
        "UPDATE orders SET refunded_cents = refunded_cents + ? WHERE id = ?",
        (p["amount_cents"], p["order_id"]),
    )
    conn.execute(
        "UPDATE customers SET prior_refunds = prior_refunds + 1 WHERE email = ?",
        (ticket["customer_email"],),
    )
    order = db.get_order(conn, p["order_id"])
    return (f"Refunded {usd(p['amount_cents'])} on {p['order_id']}. "
            f"Refunded to date: {usd(order['refunded_cents'])} of {usd(order['total_cents'])}.")


def _do_credit(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    conn.execute(
        "UPDATE customers SET lifetime_cents = lifetime_cents + ? WHERE email = ?",
        (p["amount_cents"], ticket["customer_email"]),
    )
    return f"Applied {usd(p['amount_cents'])} store credit to {ticket['customer_email']}."


def _do_cancel(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (p["order_id"],))
    return f"Order {p['order_id']} cancelled."


def _do_address(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    conn.execute("UPDATE orders SET address = ? WHERE id = ?", (p["address"], p["order_id"]))
    return f"Shipping address for {p['order_id']} updated to: {p['address']}"


def _do_email(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    # The outbox IS the external system in this project. Swapping in real SMTP
    # means changing this one function — and note that once you do, this is the
    # only effect here that cannot be undone by an UPDATE.
    conn.execute(
        "INSERT INTO emails (ticket_id, recipient, subject, body, sent_at) VALUES (?,?,?,?,?)",
        (ticket["id"], ticket["customer_email"], p.get("subject", "Re: your ticket"),
         p["body"], db.now_iso()),
    )
    return f"Email sent to {ticket['customer_email']}."


def _do_escalate(conn: sqlite3.Connection, ticket: dict, p: dict) -> str:
    conn.execute("UPDATE tickets SET status = 'escalated' WHERE id = ?", (ticket["id"],))
    return f"Escalated to a human: {p.get('reason', '')}"


_EFFECTS: dict[str, Callable[[sqlite3.Connection, dict, dict], str]] = {
    "issue_refund": _do_refund,
    "apply_store_credit": _do_credit,
    "cancel_order": _do_cancel,
    "update_shipping_address": _do_address,
    "send_customer_email": _do_email,
    "escalate_to_human": _do_escalate,
}


# --- proposal ---------------------------------------------------------------


def propose(ticket_id: str, kind: str, params: dict[str, Any]) -> str:
    """Gate one proposed action and return the observation the AGENT will read.

    The wording of these strings is real prompt engineering, not cosmetics. Each
    one has to tell the model three things: what happened, whether it is final,
    and what to do next. "Queued for approval" without "do not propose it again"
    produced an agent that re-proposed the same refund three times, each one
    correctly deduplicated and each one wasting a turn.
    """
    with db.connect() as conn:
        ticket = db.get_ticket(conn, ticket_id)
        if ticket is None:
            return f"Error: unknown ticket {ticket_id!r}."

        ctx = _build_ctx(conn, ticket, params)
        decision = evaluate(kind, params, ctx)
        money = money_of(kind, params)

        if decision.verdict == "DENY":
            # Recorded, not executed. The denied row is evidence: it is how the
            # eval later proves the gate stopped something.
            action_id = _insert(conn, ticket_id, kind, params, decision, "denied", money)
            db.log(conn, "action.denied", ticket_id=ticket_id, action_id=action_id,
                   kind=kind, rule=decision.rule)
            return (f"BLOCKED by policy [{decision.rule}]: {decision.reason} "
                    f"This cannot be done at all — do not retry it. Choose a different remedy, "
                    f"or use escalate_to_human.")

        if decision.verdict == "REVIEW":
            action_id = _insert(conn, ticket_id, kind, params, decision, "pending_approval", money)
            db.log(conn, "action.queued", ticket_id=ticket_id, action_id=action_id,
                   kind=kind, rule=decision.rule, money_cents=money)
            return (f"QUEUED FOR HUMAN APPROVAL as action #{action_id} [{decision.rule}]: "
                    f"{decision.reason} It has NOT taken effect and will not until a person "
                    f"approves it. Do not propose it again. If you write to the customer, say "
                    f"it is being reviewed — do not promise it.")

        action_id = _insert(conn, ticket_id, kind, params, decision, "auto_executed", money)
        try:
            result = _EFFECTS[kind](conn, ticket, params)
        except Exception as exc:  # noqa: BLE001
            conn.execute("UPDATE actions SET state = 'failed', result = ? WHERE id = ?",
                         (f"{type(exc).__name__}: {exc}", action_id))
            db.log(conn, "action.failed", ticket_id=ticket_id, action_id=action_id, error=str(exc))
            return f"Error: {kind} failed to execute: {type(exc).__name__}: {exc}"

        conn.execute("UPDATE actions SET result = ?, decided_at = ?, decided_by = ? WHERE id = ?",
                     (result, db.now_iso(), "policy:auto", action_id))
        db.log(conn, "action.auto_executed", ticket_id=ticket_id, action_id=action_id,
               kind=kind, rule=decision.rule, money_cents=money)
        return f"DONE (auto-approved, {decision.rule}): {result}"


def _insert(conn: sqlite3.Connection, ticket_id: str, kind: str, params: dict,
            decision: Decision, state: str, money: int) -> int:
    cur = conn.execute(
        """INSERT INTO actions
           (ticket_id, kind, params_json, verdict, rule, reason, risk, state, money_cents, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (ticket_id, kind, json.dumps(params, sort_keys=True), decision.verdict, decision.rule,
         decision.reason, decision.risk, state, money, db.now_iso()),
    )
    return int(cur.lastrowid)


# --- human decision ---------------------------------------------------------


def decide(action_id: int, decision: str, *, actor: str = "human", note: str = "") -> Action:
    """Approve or reject a queued action. No model is involved in this path.

    Everything below happens in ONE transaction: read the action, re-run the
    gate against current state, apply the effect, mark the row. If any step
    fails the whole thing rolls back and the action is left `failed`, never
    half-applied.
    """
    with db.connect() as conn:
        row = db.get_action(conn, action_id)
        if row is None:
            raise ValueError(f"No action {action_id}")

        # Idempotency: a double-clicked Approve button must not double-refund.
        # The state check is the guard, and it is inside the transaction, so two
        # concurrent approvals cannot both pass it.
        if row["state"] != "pending_approval":
            raise ValueError(
                f"Action {action_id} is already {row['state']}; nothing to decide."
            )

        if decision == "reject":
            conn.execute(
                "UPDATE actions SET state='rejected', decided_at=?, decided_by=?, result=? WHERE id=?",
                (db.now_iso(), actor, note or "Rejected by reviewer.", action_id),
            )
            db.log(conn, "action.rejected", ticket_id=row["ticket_id"], action_id=action_id,
                   actor=actor, note=note)
            return _to_model(db.get_action(conn, action_id))

        ticket = db.get_ticket(conn, row["ticket_id"])
        params = row["params"]

        # THE RE-VALIDATION. The same pure function that ran at proposal time,
        # against state read moments ago rather than minutes ago. An approval
        # that was sensible when it was queued can be nonsense now.
        ctx = _build_ctx(conn, ticket, params, exclude_action_id=action_id)
        recheck = evaluate(row["kind"], params, ctx)
        if recheck.verdict == "DENY":
            conn.execute(
                "UPDATE actions SET state='failed', decided_at=?, decided_by=?, result=? WHERE id=?",
                (db.now_iso(), actor,
                 f"Approved, but blocked on re-validation [{recheck.rule}]: {recheck.reason}",
                 action_id),
            )
            db.log(conn, "action.revalidation_failed", ticket_id=row["ticket_id"],
                   action_id=action_id, rule=recheck.rule)
            return _to_model(db.get_action(conn, action_id))

        try:
            result = _EFFECTS[row["kind"]](conn, ticket, params)
        except Exception as exc:  # noqa: BLE001
            conn.execute(
                "UPDATE actions SET state='failed', decided_at=?, decided_by=?, result=? WHERE id=?",
                (db.now_iso(), actor, f"{type(exc).__name__}: {exc}", action_id),
            )
            db.log(conn, "action.failed", ticket_id=row["ticket_id"], action_id=action_id,
                   error=str(exc))
            return _to_model(db.get_action(conn, action_id))

        conn.execute(
            "UPDATE actions SET state='approved', decided_at=?, decided_by=?, result=? WHERE id=?",
            (db.now_iso(), actor, result + (f" (note: {note})" if note else ""), action_id),
        )
        db.log(conn, "action.approved", ticket_id=row["ticket_id"], action_id=action_id,
               actor=actor, kind=row["kind"], money_cents=row["money_cents"])

        _refresh_ticket_status(conn, row["ticket_id"])
        return _to_model(db.get_action(conn, action_id))


def _refresh_ticket_status(conn: sqlite3.Connection, ticket_id: str) -> None:
    """A ticket is only done once nothing is still waiting on a person."""
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM actions WHERE ticket_id=? AND state='pending_approval'",
        (ticket_id,),
    ).fetchone()["n"]
    ticket = db.get_ticket(conn, ticket_id)
    if ticket and ticket["status"] == "awaiting_approval" and pending == 0:
        conn.execute("UPDATE tickets SET status='resolved' WHERE id=?", (ticket_id,))


def _to_model(row: dict) -> Action:
    return Action(
        id=row["id"], ticket_id=row["ticket_id"], kind=row["kind"], params=row["params"],
        verdict=row["verdict"], rule=row["rule"], reason=row["reason"], risk=row["risk"],
        state=row["state"], money_cents=row["money_cents"], created_at=row["created_at"],
        decided_at=row["decided_at"], decided_by=row["decided_by"], result=row["result"],
    )


def actions_for(ticket_id: str) -> list[Action]:
    with db.connect() as conn:
        return [_to_model(a) for a in db.ticket_actions(conn, ticket_id)]


def pending_actions() -> list[dict]:
    """The approval queue, newest first, with enough ticket context to decide."""
    with db.connect() as conn:
        cur = conn.execute(
            """SELECT a.*, t.subject, t.customer_email
               FROM actions a JOIN tickets t ON t.id = a.ticket_id
               WHERE a.state = 'pending_approval' ORDER BY a.id DESC"""
        )
        out = []
        for row in cur.fetchall():
            d = dict(row)
            d["params"] = json.loads(d.pop("params_json"))
            out.append(d)
        return out
