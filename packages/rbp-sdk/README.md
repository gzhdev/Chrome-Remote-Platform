# `rbp-sdk` — RBP Python Client SDK

Independent synchronous & async client SDK for Remote Browser Pool (Python `>= 3.11`). Zero dependency on Browser Use.

## Configuration

Set via arguments or environment variables:
- `RBP_BASE_URL` (e.g. `https://browser.example.com`)
- `RBP_API_KEY` (`rbp_<prefix>_<secret>`)
- `RBP_CA_BUNDLE` (optional private CA PEM file path)

## Quick Start (Async + Browser Use 1.0.6)

See [`examples/browser_use_remote.py`](examples/browser_use_remote.py):

```python
from rbp_sdk import RbpAsyncClient
from browser_use import Browser

async with RbpAsyncClient() as rbp:
    async with await rbp.acquire(profile_id="...", wait_timeout=60) as session:
        browser = Browser(cdp_url=await session.cdp_url(), keep_alive=True)
        ...
```
