# threads-public-views

A minimal, standalone Python CLI and module that reads public **view** (plus **like** and **reply** when exposed on the public page) counts for Threads posts using stateless headless Chromium. No login and no session state are required.

## Features

- **Unauthenticated & stateless**: Launches a clean browser context with no saved session state.
- **Honest results**: Returns `null` (`None` in Python) whenever a metric cannot be read cleanly instead of coercing missing values to `0`.
- **URL normalization**: Automatically converts `threads.net` post URLs to canonical `https://www.threads.com` URLs and strips query parameters.
- **Bandwidth & RAM friendly**: Blocks images, fonts, and video streams during page load and applies low-memory Chromium flags.
- **Flexible output**: Export single or batch lookups as `json` or `csv`.
- **Optional networking flags**: Supports user-supplied `--bind-ip` (local IPv4/IPv6 egress via a loopback bridge) or `--proxy` (disabled by default).

## Quick Start

```bash
git clone https://github.com/YOUR_USERNAME/threads-public-views.git
cd threads-public-views
pip install -r requirements.txt
playwright install chromium
```

## CLI Usage

Fetch a single public post (JSON output):

```bash
python threads_views.py "https://www.threads.com/@nasa/post/DhYF8iAnqX4"
```

Older `threads.net` links are normalized automatically:

```bash
python threads_views.py "https://www.threads.net/@nasa/post/DhYF8iAnqX4" --output json
```

Batch read from a file (`#` comment lines and blank lines are ignored) and export CSV:

```bash
python threads_views.py --file urls.txt --output csv --pace 3.5 > metrics.csv
```

Optional outbound IP binding or proxy (off by default):

```bash
python threads_views.py "https://www.threads.com/@nasa/post/DhYF8iAnqX4" --proxy http://127.0.0.1:8080
python threads_views.py "https://www.threads.com/@nasa/post/DhYF8iAnqX4" --bind-ip 2001:db8::10
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `urls` | - | One or more Threads post URLs |
| `-f`, `--file` | `None` | Text file with one Threads URL per line |
| `-o`, `--output` | `json` | Output format (`json` or `csv`) |
| `--pace` | `3.0` | Delay in seconds between consecutive URLs |
| `--timeout` | `30.0` | Per-page navigation timeout in seconds |
| `--bind-ip` | `None` | Optional local IPv4 or IPv6 address for outbound traffic |
| `--proxy` | `None` | Optional proxy URL (`http`, `https`, `socks5`, `socks5h`) |
| `--version` | - | Print version and exit |

## Sample JSON Output

```json
[
  {
    "url": "https://www.threads.com/@nasa/post/DhYF8iAnqX4",
    "views": 255000,
    "likes": 7500,
    "replies": 213,
    "status": "ok",
    "error": null,
    "fetched_at": "2026-12-28T09:15:00Z"
  },
  {
    "url": "https://www.threads.com/@example/post/MissingViews",
    "views": null,
    "likes": null,
    "replies": null,
    "status": "unavailable",
    "error": "views_not_found",
    "fetched_at": "2026-12-28T09:15:06Z"
  }
]
```

Possible `status` values:
- `ok`: Views were parsed and passed basic consistency checks.
- `unavailable`: Page loaded without a block, but no public view counter was found (`views` is `null`).
- `suspect`: Parsed likes or replies exceeded views (`views` is set to `null`).
- `blocked`: The page redirected to a login or challenge wall.
- `error`: Invalid URL, navigation timeout, or unexpected browser error.

## Python API

```python
from threads_views import fetch_post_views, fetch_views

single = fetch_post_views("https://www.threads.net/@nasa/post/DhYF8iAnqX4")
print(single.to_dict())

batch = fetch_views(
    [
        "https://www.threads.com/@nasa/post/DhYF8iAnqX4",
    ],
    pace=3.0,
    timeout=30.0,
)
```

## Resource Usage & Polite Pacing

- Headless Chromium typically consumes **~300-400 MB RAM** while running. Batch lookups reuse a single browser instance and close all resources in a `finally` block.
- Keep `--pace` at **3.0 seconds or higher** for batch jobs to avoid unnecessary load and reduce the chance of temporary rate limits.

## Disclaimer

This tool only reads publicly visible, unauthenticated data from Threads post pages. It does not log in, bypass access controls, or handle private content. Users are solely responsible for complying with the platform's Terms of Service, rate limits, and applicable laws in their jurisdiction.

## License

MIT License. See [LICENSE](LICENSE).
