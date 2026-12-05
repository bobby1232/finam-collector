FROM node:22-bookworm-slim AS chart-build

WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN npm ci --prefix frontend --no-audit --no-fund
COPY frontend/build.mjs frontend/index.html frontend/chart.css frontend/NOTICE frontend/LICENSE.fancy-canvas ./frontend/
COPY frontend/src ./frontend/src
RUN npm --prefix frontend run build

FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY finam_mcp/__init__.py finam_mcp/analytics.py finam_mcp/market.py ./finam_mcp/
COPY telegram_signals/*.py ./telegram_signals/
COPY telegram_signals/reports/*.py ./telegram_signals/reports/
COPY --from=chart-build /build/app/static/chart ./app/static/chart

ARG VCS_REF=unknown
LABEL org.opencontainers.image.revision=${VCS_REF}

ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
