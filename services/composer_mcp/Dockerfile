FROM python:3.12-slim
WORKDIR /app

# Install composeio library first (local package, not on PyPI). composeio
# depends on composebus==0.1.5, shipped beside it by build.sh: one pip command
# installs both from local source.
COPY composeio_lib/ /tmp/composeio_lib/
RUN pip install --no-cache-dir /tmp/composeio_lib/composebus /tmp/composeio_lib/ && rm -rf /tmp/composeio_lib/

# Install MCP server dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy MCP server code
COPY composer_mcp/ ./composer_mcp/

# This server has no login. A process that listens on 127.0.0.1 inside a container cannot be reached
# through a published port, so this image listens on every address of the container, and the published
# port decides who can reach it:
#   docker run -e MCP_PORT=8433 -p 127.0.0.1:8433:8433 ...   this machine only
#   docker run -e MCP_PORT=8433 -p 8433:8433 ...             every address the host has
# The server cannot see which of the two you chose, so it logs the WARNING in both cases.
# With network_mode: host no port is published, so docker-compose.yml sets MCP_HOST itself.
ENV MCP_HOST=0.0.0.0
EXPOSE 8433
CMD ["python", "-m", "composer_mcp"]
