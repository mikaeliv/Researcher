FROM ghcr.io/v2raya/v2raya:v2.5.9@sha256:f9c59aad0372105b2028e954efd1ed24c3d17a8e032c41e75fc3879f4e362102 AS proxy-core

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts ./scripts
RUN pip install --no-cache-dir .
COPY sources.json ./
RUN useradd --create-home researcher
RUN mkdir -p /app/.var && chown -R researcher:researcher /app/.var
USER researcher
CMD ["uvicorn", "researcher.api:app", "--host", "0.0.0.0", "--port", "8000"]

FROM runtime AS proxy-controller
USER root
RUN useradd --uid 10001 --create-home proxy-controller
COPY --from=proxy-core /usr/bin/v2raya_core /usr/local/bin/v2raya_core
USER proxy-controller
CMD ["python", "-m", "researcher.proxy_controller"]

FROM runtime AS app
