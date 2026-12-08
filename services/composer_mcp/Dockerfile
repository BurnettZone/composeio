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

EXPOSE 8433
CMD ["python", "-m", "composer_mcp", "--host", "0.0.0.0"]
