import os
from contextlib import contextmanager

from multi_agent_sdlc.core.settings import get_settings


@contextmanager
def postgres_checkpointer():
    settings = get_settings()
    if not settings.database_url.startswith(
        ("postgresql://", "postgresql+psycopg://", "postgres://")
    ):
        raise RuntimeError("Persistent LangGraph checkpoints require PostgreSQL")
    os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")
    from langgraph.checkpoint.postgres import PostgresSaver

    uri = settings.database_url.replace("postgresql+psycopg://", "postgres://", 1)
    with PostgresSaver.from_conn_string(uri) as saver:
        saver.setup()
        yield saver
