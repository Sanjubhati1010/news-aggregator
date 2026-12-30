# News Collector

A fault-isolated RSS/Atom news collector that fetches headlines and short summaries from configurable sources, strips HTML and tracking codes, obeys `robots.txt`, and writes clean UTF-8 JSON to `output/news.json`.

---

## Project Structure

```text
news-aggregator/
├── collector.py           # RSS/Atom collector, cleaner, robots.txt & rate limiter, CLI loop
├── sources.json           # Configurable feed list (name, url, category, enabled)
├── requirements.txt       # Runtime dependencies (fresh venv ready)
├── requirements-dev.txt   # Runtime + test and lint tools (pytest, pytest-asyncio, ruff)
├── pyproject.toml         # Project, ruff, and pytest configuration
├── .env.example           # Environment variable reference
├── output/
│   └── news.json          # Generated UTF-8 JSON feed output
└── tests/
    ├── fixtures/          # Offline RSS/Atom XML test fixtures
    └── test_collector.py  # Offline unit and integration tests
```

---

## Setup

Requires **Python 3.12+**.

### 1. Runtime only (to run `collector.py`)

```bash
python -m venv .venv
```

Activate the virtual environment:
- **Windows (PowerShell):** `.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Install runtime dependencies:

```bash
pip install -r requirements.txt
```

### 2. Development & testing (to run `pytest` and `ruff`)

```bash
pip install -r requirements-dev.txt
```

*(Alternatively, if using `uv`: `uv sync` installs both runtime and dev dependencies into `.venv`.)*

---

## How to Run

### Single run (recommended for cron or quick checks)

```bash
python collector.py --once
```

### Continuous 30-minute loop (default)

```bash
python collector.py
```

- Runs immediately, then waits **30 minutes** (`1800` seconds) before the next run.
- Each 30-minute run re-checks `robots.txt` fresh (never reusing a stale cache from a previous run).
- If one run fails unexpectedly, the error is logged and the loop continues on schedule.
- Press **`Ctrl+C`** to exit cleanly without a traceback.

Optional CLI flags:
- `--once` — Run once and exit.
- `--interval <seconds>` — Override loop pause in seconds (e.g., `python collector.py --interval 600`).

---

## Settings

`collector.py` reads configuration from environment variables (with safe defaults listed in [.env.example](.env.example)):

| Variable | Default | Description |
| --- | --- | --- |
| `SOURCES_PATH` | `sources.json` | Path to feed configuration JSON |
| `OUTPUT_PATH` | `output/news.json` | Output JSON file path |
| `FETCH_TIMEOUT_SECONDS` | `10.0` | HTTP request timeout per request |
| `FETCH_MAX_CONCURRENCY` | `5` | Maximum concurrent hosts |
| `SUMMARY_MAX_LENGTH` | `280` | Max character length for short summaries |
| `SITE_DELAY_SECONDS` | `1.0` | Minimum pause (seconds) between requests to the same host |
| `RUN_INTERVAL_SECONDS` | `1800` | Loop interval in seconds (default 30 minutes) |
| `USER_AGENT` | `news-aggregator/0.2 (+https://github.com/Sanjubhati1010/news-aggregator)` | `User-Agent` sent on all requests |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

### `sources.json` Format

Each entry is an object with:
- `name` (string, required): Display name saved as `source`.
- `url` (string, required): `http` or `https` feed URL.
- `category` (string, optional): Category label.
- `enabled` (boolean, optional, default `true`): Set to `false` to skip a source.

---

## Output Format for Samarth (`output/news.json`)

The collector writes a **UTF-8** JSON array (`ensure_ascii=False`) to `output/news.json`:

```json
[
  {
    "title": "Headline text with all HTML removed",
    "link": "https://example.com/article?id=42",
    "source": "Example Source",
    "published_at": "2026-12-30T15:44:11Z",
    "summary": "Short plain-text summary up to 280 characters."
  }
]
```

### Field Reference & Guarantees
- **`title`** (`string`): Plain text with all HTML tags/scripts stripped. Entries without a valid title are skipped.
- **`link`** (`string`): Normalized `http`/`https` URL with `#fragment` and tracking parameters (`utm_*`, `at_medium`, `at_campaign`, `fbclid`, `gclid`) stripped, while article-identifying query parameters (such as `?id=42`) are preserved without re-encoding. Duplicate links are removed.
- **`source`** (`string`): Source `name` from `sources.json`.
- **`published_at`** (`string | null`): **ISO 8601 UTC** timestamp ending in `"Z"` (e.g. `"2026-12-30T15:44:11Z"`), or `null` when the upstream feed provides no date.
- **`summary`** (`string`): Plain-text short summary (max `SUMMARY_MAX_LENGTH` chars, never full articles), or `""` when missing or boilerplate-only (e.g. `"Comments"`).
- **Ordering:** Sorted **newest first** by `published_at`, with undated (`null`) items placed last.
- **Safe writes:** Output is written to a temporary file in `output/` and swapped atomically via `os.replace`. If **all** feeds fail/are skipped, or if the final article list is empty, the previous `output/news.json` is kept untouched.

---

## How `robots.txt` & Politeness Are Handled

1. **Checked every run & cached per site:** On each run, `<scheme>://<host>/robots.txt` is fetched once per site origin and cached only for that run (next 30-minute run checks `robots.txt` again).
2. **Rule matching:** Supports `User-agent` selection, `*` wildcards, `$` end anchors, longest-match `Allow`/`Disallow` precedence, and `Crawl-delay`.
3. **Decision policy:**
   - `2xx`: Obeys parsed rules; disallowed feeds are skipped and never bypassed.
   - `404`: Allowed.
   - Timeout, `5xx`, network error, or non-`2xx`/`404` status: Skips that site for the current run while other feeds continue.
4. **Redirects:** Follows up to 5 HTTP redirects for both `robots.txt` and feeds. If a feed redirects to another host, that target host's `robots.txt` and rate limit are checked **before** requesting the redirected URL.
5. **Per-site rate limiting:** Serializes requests to the same host and pauses `max(SITE_DELAY_SECONDS, Crawl-delay)` between requests (including after the `robots.txt` request).

---

## Running Tests & Linting

All tests run **100% offline** using saved sample feeds in `tests/fixtures/`, `httpx.MockTransport`, and an injected fake clock (no real sleeping):

```bash
ruff check .
ruff format --check .
pytest -v
```
