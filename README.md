# cloudflare-bypasser

A small Python library that opens a page behind Cloudflare's Turnstile
challenge with [Camoufox](https://github.com/daijro/camoufox) and returns a
valid `cf_clearance` cookie. If the challenge doesn't clear automatically, it
locates the Turnstile checkbox and clicks it directly.

Cloudflare's widget isn't a simple thing to find: its iframe isn't reliably
surfaced through Playwright's own frame tracking on Camoufox/Firefox, and its
wrapper attaches a *closed* shadow root that hides it from a JS-side DOM walk
too. This library resolves the iframe by walking the shadow DOM and loads a
small bundled Firefox addon that forces every shadow root open before any
page script runs, so the checkbox can actually be found and clicked. If the
click still doesn't clear the challenge, it falls back to waiting for a
human to solve it by hand in a visible (`headless=False`) browser window.
A cf_clearance cookie appearing is also not treated as final proof by
itself — some sites re-issue the checkbox shortly after, so this retries the
click a few times and raises a dedicated error if it keeps coming back
instead of actually clearing.

## Features

- `get_clearance(url, timeout_ms, headless)` — one call, returns the full
  cookie jar for the site (`cf_clearance` plus any session/CSRF cookies the
  site itself set alongside it) and the user agent that solved it.
- Detects whether the challenge already passed before attempting any click.
- Retries the click and raises a dedicated error if the checkbox keeps
  reappearing instead of the challenge actually clearing.
- Typed exception hierarchy so callers can distinguish navigation, browser
  interaction, timeout, challenge-loop, and missing-cookie failures.
- Fully type-hinted (ships a `py.typed` marker).

## Requirements

- Python >= 3.12

## Installation

```
pip install git+https://github.com/AnakynDev/cloudflare-bypasser.git
```

Camoufox bundles a patched Firefox build that needs to be downloaded once
after installing:

```
python -m camoufox fetch
```

### Development install

`uv` is just the tool this project happens to be developed with — it's not
required. Any standard Python packaging tool works, since dependencies are
declared in `pyproject.toml`:

```
git clone https://github.com/AnakynDev/cloudflare-bypasser.git
cd cloudflare-bypasser
pip install -e .
python -m camoufox fetch
```

Or, with `uv`:

```
git clone https://github.com/AnakynDev/cloudflare-bypasser.git
cd cloudflare-bypasser
uv venv
uv sync
python -m camoufox fetch
```

## Usage

### Basic

Catch `CloudflareBypasserError`, the common base class, when you don't need
to distinguish why the bypass failed:

```python
from cloudflare_bypasser import CloudflareBypasserError, get_clearance

URL = "https://example.com"

try:
    clearance = get_clearance(URL, timeout_ms=15000, headless=False)
except CloudflareBypasserError as e:
    print(f"Failed to bypass Cloudflare: {e}")
else:
    print(f"cf_clearance: {clearance['cf_clearance']}")
    print(f"cookies: {clearance['cookies']}")
    print(f"user_agent: {clearance['user_agent']}")
```

See [`examples/basic_usage.py`](examples/basic_usage.py) for the full script.

### Handling specific failures

Catch individual exceptions when the caller should react differently
depending on where the bypass failed (see [Exceptions](#exceptions) below):

```python
from cloudflare_bypasser import (
    BrowserTimeoutError,
    ChallengeLoopError,
    ClearanceNotFoundError,
    NavigationError,
    get_clearance,
)

URL = "https://example.com"

try:
    clearance = get_clearance(URL, timeout_ms=15000, headless=False)
except NavigationError as e:
    print(f"Could not reach {URL}: {e}")
except BrowserTimeoutError as e:
    print(f"Challenge widget never appeared: {e}")
except ChallengeLoopError as e:
    print(f"Checkbox kept reappearing instead of clearing: {e}")
except ClearanceNotFoundError as e:
    print(f"Challenge did not resolve into a clearance cookie: {e}")
else:
    print(f"cf_clearance: {clearance['cf_clearance']}")
    print(f"cookies: {clearance['cookies']}")
    print(f"user_agent: {clearance['user_agent']}")
```

## API

### `get_clearance(url: str, timeout_ms: int, headless: bool, profile_dir: str | None = None) -> dict`

Navigates to `url` and returns a dict with the `cf_clearance` cookie value,
the full `cookies` jar for the site (name -> value), and the `user_agent`
that solved the challenge, once the Cloudflare Turnstile challenge is passed
(automatically or via a click). Replay `cookies` and `user_agent` together
on every subsequent request — Cloudflare binds the clearance cookie to the
client fingerprint (User-Agent included) that solved it, and a mismatched
User-Agent gets the cookie rejected. Some sites also gate on their own
session/CSRF cookies set alongside `cf_clearance`, which is why the full
jar is returned instead of just that one cookie.

`profile_dir` is optional and off by default. Pass a directory to reuse a
persistent Firefox profile across calls instead of a fresh throwaway one
every time — some fingerprint signals (WebGPU adapter, WebRTC's H.264 codec
entry) only look genuine once a profile has had time to accumulate real
state. See [`docs/browser-policies.md`](docs/browser-policies.md) for both
cases this fixes, and why each also requires a one-time manual change to
the installed browser bundle.

### Exceptions

All exceptions live in `cloudflare_bypasser` and derive from
`CloudflareBypasserError`:

```
CloudflareBypasserError
├── BrowserError
│   ├── NavigationError            # navigating to the URL failed
│   └── BrowserInteractionError    # mouse/locator interaction failed
├── BrowserTimeoutError            # the Turnstile widget never attached
├── ClearanceNotFoundError         # cf_clearance cookie was never set
└── ChallengeLoopError             # checkbox kept reappearing instead of clearing
```

Catch `CloudflareBypasserError` for a catch-all, or a specific subclass to
handle a particular failure mode.

## Development

This project is developed with [uv](https://docs.astral.sh/uv/), but `uv` is
not a hard requirement — `pyproject.toml` is the single source of truth for
dependencies, so `pip`, `poetry`, or `pdm` work just as well. `uv.lock` only
pins exact versions for `uv`-based contributor setups; it's ignored by every
other tool.

```
uv venv
uv sync
```

### Testing

```
uv run pytest
```

Without `uv`: `pip install -e . pytest ruff`, then `pytest`.

### Linting

```
uv run ruff check .
```

## License

MIT — see [LICENSE](LICENSE).
