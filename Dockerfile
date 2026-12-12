# Causal Memory Core — hosted server (REST + MCP, per-agent auth)
FROM python:3.12-slim AS builder
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt constraints.txt ./
# CPU-only PyTorch keeps the image ~1.5GB smaller than the CUDA build.
RUN pip install --no-cache-dir torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt -c constraints.txt
# Bake the embedding model into the image: no download at boot, no HF outage risk.
ENV HF_HOME=/opt/hf
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /opt/hf /opt/hf
COPY config.py ./
COPY src ./src
COPY scripts/cmc_agent_token.py ./scripts/
RUN mkdir -p /app/data
ENV PYTHONPATH=/app:/app/src \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/opt/hf \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    DB_PATH=/app/data/causal_memory.db \
    CMC_LLM_OPTIONAL=true \
    HOST=0.0.0.0 \
    PORT=8000
EXPOSE 8000
# Runs as root so Railway volumes (mounted root-owned) are writable.
CMD ["python", "-m", "src.cmc_server"]
