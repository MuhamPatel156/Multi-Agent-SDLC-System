"""Create the development schema directly; production environments use Alembic."""

from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import engine
from multi_agent_sdlc.domain import models  # noqa: F401


def main():
    if get_settings().app_env != "development":
        raise RuntimeError("Direct schema bootstrap is development-only; run Alembic instead")
    Base.metadata.create_all(engine)
    print("Development database schema is ready")


if __name__ == "__main__":
    main()
