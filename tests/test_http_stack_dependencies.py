"""httpcore's async-backend detection must take the real sniffio path.

httpcore._synchronization.current_async_library() does
``try: import sniffio / except ImportError: "asyncio"`` and is called
from the setup() of every httpcore AsyncLock/AsyncEvent/AsyncSemaphore
— lazily, per connection and per pool request. httpx >= 0.28 no longer
depends on sniffio, so an environment that installs only the declared
dependencies silently takes the fallback. A failed import is never
cached in sys.modules, so every setup re-runs the full import path
scan on the event loop: measured live 2026-12-23 at 168 _path_stat
calls per 4 ordinary requests, recurring indefinitely, with the loop
watchdog's stall samples landing inside importlib in ~52% of stalls.

Declaring sniffio makes the import succeed once and cache. The
function returns "asyncio" on both paths (verified against the live
bot, which is asyncio-only), so behaviour is identical — only the
repeated scan disappears. This test guards the dependency: it fails
in any environment where sniffio is missing, because then the import
inside current_async_library() falls back and nothing is cached.
"""
import asyncio
import sys

from httpcore._synchronization import current_async_library


def test_current_async_library_uses_installed_sniffio():
    async def probe():
        return current_async_library()

    sys.modules.pop("sniffio", None)
    assert asyncio.run(probe()) == "asyncio"
    # The silent fallback also returns "asyncio"; what proves the real
    # path was taken is that sniffio was actually imported and cached.
    assert "sniffio" in sys.modules
