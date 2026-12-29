"""Langfuse client. Normalises LANGFUSE_BASE_URL -> LANGFUSE_HOST so either
spelling works in .env; must run before the first get_client() call."""

import os

from langfuse import Langfuse, get_client

from app.config import get_settings


def init_tracing() -> None:
    settings = get_settings()
    os.environ.setdefault("LANGFUSE_HOST", settings.resolved_langfuse_host)
    if settings.langfuse_public_key:
        os.environ.setdefault("LANGFUSE_PUBLIC_KEY", settings.langfuse_public_key)
    if settings.langfuse_secret_key:
        os.environ.setdefault("LANGFUSE_SECRET_KEY", settings.langfuse_secret_key)


def get_langfuse() -> Langfuse:
    init_tracing()
    return get_client()
