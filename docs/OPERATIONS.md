# Operations: embeddings, backups, restore, MCP

## Embeddings

- Default model: `minishlab/blink-8M` (model2vec, 256-dim, no PyTorch, ~155 MB RSS, sub-second load). It is baked into the Docker image and loaded offline.
- To use a transformer model instead, set `EMBEDDING_MODEL=all-MiniLM-L6-v2` (or similar) and `pip install sentence-transformers`.
- **Changing models is safe.** On startup the core compares the stored model and vector size (kept in `_cmc_meta`) with the live model. If they differ, it re-embeds every live and archived event in one transaction. Text, links, vitality and history are kept. The result appears as `migration` in `/health` and `/stats`.
- Thresholds:
  - `SIMILARITY_THRESHOLD` is the query-anchor cutoff. It defaults to 0.25 for blink and 0.5 for MiniLM.
  - `CAUSE_CANDIDATE_THRESHOLD` (default 0.15) is the shortlist floor for cause candidates.
  - `SOFT_LINK_THRESHOLD` (default 0.85) is the cutoff for heuristic links made without a judge.
- Similarity search runs inside DuckDB (`list_cosine_similarity`). Rows with a mismatched vector size or a zero vector are skipped.

## Backups

- Every `BACKUP_INTERVAL_HOURS` (default 24) the server writes a verified, gzipped DuckDB snapshot to `BACKUP_DIR` (default `<db dir>/backups`) and keeps `BACKUP_KEEP` copies (default 7).
- A snapshot is only kept once its row counts match the live database.
- The schedule is stored in the database, so restarts, redeploys and sleeps catch up on any overdue run rather than skipping it.
- Off-site copy: set `BACKUP_S3_BUCKET`, `BACKUP_S3_ENDPOINT`, `BACKUP_S3_ACCESS_KEY_ID`, `BACKUP_S3_SECRET_ACCESS_KEY` and optionally `BACKUP_S3_REGION` (default `auto`), `BACKUP_S3_URL_STYLE` (`virtual-host` or `path`) and `BACKUP_S3_PREFIX` (default `cmc/`).
  - This works with Railway Buckets, Tigris, R2 and S3.
  - Each run uploads the snapshot plus `latest.json`, retrying up to 3 times.
- Admin endpoints:
  - `POST /backup` runs a backup now.
  - `GET /backup/latest` downloads the newest snapshot.
- Health: `/health` reports `last_backup_at`, `last_backup_error` and `offsite_backup`.

## Restore drill

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" -o snap.duckdb.gz https://<host>/backup/latest
python -c "import sys; sys.path.insert(0,'src'); import cmc_backup; cmc_backup.restore_snapshot('snap.duckdb.gz','restored.db')"
duckdb restored.db "SELECT COUNT(*) FROM events"
```

To restore in production:

1. Stop the service.
2. Move the live `DB_PATH` file aside (keep it).
3. Put `restored.db` at `DB_PATH`.
4. Start the service and check `/health` and `/stats`.

## Causal judge (Liquid d1)

- Selection uses `CAUSAL_JUDGE`, which defaults to `auto`:
  - With `LIQUID_API_KEY` set, the server uses Liquid d1.
  - Otherwise, with `OPENAI_API_KEY` set, it uses the OpenAI-compatible LLM.
  - Otherwise it uses heuristic soft-links.
- To force a mode, set `CAUSAL_JUDGE` to `d1`, `llm` or `heuristic`. `d1` without a key refuses to start.
- **One call per new event:** the new event plus the shortlisted candidates (most similar recent events) go to a Choice question ("which caused it, or none") and a Noul question ("caused at all").
- **Decision bands** use the probability of the best non-`none` option:

  | Probability | Action |
  |---|---|
  | ≥ `D1_LINK_THRESHOLD` (0.8) | Link. The probability and model are stored on the event. |
  | ≥ `D1_REVIEW_THRESHOLD` (0.5) | Queued in `causal_reviews`, not linked. |
  | Lower | No link. |

- **Model:** `D1_MODEL` defaults to `d1.3-ultra`, which calibrated best on the CMC workflow set: 9/12 true pairs linked and no clear false links. Each call costs about $0.00001.
- **Reliability:**
  - `D1_TIMEOUT_S` (6) and `D1_RETRIES` (1) bound each call. Retries happen only on 5xx, 429 and network errors.
  - After 3 straight failures a circuit breaker pauses calls for 120 s. During errors the server falls back to heuristic linking.
  - The judge call runs outside the database lock, so a slow d1 response never blocks other reads or writes. Afterwards the write re-checks the idempotency key and drops a chosen cause that maintenance archived in the meantime.
  - `/health` → `judge` reports calls, errors, last error, latency and breaker state.
- **Reviews:**
  - `GET /reviews?status=pending` (read role) lists queued verdicts.
  - `POST /reviews/resolve {"event_id", "candidate_id", "accept"}` (admin role) links or rejects one. It is idempotent.

## MCP (SDK v2, protocol 2026-07-28)

- The server runs MCP Python SDK 2.3 (Python 3.11+). One server object speaks the stateless, handshake-free 2026-07-28 protocol and older protocols (2025-11-25 and earlier), so v1 and v2 clients both work.
- Endpoints, all behind the same agent tokens as REST:
  - `/mcp`: Streamable HTTP. Use this one.
  - `/sse` + `/messages/`: legacy SSE, for older clients.
- To connect a client, point it at `https://cmc-memory-live.up.railway.app/mcp` with the header `Authorization: Bearer <agent token>`. `mcp_config_railway.json` has an example. Clients that only speak stdio can use `npx mcp-remote <url> --header "Authorization: Bearer <token>"`.
- Results: tool failures (bad arguments, a forbidden role, core errors) return `isError: true` with a readable message. An unknown tool name returns JSON-RPC error -32602.
- `tools/list` only shows the tools the caller's role allows.
