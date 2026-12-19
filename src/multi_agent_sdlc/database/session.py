from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.core.settings import get_settings


def make_engine(url: str | None = None):
    target = url or get_settings().database_url
    kwargs = {"check_same_thread": False} if target.startswith("sqlite") else {}
    return create_engine(target, connect_args=kwargs, pool_pre_ping=True)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def get_db():
    with SessionLocal() as session:
        yield session
