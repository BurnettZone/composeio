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

# Who can reach this server has no login behind it. Inside a container a process that listens on
# 127.0.0.1 cannot be reached through a published port, so the image listens on the container's own
# address, and WHO can reach it is decided where the port is published:
#   docker run -p 127.0.0.1:8433:8433 ...   this machine only
#   docker run -p 8433:8433 ...             every address the host has (the server logs a WARNING)
# With network_mode: host there is no publishing step, so docker-compose.yml sets MCP_HOST itself.
ENV MCP_HOST=0.0.0.0
EXPOSE 8433
CMD ["python", "-m", "composer_mcp"]
