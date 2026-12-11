# Connecting agents to the hosted CMC

The hosted Causal Memory Core is one service that exposes every tool over
MCP and REST, protected by per-agent tokens.

| What | URL |
|---|---|
| MCP (Streamable HTTP, preferred) | `https://<your-cmc-domain>/mcp` |
| MCP (legacy SSE) | `https://<your-cmc-domain>/sse` |
| REST | `https://<your-cmc-domain>/events`, `/query`, `/query_as_ref`, `/event_chain`, `/maintenance`, `/stats`, `/whoami` |
| Health (public, no secrets) | `https://<your-cmc-domain>/health` |

Send the token as `Authorization: Bearer <token>` (or `X-API-Key: <token>`).

## Roles

| Role | Tools |
|---|---|
| `read` | `query`, `query_as_ref` |
| `write` | read + `add_event`, `add_event_chain` |
| `admin` | write + `run_memory_maintenance` |

Agents only see the tools their role allows. Every stored event records which
agent wrote it (`/stats` → `events_by_agent`).

## Add an agent (about 30 seconds)

1. Generate a token:

   ```bash
   python scripts/cmc_agent_token.py beatrice --role write
   ```

   It prints the token once and a line like `beatrice:write:<sha256>`.
2. Append that line to the `CMC_AGENT_KEYS` variable on the Railway service
   (comma-separated). Railway redeploys automatically.
3. Give the token to the agent using one of the configs below.

Revoke an agent by deleting its line. The server stores only hashes, and a
malformed `CMC_AGENT_KEYS` makes the server refuse all requests (fail closed)
instead of opening up.

## Client configs

Claude Desktop / any stdio-only client (via `mcp-remote`):

```json
{
  "mcpServers": {
    "cmc": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://<your-cmc-domain>/mcp",
               "--header", "Authorization:Bearer ${CMC_TOKEN}"],
      "env": { "CMC_TOKEN": "cmc_..." }
    }
  }
}
```

Cursor / VS Code / Windsurf / Codex (native remote MCP):

```json
{
  "mcpServers": {
    "cmc": {
      "url": "https://<your-cmc-domain>/mcp",
      "headers": { "Authorization": "Bearer cmc_..." }
    }
  }
}
```

Codex `~/.codex/config.toml`:

```toml
[mcp_servers.cmc]
url = "https://<your-cmc-domain>/mcp"
bearer_token_env_var = "CMC_TOKEN"
```

REST (scripts, mobile, other services):

```bash
curl -H "Authorization: Bearer $CMC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"query":"what happened with the deploy?"}' https://<your-cmc-domain>/query

# Retry-safe write: reuse the same idempotency_key on retries
curl -H "Authorization: Bearer $CMC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"effect_text":"Deployed v1.3.0","idempotency_key":"deploy-1.3.0"}' \
  https://<your-cmc-domain>/events
```

## Configuration

| Variable | Purpose |
|---|---|
| `CMC_AGENT_KEYS` | Agent registry `name:role:sha256` entries (required) |
| `OPENAI_API_KEY` | Optional. Enables LLM causal judgments; without it CMC runs in `heuristic` mode (semantic soft-links), reported on `/health` |
| `OPENAI_BASE_URL` | Optional OpenAI-compatible endpoint (OpenRouter, local, etc.) |
| `LLM_MODEL` | Default `gpt-4o-mini` |
| `DB_PATH` | Default `/app/data/causal_memory.db` (mount the Railway volume at `/app/data`) |
| `CMC_RATE_LIMIT_PER_MIN` | Per-agent request limit, default 300 |
| `CMC_CORS_ORIGINS` | Comma-separated browser origins; empty = no CORS |
| `MAINTENANCE_INTERVAL_HOURS` | Automatic vitality sweep interval, default 6 (0 disables) |

Run a single replica: DuckDB allows one writer per database file.
