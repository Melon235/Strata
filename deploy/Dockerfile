FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_CACHE=/models/hub

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 strata \
    && useradd --uid 10001 --gid 10001 --create-home strata

WORKDIR /app
COPY vendor/AtlasRAG/pyproject.toml vendor/AtlasRAG/README.md vendor/AtlasRAG/alembic.ini vendor/AtlasRAG/
COPY vendor/AtlasRAG/src/ vendor/AtlasRAG/src/
COPY vendor/AtlasRAG/migrations/ vendor/AtlasRAG/migrations/
COPY pyproject.toml README.md ./
COPY src/ src/
COPY data/snapshots/manifest.json data/snapshots/manifest.json
COPY data/probe_map.yaml data/probe_map.yaml

RUN python -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu126 'torch==2.13.0' \
    && python -m pip install --no-cache-dir 'transformers==5.19.0' 'huggingface-hub==1.33.0' ./vendor/AtlasRAG . \
    && install -o strata -g strata -d /app/data/snapshots/materialized

USER strata
CMD ["python", "-m", "strata.mcp_server"]
