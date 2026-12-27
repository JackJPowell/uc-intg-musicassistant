"""Helpers for waiting on Music Assistant's background listener."""

from __future__ import annotations

import asyncio
from contextlib import suppress


async def wait_for_initial_state(listener: asyncio.Task, ready: asyncio.Event, timeout: float = 30) -> None:
    """Wait for initial state, propagating listener failures without a timeout delay.

    The caller owns the listener and must stop it when the connection is closed.
    """
    waiter = asyncio.create_task(ready.wait())
    try:
        done, _ = await asyncio.wait((listener, waiter), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if listener in done:
            await listener
            raise ConnectionError("Music Assistant listener stopped before initial state was ready")
        if waiter not in done:
            raise TimeoutError("Timed out waiting for Music Assistant initial state")
    finally:
        waiter.cancel()
        with suppress(asyncio.CancelledError):
            await waiter
