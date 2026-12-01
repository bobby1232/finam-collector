FROM python:3.12.16-slim-trixie

RUN apt-get update && \
    apt-get upgrade --yes && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ARG SOURCE_COMMIT=unknown
ARG PRODUCTION_BUILD=0
LABEL org.opencontainers.image.revision=${SOURCE_COMMIT}
RUN printf '%s\n' "$SOURCE_COMMIT" > /app/.image-revision && \
    if [ "$PRODUCTION_BUILD" = 1 ]; then touch /app/.production-image; fi

ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
