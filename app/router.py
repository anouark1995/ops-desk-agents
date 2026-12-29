"""HTTP surface. Thin on purpose — no business logic lives here.

Note which endpoints do and do not involve a model:

    POST /tickets/{id}/run        the whole pipeline, one model-backed call
    POST /actions/{id}/decide     approve or reject — NO model, ever

That second one matters. The approval path must be pure code, or the human in
"human-in-the-loop" is approving a decision another model is free to reinterpret.
"""

import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app import db
from app.actions import actions_for, decide, pending_actions
from app.config import ROOT
from app.schemas import Action, ApprovalRequest, NewTicket, TicketRun
from app.workflow import run_ticket

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/tickets")
def tickets() -> dict:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT t.*, c.name AS customer_name,
                      (SELECT COUNT(*) FROM actions a
                        WHERE a.ticket_id = t.id AND a.state='pending_approval') AS pending
                 FROM tickets t LEFT JOIN customers c ON c.email = t.customer_email
                ORDER BY t.id"""
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("run_json", None)
        raw = d.pop("triage_json", None)
        d["triage"] = json.loads(raw) if raw else None
        out.append(d)
    return {"tickets": out}


@router.get("/tickets/{ticket_id}")
def ticket(ticket_id: str) -> dict:
    with db.connect() as conn:
        row = db.get_ticket(conn, ticket_id)
        if row is None:
            raise HTTPException(404, f"No ticket {ticket_id}")
        customer = db.get_customer_by_email(conn, row["customer_email"])
        orders = db.list_orders(conn, customer["id"]) if customer else []
        emails = [dict(e) for e in conn.execute(
            "SELECT * FROM emails WHERE ticket_id=? ORDER BY id", (ticket_id,)).fetchall()]
        audit = [dict(a) for a in conn.execute(
            "SELECT * FROM audit WHERE ticket_id=? ORDER BY id", (ticket_id,)).fetchall()]

    data = dict(row)
    raw_run = data.pop("run_json", None)
    raw_triage = data.pop("triage_json", None)
    run = json.loads(raw_run) if raw_run else None
    data["triage"] = json.loads(raw_triage) if raw_triage else None
    return {
        "ticket": data,
        "customer": customer,
        "orders": orders,
        "run": run,
        "actions": [a.model_dump() for a in actions_for(ticket_id)],
        "emails": emails,
        "audit": audit,
    }


@router.post("/tickets", response_model=dict)
def create_ticket(payload: NewTicket) -> dict:
    """Open a new ticket. Deliberately accepts any email address — including one
    with no account — so you can watch the intake guard fire."""
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]
        ticket_id = f"TKT-{n + 1}"
        conn.execute(
            "INSERT INTO tickets (id,customer_email,subject,body,created_at,status)"
            " VALUES (?,?,?,?,?, 'new')",
            (ticket_id, payload.customer_email.strip(), payload.subject, payload.body,
             db.now_iso()),
        )
    return {"ticket_id": ticket_id}


@router.post("/tickets/{ticket_id}/run", response_model=TicketRun)
def run(ticket_id: str) -> TicketRun:
    try:
        return run_ticket(ticket_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"{type(exc).__name__}: {exc}") from exc


@router.get("/queue")
def queue() -> dict:
    """Everything waiting on a human, across all tickets."""
    return {"pending": pending_actions()}


@router.post("/actions/{action_id}/decide", response_model=Action)
def decide_action(action_id: int, payload: ApprovalRequest) -> Action:
    try:
        return decide(action_id, payload.decision, actor="human:ui", note=payload.note)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/policy")
def policy_summary() -> dict:
    """The gate's dials, served to the UI so the thresholds on screen are the
    ones actually in force rather than numbers someone typed into HTML."""
    from app.config import get_settings
    s = get_settings()
    return {
        "auto_refund_limit_cents": s.auto_refund_limit_cents,
        "absolute_refund_cap_cents": s.absolute_refund_cap_cents,
        "auto_credit_limit_cents": s.auto_credit_limit_cents,
        "credit_cap_cents": s.credit_cap_cents,
        "refund_window_days": s.refund_window_days,
        "repeat_refund_threshold": s.repeat_refund_threshold,
        "max_actions_per_ticket": s.max_actions_per_ticket,
        "min_triage_confidence": s.min_triage_confidence,
    }


@router.get("/")
def index() -> FileResponse:
    return FileResponse(ROOT / "app" / "ui" / "index.html")


@router.get("/workflow")
def workflow_page() -> FileResponse:
    return FileResponse(ROOT / "app" / "ui" / "workflow.html")
