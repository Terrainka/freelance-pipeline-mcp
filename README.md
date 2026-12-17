# Freelance Pipeline MCP Server

An MCP server that lets Claude log and analyse freelance jobs and proposals in Google Sheets.
Nothing is written until you approve it.

Ask Claude things like:

- "Have I seen a job like this before? How did it end?"
- "Log this job as skipped: the client pays $5/hr on average."
- "Which kind of opening line gets my proposals opened?"
- "How many Connects did I really spend in November, after refunds?"

## What it provides

| Tool | What it does | Writes? |
|---|---|---|
| `find_similar_jobs` | Past jobs that match keywords, with the decision and the outcome | no |
| `get_job` | One job with its client and proposal | no |
| `list_proposals` | Sent proposals by status and date | no |
| `stats` | Open rate by hook type, Connects by month, no-code vs code demand by month | no |
| `log_job` | Prepare a row for an evaluated job and its client | after approval |
| `log_proposal` | Prepare a row for a sent proposal | after approval |
| `update_status` | Prepare a status change | after approval |
| `confirm_write` | Save a prepared change | yes |

Resources: `pipeline://schema`, `job://{job_id}`, `pipeline://stats/{month}`.
Prompts: `review_job`, `weekly_review`.

## How approval works

1. A write tool prepares the change and saves nothing.
2. If the client supports MCP elicitation, the user sees a form with every field that will change.
   Otherwise the tool returns a preview and a one-time token, valid for 10 minutes, and
   `confirm_write` saves it.
3. If the row was edited in the meantime, the save is rejected instead of overwriting the edit.
4. Every save, refusal and failure is recorded in the `Log` sheet.

The server cannot see whether a person or the model decided to call `confirm_write`. In clients
without elicitation, keep that tool on "ask every time" and do not choose "always allow".

## Reliability

- Logging the same job twice updates its row. There are no duplicates, and a field you leave out keeps its value.
- Rate limits, 5xx and network errors are retried with exponential backoff. Before repeating an
  append, the server checks whether the first attempt reached the sheet.
- Text from job posts is written as plain text, so it never runs as a spreadsheet formula.
- A mistyped cell is skipped and reported in `warnings`. It does not break the statistics.
- `stats` warns when a sample is too small to compare.

## Setup

Requires Python 3.12+.

```
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

### Google Sheets

1. In Google Cloud, enable the **Google Sheets API** and create a **service account** with no roles.
2. Create a JSON key for it and keep the file outside this folder.
3. Create an empty spreadsheet and share it with the service account email as **Editor**.
4. Set the variables from [.env.example](.env.example) and create the sheets:

```
freelance-pipeline-mcp init
```

The service account can open only the spreadsheets you share with it.

### Without a Google account

Set `FPM_STORAGE=sqlite` and run `freelance-pipeline-mcp init`. The data goes to a local `pipeline.db`.

### Claude Desktop

```json
{
  "mcpServers": {
    "freelance-pipeline": {
      "command": "C:\\path\\to\\freelance-pipeline-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "freelance_pipeline_mcp"],
      "env": {
        "FPM_SPREADSHEET_ID": "...",
        "FPM_GOOGLE_CREDENTIALS": "C:\\path\\to\\key.json"
      }
    }
  }
}
```

## Remote mode (Streamable HTTP)

```
set FPM_API_TOKEN=<at least 32 random characters>
freelance-pipeline-mcp serve --http --port 8080
```

- Every request needs `Authorization: Bearer <token>`. Only `GET /health` is open.
- The token is compared in constant time. A server started without a token, or with one shorter than 32 characters, refuses to run.
- The server is stateless. Any instance can answer any request, and a restart loses no session.
- Set `FPM_ALLOWED_HOSTS` (for example `my-service.run.app`) to turn on Host header checks.

Connect Claude Code:

```
claude mcp add --transport http freelance-pipeline https://<host>/mcp --header "Authorization: Bearer <token>"
```

### OAuth for claude.ai

claude.ai custom connectors sign in with OAuth, not a fixed header. Set `FPM_PUBLIC_URL` to the
server's public address and the server also becomes its own OAuth 2.1 authorization server:

- discovery (RFC 9728 protected resource metadata, RFC 8414 server metadata), dynamic client
  registration (RFC 7591), authorization code with PKCE (S256), refresh tokens;
- the owner approves a connection on a small login page by entering the access key (`FPM_API_TOKEN`);
- clients may only redirect to Claude's callback (`https://claude.ai/api/mcp/auth_callback`,
  `https://claude.com/...`) or to a local port;
- client ids, codes and tokens are signed JWTs, so nothing is lost when Cloud Run stops an idle
  instance. Codes work once; access tokens last 1 hour, refresh tokens 30 days. Changing
  `FPM_API_TOKEN` revokes all of them;
- the access key itself still works as a bearer token, for Claude Code and scripts.

In claude.ai: Settings → Connectors → Add custom connector, URL `https://<host>/mcp`, then Connect.

### Docker

```
docker build -t freelance-pipeline-mcp .
docker run -p 127.0.0.1:8080:8080 -e FPM_SPREADSHEET_ID=... -e FPM_API_TOKEN=... \
  -e FPM_GOOGLE_CREDENTIALS=/secrets/key.json -v /path/to/key.json:/secrets/key.json:ro freelance-pipeline-mcp
```

The image runs as a non-root user and holds no keys.

### Google Cloud Run

On Cloud Run no key file is needed. The service runs as the service account that the spreadsheet is
shared with, and the token comes from Secret Manager:

```
gcloud run deploy freelance-pipeline --source . --region europe-west1 \
  --service-account <name>@<project>.iam.gserviceaccount.com \
  --set-env-vars FPM_SPREADSHEET_ID=<id>,FPM_PUBLIC_URL=https://<service-url> \
  --set-secrets FPM_API_TOKEN=fpm-api-token:latest \
  --max-instances 1 --allow-unauthenticated
```

- `--allow-unauthenticated` only lets requests reach the server. The server itself still requires the
  bearer token: MCP clients cannot send Google identity tokens.
- `--max-instances 1`: prepared changes wait for confirmation in memory, so the confirmation has to
  reach the same instance.

`scripts/http_check.py` checks a running server: health, refusal without the token, and the read tools.

## Tests

```
.venv\Scripts\python -m pytest
```

The tests call the server through a real MCP client: in-process, as a stdio subprocess and over HTTP,
on both the current and the previous generation of the protocol. Google Sheets failures are simulated.

## License

MIT
