# Multi-stage build for the patterns app.
# BUILD CONTEXT = REPOSITORY ROOT (the image installs ./accelerator_common):
#   docker build -f patterns/Dockerfile -t patterns .
#
# Stage 1: Build Frontend
FROM node:18-alpine AS frontend-builder

WORKDIR /app/frontend

# Copy frontend package files
COPY patterns/frontend/package*.json ./
RUN npm ci

# Copy frontend source and build
COPY patterns/frontend/ ./
RUN npm run build

# Stage 2: Build Backend dependencies (accelerator_common + app requirements)
FROM python:3.11-slim AS backend-builder

# The layout mirrors the repo so requirements.txt's ../../accelerator_common resolves:
#   /app/accelerator_common  and  /app/patterns/backend
WORKDIR /app/patterns/backend

RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ \
    && rm -rf /var/lib/apt/lists/*

COPY constraints-maf128.txt /app/constraints-maf128.txt
COPY accelerator_common /app/accelerator_common
COPY patterns/backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -c /app/constraints-maf128.txt

# Stage 3: Runtime
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Copy Python dependencies from builder
COPY --from=backend-builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=backend-builder /usr/local/bin /usr/local/bin

# Add backend to Python path and expose frontend dist location
ENV PYTHONPATH=/app/backend
ENV FRONTEND_DIST_PATH=/app/frontend/dist

# Copy backend application code and config
COPY patterns/backend /app/backend

# Copy built frontend static files to be served by FastAPI
COPY --from=frontend-builder /app/frontend/dist /app/frontend/dist

# Create necessary directories
RUN mkdir -p /app/backend/logs /app/backend/data

# Run as a non-root user
RUN useradd --system --uid 10001 appuser && chown -R appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

WORKDIR /app/backend

CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
