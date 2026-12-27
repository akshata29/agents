# Multi-stage build for Finagent Dynamic App

# Stage 1: Build Frontend (Node 24 LTS is supported through April 2028).
FROM node:24-alpine AS frontend-builder

WORKDIR /app/frontend
COPY finagent_dynamic_app/frontend/package*.json ./
RUN npm ci
# Copy only build inputs, not host node_modules or an existing dist directory.
COPY finagent_dynamic_app/frontend/index.html finagent_dynamic_app/frontend/*.config.* finagent_dynamic_app/frontend/tsconfig*.json ./
COPY finagent_dynamic_app/frontend/src/ ./src/
RUN npm run build

# Stage 2: Build Backend
FROM python:3.11-slim AS backend-builder
WORKDIR /workspace/finagent_dynamic_app/backend
COPY constraints-maf128.txt /workspace/constraints-maf128.txt
COPY accelerator_common/pyproject.toml accelerator_common/README.md /workspace/accelerator_common/
COPY accelerator_common/src/ /workspace/accelerator_common/src/
COPY finagent_dynamic_app/backend/requirements.txt ./
# The frozen constraints were produced on Windows. Keep every other pin unchanged.
RUN python -c "from pathlib import Path; p = Path('/workspace/constraints-maf128.txt'); Path('/workspace/constraints-linux.txt').write_text(''.join(line for line in p.read_text(encoding='utf-8').splitlines(keepends=True) if not line.strip().lower().startswith('pywin32==')), encoding='utf-8')" \
    && python -m pip install --no-cache-dir -c /workspace/constraints-linux.txt -r requirements.txt \
    && python -m pip check

# Stage 3: Runtime
FROM python:3.11-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy Python dependencies from builder
COPY --from=backend-builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=backend-builder /usr/local/bin /usr/local/bin

# Add framework to Python path
ENV PYTHONPATH="/app:${PYTHONPATH}"

# Copy backend application
COPY finagent_dynamic_app/backend/app /app/app
COPY finagent_dynamic_app/backend/requirements.txt /app/

# Copy built frontend static files to be served by FastAPI
COPY --from=frontend-builder /app/frontend/dist /app/static

# Create necessary directories
RUN mkdir -p /app/reports /app/logs

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PORT=8000

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
