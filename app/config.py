"""Settings, and every dial the policy gate turns.

Two kinds of knob live here and it is worth seeing why they share a file.

The `agent` block is the usual model plumbing. The `policy` block is different:
those numbers are the difference between "the agent refunded $12" and "the agent
refunded $12,000". They are configuration, not prompt text, precisely because a
number in a prompt is a suggestion and a number in an `if` is a rule.

Every experiment in eval/ prints these values, because a quality score means
nothing without the thresholds it was measured under.
"""

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

# Resolved at import time so a caller can redirect the whole app at a different
# database by setting OPSDESK_DB *before* importing anything from app/.
# eval/run_experiment.py does exactly that: an experiment issues real refunds,
# and it should not issue them against the database you are demoing from.
DB_PATH = Path(os.environ.get("OPSDESK_DB") or (DATA_DIR / "opsdesk.sqlite3"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str = ""

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""
    langfuse_base_url: str = ""

    # --- the policy gate's dials -----------------------------------------
    # Below this, a refund executes with no human involved.
    auto_refund_limit_cents: int = 5_000          # $50.00
    # Above this, NOBODY in this system may approve — not the agent, not the
    # human reviewer. It goes to finance out-of-band. A ceiling that no role in
    # the app can lift is the only kind that survives a convincing argument.
    absolute_refund_cap_cents: int = 50_000       # $500.00
    auto_credit_limit_cents: int = 2_000          # $20.00
    credit_cap_cents: int = 10_000                # $100.00
    # Refunds outside this window are still possible, but a human signs them.
    refund_window_days: int = 30
    # A customer with this many prior refunds gets human eyes on the next one.
    repeat_refund_threshold: int = 2
    # Hard ceiling on side effects per ticket. An agent stuck in a loop costs
    # money in tokens; an agent stuck in a loop *with write tools* costs money
    # in refunds. This is the circuit breaker.
    max_actions_per_ticket: int = 6
    # Below this triage confidence the workflow refuses to pick a lane and
    # hands the ticket to a human instead of guessing.
    min_triage_confidence: float = 0.55

    # --- agents -----------------------------------------------------------
    agent_max_steps: int = 8
    reasoning_effort: str = "low"

    # --- resilience -------------------------------------------------------
    # Same reasoning as chatbot_102: the SDK's 600 s default is catastrophic
    # for an agent making many sequential calls.
    request_timeout_seconds: float = 90.0
    max_retries: int = 3

    @property
    def resolved_langfuse_host(self) -> str:
        return self.langfuse_host or self.langfuse_base_url or "https://cloud.langfuse.com"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def usd(cents: int) -> str:
    """Money is stored as integer cents everywhere and formatted only at the
    edges. Floats for currency is the oldest bug in commerce software."""
    return f"${cents / 100:,.2f}"
