FROM python:3.13-slim

# This image is used only to test generated projects in a networkless container.
# It is built explicitly on the developer machine; runtime verification never pulls it.
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
    pytest==9.0.2 \
    fastapi==0.141.1 \
    uvicorn==0.52.4 \
    pydantic==2.13.5 \
    pydantic-settings==2.15.0 \
    sqlalchemy==2.0.54 \
    alembic==1.18.4 \
    psycopg[binary]==3.3.3 \
    httpx==0.28.1

WORKDIR /workspace
USER 65532:65532
ENTRYPOINT ["python", "-I", "-m", "pytest"]
