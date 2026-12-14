# Operations: embeddings, backups, restore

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
