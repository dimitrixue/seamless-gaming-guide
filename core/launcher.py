"""Run one local core.server gateway and one Qt HUD."""
import argparse
import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
from threading import Thread

from aiohttp import ClientTimeout, web

from core.runtime_paths import ROOT
from core.http_client import client_session

from core.server import create_app

HOST, PORT = "127.0.0.1", 17890
URL = f"http://{HOST}:{PORT}"


async def _serve(ready, port):
    app = create_app(discovery_dir=ROOT / "data/runtime/discovery", enable_poll_adapters=True)
    runner = web.AppRunner(app, shutdown_timeout=2)
    await runner.setup()
    try:
        try:
            await web.TCPSite(runner, HOST, port).start()
        except OSError as bind_error:
            # Only reuse a server that implements our health and catalog API.
            async with client_session(timeout=ClientTimeout(total=3)) as client:
                async with client.get(f"http://{HOST}:{port}/health", allow_redirects=False) as response:
                    health = await response.json()
                async with client.get(f"http://{HOST}:{port}/api/v1/games", allow_redirects=False) as response:
                    catalog = await response.json()
            if (health.get("status") != "ok" or "active_game_id" not in health
                    or not isinstance(catalog.get("games"), dict)):
                raise bind_error
            ready.set_result(None)
            return
        stop = asyncio.Event()
        ready.set_result((asyncio.get_running_loop(), stop))
        await stop.wait()
    finally:
        await runner.cleanup()


@contextmanager
def gateway(port=PORT):
    ready = Future()

    def run():
        try:
            asyncio.run(_serve(ready, port))
        except Exception as exc:
            if ready.done():
                raise
            ready.set_exception(exc)

    thread = Thread(target=run, name="core.server", daemon=True)
    thread.start()
    owned = ready.result()
    try:
        yield bool(owned)
    finally:
        if owned:
            loop, stop = owned
            loop.call_soon_threadsafe(stop.set)
        thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-in-capture", action="store_true")
    parser.add_argument("--always-on", action="store_true")
    parser.add_argument("--no-voice", action="store_true")
    args = parser.parse_args()
    from core import hud_overlay
    flags = ["--auto-switch", "--server", URL]
    if args.include_in_capture:
        flags.append("--include-in-capture")
    if args.always_on:
        flags.append("--always-on")
    if args.no_voice:
        flags.append("--no-voice")
    with gateway() as owned:
        print("[launcher]", "started" if owned else "reusing", URL, flush=True)
        return hud_overlay.main(flags)


if __name__ == "__main__":
    raise SystemExit(main())
