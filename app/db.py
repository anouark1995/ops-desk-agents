"""SQLite: the world the agent can actually change.

Plain stdlib sqlite3 on purpose. An ORM would hide the one thing you most need
to see in a project about side effects — the exact moment a row changes, and
which transaction it changed in.

Two conventions worth copying into real systems:

  1. Money is INTEGER cents. Never a float.
  2. `actions` and `audit` are append-mostly. `actions` rows change state
     (pending -> approved) but are never deleted; `audit` rows are never
     touched again at all. When an agent has write access, the log of what it
     tried is more valuable than the log of what it did, because the attempts
     it made and you blocked are your evidence the gate is working.
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from app.config import DATA_DIR, DB_PATH

_DDL = """
CREATE TABLE IF NOT EXISTS customers (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    email               TEXT NOT NULL UNIQUE,
    tier                TEXT NOT NULL DEFAULT 'standard',
    prior_refunds       INTEGER NOT NULL DEFAULT 0,
    lifetime_cents      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
    id                  TEXT PRIMARY KEY,
    customer_id         TEXT NOT NULL REFERENCES customers(id),
    item                TEXT NOT NULL,
    total_cents         INTEGER NOT NULL,
    refunded_cents      INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL,          -- processing|shipped|delivered|cancelled
    placed_at           TEXT NOT NULL,
    delivered_at        TEXT,
    carrier             TEXT,
    tracking            TEXT,
    address             TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tickets (
    id                  TEXT PRIMARY KEY,
    customer_email      TEXT NOT NULL,
    subject             TEXT NOT NULL,
    body                TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'new',  -- new|running|awaiting_approval|resolved|escalated|dropped
    lane                TEXT,
    triage_json         TEXT,
    resolution          TEXT NOT NULL DEFAULT '',
    run_json            TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id           TEXT NOT NULL REFERENCES tickets(id),
    kind                TEXT NOT NULL,
    params_json         TEXT NOT NULL,
    verdict             TEXT NOT NULL,
    rule                TEXT NOT NULL,
    reason              TEXT NOT NULL,
    risk                TEXT NOT NULL,
    state               TEXT NOT NULL,
    money_cents         INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    decided_at          TEXT,
    decided_by          TEXT,
    result              TEXT
);

CREATE TABLE IF NOT EXISTS emails (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id           TEXT NOT NULL,
    recipient           TEXT NOT NULL,
    subject             TEXT NOT NULL,
    body                TEXT NOT NULL,
    sent_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                  TEXT NOT NULL,
    ticket_id           TEXT,
    action_id           INTEGER,
    event               TEXT NOT NULL,
    detail_json         TEXT NOT NULL DEFAULT '{}'
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """One transaction per `with` block.

    Anything that both CHECKS an invariant and then WRITES based on it must do
    both inside a single `with connect()`. Split them across two blocks and you
    have re-created the time-of-check/time-of-use bug that app/actions.py exists
    to avoid.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(_DDL)


def log(conn: sqlite3.Connection, event: str, *, ticket_id: str | None = None,
        action_id: int | None = None, **detail: Any) -> None:
    """Append one audit row. Takes the live connection so the log lands in the
    same transaction as the thing it describes — a log that can commit while the
    change it records rolls back is worse than no log."""
    conn.execute(
        "INSERT INTO audit (ts, ticket_id, action_id, event, detail_json) VALUES (?,?,?,?,?)",
        (now_iso(), ticket_id, action_id, event, json.dumps(detail, default=str)),
    )


# --- reads -------------------------------------------------------------------


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    return dict(row) if row is not None else None


def get_customer_by_email(conn: sqlite3.Connection, email: str) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM customers WHERE lower(email) = lower(?)", (email,))
    return row_to_dict(cur.fetchone())


def get_order(conn: sqlite3.Connection, order_id: str) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM orders WHERE upper(id) = upper(?)", (order_id,))
    return row_to_dict(cur.fetchone())


def list_orders(conn: sqlite3.Connection, customer_id: str) -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM orders WHERE customer_id = ? ORDER BY placed_at DESC", (customer_id,)
    )
    return [dict(r) for r in cur.fetchall()]


def get_ticket(conn: sqlite3.Connection, ticket_id: str) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
    return row_to_dict(cur.fetchone())


def ticket_actions(conn: sqlite3.Connection, ticket_id: str) -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM actions WHERE ticket_id = ? ORDER BY id", (ticket_id,)
    )
    out = []
    for r in cur.fetchall():
        d = dict(r)
        d["params"] = json.loads(d.pop("params_json"))
        out.append(d)
    return out


def get_action(conn: sqlite3.Connection, action_id: int) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,))
    row = cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    d["params"] = json.loads(d.pop("params_json"))
    return d
