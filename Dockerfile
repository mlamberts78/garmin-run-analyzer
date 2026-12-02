FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /build
ENV UV_PROJECT_ENVIRONMENT=/opt/analyzer UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --extra workouts

FROM python:3.12-slim-bookworm
ENV PATH=/opt/analyzer/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=build /opt/analyzer /opt/analyzer
RUN install -d -o 10001 -g 10001 -m 0700 /data \
    && install -o 10001 -g 10001 -m 0600 /dev/null /data/.volume
WORKDIR /opt/analyzer
USER 10001:10001
ENTRYPOINT ["garmin-run-analyzer"]
CMD ["watch"]
