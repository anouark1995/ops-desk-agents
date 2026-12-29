"""Model pins, in one place.

Three different models for three different jobs, and the split is the lesson:

- TRIAGE_MODEL   classifies a ticket into one of six buckets. This is a
                 CLASSIFIER, not an agent: one call, no tools, no loop. Reach
                 for the cheapest model that holds the accuracy, because this
                 call runs on every single ticket including the spam.
- AGENT_MODEL    the resolution agent — reasons over tools, proposes actions.
                 Worth spending on: its mistakes cost money, not tokens.
- JUDGE_MODEL    grades resolutions in eval/ only, never in the request path.

chatbot_102 deliberately ran one model everywhere to prove that an "agent" is
just a model plus a loop plus tools. This project makes the opposite point: once
you know the loop is the same, you should stop paying agent prices for work that
is really a classification.
"""

from functools import lru_cache

from openai import OpenAI

from app.config import get_settings

TRIAGE_MODEL = "gpt-5-nano"
AGENT_MODEL = "gpt-5-mini"
JUDGE_MODEL = "gpt-4o-mini"


@lru_cache
def get_openai_client() -> OpenAI:
    settings = get_settings()
    return OpenAI(
        api_key=settings.openai_api_key or None,
        timeout=settings.request_timeout_seconds,
        max_retries=settings.max_retries,
    )
