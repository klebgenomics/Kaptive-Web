FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Set working directory
WORKDIR /app

# Enable Python bytecode compilation for faster startup
ENV UV_COMPILE_BYTECODE=1

# Copy from the cache instead of linking since it's a mounted volume
ENV UV_LINK_MODE=copy

# Copy the dependency manifests
COPY pyproject.toml uv.lock ./

# Install dependencies (without the project itself) to cache the layer
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Copy the rest of the project source
COPY src ./src
COPY README.md LICENSE ./

# Accept the version explicitly to avoid needing git installed in the slim container
ARG SETUPTOOLS_SCM_PRETEND_VERSION
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${SETUPTOOLS_SCM_PRETEND_VERSION}

# Install the project
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Add the virtual environment to the PATH so 'kaptive-web', 'kaptive', and 'uvicorn' are available globally
ENV PATH="/app/.venv/bin:$PATH"

# Expose the standard FastAPI port
EXPOSE 8000

# Set the default entrypoint for the container
CMD ["uvicorn", "kaptive_web.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
