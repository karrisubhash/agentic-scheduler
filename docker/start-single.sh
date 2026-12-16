#!/bin/sh
# One container with the API, the agent and the MCP server on one port, for hosts such as Render.
set -e
PORT="${PORT:-8000}"
export MCP_URL="http://127.0.0.1:${PORT}/mcp"
export MCP_ALLOWED_HOSTS="localhost:*,127.0.0.1:*${RENDER_EXTERNAL_HOSTNAME:+,$RENDER_EXTERNAL_HOSTNAME}"

alembic upgrade head
python -m scheduler.seed
exec uvicorn scheduler.api:create_combined --factory --host 0.0.0.0 --port "$PORT" --forwarded-allow-ips '*'
