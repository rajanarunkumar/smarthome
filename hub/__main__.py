"""Run the hub:  python -m hub  [--port 8420]"""

from __future__ import annotations

import argparse
import logging
import sys

from . import deploy


def main() -> None:
    parser = argparse.ArgumentParser(description="Smart home hub")
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="address to listen on (default: this Mac only; phones connect through Tailscale)",
    )
    parser.add_argument("--port", type=int, default=8420)
    args = parser.parse_args()
    deploy.on_boot()             # right after an update: count this start, or go back to the previous version

    try:
        import uvicorn
        from .config import Secrets
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        origins = (Secrets().get("auth") or {}).get("origins") or [f"http://localhost:{args.port}"]
        print("\nSmart home hub")
        for origin in origins:
            print(f"  {origin}")
        print("  Sign in with Google, then turn on Face ID.\n", flush=True)
        sock = deploy.listen(args.host, args.port)
        # open streams (the live log, Ask Home) get a few seconds to finish, then the hub stops anyway
        server = uvicorn.Server(uvicorn.Config("hub.app:app", log_level="warning", timeout_graceful_shutdown=5))
        deploy.server = server
        server.run(sockets=[sock])
        failed = None if server.started else "It stopped while starting."
    except KeyboardInterrupt:
        return
    except SystemExit:
        failed = "It stopped while starting."
    except Exception as exc:  # noqa: BLE001 - after an update the previous version comes back; otherwise it's raised
        if not deploy.pending():
            raise
        failed = f"{type(exc).__name__}: {exc}"
    if failed:
        if deploy.go_back(failed):
            deploy.start_over()
        sys.exit(3)
    if deploy.restart_requested():
        deploy.start_over()


if __name__ == "__main__":
    main()
