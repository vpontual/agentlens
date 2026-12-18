# AgentLens

AgentLens reads public pages and returns structured JSON for agents. Version 0.6.1 records the destination after redirects, separates publication and retrieval times, and reports failures and partial reads. See [the extraction contract](docs/reader.md).

![AgentLens landing page](static/screenshots/landing.png)

## Supported pages

- Documentation is grouped by heading with nested lists and tables counted once. The text budget and 50-section limit both apply.
- Articles use Trafilatura with a visible-body Markdown fallback when extraction fails or produces too little text.
- Product pages, search results, search forms and discussions can return specialized fields. PDFs and video transcripts use separate readers.

## Quick start

```bash
# Docker (recommended)
docker run -p 7001:7001 agentlens

# Or from source
git clone git@github.com:vpontual/agentlens.git && cd agentlens
pip install -r requirements.txt
python -m playwright install chromium
uvicorn main:app --host 0.0.0.0 --port 7001
```

## API

### Parse a URL (`/parse`)

```bash
# POST keeps the requested URL out of the request path
curl -X POST http://localhost:7001/parse -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","max_tokens":1000,"include_links":false,"include_actions":false}'
```

**Example article response**
```json
{
  "source": "https://example.com",
  "final_url": "https://example.com/",
  "status_code": 200,
  "retrieved_at": "2026-12-18T20:00:00+00:00",
  "cache_hit": false,
  "truncated": false,
  "type": "article",
  "title": "Example Domain",
  "content": "This domain is for use in documentation examples.",
  "token_estimate": 12,
  "render_mode": "static",
  "actions": [],
  "links": [],
  "agent_hint": "Page: Example Domain | Type: article | Actions: 0"
}
```

### Agent Manifest (`/agent-manifest`)

Returns only links, forms, and buttons — zero content extraction. Use this to scout a site's structure before committing tokens to a full parse.

```bash
# GET
curl "http://localhost:7001/agent-manifest?url=https://example.com"
```

### Batch Parse (`/batch-parse`)

Process multiple URLs in a single request, returned via HTTP Streaming as Newline-Delimited JSON (JSONL) as they complete.

```bash
# POST
curl -X POST "http://localhost:7001/batch-parse" \
     -H "Content-Type: application/json" \
     -d '{"urls": ["https://example.com", "https://example.org"]}'
```

## For AI Agents

AgentLens is designed to be used autonomously by LLMs.

### 1. Self-Onboarding
Tell your model to read its own manual:
> "Run `curl https://your-agentlens-host/instructions` and follow the instructions."

Set the `AGENTLENS_PUBLIC_URL` environment variable so the instructions include your real base URL with full endpoint examples. The instructions also prompt the agent to save the config to memory, so it persists across context compaction.

### 2. Tool Definition (Function Calling)
If your model supports tool calling, use this schema:
```json
{
  "name": "web_browse",
  "description": "Fetch and parse any URL into structured, agent-ready data.",
  "parameters": {
    "type": "object",
    "properties": {
      "url": { "type": "string", "description": "The URL to read." },
      "force_browser": { "type": "boolean", "description": "Use for JS-heavy or protected sites." }
    },
    "required": ["url"]
  }
}
```

### 3. System Prompt Injection
For models without native tool support:
> "You have access to a web proxy at `http://localhost:7001/parse?url={URL}`. It returns structured JSON. Check the returned status and content warnings. Use `force_browser=true` only for permitted pages that require JavaScript."


## Testing

The project includes a robust test suite covering heuristics, interaction mapping, and API endpoints.

```bash
# Run all tests
pytest tests/

# Run with coverage
pytest --cov=main tests/
```

## Stack
Python 3.13+ · FastAPI · Trafilatura · Playwright · BeautifulSoup · httpx
