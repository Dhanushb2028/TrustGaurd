# Stage 1: build the analyst console (React + TypeScript + Tailwind).
FROM node:22-slim AS console
WORKDIR /web
COPY web/console/package.json web/console/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/console/ ./
RUN npm run build

# Stage 2: the Python services (ingestion gateway, console API, rule generator, workers).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
# LightGBM needs the OpenMP runtime.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY services ./services
COPY data ./data
RUN pip install --no-cache-dir .

COPY infra ./infra
COPY scripts ./scripts
COPY --from=console /web/dist ./web/console/dist

# Run as an unprivileged user; the services need no write access outside /app/var.
RUN useradd --create-home --uid 10001 trustguard && mkdir -p /app/var && chown -R trustguard /app/var
USER trustguard

EXPOSE 8000 8080
CMD ["uvicorn", "--factory", "services.ingestion.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
