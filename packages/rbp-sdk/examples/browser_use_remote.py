"""Example: Drive a remote RBP Windows Chrome instance with Browser Use 1.0.6."""

from __future__ import annotations

import asyncio
import os

from browser_use import Agent, Browser  # Pinned browser-use==1.0.6
from rbp_sdk import RbpAsyncClient


async def main() -> None:
    profile_id = os.environ.get("RBP_PROFILE_ID")
    async with RbpAsyncClient() as rbp:
        async with await rbp.acquire(profile_id=profile_id, wait_timeout=60) as session:
            cdp_url = await session.cdp_url()
            # keep_alive=True ensures Agent completion preserves the persistent Chrome instance
            browser = Browser(cdp_url=cdp_url, keep_alive=True)
            agent = Agent(
                task="Open https://example.com and summarize the heading.",
                browser=browser,
            )
            result = await agent.run(max_steps=10)
            print("Agent finished:", result.output)


if __name__ == "__main__":
    asyncio.run(main())
