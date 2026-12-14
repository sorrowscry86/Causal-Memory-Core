# Causal Memory Core — hosted server (REST + MCP, per-agent auth)
# Static model2vec embeddings: no PyTorch, ~150 MB RSS, sub-second boot.
FROM python:3.12-slim AS builder
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
# Bake the embedding model into the image: no download at boot, no HF outage risk.
ENV HF_HOME=/opt/hf
ARG EMBEDDING_MODEL=minishlab/blink-8M
RUN python -c "from model2vec import StaticModel; m=StaticModel.from_pretrained('${EMBEDDING_MODEL}'); assert m.encode(['ok']).shape[1]>0"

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
