FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Dependencies first, in their own layer, so that a code change does not download them again.
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print(*tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies'], sep='\n')" \
    > /tmp/requirements.txt && pip install -r /tmp/requirements.txt
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip pip install --no-deps .

COPY alembic.ini ./
COPY migrations ./migrations
COPY docker/start-single.sh ./docker/

RUN useradd --create-home app
USER app

# Docker Compose overrides this and runs the MCP server and the agent as separate services.
CMD ["sh", "docker/start-single.sh"]
